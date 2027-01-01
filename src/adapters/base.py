"""采集层唯一契约（方案 §5）。

ReadAdapter：只读，平台改版只换一格实现。
ChannelAdapter：P2 联络通道接口，P0 仅定义、不启用。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from src.result import Result


@dataclass(frozen=True)
class SearchItem:
    platform: str
    item_id: str
    url: str
    title: str
    published_at: str


@dataclass(frozen=True)
class Profile:
    platform: str
    creator_id: str
    nickname: str
    homepage_url: str
    bio: str


@dataclass(frozen=True)
class Work:
    work_id: str
    title: str
    summary: str
    published_at: str


@dataclass(frozen=True)
class Comment:
    comment_id: str
    commenter_id: str
    commenter_nickname: str
    text: str
    published_at: str
    source_url: str


@runtime_checkable
class ReadAdapter(Protocol):
    platform: str

    def search(self, keyword: str, limit: int) -> Result: ...
    def get_profile(self, creator_id: str) -> Result: ...
    def list_works(self, creator_id: str, limit: int) -> Result: ...
    def list_comments(self, post_url: str, limit: int) -> Result: ...


@runtime_checkable
class ChannelAdapter(Protocol):
    channel: str

    def send(self, request: dict) -> Result: ...
