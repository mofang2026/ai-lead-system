"""repositories：按领域拆分的 DAO 数据访问 mixin。

`src/dao.py` 是唯一门面；这里的类只提供方法，不持有连接 / 不自行初始化，
统一通过 self.connect() / self._guard() 走门面实现。
"""
from src.repositories import (drafts, inbound_replies, leads,
                                operations, outreach, platform)

__all__ = ["drafts", "leads", "operations", "outreach", "platform", "replies"]
