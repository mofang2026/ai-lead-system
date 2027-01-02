"""装配层：读/判定/草稿/收件箱适配器工厂 + build/build_stack + 常量。
从 src/main.py 拆出（工程化收尾）；main.py 与测试仍从 src.main 导入这些名字。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from src import backup, errors, evaluation, guard, health, metrics, notify, privacy, router
from src import auth as auth_module
from src.adapters.email import EmailChannel
from src.adapters.fake import FakeReadAdapter
from src.adapters.imap_inbox import ImapInboxAdapter
from src.adapters.llm import OllamaClient, ollama_from_env
from src.adapters.platform_write import FakePlatformAdapter, RelayPlatformAdapter
from src.adapters.rss import RssReadAdapter
from src.adapters.verification import FakeVerificationAdapter, TycCliAdapter
from src.dao import DAO
from src.drafting import DraftGenerator
from src.inbox import FakeInboxAdapter, FileInboxAdapter
from src.llm_judge import FallbackJudge, LLMJudge
from src.registry import Registry, build_registry
from src.result import Result
from src.scheduler import Scheduler
from src.workflows import lead_hunting as hunting
from src.workflows.interaction import Interaction
from src.workflows.platform_write import PlatformWrite
from src.workflows.reply_flow import ConversionWorkflow, ReplyWorkflow
from src.workflows.review import DraftWorkflow
from src.workflows.verification import Verification

DEFAULT_DB = Path(__file__).resolve().parent.parent.parent / "data" / "lead.db"
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

SAMPLE_CREATOR: dict[str, Any] = {
    "platform": "fake",
    "creator_id": "10001",
    "homepage_url": "https://fake.example.com/u/10001",
    "strategy": "A",
    "nickname": "设计工作室阿岚",
    "qualified": 1,
    "evidence": "品牌视觉设计，接中小企业单",
    "source_url": "https://fake.example.com/p/7001",
    "source_id": "p-7001",
    "notes": "定位与需求匹配；缺项为预算区间",
}


def make_read_adapter(name: str | None = None, *, fail_with: str | None = None,
                      rss_feeds: list[str] | None = None,
                      rss_file: str | Path | None = None,
                      rss_timeout: float = 8.0,
                      rss_proxy: str | None = None) -> Any:
    """W1：按名称装配读适配器；缺省 fake，保持 171 项验收基线不变。

    未显式传 name 时读环境变量 READ_ADAPTER（CLI --read-adapter 会写入本进程环境），
    使所有已有 build/build_stack 调用点无需改动即可切换真实来源。
    """
    name = name or os.environ.get("READ_ADAPTER", "fake")
    if name == "rss":
        feeds = rss_feeds or [u for u in os.environ.get("RSS_FEEDS", "").split(",") if u]
        if not feeds and os.environ.get("RSS_FEED"):
            feeds = [os.environ["RSS_FEED"]]
        return RssReadAdapter(
            feeds=feeds or None,
            feed_file=rss_file or os.environ.get("RSS_FILE"),
            timeout=float(os.environ.get("RSS_TIMEOUT", rss_timeout)),
            fail_with=fail_with,
            proxy=rss_proxy or os.environ.get("RSS_PROXY") or None,
        )
    return FakeReadAdapter(fail_with=fail_with)


def make_judge(name: str | None = None, *, model: str | None = None,
               endpoint: str | None = None, timeout: float | None = None) -> Any:
    """W2b：按名称装配判定器。

    缺省 rule（验收基线不变）；llm 走本地 Ollama，外面包一层 FallbackJudge：
    模型超时 / 不可达 / 输出不合规时降级到规则判定，并显式记录降级次数与错误分类。
    """
    name = (name or os.environ.get("LEAD_JUDGE", "rule")).strip().lower()
    if name == "cloud":
        # 0.6.0：云端模型（DeepSeek / 硅基流动 / 自定义）挂到同一套 LLMJudge +
        # FallbackJudge，降级与错误分类口径与本地 Ollama 完全一致。
        from src import model_settings
        from src.adapters.cloud_llm import from_config
        conf = model_settings.client_config(model_settings.load_settings(PROJECT_ROOT))
        if model is not None:
            conf["model"] = model
        if timeout is not None:
            conf["timeout"] = float(timeout)
        client: Any = from_config(conf)
        primary = LLMJudge(client)
        return FallbackJudge(primary, label=primary.label, model=client.model,
                             prompt_version=primary.prompt_version)
    if name == "llm":
        base = ollama_from_env()
        client = OllamaClient(
            model=model or base.model,
            endpoint=endpoint or base.endpoint,
            timeout=float(timeout) if timeout is not None else base.timeout,
        )
        primary = LLMJudge(client)
        return FallbackJudge(primary, label=primary.label, model=client.model,
                             prompt_version=primary.prompt_version)
    if name != "rule":
        raise ValueError(f"judge 只能是 rule / llm / cloud，收到 {name}")
    return hunting.RuleBasedJudge()


def make_draft_generator(*, model: str | None = None, endpoint: str | None = None,
                         timeout: float | None = None) -> DraftGenerator:
    """W4：装配草稿生成器（与判定器共用同一套本地 Ollama 客户端参数）。

    只在显式调用 `draft.generate` 时才真正发请求；装配期不触网、不冷加载模型。
    """
    base = ollama_from_env()
    client = OllamaClient(
        model=model or base.model,
        endpoint=endpoint or base.endpoint,
        timeout=float(timeout) if timeout is not None else base.timeout,
    )
    return DraftGenerator(client)


def make_inbox_adapter(name: str | None = None, *, file: str | Path | None = None,
                       fail_with: str | None = None,
                       senders: Any = None) -> Any:
    """W6 / 第 3 步：装配收件箱读取适配器（只读，不发送、不自动回复）。

    - fake（缺省）：验收基线，不触网；
    - file：读外部导出的本地 JSON 收件箱快照（离线可复现）；
    - imap：只读 IMAP（`src/adapters/imap_inbox.py`），凭据只读环境变量；
      `senders` 为已知联络目标集合（缺省不过滤，生产入口由 DAO 传入）。
    """
    resolved = (name or os.environ.get("INBOX_ADAPTER", "")).strip().lower()
    path = file or os.environ.get("INBOX_FILE")
    if resolved == "imap":
        return ImapInboxAdapter(fail_with=fail_with, senders=senders)
    if resolved == "file" or (not resolved and path):
        if resolved == "file" and not path:
            raise ValueError("inbox 适配器为 file 时必须给 --inbox-file 或 INBOX_FILE")
        return FileInboxAdapter(path or "", fail_with=fail_with)
    return FakeInboxAdapter(fail_with=fail_with)


def build_stack(db_path: str | Path, fail_with: str | None = None,
                report_root: str | Path | None = None, *,
                read_adapter: Any = None,
                channel_outcome: str = "accepted",
                log_root: str | Path | None = None,
                verify_adapter: str = "fake",
                verify_installed: bool = False,
                verify_outcome: str = "ok",
                platform_adapter: str = "fake",
                platform_outcome: str = "accepted",
                platform_missing: str | None = None,
                judge: Any = None,
                draft_generator: Any = None,
                inbox_adapter: Any = None,
                auth_mode: str | None = None,
                auth_token: str | None = None) -> tuple[DAO, Registry, Scheduler]:
    """共用同一实例装配：注册表中的 schedule.* 与 CLI 调度器指向同一个 Scheduler；
    verify.* 与 CLI 核验工作流指向同一个 Verification；L2 门面同时挂到
    Interaction.channels 的 dm/comment 与 platform.* 工具；judge 传给调度器的线索发现；
    W6 的 reply.* 与 conversion.* 共用同一 DAO / 收件箱适配器 / 报告目录。

    B 档：`auth_mode` 缺省读 LEAD_AUTH（off / strict），`auth_token` 缺省读
    LEAD_AUTH_TOKEN；令牌解析失败不抛异常，而是记到 `reg.auth_error`，
    让写动作显式返回 AUTH_EXPIRED 而不是「参数错误」。
    """
    dao = DAO(db_path)
    dao.init_db()
    if platform_adapter == "relay":
        padapter: Any = RelayPlatformAdapter(
            receipt_root=log_root,
            raw_root=(Path(log_root) / "platform" / "raw") if log_root else None)
    else:
        padapter = FakePlatformAdapter(
            outcome=platform_outcome, missing=platform_missing,
            receipt_root=log_root)
    platform_write = PlatformWrite(dao, padapter, log_root=log_root)
    interaction = Interaction(
        dao, {"email": EmailChannel(receipt_root=log_root, outcome=channel_outcome),
              "dm": platform_write, "comment": platform_write},
        log_root=log_root,
    )
    scheduler = Scheduler(dao, report_root=report_root, log_root=log_root, judge=judge)
    vadapter: Any
    if verify_adapter == "cli":
        vadapter = TycCliAdapter(raw_root=(Path(log_root) / "verification" / "raw")
                                 if log_root else None)
    else:
        vadapter = FakeVerificationAdapter(installed=verify_installed, outcome=verify_outcome)
    verification = Verification(dao, vadapter, log_root=log_root)
    adapter = read_adapter or make_read_adapter(fail_with=fail_with)
    draft_workflow = DraftWorkflow(dao, draft_generator)
    reply_workflow = ReplyWorkflow(dao, inbox_adapter)
    conversion_workflow = ConversionWorkflow(dao, report_root=report_root)
    auth_store = auth_module.AuthStore(
        dao.db_path, strict=(auth_mode or auth_module.mode_from_env()) == "strict")
    reg = build_registry(dao, adapter,
                         report_root=report_root, interaction=interaction,
                         scheduler=scheduler, verification=verification,
                         platform_write=platform_write,
                         draft_workflow=draft_workflow,
                         reply_workflow=reply_workflow,
                         conversion_workflow=conversion_workflow, auth=auth_store)
    token = (auth_token if auth_token is not None
             else auth_module.token_from_env()).strip()
    if token and auth_store is not None:
        try:
            reg.actor = auth_store.resolve(token)
        except auth_module.AuthError as exc:
            # 令牌失效不抛栈：让写动作显式返回 AUTH_EXPIRED，读动作也一并被拦
            reg.auth_error = f"{exc.code}: {exc.message}"
    scheduler.reg = reg
    return dao, reg, scheduler


def build(db_path: str | Path, fail_with: str | None = None,
          report_root: str | Path | None = None, *,
          read_adapter: Any = None,
          channel_outcome: str = "accepted",
          log_root: str | Path | None = None,
          verify_adapter: str = "fake",
          verify_installed: bool = False,
          verify_outcome: str = "ok",
          platform_adapter: str = "fake",
          platform_outcome: str = "accepted",
          platform_missing: str | None = None,
          judge: Any = None,
          draft_generator: Any = None,
          inbox_adapter: Any = None,
          auth_mode: str | None = None,
          auth_token: str | None = None) -> tuple[DAO, Registry]:
    dao, reg, _ = build_stack(db_path, fail_with, report_root,
                              read_adapter=read_adapter,
                              channel_outcome=channel_outcome, log_root=log_root,
                              verify_adapter=verify_adapter,
                              verify_installed=verify_installed,
                              verify_outcome=verify_outcome,
                              platform_adapter=platform_adapter,
                              platform_outcome=platform_outcome,
                              platform_missing=platform_missing,
                              judge=judge, draft_generator=draft_generator,
                              inbox_adapter=inbox_adapter,
                              auth_mode=auth_mode, auth_token=auth_token)
    return dao, reg
