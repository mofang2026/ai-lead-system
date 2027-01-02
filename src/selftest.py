"""P0 + P1 + P2 + P3 从零建库验收清单（原 src/main.py::cmd_selftest）。

工程化清单第 2 项：把 701 行验收逻辑从 CLI 入口里抽出来，独立成模块，
`src/main.py` 只留一层薄封装（`cmd_selftest` 内延迟导入本模块，避免循环导入）。

口径不变：验收基线固定用 fake 读适配器，不触网、不写真实平台，
跑完打印 171 项检查的结论；任何一项失败即以退出码 1 结束。
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from src import errors, guard, router
from src.adapters.fake import FakeReadAdapter
from src.adapters.platform_write import RelayPlatformAdapter
from src.registry import build_registry
from src.workflows import lead_hunting as hunting
from src.workflows.interaction import Interaction

# main 加载完毕之后才导入本模块（cmd_selftest 内延迟导入），此处不会形成循环
from src.main import SAMPLE_CREATOR, build, build_stack


def run(args: argparse.Namespace) -> int:
    """P0 + P1 + P2 + P3 验收：无需真实平台调用即可跑通全链路。"""
    # 验收基线固定用 fake 读适配器；即便外部设了 --read-adapter rss 也不污染
    for key in ("READ_ADAPTER", "RSS_FEEDS", "RSS_FEED", "RSS_FILE", "RSS_TIMEOUT"):
        os.environ.pop(key, None)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        checks.append((name, bool(condition), detail))

    with tempfile.TemporaryDirectory() as tmp:
        dao, reg = build(Path(tmp) / "lead.db")

        pre = reg.call("lead.check_creator", {"platform": "fake", "creator_id": "10001"})
        check("去重检查未命中", pre.ok and pre.data.get("exists") is False)

        first = reg.call("lead.record_creator", SAMPLE_CREATOR)
        check("首次写入 inserted", first.ok and first.data.get("action") == "inserted",
              first.to_json() if not first.ok else "")

        again = reg.call("lead.record_creator", SAMPLE_CREATOR)
        check("重复写入 updated", again.ok and again.data.get("action") == "updated",
              again.to_json() if not again.ok else "")
        check("行数仍为 1", dao.count_leads() == 1, f"count={dao.count_leads()}")

        post = reg.call("lead.check_creator", {"platform": "fake", "creator_id": "10001"})
        check("去重检查已命中", post.ok and post.data.get("exists") is True)

        unknown = reg.call("no.such.tool", {})
        check("未知工具被注册表拒绝",
              bool(not unknown.ok and unknown.error and unknown.error["code"] == errors.UNKNOWN_TOOL))

        bad_id = dict(SAMPLE_CREATOR, creator_id="https://fake.example.com/u/10001")
        r_bad = reg.call("lead.record_creator", bad_id)
        check("短链当 creator_id 被拒绝",
              bool(not r_bad.ok and r_bad.error and r_bad.error["code"] == errors.INVALID_PARAMS))

        over = reg.call("hunter.list_works", {"platform": "fake", "creator_id": "10001", "limit": 12})
        check("list_works limit 上限 10 生效",
              bool(not over.ok and over.error and over.error["code"] == errors.INVALID_PARAMS))

        works = reg.call("hunter.list_works", {"platform": "fake", "creator_id": "10001", "limit": 10})
        check("假适配器返回前 10 个作品", works.ok and len(works.data.get("works", [])) == 10)

        failing = build_registry(dao, FakeReadAdapter(fail_with=errors.RATE_LIMITED))
        limited = failing.call("hunter.search", {"platform": "fake", "keyword": "品牌设计"})
        check("限频单独上报且不带无潜客结论",
              bool(not limited.ok and limited.error and limited.error["code"] == errors.RATE_LIMITED))

        post_rec = reg.call("lead.record_post", {
            "platform": "fake", "post_url": "https://fake.example.com/p/7001", "strategy": "B",
        })
        check("帖子幂等登记", post_rec.ok and post_rec.data.get("replied") == 0)

        hit = router.route("帮我找客户的线索")
        check("薄路由命中 lead_hunting", hit["capability"] == "workflow" and hit["phase"] == "P1")
        check("P1 能力包可按需加载",
              "Lead Hunting" in router.load_pack("workflows/lead_hunting.md"))
        check("P2 路由已登记", router.route("回复客户私信")["phase"] == "P2")
        check("P2 能力包可按需加载",
              "Interaction" in router.load_pack("workflows/interaction.md"))
        check("未落地能力包显式报缺口",
              "能力缺口" in router.load_pack("workflows/p3_cron.md"))

        check("系统提示只暴露 name/description/capability",
              all(set(d) == {"name", "description", "capability"} for d in reg.descriptions()))
        check("护栏清单已登记 10 条", len(guard.GUARD_RULES) == 10)
        check("report.write 已注册", reg.spec("report.write") is not None)

        # ---- P1 验收 ----
        report_root = Path(tmp) / "reports"
        p1_dao, p1_reg = build(Path(tmp) / "p1.db", report_root=report_root)
        p1 = hunting.run(hunting.Scope(strategy="A", max_explore=10),
                         p1_dao, p1_reg, report_root=report_root)
        check("P1 报告双份落盘",
              p1.ok and Path(p1.data["md_path"]).exists() and Path(p1.data["json_path"]).exists(),
              "" if p1.ok else p1.to_json())
        payload = json.loads(Path(p1.data["json_path"]).read_text(encoding="utf-8"))
        check("四项计数齐全",
              all(k in payload["counts"] for k in ("explored", "matched", "skipped", "unverifiable")))
        check("四项计数之和等于探索量",
              sum(payload["counts"][k] for k in ("matched", "skipped", "unverifiable"))
              == payload["counts"]["explored"])
        check("策略 A 只取前 10 作品",
              all(s.get("works_analyzed", 0) <= 10 * s.get("explored", 0)
                  for s in payload["by_strategy"].values()))
        check("同行被排除", payload["counts"]["skipped"] >= 1)
        check("报告不含无潜客结论",
              "无潜客" not in Path(p1.data["md_path"]).read_text(encoding="utf-8"))
        check("report.write 工具可调用", p1_reg.call("report.write", {"report": payload}).ok)

        lim_dao, lim_reg = build(Path(tmp) / "lim.db", fail_with=errors.RATE_LIMITED,
                                 report_root=report_root)
        lim = hunting.run(hunting.Scope(strategy="A"), lim_dao, lim_reg, report_root=report_root)
        lim_payload = json.loads(Path(lim.data["json_path"]).read_text(encoding="utf-8"))
        check("限频单列为采集状态",
              any(s["status"] == "rate_limited" for s in lim_payload["collection_status"]))
        check("限频报告不含无潜客结论",
              "无潜客" not in Path(lim.data["md_path"]).read_text(encoding="utf-8"))

        # ---- P2 验收（方案 §9 四条 + §10 反向必测）----
        log_root = Path(tmp) / "logs"
        p2_dao, p2_reg = build(Path(tmp) / "p2.db", log_root=log_root)
        base: dict[str, Any] = {
            "platform": "fake", "account_id": "me@example.com",
            "target_id": "ops@example.com", "channel": "email",
            "content": "您好，看到您在找品牌视觉设计服务，想介绍我们的方案。",
            "target_type": "email", "authorized": True,
        }
        check("contact.* 三个工具已注册",
              all(p2_reg.spec(n) is not None for n in
                  ("contact.preview", "contact.confirm", "contact.status")))
        p2_reg.call("lead.record_creator", dict(
            SAMPLE_CREATOR, creator_id="ops@example.com",
            homepage_url="https://fake.example.com/u/ops"))
        p2_reg.call("lead.record_post", {
            "platform": "fake", "post_url": "https://fake.example.com/p/7001",
            "strategy": "B",
        })

        pv = p2_reg.call("contact.preview", base)
        check("预览/授权不提交、不产生回执",
              pv.ok and pv.data["state"] == "authorized" and pv.data["receipt_path"] is None,
              "" if pv.ok else pv.to_json())
        rid, digest = pv.data["request_id"], pv.data["content_hash"]
        st = p2_reg.call("contact.status", {"request_id": rid})
        check("status 只读本地回执且证据等级为 none",
              st.ok and st.data["state"] == "authorized" and st.data["evidence_level"] == "none")
        check("同目标同内容预览幂等",
              p2_reg.call("contact.preview", base).data.get("action") == "existing")

        cf = p2_reg.call("contact.confirm", {"request_id": rid, "content_hash": digest})
        check("端到端邮件联络推进到 platform_ack",
              cf.ok and cf.data["state"] == "platform_ack", "" if cf.ok else cf.to_json())
        check("证据等级为 platform-ack",
              cf.ok and cf.data["evidence_level"] == "platform-ack")
        check("回执落盘", cf.ok and bool(cf.data["receipt_path"])
              and Path(cf.data["receipt_path"]).exists())
        check("回执脱敏不写正文全文",
              cf.ok and base["content"] not in
              Path(cf.data["receipt_path"]).read_text(encoding="utf-8"))
        check("v_contactable 排除已联络目标",
              all(r["creator_id"] != "ops@example.com" for r in p2_dao.contactable()))
        check("platform_ack 不写 replied=1",
              (p2_dao.mark_post_replied(
                  platform="fake", post_url="https://fake.example.com/p/7001",
                  strategy="B", request_id=rid,
              ).error or {})["code"] == errors.INVALID_PARAMS)

        dup = p2_reg.call("contact.confirm", {"request_id": rid, "content_hash": digest})
        check("已结案请求重复 confirm 被拒",
              bool(not dup.ok and dup.error and dup.error["code"] == errors.DUPLICATE))

        # 预览内容篡改
        pv2 = p2_reg.call("contact.preview", dict(base, target_id="ceo@example.com"))
        bad = p2_reg.call("contact.confirm", {"request_id": pv2.data["request_id"],
                                              "content_hash": "0" * 64})
        check("预览内容篡改返回 PREVIEW_MISMATCH",
              bool(not bad.ok and bad.error and bad.error["code"] == errors.PREVIEW_MISMATCH))
        # 未授权提交
        pv3 = p2_reg.call("contact.preview",
                          dict(base, target_id="hr@example.com", authorized=False))
        check("未授权预览保持 preview", pv3.data["state"] == "preview")
        noauth = p2_reg.call("contact.confirm", {"request_id": pv3.data["request_id"],
                                                 "content_hash": pv3.data["content_hash"]})
        check("未授权提交返回 AUTH_MISSING",
              bool(not noauth.ok and noauth.error and noauth.error["code"] == errors.AUTH_MISSING))
        # 无来源帖子不编造 URL
        fab = p2_reg.call("contact.preview", dict(
            base, target_id="fake-source@example.com", has_real_source=False,
            source_url="https://fake.example.com/p/9999"))
        check("无真实来源时编造 source_url 被拒",
              bool(not fab.ok and fab.error and fab.error["code"] == errors.INVALID_PARAMS))
        # L2 已启用，但未接入组合须经 preflight 报缺口且不进入提交链
        l2 = p2_reg.call("contact.preview", dict(
            base, channel="dm", target_id="l2-gap@example.com"))
        check("L2 通道已启用且预览可生成",
              l2.ok and l2.data["state"] == "authorized", "" if l2.ok else l2.to_json())
        l2cf = p2_reg.call("contact.confirm", {
            "request_id": l2.data["request_id"], "content_hash": l2.data["content_hash"]})
        check("未接入组合经 preflight 报能力缺口且不推进状态",
              bool(bool(not l2cf.ok and l2cf.error and l2cf.error["code"] == errors.CAPABILITY_MISSING)
                  and (p2_dao.get_request(l2.data["request_id"]) or {})["state"] == "authorized"))
        manual = p2_reg.call("contact.preview", dict(base, channel="manual"))
        check("未启用通道 manual 显式报能力缺口",
              bool(not manual.ok and manual.error and manual.error["code"] == errors.CAPABILITY_MISSING))
        # 状态机不可跳级
        check("状态机禁止跳级 platform_ack → user_confirmed",
              not guard.can_transition("platform_ack", "user_confirmed"))

        # unknown 重发 + 换编号绕过
        unk_dao, unk_reg = build(Path(tmp) / "unknown.db",
                                 channel_outcome="unknown", log_root=log_root)
        upv = unk_reg.call("contact.preview", base)
        ucf = unk_reg.call("contact.confirm", {"request_id": upv.data["request_id"],
                                               "content_hash": upv.data["content_hash"]})
        check("unknown 结果保留回执",
              ucf.ok and ucf.data["state"] == "unknown"
              and Path(ucf.data["receipt_path"]).exists())
        resend = unk_reg.call("contact.confirm", {"request_id": upv.data["request_id"],
                                                  "content_hash": upv.data["content_hash"]})
        check("unknown 重发被拒",
              bool(not resend.ok and resend.error and resend.error["code"] == errors.UNKNOWN_RESULT))
        bypass = unk_reg.call("contact.preview", dict(base, content="换内容试图绕过"))
        check("换 request_id 重发 unknown 被拒",
              bool(not bypass.ok and bypass.error and bypass.error["code"] == errors.DUPLICATE))

        # 外部证据推进到用户核实结案，才允许 replied=1
        inter = Interaction(unk_dao)
        # 用 p2 的已结案请求演示合法链
        check("platform_ack → business_response 合法",
              p2_dao.set_state(rid, "business_response").ok)
        check("business_response → user_confirmed 合法",
              p2_dao.set_state(rid, "user_confirmed").ok)
        check("用户核实结案证据等级 user-confirmed-app",
              (p2_dao.get_request(rid) or {})["evidence_level"] == "user-confirmed-app")
        marked = p2_dao.mark_post_replied(
            platform="fake", post_url="https://fake.example.com/p/7001",
            strategy="B", request_id=rid)
        check("仅 user_confirmed 可写 replied=1", marked.ok and marked.data["replied"] == 1)
        check("advance 已收口为受控工具：缺真实回执/显式确认不得推进",
              p2_reg.spec("contact.advance") is not None
              and not inter.advance(upv.data["request_id"], "platform_ack").ok)

        # ---- P3 验收（方案 §6.4 / §9 / §10）----
        p3_log = Path(tmp) / "p3-logs"
        p3_dao, p3_reg, p3_sched = build_stack(
            Path(tmp) / "p3.db", report_root=Path(tmp) / "p3-reports", log_root=p3_log)
        check("schedule.* 三个工具已注册",
              all(p3_reg.spec(n) is not None for n in
                  ("schedule.register", "schedule.run", "schedule.status")))
        check("任务类型白名单仅两类",
              guard.SCHEDULE_TASK_TYPES == frozenset({"discover", "follow_up"}))
        bad_type = p3_reg.call("schedule.register",
                               {"task_type": "monitor", "user_confirmed": True})
        check("非白名单任务类型被拒",
              bool(not bad_type.ok and bad_type.error and bad_type.error["code"] == errors.INVALID_PARAMS))
        no_confirm = p3_reg.call("schedule.register",
                                 {"task_type": "discover", "scope": {"strategy": "A"}})
        check("新增调度须用户确认",
              bool(not no_confirm.ok and no_confirm.error and no_confirm.error["code"] == errors.AUTH_MISSING))
        check("未确认时不写调度记录", p3_dao.count_schedules() == 0)
        bad_scope = p3_reg.call("schedule.register", {
            "task_type": "discover", "scope": {"credential": "x"}, "user_confirmed": True})
        check("范围白名单拒绝凭据类字段",
              bool(not bad_scope.ok and bad_scope.error and bad_scope.error["code"] == errors.INVALID_PARAMS))
        bad_cron = p3_reg.call("schedule.register", {
            "task_type": "discover", "scope": {"strategy": "A"},
            "cron_expr": "0 9 * *", "user_confirmed": True})
        check("非法 cron 表达式被拒",
              bool(not bad_cron.ok and bad_cron.error and bad_cron.error["code"] == errors.INVALID_PARAMS))

        dreg = p3_reg.call("schedule.register", {
            "task_type": "discover", "scope": {"strategy": "A"},
            "cron_expr": "0 9 * * *", "user_confirmed": True})
        freg = p3_reg.call("schedule.register",
                           {"task_type": "follow_up", "user_confirmed": True})
        check("确认后启用两类调度",
              dreg.ok and freg.ok and dreg.data["enabled"] == 1 and p3_dao.count_schedules() == 2)
        idem = p3_reg.call("schedule.register", {
            "task_type": "discover", "scope": {"strategy": "A"}, "user_confirmed": True})
        check("同范围重复登记幂等",
              idem.data.get("action") == "existing" and p3_dao.count_schedules() == 2)
        crontab = p3_sched.render_crontab()
        check("crontab 片段只含两类且注明手动安装",
              "cron tick" in crontab and "不自动写 crontab" in crontab
              and "discover" in crontab and "follow_up" in crontab)
        check("P3 路由与能力包可按需加载",
              router.route("配置定时任务")["phase"] == "P3"
              and "Scheduler" in router.load_pack("workflows/scheduler.md"))

        # §10 反向：单次联络后不得自动创建周期任务
        cpv = p3_reg.call("contact.preview", base)
        p3_reg.call("contact.confirm", {"request_id": cpv.data["request_id"],
                                        "content_hash": cpv.data["content_hash"]})
        check("单次联络后无新调度记录", p3_dao.count_schedules() == 2)
        check("单次联络后无自动跟进记录", len(p3_dao.list_follow_ups()) == 0)

        at9 = p3_sched.tick("2026-12-28 09:00")
        check("09:00 只命中 discover 调度",
              at9.ok and at9.data["due"] == 1
              and at9.data["runs"][0]["task_type"] == "discover",
              "" if at9.ok else at9.to_json())
        at10 = p3_sched.tick("2026-12-28 10:00")
        check("10:00 无到期调度", at10.ok and at10.data["due"] == 0)
        runs = p3_dao.list_runs()
        check("discover 运行写 schedule_runs",
              any(r["status"] == "ok" and r["task_type"] == "discover" for r in runs))
        detail = json.loads(next(r["detail"] for r in runs if r["task_type"] == "discover"))
        check("discover 复用线索报告并留四项计数",
              Path(detail["md_path"]).exists() and "counts" in detail)

        p3_dao.add_follow_up(target_id="lead-20001", due_at="2026-12-27 08:00:00",
                             reason="客户说明天再买")
        frun = p3_reg.call("schedule.run", {"schedule_id": freg.data["schedule_id"]})
        check("follow_up 到期项生成待办",
              frun.ok and frun.data["detail"]["due_count"] >= 1
              and len(p3_dao.list_todos()) == 1, "" if frun.ok else frun.to_json())
        check("待办文件落盘且注明不代表已联络",
              Path(frun.data["detail"]["todo_path"]).exists()
              and "仅待办" in Path(frun.data["detail"]["todo_path"]).read_text(encoding="utf-8"))
        p3_reg.call("schedule.run", {"schedule_id": freg.data["schedule_id"]})
        check("重复运行不重复生成待办", len(p3_dao.list_todos()) == 1)
        check("待办不自动改跟进状态", len(p3_dao.due_follow_ups("2026-12-30 00:00:00")) == 1)
        stt = p3_reg.call("schedule.status", {})
        check("schedule.status 可查询三类记录",
              stt.ok and len(stt.data["schedules"]) == 2
              and len(stt.data["runs"]) >= 3 and len(stt.data["todos"]) == 1)
        with p3_dao.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        check("schema 迁移推进 user_version 到 10", version == 10, f"version={version}")

        # ---- P3 第二块：日报 + 跟进表工具入口 ----
        p3_report_root = Path(tmp) / "p3-reports"
        check("日报与跟进表 4 个工具已注册",
              all(p3_reg.spec(n) is not None for n in
                  ("report.daily", "followup.add", "followup.list", "followup.resolve")))
        check("P3 运营路由与能力包可按需加载",
              router.route("生成运营日报")["phase"] == "P3"
              and "Operations" in router.load_pack("workflows/operations.md"))
        check("跟进表路由优先于 P2 联络路由",
              router.route("登记跟进表")["pack"] == "workflows/operations.md")

        day = "2026-12-28"
        daily = p3_reg.call("report.daily", {"date": day})
        check("日报生成并落盘",
              daily.ok and Path(daily.data["md_path"]).exists(),
              "" if daily.ok else daily.to_json())
        md = Path(daily.data["md_path"]).read_text(encoding="utf-8")
        check("日报落在 reports/daily/ 目录",
              daily.ok and Path(daily.data["md_path"]).parent.name == "daily")
        check("日报三个段落齐全",
              all(title in md for title in ("线索发现", "联络状态", "调度与待办")))
        check("日报不含无潜客结论", "无潜客" not in md)
        check("日报不泄漏联络正文", base["content"] not in md)
        check("日报采集状态单列且补零值",
              all(k in md for k in ("rate_limited", "insufficient_sample", "blocked")))
        check("日报注明 platform_ack 仅为平台受理",
              "不代表送达或回应" in md and "平台受理" in md)
        check("日报注明仅两类调度", "仅两类调度" in md)
        snap = daily.data["snapshot"]
        check("日报快照含当日调度运行事实", snap["schedules"]["total"] >= 1)
        check("日报快照单列采集状态", "by_status" in snap["collection"])
        check("日报不新增调度记录", p3_dao.count_schedules() == 2)
        bad_day = p3_reg.call("report.daily", {"date": "2026/12/28"})
        check("非法日报日期返回 INVALID_PARAMS",
              bool(not bad_day.ok and bad_day.error and bad_day.error["code"] == errors.INVALID_PARAMS))
        check("默认日期调用也成功", p3_reg.call("report.daily", {}).ok)

        # 单次联络不得自动写跟进表（§10 反向必测延伸，断言见第一块联络后）
        before_fups = len(p3_dao.list_follow_ups())
        fup = p3_reg.call("followup.add", {
            "target_id": "lead-20001", "due_at": "2026-12-29 09:00",
            "reason": "客户说明天再买",
        })
        check("显式登记跟进成功且不创建调度",
              fup.ok and fup.data["state"] == "pending"
              and fup.data["schedule_created"] == 0 and p3_dao.count_schedules() == 2,
              "" if fup.ok else fup.to_json())
        check("跟进登记落在 follow_ups 表",
              len(p3_dao.list_follow_ups()) == before_fups + 1)
        for label, payload in (
            ("跟进缺理由被拒", {"target_id": "x", "due_at": "2026-12-29", "reason": "  "}),
            ("跟进到期时间非法被拒", {"target_id": "x", "due_at": "明天", "reason": "再联系"}),
            ("跟进理由不塞原始回包被拒",
             {"target_id": "x", "due_at": "2026-12-29", "reason": "a" * 201}),
        ):
            r = p3_reg.call("followup.add", payload)
            check(label, bool(not r.ok and r.error and r.error["code"] == errors.INVALID_PARAMS))
        lst = p3_reg.call("followup.list", {"state": "pending"})
        check("followup.list 可按状态过滤",
              lst.ok and lst.data["count"] == len(p3_dao.list_follow_ups())
              and any(i["id"] == fup.data["id"] for i in lst.data["items"]))
        early = p3_reg.call("followup.list", {"due_before": "2026-12-28 00:00:00"})
        check("followup.list 可按到期时间过滤",
              early.ok and early.data["count"] >= 1
              and all(i["id"] != fup.data["id"] for i in early.data["items"]))
        check("跟进回退到 pending 被拒",
              not p3_reg.call("followup.resolve",
                              {"id": fup.data["id"], "state": "pending"}).ok)
        done = p3_reg.call("followup.resolve", {"id": fup.data["id"], "state": "done"})
        check("显式结案推进到 done",
              done.ok and done.data["state"] == "done"
              and (p3_dao.get_follow_up(fup.data["id"]) or {})["state"] == "done")
        check("重复结案返回 DUPLICATE",
              (p3_reg.call("followup.resolve",
                           {"id": fup.data["id"], "state": "cancelled"}).error or {})["code"]
              == errors.DUPLICATE)
        check("结案不联动待办状态",
              all(t["state"] == "pending" for t in p3_dao.list_todos()))
        empty = build_stack(Path(tmp) / "empty.db", log_root=Path(tmp) / "empty-logs")[2]
        check("无启用调度时 crontab 片段给出提示",
              "当前无已启用调度" in empty.render_crontab())

        # ---- #9 企业核验（方案 §8 / §10；基线 expert-bd 天眼查规则）----
        v_log = Path(tmp) / "v9-logs"
        v9_dao, v9_reg, _ = build_stack(Path(tmp) / "v9.db", log_root=v_log)
        check("verify.* 五个工具已注册（历史登记时 24，现共 41 个）",
              all(v9_reg.spec(n) is not None for n in
                  ("verify.quote", "verify.install", "verify.login",
                   "verify.query", "verify.status")) and len(v9_reg.names) == 41)
        check("护栏 #9 标注为已启用", "已启用" in guard.GUARD_RULES[9][1])
        check("核验路由与能力包可按需加载",
              router.route("做一次企业核验")["pack"] == "workflows/verification.md"
              and "Verification" in router.load_pack("workflows/verification.md"))

        _, noquote_reg, _ = build_stack(Path(tmp) / "v9-noquote.db", log_root=v_log)
        pre_install = noquote_reg.call("verify.install", {"user_confirmed": True})
        check("未先展示额度不得安装",
              bool(not pre_install.ok and pre_install.error and pre_install.error["code"] == errors.AUTH_MISSING))
        qt = v9_reg.call("verify.quote", {})
        check("未安装时先展示额度与计费",
              qt.ok and qt.data["phase"] == "quota_shown" and qt.data["quota_shown"],
              "" if qt.ok else qt.to_json())
        brief = qt.data["brief"]
        check("额度说明给官方计费与安装文档链接",
              brief["source_url"] == guard.TYC_QUOTA_URL
              and brief["install_url"] == guard.TYC_INSTALL_URL)
        check("无法确认额度时不编造价格或额度",
              brief["confirmed"] is False and "quota_text" not in brief
              and "daily_free" not in brief)
        decline = v9_reg.call("verify.install", {})
        check("未同意安装标未完成且无外部动作",
              decline.ok and decline.data["status"] == "unfinished"
              and decline.data["unfinished_reason"] == "install_declined"
              and decline.data["performed"] is False)
        check("未同意时不使用 npx 临时下载", "不用 npx 临时下载" in decline.data["note"])
        consent = v9_reg.call("verify.install", {"user_confirmed": True})
        check("明确同意后才安装 tyc-cli",
              consent.ok and consent.data["installed"]
              and consent.data["command"] == list(guard.TYC_INSTALL_CMD),
              "" if consent.ok else consent.to_json())
        check("安装同意不等于升级会员或购买额度",
              "不代表同意升级会员或购买额度" in consent.data["note"])
        skip = v9_reg.call("verify.quote", {})
        check("已安装后 quote 跳过额度与安装问询",
              skip.ok and skip.data["phase"] == "ready" and skip.data["quota_shown"] is False)

        unclear = v9_reg.call("verify.query", {"company": "阿岚设计工作室"})
        check("主体不明标 subject_unclear，不写成核验成功",
              unclear.ok and unclear.data["status"] == "unfinished"
              and unclear.data["unfinished_reason"] == "subject_unclear"
              and "核验通过" not in unclear.data["note"])
        bad_company = v9_reg.call("verify.query", {"company": "https://example.com/x"})
        check("企业名称为 URL 被拒",
              bool(not bad_company.ok and bad_company.error and bad_company.error["code"] == errors.INVALID_PARAMS))
        bad_head = v9_reg.call("verify.query", {"company": "某某科技有限公司", "head": 0})
        check("head 越界被拒",
              bool(not bad_head.ok and bad_head.error and bad_head.error["code"] == errors.INVALID_PARAMS))
        bad_dim = v9_reg.call("verify.query", {"company": "某某科技有限公司", "dimension": "all"})
        check("核验维度白名单生效",
              bool(not bad_dim.ok and bad_dim.error and bad_dim.error["code"] == errors.INVALID_PARAMS))

        ok = v9_reg.call("verify.query", {"company": "某某科技有限公司"})
        check("信用代码/企业全称核验成功并留痕",
              ok.ok and ok.data["status"] == "ok" and ok.data["record"]["status"] == "ok"
              and ok.data["head_limited"] is True
              and Path(ok.data["log_path"]).exists(),
              "" if ok.ok else ok.to_json())
        check("核验记录含来源与命令",
              "tyc" in ok.data["record"]["source"]
              and "registration-info" in ok.data["record"]["command"])
        events_before = len(v9_dao.list_verification_events("query"))
        again = v9_reg.call("verify.query", {"company": "某某科技有限公司"})
        check("复用已有结果不重复消耗额度",
              again.ok and again.data["action"] == "existing"
              and len(v9_dao.list_verification_events("query")) == events_before)
        check("核验日志不写原始回包正文",
              "存续（假数据）" not in Path(ok.data["log_path"]).read_text(encoding="utf-8"))

        for outcome, reason in (
            ("no_data", "no_data"), ("no_permission", "no_permission"),
            ("quota_exhausted", "quota_exhausted"), ("login_required", "login_required"),
        ):
            _, o_reg, _ = build_stack(Path(tmp) / f"v9-{outcome}.db",
                                      log_root=v_log, verify_installed=True,
                                      verify_outcome=outcome)
            r = o_reg.call("verify.query", {"company": f"{outcome}科技有限公司"})
            check(f"核验缺口分别标注 {reason}",
                  r.ok and r.data["status"] == "unfinished"
                  and r.data["unfinished_reason"] == reason
                  and "核验通过" not in r.data["note"],
                  "" if r.ok else r.to_json())

        nd_dao, nd_reg, _ = build_stack(Path(tmp) / "v9-notinstalled.db", log_root=v_log)
        check("未安装时查询标 not_installed",
              nd_reg.call("verify.query", {"company": "某某科技有限公司"}).data[
                  "unfinished_reason"] == "not_installed")
        check("未安装时登录不发外部动作",
              nd_reg.call("verify.login", {}).data["status"] == "unfinished")
        lg = v9_reg.call("verify.login", {})
        check("按需登录返回授权入口且不复制 token",
              lg.ok and lg.data["status"] == "authorization_required"
              and "tyc login --resume" == lg.data["resume_cmd"]
              and "不手工复制 token" in lg.data["note"])
        check("resume 由用户网页授权后显式执行",
              v9_reg.call("verify.login", {"resume": True}).data["status"] == "resumed")
        vstat = v9_reg.call("verify.status", {})
        check("verify.status 只读本地记录与闸门事件",
              vstat.ok and len(vstat.data["records"]) >= 1
              and len(vstat.data["events"]) >= 4
              and "install_declined" in vstat.data["unfinished_reasons"])
        check("核验闸门顺序事件已留痕",
              [e["action"] for e in vstat.data["events"][:3]] == ["quote", "install", "install"])

        fabricated = dict(brief, daily_free=100)
        try:
            guard.assert_quota_brief(fabricated)
            quota_ok = False
        except guard.GuardError as exc:
            quota_ok = exc.code == errors.INVALID_PARAMS
        check("额度未确认时编造数值被 guard 拒绝", quota_ok)
        _, cli_reg, _ = build_stack(Path(tmp) / "v9-cli.db", log_root=v_log,
                                    verify_adapter="cli")
        cli_quote = cli_reg.call("verify.quote", {})
        check("cli 适配器不编造额度，默认仍走假适配器",
              cli_quote.ok and cli_quote.data["brief"]["confirmed"] is False
              and "quota_text" not in cli_quote.data["brief"])

        v_daily = v9_reg.call("report.daily", {"date": day})
        v_md = Path(v_daily.data["md_path"]).read_text(encoding="utf-8")
        check("日报含企业核验段且不算核验成功",
              v_daily.ok and "四、企业核验" in v_md and "未完成一律不算核验成功" in v_md
              and "核验通过" not in v_md)
        check("日报核验段分列未完成原因",
              "subject_unclear" in v_md and "quota_exhausted" in v_md)
        check("核验不新增调度记录", v9_dao.count_schedules() == 0)
        with v9_dao.connect() as conn:
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            contact_count = conn.execute(
                "SELECT COUNT(*) AS n FROM contact_requests").fetchone()["n"]
        check("核验不新增联络请求", contact_count == 0)
        check("迁移 003 两张核验表存在",
              {"verification_records", "verification_events"} <= tables)
        _, retry_reg, _ = build_stack(Path(tmp) / "v9-retry.db", log_root=v_log,
                                      verify_installed=True, verify_outcome="no_data")
        r1 = retry_reg.call("verify.query", {"company": "重试科技有限公司"})
        _, retry_ok_reg, _ = build_stack(Path(tmp) / "v9-retry.db", log_root=v_log,
                                         verify_installed=True)
        r2 = retry_ok_reg.call("verify.query", {"company": "重试科技有限公司"})
        check("可恢复缺口允许重试并更新为 ok",
              r1.data["unfinished_reason"] == "no_data" and r2.data["status"] == "ok")
        _, persist_reg, _ = build_stack(Path(tmp) / "v9-persist.db", log_root=v_log)
        persist_reg.call("verify.quote", {})
        persist_reg.call("verify.install", {"user_confirmed": True})
        _, fresh_reg, _ = build_stack(Path(tmp) / "v9-persist.db", log_root=v_log)
        check("假适配器安装态跨进程由闸门事件恢复",
              fresh_reg.call("verify.status", {}).data["installed"] is True)

        # ---- L2 平台私信/评论（方案 §6.3 / §8 #7 #8 #10）----------------
        p4_log = Path(tmp) / "p4-logs"
        p4_dao, p4_reg, _ = build_stack(Path(tmp) / "p4.db", log_root=p4_log)
        check("platform.* 三个工具已注册（历史登记时 27，现共 41 个）",
              all(p4_reg.spec(n) is not None for n in
                  ("platform.capabilities", "platform.status", "platform.prepare"))
              and len(p4_reg.names) == 41)
        check("护栏 #7 / #8 标注含 L2",
              "L2" in guard.GUARD_RULES[7][1] and "L2" in guard.GUARD_RULES[8][1])
        caps = p4_reg.call("platform.capabilities", {})
        check("能力矩阵只列基线已接入组合",
              caps.ok and set(caps.data["capability_matrix"]) ==
              {"douyin", "xhs", "tiktok"}
              and "kuaishou" in caps.data["unsupported"])
        check("L2 通道已启用且 manual 仍禁用",
              guard.L2_CHANNELS <= guard.ENABLED_CHANNELS
              and guard.DISABLED_CHANNELS.isdisjoint(guard.ENABLED_CHANNELS))
        with p4_dao.connect() as conn:
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        check("迁移 004 两张平台写表存在",
              {"platform_sessions", "platform_write_events"} <= tables)

        prep_no = p4_reg.call("platform.prepare", {
            "platform": "douyin", "channel": "dm", "session_ref": "sess-1"})
        check("未确认登记返回 AUTH_MISSING",
              bool(not prep_no.ok and prep_no.error and prep_no.error["code"] == errors.AUTH_MISSING))
        prep_bad = p4_reg.call("platform.prepare", {
            "platform": "kuaishou", "channel": "dm", "session_ref": "sess-1",
            "user_confirmed": True})
        check("未接入平台显式报能力缺口",
              bool(not prep_bad.ok and prep_bad.error and prep_bad.error["code"] == errors.CAPABILITY_MISSING))
        prep_secret = p4_reg.call("platform.prepare", {
            "platform": "douyin", "channel": "dm", "session_ref": "sess-1",
            "signing_ref": "Bearer abc123", "user_confirmed": True})
        check("引用名不得粘贴凭据值",
              bool(not prep_secret.ok and prep_secret.error and prep_secret.error["code"] == errors.INVALID_PARAMS))
        prep = p4_reg.call("platform.prepare", {
            "platform": "douyin", "channel": "dm", "session_ref": "douyin-main-01",
            "signing_ref": "relay-sign-01", "ofb_key_ref": "ofb-ref-01",
            "user_confirmed": True})
        check("用户确认后只登记引用名",
              prep.ok and prep.data["action"] == "inserted"
              and "session_ref" in prep.data["materials"])
        pstat = p4_reg.call("platform.status", {})
        check("platform.status 只读本地引用与脱敏事件",
              pstat.ok and len(pstat.data["sessions"]) == 1
              and len(pstat.data["events"]) >= 1)

        # #2：抖音私信须真实数字 UID，不把 sec_uid/昵称/主页短链当 UID
        try:
            guard.assert_platform_target(platform="douyin", channel="dm",
                                         target_id="MS4wLjABAAAA-nick")
            uid_ok = False
        except guard.GuardError as exc:
            uid_ok = exc.code == errors.INVALID_PARAMS
        check("抖音私信非数字 UID 被拒", uid_ok)
        try:
            guard.assert_no_auto_retry("captcha")
            stop_ok = False
        except guard.GuardError as exc:
            stop_ok = exc.code == errors.CAPTCHA_REQUIRED
        check("验证码按工具返回停止，不自动解验证码或换渠道重试", stop_ok)

        l2base: dict[str, Any] = {
            "platform": "douyin", "account_id": "acct-01", "target_id": "12345678901",
            "channel": "dm", "content": "您好，看到您在找品牌视觉设计服务，想介绍我们的方案。",
            "target_type": "creator", "authorized": True,
        }
        lpv = p4_reg.call("contact.preview", l2base)
        check("L2 预览/授权不提交、不产生回执",
              lpv.ok and lpv.data["state"] == "authorized"
              and lpv.data["receipt_path"] is None, "" if lpv.ok else lpv.to_json())
        lcf = p4_reg.call("contact.confirm", {
            "request_id": lpv.data["request_id"],
            "content_hash": lpv.data["content_hash"]})
        check("L2 端到端推进到 platform_ack",
              lcf.ok and lcf.data["state"] == "platform_ack",
              "" if lcf.ok else lcf.to_json())
        check("L2 证据等级仍为 platform-ack",
              lcf.ok and lcf.data["evidence_level"] == "platform-ack")
        check("L2 回执脱敏不写正文全文",
              lcf.ok and l2base["content"] not in
              Path(lcf.data["receipt_path"]).read_text(encoding="utf-8"))
        send_events = p4_dao.list_platform_events("send")
        check("发送事件留痕且 accepted 仅表示平台受理",
              len(send_events) == 1 and send_events[0]["outcome"] == "accepted")
        check("L2 不新增调度与核验记录",
              p4_dao.count_schedules() == 0 and len(p4_dao.list_verifications()) == 0)
        check("L2 不自动创建跟进记录", len(p4_dao.list_follow_ups()) == 0)

        # 验证码分支：收口为 unknown 且分列错误码，不自动重试
        cap_dao, cap_reg, _ = build_stack(Path(tmp) / "p4-captcha.db", log_root=p4_log,
                                          platform_outcome="captcha")
        cap_reg.call("platform.prepare", {
            "platform": "douyin", "channel": "dm", "session_ref": "douyin-main-01",
            "signing_ref": "relay-sign-01", "ofb_key_ref": "ofb-ref-01",
            "user_confirmed": True})
        cpv = cap_reg.call("contact.preview", dict(l2base, target_id="12345678902"))
        ccf = cap_reg.call("contact.confirm", {
            "request_id": cpv.data["request_id"], "content_hash": cpv.data["content_hash"]})
        check("验证码收口为 unknown 且错误码分列",
              ccf.ok and ccf.data["state"] == "unknown"
              and (cap_dao.get_request(cpv.data["request_id"]) or {})["error_code"]
              == errors.CAPTCHA_REQUIRED, "" if ccf.ok else ccf.to_json())
        check("unknown 重发被拒（不换渠道/账号重试）",
              not cap_reg.call("contact.confirm", {
                  "request_id": cpv.data["request_id"],
                  "content_hash": cpv.data["content_hash"]}).ok)

        # 签名材料缺口分类上报，不切本地签名
        gap_dao, gap_reg, _ = build_stack(Path(tmp) / "p4-gap.db", log_root=p4_log,
                                          platform_missing="signing")
        gap_reg.call("platform.prepare", {
            "platform": "douyin", "channel": "dm", "session_ref": "douyin-main-01",
            "signing_ref": "relay-sign-01", "ofb_key_ref": "ofb-ref-01",
            "user_confirmed": True})
        gpv = gap_reg.call("contact.preview", dict(l2base, target_id="12345678903"))
        gcf = gap_reg.call("contact.confirm", {
            "request_id": gpv.data["request_id"], "content_hash": gpv.data["content_hash"]})
        check("签名材料缺口分类上报且不推进提交链",
              bool(not gcf.ok and gcf.error and gcf.error["code"] == errors.SIGNING_MATERIAL_MISSING)
              and (gap_dao.get_request(gpv.data["request_id"]) or {})["state"] == "authorized")

        # Relay 适配器缺配置分类报缺口，不改走浏览器补造
        relay_check = RelayPlatformAdapter(env={}).check_session(
            {"session_ref": "sess-1", "signing_ref": "sign-1"},
            platform="douyin", channel="dm")
        check("Relay 适配器缺 OFB_KEY 报对应缺口，不切本地签名",
              bool(not relay_check.ok and relay_check.error and relay_check.error["code"] == errors.CAPABILITY_MISSING))
        check("L2 路由与能力包可按需加载",
              router.route("配置会话池与签名材料")["pack"] == "workflows/platform_write.md"
              and "Relay" in router.load_pack("workflows/platform_write.md"))

        p4_daily = p4_reg.call("report.daily", {"date": day})
        p4_md = Path(p4_daily.data["md_path"]).read_text(encoding="utf-8")
        check("日报含 L2 段且平台受理不等于送达",
              p4_daily.ok and "五、L2 平台写操作" in p4_md
              and "不代表送达" in p4_md and "不自动解验证码" in p4_md)
        check("日报 L2 段分列通道与结果",
              "dm" in p4_md and "accepted" in p4_md)

    width = max(len(name) for name, _, _ in checks)
    for name, passed, detail in checks:
        line = f"{'PASS' if passed else 'FAIL'}  {name.ljust(width)}"
        if detail:
            line += f"  {detail}"
        print(line)
    failed = sum(1 for _, passed, _ in checks if not passed)
    print(f"\n{len(checks) - failed}/{len(checks)} 通过")
    return 0 if failed == 0 else 1
