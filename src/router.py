"""薄路由表（方案 §7）：任务特征 → 能力包 / workflow。

常驻只保留关键词表；能力包全文在命中后才读取，用完即弃。
路径在代码内解析，不进模型上下文。
"""
from __future__ import annotations

from pathlib import Path

CAPABILITY_DIR = Path(__file__).resolve().parent / "capabilities"
WORKFLOW_DIR = Path(__file__).resolve().parent / "workflows"

ROUTES: list[dict] = [
    {"keywords": ("搜索", "读取", "采集", "账号", "作品", "评论", "公开内容"),
     "capability": "read", "pack": "read/SKILL.md", "phase": "P0"},
    {"keywords": ("判定", "画像", "分析", "归因", "筛选", "报告口径", "匹配"),
     "capability": "analyze", "pack": "analyze/SKILL.md", "phase": "P0"},
    {"keywords": ("企业核验", "核验企业", "天眼查", "工商", "信用代码", "核验额度", "尽调"),
     "capability": "workflow", "pack": "workflows/verification.md", "phase": "P3"},
    {"keywords": ("会话池", "签名材料", "ticket-guard", "平台写", "L2", "登录会话",
                  "中转凭证", "OFB_KEY", "平台私信评论"),
     "capability": "workflow", "pack": "workflows/platform_write.md", "phase": "L2"},
    {"keywords": ("日报", "运营汇总", "跟进表", "跟进记录", "待办清单"),
     "capability": "workflow", "pack": "workflows/operations.md", "phase": "P3"},
    {"keywords": ("预览", "确认", "联络", "联系", "写入", "落库", "登记"),
     "capability": "write", "pack": "write/SKILL.md", "phase": "P0"},
    {"keywords": ("找客户", "线索", "潜客", "lead hunting"),
     "capability": "workflow", "pack": "workflows/lead_hunting.md", "phase": "P1"},
    {"keywords": ("定时", "调度", "cron", "周期任务", "到期待办", "自动运行"),
     "capability": "workflow", "pack": "workflows/scheduler.md", "phase": "P3"},
    {"keywords": ("回复", "跟进", "私信", "interaction"),
     "capability": "workflow", "pack": "workflows/interaction.md", "phase": "P2"},
]


def route(task: str) -> dict:
    """返回第一个命中的路由；无命中返回 capability=none。"""
    text = task.lower()
    for item in ROUTES:
        if any(k.lower() in text for k in item["keywords"]):
            result = dict(item)
            result["path"] = str(
                WORKFLOW_DIR / Path(item["pack"]).name
                if item["capability"] == "workflow"
                else CAPABILITY_DIR / item["pack"]
            )
            return result
    return {"keywords": (), "capability": "none", "pack": None, "phase": None, "path": None}


def load_pack(pack: str) -> str:
    """按需加载能力包全文。未落地的能力包显式报缺口，不伪造实现。"""
    if pack.startswith("workflows/"):
        path = WORKFLOW_DIR / Path(pack).name
    else:
        path = CAPABILITY_DIR / pack
    if not path.exists():
        return f"能力缺口：{pack} 尚未落地，按 §8 #7 显式报告，不临时补装。"
    return path.read_text(encoding="utf-8")
