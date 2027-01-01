"""#9 企业核验工作流（方案 §8 / §10，基线 expert-bd 天眼查规则）。

顺序闸门：先 `quote` 检查本机并（仅未安装时）展示额度与计费 → 取得明确同意才
`install` → 按需 `login` → `query`。任何缺口都标为「未完成」并给出分类原因，
不写成「核验通过」，也不自动升级/购买额度、不用 npx 临时下载。
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors, guard
from src.adapters.verification import FakeVerificationAdapter
from src.result import Result

DEFAULT_LOG_DIR = Path(__file__).resolve().parent.parent.parent / "logs" / "verification"

# 查询错误码 → 未完成原因（不折叠成「无结果」或「核验通过」）
FAILURE_REASONS = {
    errors.LOGIN_REQUIRED: "login_required",
    errors.NO_PERMISSION: "no_permission",
    errors.QUOTA_EXHAUSTED: "quota_exhausted",
    errors.NO_DATA: "no_data",
    errors.CAPABILITY_MISSING: "not_installed",
    errors.RATE_LIMITED: "query_failed",
    errors.DB_ERROR: "query_failed",
}


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class Verification:
    def __init__(self, dao: Any, adapter: Any = None,
                 log_root: str | Path | None = None) -> None:
        self.dao = dao
        self.adapter = adapter or FakeVerificationAdapter()
        if hasattr(self.adapter, "bind"):
            self.adapter.bind(dao)
        self.log_root = Path(log_root) if log_root is not None else Path(
            os.environ.get("LOG_DIR", str(DEFAULT_LOG_DIR.parent))) / "verification"

    def _event(self, action: str, *, company: str | None = None,
               detail: str | None = None) -> None:
        self.dao.record_verification_event(action, company=company, detail=detail)

    def _write_log(self, record: dict[str, Any]) -> str:
        """留痕：企业全称、信用代码、来源/命令、查询时间、结果与未完成原因。"""
        self.log_root.mkdir(parents=True, exist_ok=True)
        path = self.log_root / f"{_now()[:10]}.md"
        lines = [
            f"- 企业：{record['company']}；信用代码：{record.get('credit_code') or '未取得'}",
            f"  维度：{record['dimension']}；来源/命令：{record.get('source')} / "
            f"{record.get('command') or '未执行查询'}",
            f"  查询时间：{record.get('queried_at') or _now()}；状态：{record['status']}",
        ]
        if record["status"] == "unfinished":
            lines.append(f"  未完成原因：{record.get('unfinished_reason')}（不写成核验通过）")
        else:
            lines.append("  结果引用：" + str(record.get("result_ref") or "摘要见记录表")
                         + "；--head 只限展示，不是完整风险清单")
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return str(path)

    def _unfinished(self, company: str, dimension: str, reason: str,
                    message: str) -> Result:
        guard.assert_unfinished_reason(reason)
        record = self.dao.upsert_verification(
            company=company, dimension=dimension, status="unfinished",
            unfinished_reason=reason, source="天眼查 tyc", allow_update=True,
        )
        row = record.data.get("record") or self.dao.get_verification(company, dimension)
        self._event("query", company=company, detail=f"unfinished:{reason}")
        path = self._write_log(row or {"company": company, "dimension": dimension,
                                       "status": "unfinished", "unfinished_reason": reason})
        return Result.success(
            {"status": "unfinished", "unfinished_reason": reason, "message": message,
             "record": row, "log_path": path,
             "note": "核验标为未完成；继续任务中不依赖它的部分，不算核验成功"},
            evidence={"captured_at": _now(), "source": "verification.query"},
        )

    # ---- 顺序闸门 --------------------------------------------------------

    def quote(self) -> Result:
        """先检查本机；已安装直接复用并跳过额度/计费与安装问询。"""
        state = self.adapter.check_installed()
        if not state.ok:
            return state
        if state.data["installed"]:
            self._event("quote", detail="installed-skip-quota")
            return Result.success(
                {"installed": True, "phase": "ready", "quota_shown": False,
                 "next": "已安装直接复用现有 CLI 与登录配置；跳过额度、计费与安装问询"},
                evidence={"captured_at": _now(), "source": "verification.quote"},
            )
        brief = self.adapter.quota_brief()
        if not brief.ok:
            return brief
        try:
            guard.assert_quota_brief(brief.data)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        self._event("quote", detail="quota-shown-uninstalled")
        return Result.success(
            {"installed": False, "phase": "quota_shown", "quota_shown": True,
             "brief": brief.data,
             "next": "已展示额度与计费规则；须取得用户明确同意后调用 verify.install，不用 npx 临时下载"},
            evidence={"captured_at": _now(), "source": "verification.quote",
                      "note": "仅未安装时展示；无法读取最新额度时只给官方链接，不编造价格或额度"},
        )

    def install(self, p: dict[str, Any]) -> Result:
        """明确同意后才安装；未同意/未先展示额度 → 标未完成，不执行安装。"""
        state = self.adapter.check_installed()
        if not state.ok:
            return state
        if state.data["installed"]:
            return Result.success(
                {"installed": True, "already_installed": True, "performed": False,
                 "note": "已安装，直接复用；不重复展示额度或安装"},
                evidence={"captured_at": _now(), "source": "verification.install"},
            )
        if not any(e["detail"] == "quota-shown-uninstalled"
                   for e in self.dao.list_verification_events("quote")):
            self._event("install", detail="declined:no-quote")
            return Result.failure(
                errors.AUTH_MISSING,
                "须先调用 verify.quote 展示额度与计费规则，再取得安装同意",
            )
        try:
            guard.assert_install_consent(bool(p.get("user_confirmed")))
        except guard.GuardError as exc:
            self._event("install", detail="declined:no-consent")
            return Result.success(
                {"status": "unfinished", "unfinished_reason": "install_declined",
                 "installed": False, "performed": False, "message": exc.message,
                 "note": "不安装、不用 npx 临时下载；核验标未完成，继续不依赖它的部分"},
                evidence={"captured_at": _now(), "source": "verification.install"},
            )
        result = self.adapter.install(user_confirmed=True)
        if not result.ok:
            return result
        self._event("install", detail="consented")
        return Result.success(
            dict(result.data, status="installed",
                 note="安装同意不代表同意升级会员或购买额度；未使用 npx 临时下载"),
            evidence={"captured_at": _now(), "source": "verification.install"},
        )

    def login(self, p: dict[str, Any]) -> Result:
        """按需登录：返回授权链接与验证码；resume 由用户完成网页授权后显式调用。"""
        state = self.adapter.check_installed()
        if not state.ok:
            return state
        if not state.data["installed"]:
            return self._unfinished("（未安装）", "registration", "not_installed",
                                   "tyc-cli 未安装，不发起登录")
        result = self.adapter.resume() if p.get("resume") else self.adapter.login()
        if not result.ok:
            return result
        self._event("login", detail="resume" if p.get("resume") else "authorization-required")
        return Result.success(
            dict(result.data, note="不手工复制 token、不拼接会话文件、不因认证失败重装 CLI"),
            evidence={"captured_at": _now(), "source": "verification.login"},
        )

    # ---- 查询与记录 ------------------------------------------------------

    def query(self, p: dict[str, Any]) -> Result:
        company = str(p.get("company") or "").strip()
        dimension = p.get("dimension") or "registration"
        head = p.get("head", 80)
        try:
            guard.assert_verify_dimension(dimension)
            guard.assert_head_limited(head)
            guard.assert_verification_subject(company)
        except guard.GuardError as exc:
            if "主体不明" in exc.message:
                return self._unfinished(company, dimension, "subject_unclear", exc.message)
            return Result.failure(exc.code, exc.message)

        existing = self.dao.get_verification(company, dimension)
        if existing is not None and existing["status"] == "ok":
            return Result.success(
                {"action": "existing", "status": "ok", "record": existing,
                 "note": "复用本轮已有成功结果，不重复消耗查询额度"},
                evidence={"captured_at": _now(), "source": "verification.query"},
            )
        # 未完成的记录允许重试（未安装/未登录/额度不足是可恢复缺口），由 upsert 更新

        state = self.adapter.check_installed()
        if not state.ok:
            return state
        if not state.data["installed"]:
            return self._unfinished(company, dimension, "not_installed",
                                   "tyc-cli 未安装；核验标未完成")

        result = self.adapter.query(company=company, dimension=dimension, head=head)
        if not result.ok:
            code = (result.error or {}).get("code", errors.DB_ERROR)
            reason = FAILURE_REASONS.get(code, "query_failed")
            return self._unfinished(company, dimension, reason,
                                   f"查询返回 {code}，不算核验成功")

        data = result.data
        record = self.dao.upsert_verification(
            company=company, dimension=dimension, status="ok",
            credit_code=data.get("credit_code"), source="天眼查 tyc",
            command=data.get("command"), result_ref=data.get("raw_ref") or "摘要见核验记录表",
            head=head, allow_update=True,
        )
        row = record.data.get("record") or self.dao.get_verification(company, dimension)
        self._event("query", company=company, detail=f"ok:{dimension}")
        path = self._write_log(row or {"company": company, "dimension": dimension,
                                       "status": "ok", "source": "天眼查 tyc"})
        return Result.success(
            {"action": "inserted", "status": "ok", "record": row, "log_path": path,
             "head_limited": True, "evidence_preview": data.get("rows"),
             "note": "--head 只限展示，不能当作完整风险清单；企业与账号对应关系需另附证据"},
            evidence={"captured_at": _now(), "source": "verification.query",
                      "raw_ref": data.get("raw_ref")},
        )

    def status(self) -> Result:
        state = self.adapter.check_installed()
        return Result.success(
            {"installed": state.data.get("installed", False),
             "records": self.dao.list_verifications(),
             "events": self.dao.list_verification_events(),
             "unfinished_reasons": sorted(guard.VERIFY_UNFINISHED_REASONS)},
            evidence={"captured_at": _now(), "source": "verification.status",
                      "note": "只读本地核验记录与闸门事件；不查询平台、不虚构核验"},
        )
