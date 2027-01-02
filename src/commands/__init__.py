"""CLI 命令实现包（按域分组）；main.py 重导出全部 cmd_* 保持导入兼容。"""
from __future__ import annotations

from src.commands.core import cmd_call, cmd_init_db, cmd_route, cmd_tools
from src.commands.dataops import cmd_backup, cmd_forget, cmd_prune, cmd_restore
from src.commands.discover import cmd_discover, cmd_eval
from src.commands.interaction import cmd_contact, cmd_draft
from src.commands.ops import (cmd_auth, cmd_followup, cmd_model, cmd_notify,
                             cmd_platform, cmd_selftest, cmd_verify)
from src.commands.reply_conv import cmd_conversion, cmd_reply
from src.commands.reports import cmd_cron, cmd_daily, cmd_health, cmd_weekly

__all__ = ["cmd_auth", "cmd_backup", "cmd_call", "cmd_contact", "cmd_conversion", "cmd_cron", "cmd_daily", "cmd_discover", "cmd_draft", "cmd_eval", "cmd_followup", "cmd_forget", "cmd_health", "cmd_init_db", "cmd_model", "cmd_notify", "cmd_platform", "cmd_prune", "cmd_reply", "cmd_restore", "cmd_route", "cmd_selftest", "cmd_tools", "cmd_verify", "cmd_weekly"]
