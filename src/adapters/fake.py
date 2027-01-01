"""假数据只读适配器：P0 无真实平台调用即可跑通全链路。

fail_with 可注入 RATE_LIMITED 等错误码，供 P1 验收用例复用
（限频必须单独上报，不能折叠成「无潜客」）。
"""
from __future__ import annotations

from datetime import datetime

from src import errors
from src.result import Result


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class FakeReadAdapter:
    platform = "fake"

    def __init__(self, fail_with: str | None = None) -> None:
        self.fail_with = fail_with
        self._profiles = {
            "10001": ("设计工作室阿岚", "https://fake.example.com/u/10001", "品牌视觉设计，接中小企业单"),
            "10002": ("跨境小卖家", "https://fake.example.com/u/10002", "独立站与社媒投放"),
            "10003": ("同行观察号", "https://fake.example.com/u/10003", "同行，做获客工具测评"),
            "20001": ("想做品牌的阿泽", "https://fake.example.com/u/20001", "中小企业品牌方，正在找设计服务"),
        }
        # 策略 A 的搜索候选；与 _profiles 分开，避免评论者混入发布者画像样本
        self._search_creator_ids = ("10001", "10002", "10003")
        self._comments = [
            {"comment_id": "c-9001", "commenter_id": "20001", "commenter_nickname": "想做品牌的阿泽",
             "text": "我们想找能做品牌视觉的团队，有没有推荐？预算大概三万", "published_at": "2026-12-24",
             "source_url": "https://fake.example.com/p/7001"},
            {"comment_id": "c-9002", "commenter_id": "20002", "commenter_nickname": "路人甲",
             "text": "拍得真好", "published_at": "2026-12-24",
             "source_url": "https://fake.example.com/p/7001"},
            {"comment_id": "c-9003", "commenter_id": "", "commenter_nickname": "匿名",
             "text": "求一个能自动找客户的方案", "published_at": "2026-12-25",
             "source_url": "https://fake.example.com/p/7001"},
        ]

    def _guard_fail(self) -> Result | None:
        if self.fail_with:
            return Result.failure(
                self.fail_with,
                f"假适配器注入错误 {self.fail_with}；这是采集状态，不是线索结论",
                evidence={"captured_at": _now(), "source": "fake"},
            )
        return None

    @staticmethod
    def _evidence(ref: str) -> dict:
        return {"captured_at": _now(), "source": "fake", "raw_ref": ref}

    def search(self, keyword: str, limit: int = 20) -> Result:
        fail = self._guard_fail()
        if fail:
            return fail
        ids = self._search_creator_ids[:min(limit, len(self._search_creator_ids))]
        items = [
            {"platform": self.platform, "item_id": f"p-{7000 + i}",
             "url": f"https://fake.example.com/p/{7000 + i}",
             "title": f"{keyword} 相关公开内容 {i + 1}",
             "published_at": "2026-12-2" + str(i % 6),
             "creator_id": creator_id}
            for i, creator_id in enumerate(ids)
        ]
        return Result.success(
            {"items": items, "captured_at": _now(), "keyword": keyword},
            evidence=self._evidence("logs/raw/fake-search.json"),
        )

    def get_profile(self, creator_id: str) -> Result:
        fail = self._guard_fail()
        if fail:
            return fail
        if creator_id not in self._profiles:
            return Result.failure("NOT_FOUND", f"假数据无此账号: {creator_id}")
        nickname, homepage_url, bio = self._profiles[creator_id]
        return Result.success(
            {"profile": {"platform": self.platform, "creator_id": creator_id,
                         "nickname": nickname, "homepage_url": homepage_url, "bio": bio}},
            evidence=self._evidence(f"logs/raw/fake-profile-{creator_id}.json"),
        )

    def list_works(self, creator_id: str, limit: int = 10) -> Result:
        fail = self._guard_fail()
        if fail:
            return fail
        # 故意给 12 个，便于验证策略 A 只取前 10
        works = [
            {"work_id": f"w-{creator_id}-{i}", "title": f"作品 {i}",
             "summary": f"公开简介摘要 {i}", "published_at": f"2026-12-{i + 1:02d}"}
            for i in range(1, 13)
        ]
        return Result.success(
            {"works": works[:limit], "total": len(works), "creator_id": creator_id},
            evidence=self._evidence(f"logs/raw/fake-works-{creator_id}.json"),
        )

    def list_comments(self, post_url: str, limit: int = 20) -> Result:
        fail = self._guard_fail()
        if fail:
            return fail
        comments = [c for c in self._comments if c["source_url"] == post_url][:limit]
        return Result.success(
            {"comments": comments, "post_url": post_url},
            evidence=self._evidence("logs/raw/fake-comments.json"),
        )


# 便于 P1 直接引用标准错误码，避免字符串漂移
INJECTABLE = (
    errors.RATE_LIMITED,
    errors.LOGIN_REQUIRED,
    errors.CAPTCHA_REQUIRED,
    errors.SAMPLE_INSUFFICIENT,
)
