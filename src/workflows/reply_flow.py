"""W6 工作流：收件箱轮询（ReplyWorkflow）与转化回流（ConversionWorkflow）。

模块名 reply_flow（编排）与 inbox（收件箱适配）、repositories/inbound_replies（DAO）分工命名。

边界：
- `ReplyWorkflow.poll` 只读收件箱 → 幂等落 `inbound_replies` → 匹配唯一时由
  `DAO.record_reply` 同事务推进 `platform_ack → business_response`；
  不匹配不猜、不发送、不自动回复。
- `ConversionWorkflow.record` 把成交/流失/商机登记到线索（可反查来源线索与请求），
  由 DAO 同事务推进阶段并记录当时档位快照；`feedback` 只产出校准报告与候选样本，
  不自动改分数、不自动改评测集。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from src import conversion, errors, guard, inbox
from src.result import Result


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class ReplyWorkflow:
    def __init__(self, dao: Any, inbox_adapter: Any = None) -> None:
        self.dao = dao
        self.inbox = inbox_adapter or inbox.FakeInboxAdapter()

    def poll(self, p: dict[str, Any]) -> Result:
        """拉取收件箱一次：幂等入库 + 唯一匹配才推进状态；不发送、不回复。"""
        limit = int(p.get("limit") or 50)
        if limit < 1 or limit > 200:
            return Result.failure(errors.INVALID_PARAMS, "limit 取值范围 1–200")
        operator = str(p.get("operator") or "reply.poll").strip() or "reply.poll"
        polled = self.inbox.poll(limit=limit)
        if not polled.ok:
            return polled
        items = polled.data.get("replies")
        if not isinstance(items, list):
            return Result.failure(errors.INVALID_PARAMS, "收件箱适配器返回的 replies 必须是数组")
        source_ref = str(polled.data.get("source_ref") or polled.data.get("source") or "inbox")
        results: list[dict[str, Any]] = []
        summary = {"polled": len(items), "inserted": 0, "existing": 0, "advanced": 0,
                   "unmatched": 0, "ambiguous": 0, "invalid": 0, "failed": 0}
        advanced_ids: list[str] = []
        for raw in items:
            try:
                reply = inbox.normalize_reply(raw)
            except guard.GuardError as exc:
                summary["invalid"] += 1
                results.append({"ok": False, "error": exc.code, "message": exc.message})
                continue
            candidates = self.dao.reply_match_candidates(
                platform=reply["platform"], target_id=reply["target_id"],
                channel=reply["channel"], account_id=reply["account_id"] or None)
            status, request_id = inbox.match_reply(reply, candidates)
            row = inbox.reply_row(dict(
                reply, request_id=request_id, match_status=status,
                evidence_ref=f"{source_ref}#{reply['external_id']}"[:200]))
            saved = self.dao.record_reply(row, operator=operator)
            if not saved.ok:
                summary["failed"] += 1
                results.append({"ok": False, "error": saved.error["code"],
                                "message": saved.error["message"],
                                "reply_id": reply["reply_id"]})
                continue
            data = saved.data
            if data.get("action") == "inserted":
                summary["inserted"] += 1
            else:
                summary["existing"] += 1
            if data.get("advanced"):
                summary["advanced"] += 1
                advanced_ids.append(data["request_id"])
            final_status = data.get("match_status") or status
            if final_status == "unmatched":
                summary["unmatched"] += 1
            elif final_status == "ambiguous":
                summary["ambiguous"] += 1
            results.append({
                "ok": True, "action": data.get("action"), "reply_id": data["reply_id"],
                "request_id": data.get("request_id"), "match_status": final_status,
                "intent": data.get("intent"), "advanced": bool(data.get("advanced")),
                "lead_id": data.get("lead_id"), "lead_stage": data.get("lead_stage"),
                "candidate_count": len(candidates),
            })
        return Result.success(
            dict(summary, advanced_requests=advanced_ids, items=results),
            evidence={"captured_at": _now(), "source": "reply.poll", "raw_ref": source_ref,
                      "note": "回复由收件箱回执驱动；不匹配不猜归属，不自动回复或发送"})

    def list(self, p: dict[str, Any]) -> Result:
        items = self.dao.list_replies(
            request_id=p.get("request_id"), match_status=p.get("match_status"),
            intent=p.get("intent"))
        return Result.success(
            {"items": items, "count": len(items)},
            evidence={"source": "reply.list",
                      "note": "只读本地收件箱检测记录；不代表已送达或已回复"})


class ConversionWorkflow:
    def __init__(self, dao: Any, report_root: Any = None) -> None:
        self.dao = dao
        self.report_root = report_root

    def record(self, p: dict[str, Any]) -> Result:
        """登记转化结果（opportunity/won/lost）；可由 lead_id 或 request_id 反查线索。"""
        outcome = str(p.get("outcome") or "")
        operator = p.get("operator")
        amount = p.get("amount")
        note = p.get("note")
        evidence_ref = p.get("evidence_ref")
        try:
            conversion.validate_conversion_input(outcome, operator, amount,
                                                 note, evidence_ref)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        lead_id = p.get("lead_id")
        request_id = p.get("request_id") or None
        reply_id = p.get("reply_id") or None
        if lead_id is not None and (not isinstance(lead_id, int) or isinstance(lead_id, bool)
                                    or lead_id <= 0):
            return Result.failure(errors.INVALID_PARAMS, "lead_id 必须是正整数")
        if request_id is None and lead_id is None:
            return Result.failure(errors.INVALID_PARAMS,
                                  "须提供 lead_id 或 request_id 以反查来源线索")
        if request_id is not None:
            request = self.dao.get_request(request_id)
            if request is None:
                return Result.failure(errors.INVALID_PARAMS, f"联络请求不存在：{request_id}")
            req_lead = self.dao.lead_id_for_request(request_id)
            if req_lead is None:
                return Result.failure(errors.CONVERSION_MISMATCH,
                                      "该请求无法反查到来源线索，请显式给 lead_id 并核对归属")
            if lead_id is not None and lead_id != req_lead:
                return Result.failure(errors.CONVERSION_MISMATCH,
                                      "lead_id 与请求反查到的线索不一致，禁止跨线索挪用")
            lead_id = req_lead
            if reply_id is None:
                matched = self.dao.list_replies(request_id=request_id, match_status="matched")
                if matched:
                    reply_id = matched[-1]["reply_id"]
        lead = self.dao.get_lead(lead_id)
        if lead is None:
            return Result.failure(errors.INVALID_PARAMS, f"线索不存在：{lead_id}")
        occurred_at = str(p.get("occurred_at") or "").strip() or _now()
        currency = str(p.get("currency") or "CNY").strip() or "CNY"
        assert lead_id is not None  # 已反查到线索才会登记
        row = {
            "conversion_id": conversion.stable_conversion_id(
                lead_id=lead_id, outcome=outcome, occurred_at=occurred_at),
            "lead_id": lead_id, "request_id": request_id, "reply_id": reply_id,
            "outcome": outcome, "amount": amount, "currency": currency, "note": note,
            "evidence_ref": evidence_ref, "operator": str(operator).strip(),
            "occurred_at": occurred_at,
        }
        return self.dao.record_conversion(row)

    def list(self, p: dict[str, Any]) -> Result:
        items = self.dao.list_conversions(
            lead_id=p.get("lead_id"), outcome=p.get("outcome"),
            request_id=p.get("request_id"))
        return Result.success(
            {"items": items, "count": len(items)},
            evidence={"source": "conversion.list",
                      "note": "只读转化登记；不代表自动联络或回填分数"})

    def feedback(self, p: dict[str, Any]) -> Result:
        """产出转化回流校准报告（按当时档位分桶）与判定器候选样本；不自动改分数/评测集。"""
        trace = self.dao.conversion_trace()
        summary = conversion.calibration(trace)
        samples = conversion.candidate_samples(trace)
        generated_at = _now()
        paths = conversion.write_feedback(summary, samples, root=self.report_root,
                                          generated_at=generated_at)
        return conversion.feedback_result(
            summary, samples, paths)
