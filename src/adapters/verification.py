"""#9 企业核验适配层（方案 §8 / §10；基线 expert-bd 天眼查规则）。

与 L1 邮件通道对称：默认 `FakeVerificationAdapter` 零外部动作，
`TycCliAdapter` 为显式可选实现（CLI `--adapter cli`），安装与登录都需用户闸门。

铁律：
- 先检查本机；已安装直接复用，跳过额度/计费/安装问询。
- 仅未安装时展示额度与计费；无法确认最新额度时给官方链接，不编造价格/额度。
- 明确同意后才 `npm install -g tyc-cli`；不用 npx 临时下载；同意安装 ≠ 同意升级或购买额度。
- 按需登录，不手工复制 token；不因认证失败重装 CLI。
- `--head` 只限展示，不能把截断结果当完整风险清单；无数据/无权限/额度不足分别上报。
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from src import errors, guard
from src.result import Result

MAX_OUTPUT_CHARS = 4000


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _evidence(source: str) -> dict[str, str]:
    return {"captured_at": _now(), "source": source}


class VerificationAdapter(Protocol):
    def check_installed(self) -> Result: ...
    def quota_brief(self) -> Result: ...
    def install(self, *, user_confirmed: bool) -> Result: ...
    def login(self) -> Result: ...
    def resume(self) -> Result: ...
    def query(self, *, company: str, dimension: str, head: int) -> Result: ...


class FakeVerificationAdapter:
    """可注入状态与结果的本地适配器；不执行任何外部命令。"""

    def __init__(self, *, installed: bool = False, quota_confirmed: bool = False,
                 outcome: str = "ok", credit_code: str = "91110108MA01X1234A") -> None:
        self.installed = installed
        self.quota_confirmed = quota_confirmed
        self.outcome = outcome
        self.credit_code = credit_code
        self.install_calls = 0
        self.query_calls = 0
        self.login_calls = 0
        self._dao: Any = None

    def bind(self, dao: Any) -> None:
        """让模拟的安装状态跨进程由闸门事件恢复（CLI 每次是独立进程）。"""
        self._dao = dao

    def check_installed(self) -> Result:
        installed = self.installed
        if not installed and self._dao is not None:
            installed = any(e["detail"] == "consented"
                            for e in self._dao.list_verification_events("install"))
        return Result.success(
            {"installed": installed, "path": "fake://tyc" if installed else None,
             "checked_by": "command -v tyc（假适配器模拟，跨进程由 install 事件恢复）"},
            evidence=_evidence("verification.check_installed"),
        )

    def quota_brief(self) -> Result:
        brief: dict[str, Any] = {
            "confirmed": self.quota_confirmed,
            "source_url": guard.TYC_QUOTA_URL,
            "install_url": guard.TYC_INSTALL_URL,
            "summary": ("免费日/月额度、不同会员的数据权益、额度用完后等待重置/升级会员/增购方式"
                        "以官方当前说明和账号实际配置为准。"),
        }
        if self.quota_confirmed:
            brief["quota_text"] = "假适配器注入的已确认额度说明（演示用，非官方数值）"
        else:
            brief["note"] = "无法读取最新额度与计费数值，只提供官方链接，不编造价格或额度"
        return Result.success(brief, evidence=_evidence("verification.quota_brief"))

    def install(self, *, user_confirmed: bool) -> Result:
        try:
            guard.assert_install_consent(user_confirmed)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        self.install_calls += 1
        self.installed = True
        return Result.success(
            {"installed": True, "performed": False, "command": list(guard.TYC_INSTALL_CMD),
             "note": "仅模拟安装；安装同意不代表同意升级会员或购买额度，未使用 npx 临时下载"},
            evidence=_evidence("verification.install"),
        )

    def login(self) -> Result:
        self.login_calls += 1
        return Result.success(
            {"status": "authorization_required",
             "auth_url": "https://fake.example.com/tyc/authorize",
             "code": "FAKE-CODE",
             "command": "tyc login --no-open --no-block",
             "resume_cmd": "tyc login --resume",
             "note": "由用户网页完成授权后再 resume；不手工复制 token、不拼接会话文件、不重装 CLI"},
            evidence=_evidence("verification.login"),
        )

    def resume(self) -> Result:
        return Result.success(
            {"status": "resumed",
             "note": "用户网页授权后由 CLI 自行保存登录中间状态；不手工复制 token、不拼接会话文件"},
            evidence=_evidence("verification.resume"),
        )

    def query(self, *, company: str, dimension: str, head: int) -> Result:
        self.query_calls += 1
        if not self.check_installed().data["installed"]:
            return Result.failure(errors.CAPABILITY_MISSING, "tyc-cli 未安装，核验标为未完成")
        failure = {
            "login_required": errors.LOGIN_REQUIRED,
            "no_permission": errors.NO_PERMISSION,
            "quota_exhausted": errors.QUOTA_EXHAUSTED,
            "no_data": errors.NO_DATA,
        }.get(self.outcome)
        if failure:
            return Result.failure(failure, f"核验查询返回 {self.outcome}，不算核验成功")
        return Result.success(
            {"company": company, "credit_code": self.credit_code,
             "dimension": dimension, "command": f"{guard.VERIFY_COMMANDS[dimension]} \"{company}\" --head {head}",
             "head": head, "head_limited": True,
             "rows": [{"field": "企业名称", "value": company},
                      {"field": "统一社会信用代码", "value": self.credit_code},
                      {"field": "登记状态", "value": "存续（假数据）"}],
             "queried_at": _now(),
             "note": "--head 只限制展示行数，不能当作完整风险清单"},
            evidence=_evidence("verification.query"),
        )


class TycCliAdapter:
    """真实 tyc-cli 实现，需显式选择；安装/登录须经工作流闸门后才调用。"""

    def __init__(self, raw_root: str | Path | None = None) -> None:
        default = Path(__file__).resolve().parent.parent.parent / "logs" / "verification" / "raw"
        self.raw_root = Path(raw_root) if raw_root is not None else default

    @staticmethod
    def _run(argv: list[str]) -> tuple[int, str]:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=60, check=False)
            return proc.returncode, ((proc.stdout or "") + (proc.stderr or ""))[:MAX_OUTPUT_CHARS]
        except (OSError, subprocess.TimeoutExpired) as exc:
            return -1, f"{type(exc).__name__}: {exc}"

    def check_installed(self) -> Result:
        path = shutil.which("tyc")
        return Result.success(
            {"installed": path is not None, "path": path, "checked_by": "command -v tyc"},
            evidence=_evidence("verification.check_installed"),
        )

    def quota_brief(self) -> Result:
        # 不联网抓取官方页，避免编造额度；只给官方链接与口径说明
        return Result.success(
            {"confirmed": False, "source_url": guard.TYC_QUOTA_URL,
             "install_url": guard.TYC_INSTALL_URL,
             "summary": ("当前免费日/月额度、不同会员的数据权益、额度用完后等待重置、"
                         "升级会员或增购方式，以官方当前说明和账号实际配置为准。"),
             "note": "无法读取最新额度与计费数值，只提供官方链接，不编造价格或额度"},
            evidence=_evidence("verification.quota_brief"),
        )

    def install(self, *, user_confirmed: bool) -> Result:
        try:
            guard.assert_install_consent(user_confirmed)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        code, output = self._run(list(guard.TYC_INSTALL_CMD))
        if code != 0:
            return Result.failure(errors.DB_ERROR,
                                 f"安装失败（不自动重装、不改用 npx）：{output[:400]}")
        return Result.success(
            {"installed": True, "performed": True, "command": list(guard.TYC_INSTALL_CMD),
             "note": "安装同意不代表同意升级会员或购买额度；未使用 npx 临时下载"},
            evidence=_evidence("verification.install"),
        )

    def login(self) -> Result:
        code, output = self._run(["tyc", "login", "--no-open", "--no-block"])
        if code != 0:
            return Result.failure(errors.DB_ERROR,
                                 f"登录发起失败（不因认证失败重装 CLI）：{output[:400]}")
        return Result.success(
            {"status": "authorization_required", "output": output[:1000],
             "command": "tyc login --no-open --no-block", "resume_cmd": "tyc login --resume",
             "note": "向用户展示 CLI 返回的授权链接与验证码；网页授权后再 resume，不手工复制 token"},
            evidence=_evidence("verification.login"),
        )

    def resume(self) -> Result:
        code, output = self._run(["tyc", "login", "--resume"])
        if code != 0:
            return Result.failure(errors.DB_ERROR,
                                 f"登录续接失败（不重装 CLI）：{output[:400]}")
        return Result.success(
            {"status": "resumed", "output": output[:1000],
             "note": "登录中间状态由 CLI 自行保存；不手工复制 token、不拼接会话文件"},
            evidence=_evidence("verification.resume"),
        )

    def query(self, *, company: str, dimension: str, head: int) -> Result:
        if not self.check_installed().data["installed"]:
            return Result.failure(errors.CAPABILITY_MISSING, "tyc-cli 未安装，核验标为未完成")
        group = ("company", "registration-info") if dimension == "registration" else ("risk", "overview")
        argv = ["tyc", *group, company, "--head", str(head)]
        code, output = self._run(argv)
        lowered = output.lower()
        if code != 0 or any(k in lowered for k in ("unauthorized", "login required", "not logged")):
            return Result.failure(errors.LOGIN_REQUIRED, "需要登录或认证失效；按需 login，不重装 CLI")
        if any(k in lowered for k in ("quota", "insufficient balance", "额度不足")):
            return Result.failure(errors.QUOTA_EXHAUSTED, "额度不足；不自动升级或购买")
        if any(k in lowered for k in ("no permission", "无权限", "not entitled")):
            return Result.failure(errors.NO_PERMISSION, "无对应数据权限；如实标注")
        if any(k in lowered for k in ("no data", "无数据", "not found")):
            return Result.failure(errors.NO_DATA, "无数据；不写成核验通过")
        # 原始回包只留 raw_ref，不进上下文（方案 §7 上下文预算）
        self.raw_root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{company}:{dimension}:{_now()}".encode()).hexdigest()[:12]
        raw_path = self.raw_root / f"{digest}.txt"
        raw_path.write_text(output, encoding="utf-8")
        return Result.success(
            {"company": company, "dimension": dimension,
             "command": " ".join(argv[:-2]) + f' "{company}" --head {head}',
             "head": head, "head_limited": True, "raw_ref": str(raw_path),
             "queried_at": _now(),
             "note": "原始回包仅保留 raw_ref；--head 只限展示，不能当作完整风险清单"},
            evidence=_evidence("verification.query"),
        )
