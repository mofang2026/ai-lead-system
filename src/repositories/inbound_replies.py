"""W6 回复检测与转化回流（inbound_replies / contact_events / conversions / v_conversion_trace）。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import (
    CONVERSION_COLUMNS, REPLY_COLUMNS, _CONVERSION_SNAPSHOT_COLUMNS,
    _RepositoryMixin, _now, _sha256_text,
)

class ReplyConversionRepository(_RepositoryMixin):
    # ---- W6 回复检测与转化回流（迁移 007）---------------------------------
    # 具名写入契约：
    #   1. record_reply() 同事务完成「回复入库 + platform_ack→business_response +
    #      线索 stage→responded + lead_events/contact_events 留痕」，唯一由真实回执驱动；
    #   2. advance_to_user_confirmed() / advance_with_reply() 收口手工推进，所有转移过 guard；
    #   3. record_conversion() 同事务完成「成交入库 + 线索 stage→won/lost/responded +
    #      可选 request→user_confirmed + 事件留痕」，并记录登记当时分数快照。

    def _lead_id_for_request(self, conn: sqlite3.Connection,
                             request: dict[str, Any]) -> int | None:
        """request → 来源线索：优先经草稿绑定，其次按 platform + target_id 回查。"""
        if request.get("draft_id"):
            row = conn.execute("SELECT lead_id FROM contact_drafts WHERE draft_id = ?",
                               (request["draft_id"],)).fetchone()
            if row is not None:
                return int(row["lead_id"])
        row = conn.execute(
            "SELECT id FROM lead_creators WHERE platform = ? AND creator_id = ?",
            (request["platform"], request["target_id"])).fetchone()
        return int(row["id"]) if row is not None else None

    def lead_id_for_request(self, request_id: str) -> int | None:
        """公开的 request → 线索反查（仅供工作流解析归属，不修改数据）。"""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_requests WHERE request_id = ?",
                               (request_id,)).fetchone()
            if row is None:
                return None
            return self._lead_id_for_request(conn, dict(row))

    def _advance_business_response(self, conn: sqlite3.Connection, request: dict[str, Any],
                                   *, reply_id: str, operator: str,
                                   note: str | None = None) -> dict[str, Any]:
        """在调用方事务内推进 platform_ack → business_response 并留痕（须先过 guard）。"""
        current = request["state"]
        guard.assert_transition(current, "business_response")
        now = _now()
        conn.execute(
            "UPDATE contact_requests SET state = 'business_response', "
            "evidence_level = 'business-response', updated_at = ? WHERE request_id = ?",
            (now, request["request_id"]))
        event_id = conn.execute(
            "INSERT INTO contact_events (request_id, from_state, to_state, operator, "
            "reply_id, note, created_at) VALUES (?, ?, 'business_response', ?, ?, ?, ?)",
            (request["request_id"], current, operator, reply_id, note, now)).lastrowid
        lead_id = self._lead_id_for_request(conn, request)
        lead_stage = None
        lead_event_id = None
        if lead_id is not None:
            lead = conn.execute("SELECT stage FROM lead_creators WHERE id = ?",
                                (lead_id,)).fetchone()
            stage = lead["stage"] if lead is not None else None
            if stage is not None and stage not in ("responded", "won", "lost"):
                conn.execute("UPDATE lead_creators SET stage = 'responded' WHERE id = ?",
                             (lead_id,))
                lead_event_id = conn.execute(
                    "INSERT INTO lead_events (lead_id, event_type, from_value, to_value, "
                    "operator, detail, created_at) VALUES (?, 'restage', ?, 'responded', ?, ?, ?)",
                    (lead_id, stage, operator,
                     json.dumps({"reply_id": reply_id, "request_id": request["request_id"],
                                 "source": "reply.poll"}, ensure_ascii=False),
                     now)).lastrowid
                stage = "responded"
            lead_stage = stage
        return {"event_id": event_id, "lead_id": lead_id, "lead_stage": lead_stage,
                "lead_event_id": lead_event_id}

    def reply_targets(self, *, channel: str = "email") -> list[str]:
        """已知联络目标（小写去重）：第 3 步 IMAP 收件箱只保留这些发件人的邮件。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT lower(trim(target_id)) AS target FROM contact_requests "
                "WHERE channel = ? AND target_id IS NOT NULL AND trim(target_id) <> '' "
                "ORDER BY target", (channel,)).fetchall()
        return [str(r["target"]) for r in rows if r["target"]]

    def reply_match_candidates(self, *, platform: str, target_id: str, channel: str,
                               account_id: str | None = None) -> list[dict[str, Any]]:
        """可接收回复归属的请求：仅 platform_ack / business_response 两个状态。"""
        sql = ("SELECT request_id, state FROM contact_requests WHERE platform = ? "
               "AND target_id = ? AND channel = ? "
               "AND state IN ('platform_ack','business_response')")
        args: list[Any] = [platform, target_id, channel]
        if account_id:
            sql += " AND account_id = ?"
            args.append(account_id)
        sql += " ORDER BY id DESC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def get_reply(self, reply_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM inbound_replies WHERE reply_id = ?",
                               (reply_id,)).fetchone()
        return dict(row) if row else None

    def list_replies(self, *, request_id: str | None = None,
                     match_status: str | None = None,
                     intent: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM inbound_replies WHERE 1 = 1", []
        for column, value in (("request_id", request_id), ("match_status", match_status),
                              ("intent", intent)):
            if value is not None:
                sql += f" AND {column} = ?"
                args.append(value)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def record_reply(self, row: dict[str, Any], *, operator: str = "reply.poll") -> Result:
        """回复入库并（匹配唯一且请求为 platform_ack 时）同事务推进到 business_response。

        列值来自 replies.reply_row()；同 reply_id 幂等，不重复推送状态、不重复写事件。
        """
        unknown = sorted(set(row) - set(REPLY_COLUMNS))
        missing = sorted(set(REPLY_COLUMNS) - set(row))
        if unknown or missing:
            return Result.failure(errors.INVALID_PARAMS,
                                  f"回复列不合契约：未知 {unknown}，缺少 {missing}")
        for key in ("reply_id", "platform", "channel", "external_id", "target_id"):
            if not str(row.get(key) or "").strip():
                return Result.failure(errors.INVALID_PARAMS, f"回复字段 {key} 必填")
        if row.get("channel") not in ("comment", "dm", "email", "manual"):
            return Result.failure(errors.INVALID_PARAMS, "回复通道取值不合法")
        if row.get("match_status") not in ("matched", "unmatched", "ambiguous"):
            return Result.failure(errors.INVALID_PARAMS, "match_status 取值不合法")
        if row.get("intent") not in ("positive", "neutral", "negative",
                                     "unsubscribe", "auto_reply", "unknown"):
            return Result.failure(errors.INVALID_PARAMS, "回复意图取值不合法")
        body = str(row.get("body") or "")
        if not body.strip():
            return Result.failure(errors.INVALID_PARAMS, "回复正文为空，拒绝入库")
        if row.get("body_hash") != _sha256_text(body):
            return Result.failure(errors.INVALID_PARAMS, "回复正文哈希不一致，拒绝入库")
        matched = row.get("match_status") == "matched"
        if matched and not str(row.get("request_id") or "").strip():
            return Result.failure(errors.INVALID_PARAMS, "matched 回复必须绑定 request_id")
        if not matched and row.get("request_id") is not None:
            return Result.failure(errors.INVALID_PARAMS,
                                  "未匹配/歧义回复不得绑定 request_id")
        payload = {c: row.get(c) for c in REPLY_COLUMNS}
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM inbound_replies WHERE reply_id = ?", (payload["reply_id"],)
            ).fetchone()
            if existing is not None:
                return Result.success(
                    {"action": "existing", "reply_id": existing["reply_id"],
                     "request_id": existing["request_id"],
                     "match_status": existing["match_status"],
                     "intent": existing["intent"], "advanced": False,
                     "lead_id": None, "lead_stage": None, "lead_event_id": None,
                     "event_id": None},
                    evidence={"source": "dao.record_reply",
                              "note": "同 reply_id 幂等返回，不重复推进状态"})
            advanced = False
            lead_info: dict[str, Any] = {}
            event_id = None
            if matched:
                request = conn.execute(
                    "SELECT * FROM contact_requests WHERE request_id = ?",
                    (payload["request_id"],)).fetchone()
                if request is None:
                    return Result.failure(errors.INVALID_PARAMS,
                                          f"匹配的请求不存在：{payload['request_id']}")
                request_dict = dict(request)
                state = request_dict["state"]
                if state == "platform_ack":
                    try:
                        lead_info = self._advance_business_response(
                            conn, request_dict, reply_id=str(payload["reply_id"]),
                            operator=operator, note="收件箱回复回执驱动")
                    except guard.GuardError as exc:
                        return Result.failure(exc.code, exc.message)
                    advanced = True
                    event_id = lead_info.get("event_id")
                elif state == "business_response":
                    lead_id = self._lead_id_for_request(conn, request_dict)
                    stage = None
                    if lead_id is not None:
                        lrow = conn.execute("SELECT stage FROM lead_creators WHERE id = ?",
                                            (lead_id,)).fetchone()
                        stage = lrow["stage"] if lrow is not None else None
                    lead_info = {"lead_id": lead_id, "lead_stage": stage,
                                 "lead_event_id": None}
                else:
                    # 请求已不在可接收回复的状态（如已结案/拒绝）：降级为未匹配，不猜归属
                    payload["match_status"] = "unmatched"
                    payload["request_id"] = None
            conn.execute(
                "INSERT INTO inbound_replies (" + ", ".join(REPLY_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in REPLY_COLUMNS) + ")",
                tuple(payload[c] for c in REPLY_COLUMNS))
        return Result.success(
            {"action": "inserted", "reply_id": payload["reply_id"],
             "request_id": payload["request_id"], "match_status": payload["match_status"],
             "intent": payload["intent"], "advanced": advanced,
             "lead_id": lead_info.get("lead_id"), "lead_stage": lead_info.get("lead_stage"),
             "lead_event_id": lead_info.get("lead_event_id"), "event_id": event_id},
            evidence={"source": "dao.record_reply",
                      "note": "回复入库与状态推进同事务；受理≠送达、已读≠回应"})

    def advance_with_reply(self, request_id: str, reply_id: str, *,
                           operator: str = "contact.advance",
                           note: str | None = None) -> Result:
        """受控的 platform_ack → business_response：reply_id 必须是已匹配该请求的真实回复。"""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_requests WHERE request_id = ?",
                               (request_id,)).fetchone()
            if row is None:
                return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
            reply = conn.execute(
                "SELECT * FROM inbound_replies WHERE reply_id = ?", (reply_id,)
            ).fetchone()
            if reply is None or reply["request_id"] != request_id \
                    or reply["match_status"] != "matched":
                return Result.failure(
                    errors.REPLY_EVIDENCE_REQUIRED,
                    "缺少绑定该请求的真实回复回执；platform_ack→business_response 不人工改库")
            try:
                guard.assert_contact_advance(
                    row["state"], "business_response", reply_id=reply_id)
                lead_info = self._advance_business_response(
                    conn, dict(row), reply_id=reply_id, operator=operator, note=note)
            except guard.GuardError as exc:
                return Result.failure(exc.code, exc.message)
        return Result.success(
            {"request_id": request_id, "state": "business_response",
             "evidence_level": "business-response", "reply_id": reply_id,
             "event_id": lead_info.get("event_id"), "lead_id": lead_info.get("lead_id"),
             "lead_stage": lead_info.get("lead_stage")},
            evidence={"source": "dao.advance_with_reply",
                      "note": "由真实回复回执驱动，非人工改库"})

    def advance_to_user_confirmed(self, request_id: str, *, operator: str,
                                  note: str | None = None,
                                  conversion_id: str | None = None) -> Result:
        """business_response → user_confirmed：须显式用户确认 + 操作人，写 contact_events。"""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_requests WHERE request_id = ?",
                               (request_id,)).fetchone()
            if row is None:
                return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
            try:
                guard.assert_contact_advance(
                    row["state"], "user_confirmed", user_confirmed=True,
                    operator=operator)
            except guard.GuardError as exc:
                return Result.failure(exc.code, exc.message)
            now = _now()
            conn.execute(
                "UPDATE contact_requests SET state = 'user_confirmed', "
                "evidence_level = 'user-confirmed-app', updated_at = ? WHERE request_id = ?",
                (now, request_id))
            event_id = conn.execute(
                "INSERT INTO contact_events (request_id, from_state, to_state, operator, "
                "conversion_id, note, created_at) VALUES (?, ?, 'user_confirmed', ?, ?, ?, ?)",
                (request_id, row["state"], operator.strip(), conversion_id, note,
                 now)).lastrowid
        return Result.success(
            {"request_id": request_id, "state": "user_confirmed",
             "evidence_level": "user-confirmed-app", "operator": operator.strip(),
             "event_id": event_id},
            evidence={"source": "dao.advance_to_user_confirmed",
                      "note": "用户核实结案；受理≠送达、已读≠回应"})

    def list_contact_events(self, *, request_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM contact_events WHERE 1 = 1", []
        if request_id is not None:
            sql += " AND request_id = ?"
            args.append(request_id)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def record_conversion(self, row: dict[str, Any]) -> Result:
        """成交/流失/商机登记 + 线索阶段推进 + 可选请求结案；同事务，带登记当时分数快照。"""
        unknown = sorted(set(row) - set(CONVERSION_COLUMNS))
        missing = sorted(set(CONVERSION_COLUMNS) - set(row))
        if unknown or missing:
            return Result.failure(errors.INVALID_PARAMS,
                                  f"转化列不合契约：未知 {unknown}，缺少 {missing}")
        failure = self._guard(guard.assert_conversion_record, row.get("outcome"),
                              row.get("operator"), row.get("amount"))
        if failure is not None:
            return failure
        for key in ("conversion_id", "operator", "occurred_at", "currency"):
            if not str(row.get(key) or "").strip():
                return Result.failure(errors.INVALID_PARAMS, f"转化字段 {key} 必填")
        if not isinstance(row.get("lead_id"), int) or isinstance(row.get("lead_id"), bool) \
                or row["lead_id"] <= 0:
            return Result.failure(errors.INVALID_PARAMS, "lead_id 必须是正整数")
        with self.connect() as conn:
            lead = conn.execute("SELECT * FROM lead_creators WHERE id = ?",
                                (row["lead_id"],)).fetchone()
            if lead is None:
                return Result.failure(errors.INVALID_PARAMS,
                                      f"线索不存在：{row['lead_id']}")
            lead = dict(lead)
            if lead["qualified"] != 1:
                return Result.failure(errors.INVALID_PARAMS,
                                      "转化结果必须绑定合格线索，不把无效样本计入回流")
            existing = conn.execute(
                "SELECT * FROM conversions WHERE conversion_id = ?",
                (row["conversion_id"],)).fetchone()
            if existing is not None:
                existed_request = None
                if existing["request_id"]:
                    existed_request = conn.execute(
                        "SELECT state FROM contact_requests WHERE request_id = ?",
                        (existing["request_id"],)).fetchone()
                return Result.success(
                    {"action": "existing", "conversion_id": existing["conversion_id"],
                     "lead_id": existing["lead_id"], "outcome": existing["outcome"],
                     "lead_stage": lead["stage"],
                     "request_state": existed_request["state"] if existed_request else None,
                     "user_confirmed": False, "lead_event_id": None,
                     "event_id": None},
                    evidence={"source": "dao.record_conversion",
                              "note": "同 conversion_id 幂等返回，不重复推进"})
            if lead["stage"] in ("won", "lost"):
                return Result.failure(errors.DUPLICATE,
                                      f"线索已处于终态 {lead['stage']}，不重复登记或改写")
            request_id = row.get("request_id") or None
            reply_id = row.get("reply_id") or None
            request = None
            if request_id is not None:
                request = conn.execute(
                    "SELECT * FROM contact_requests WHERE request_id = ?",
                    (request_id,)).fetchone()
                if request is None:
                    return Result.failure(errors.INVALID_PARAMS,
                                          f"联络请求不存在：{request_id}")
                request = dict(request)
                if request["platform"] != lead["platform"] \
                        or request["target_id"] != lead["creator_id"]:
                    return Result.failure(errors.CONVERSION_MISMATCH,
                                          "请求与线索不匹配，禁止跨线索挪用")
                if request["state"] not in ("business_response", "user_confirmed"):
                    return Result.failure(
                        errors.CONVERSION_MISMATCH,
                        f"请求状态 {request['state']} 尚未收到业务回应，不能登记转化结果")
            if reply_id is not None:
                reply = conn.execute(
                    "SELECT * FROM inbound_replies WHERE reply_id = ?", (reply_id,)
                ).fetchone()
                if reply is None:
                    return Result.failure(errors.INVALID_PARAMS,
                                          f"回复不存在：{reply_id}")
                if reply["match_status"] != "matched" \
                        or reply["platform"] != lead["platform"] \
                        or reply["target_id"] != lead["creator_id"] \
                        or (request_id is not None and reply["request_id"] != request_id):
                    return Result.failure(errors.CONVERSION_MISMATCH,
                                          "回复与线索/请求不匹配，禁止挪用到本线索")
                if request is None and reply["request_id"]:
                    request_row = conn.execute(
                        "SELECT * FROM contact_requests WHERE request_id = ?",
                        (reply["request_id"],)).fetchone()
                    request = dict(request_row) if request_row is not None else None
            # 阶段：won/lost 为终态；opportunity 只把线索推进到 responded
            target_stage = {"opportunity": "responded", "won": "won", "lost": "lost"}[
                row["outcome"]]
            lead_event_id = None
            stage_after = lead["stage"]
            if lead["stage"] != target_stage:
                order = {"new": 0, "scored": 1, "reviewing": 2, "contacted": 3,
                         "responded": 4, "won": 5, "lost": 5}
                if order.get(target_stage, 0) < order.get(lead["stage"], 0):
                    return Result.failure(errors.CONVERSION_MISMATCH,
                                          "线索阶段不可回退")
                conn.execute("UPDATE lead_creators SET stage = ? WHERE id = ?",
                             (target_stage, lead["id"]))
                lead_event_id = conn.execute(
                    "INSERT INTO lead_events (lead_id, event_type, from_value, to_value, "
                    "operator, detail, created_at) VALUES (?, 'restage', ?, ?, ?, ?, ?)",
                    (lead["id"], lead["stage"], target_stage, row["operator"],
                     json.dumps({"conversion_id": row["conversion_id"],
                                 "outcome": row["outcome"], "request_id": request_id,
                                 "reply_id": reply_id, "source": "conversion.record"},
                                ensure_ascii=False), _now())).lastrowid
                stage_after = target_stage
            snapshot = {
                "score_at_record": lead.get("score"),
                "grade_at_record": lead.get("grade"),
                "score_version_at_record": lead.get("score_version"),
            }
            insert_cols = CONVERSION_COLUMNS + _CONVERSION_SNAPSHOT_COLUMNS
            insert_vals = {**{c: row.get(c) for c in CONVERSION_COLUMNS}, **snapshot}
            conn.execute(
                "INSERT INTO conversions (" + ", ".join(insert_cols) + ") VALUES ("
                + ", ".join("?" for _ in insert_cols) + ")",
                tuple(insert_vals[c] for c in insert_cols))
            user_confirmed = False
            event_id = None
            if (request is not None and request["state"] == "business_response"
                    and row["outcome"] in ("won", "lost")):
                # 只有成交/流失才算「用户核实结案」；opportunity 仍停在 business_response
                try:
                    guard.assert_transition("business_response", "user_confirmed")
                except guard.GuardError as exc:
                    return Result.failure(exc.code, exc.message)
                now = _now()
                conn.execute(
                    "UPDATE contact_requests SET state = 'user_confirmed', "
                    "evidence_level = 'user-confirmed-app', updated_at = ? "
                    "WHERE request_id = ?", (now, request["request_id"]))
                event_id = conn.execute(
                    "INSERT INTO contact_events (request_id, from_state, to_state, operator, "
                    "reply_id, conversion_id, note, created_at) "
                    "VALUES (?, 'business_response', 'user_confirmed', ?, ?, ?, ?, ?)",
                    (request["request_id"], row["operator"], reply_id,
                     row["conversion_id"], f"conversion:{row['outcome']}", now)).lastrowid
                user_confirmed = True
                request = dict(request, state="user_confirmed")
        return Result.success(
            {"action": "inserted", "conversion_id": row["conversion_id"],
             "lead_id": lead["id"], "outcome": row["outcome"], "lead_stage": stage_after,
             "request_id": request["request_id"] if request is not None else None,
             "request_state": request["state"] if request is not None else None,
             "user_confirmed": user_confirmed, "lead_event_id": lead_event_id,
             "event_id": event_id, "snapshot": snapshot},
            evidence={"source": "dao.record_conversion",
                      "note": "成交结果可反查来源线索；不自动回填分数、不自动改评测集"})

    def list_conversions(self, *, lead_id: int | None = None,
                         outcome: str | None = None,
                         request_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM conversions WHERE 1 = 1", []
        for column, value in (("lead_id", lead_id), ("outcome", outcome),
                              ("request_id", request_id)):
            if value is not None:
                sql += f" AND {column} = ?"
                args.append(value)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def conversion_trace(self, *, conversion_id: str | None = None) -> list[dict[str, Any]]:
        """只读 v_conversion_trace：conversion → 线索 → 请求 → 草稿 → 回复。"""
        sql, args = "SELECT * FROM v_conversion_trace", []
        if conversion_id is not None:
            sql += " WHERE conversion_id = ?"
            args.append(conversion_id)
        sql += " ORDER BY occurred_at, id"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

