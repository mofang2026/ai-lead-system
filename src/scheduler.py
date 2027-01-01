"""P3 调度器：仅 discover / follow_up 两类 cron 任务（方案 §6.4）。

不做常驻守护进程：由外部 cron 调 `python -m src.main cron tick`，
本模块负责「按 cron 表达式判定到期 → 执行 → 写运行记录与待办」。
新增调度必须有明确范围与用户确认；单次联络不得自动创建周期任务（§8 #5）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors, guard, health, metrics, notifications, notify
from src.result import Result
from src.workflows import lead_hunting as hunting

DEFAULT_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
DEFAULT_REPORT_DIR = Path(__file__).resolve().parent.parent / "reports"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# discover 收尾巡检的阈值：warn 也算"当天要处理"，但只写进运行记录与巡检报告，
# 不改变本次运行状态（ok 仍表示任务本身跑通），避免"数据待处理"与"任务失败"混淆。
HEALTH_FAIL_ON = "warn"

DEFAULT_CRONTAB = {
    "discover": "0 9 * * *",     # 每天 09:00 跑一轮线索发现
    "follow_up": "0 8 * * *",    # 每天 08:00 生成到期待办
}


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_when(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value
    if value is None:
        return datetime.now()
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间：{value}")


def _parse_field(text: str, lo: int, hi: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            step = int(raw_step)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
        else:
            start = end = int(part)
        if start < lo or end > hi or start > end or step < 1:
            raise ValueError(f"cron 字段越界：{text}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expr: str) -> list[frozenset[int]]:
    """标准 5 段：minute hour day month weekday（0=Sunday）。"""
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("cron 必须是 5 段：分 时 日 月 周")
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
    return [_parse_field(text, lo, hi) for text, (lo, hi) in zip(parts, bounds)]


def cron_matches(expr: str, when: datetime) -> bool:
    minute, hour, day, month, weekday = parse_cron(expr)
    return (when.minute in minute and when.hour in hour and when.day in day
            and when.month in month and (when.weekday() + 1) % 7 in weekday)


def todo_dir(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else Path(
        os.environ.get("LOG_DIR", str(DEFAULT_LOG_DIR)))
    return base / "todos"


class Scheduler:
    def __init__(self, dao: Any, reg: Any = None,
                 report_root: str | Path | None = None,
                 log_root: str | Path | None = None,
                 judge: Any = None) -> None:
        self.dao = dao
        self.reg = reg
        self.report_root = report_root
        self.judge = judge  # W2b：可选判定器注入；None 时线索发现默认规则判定
        self.log_root = Path(log_root) if log_root is not None else Path(
            os.environ.get("LOG_DIR", str(DEFAULT_LOG_DIR)))

    def _registry(self) -> Any:
        if self.reg is None:
            from src.adapters.fake import FakeReadAdapter
            from src.registry import build_registry
            self.reg = build_registry(self.dao, FakeReadAdapter(),
                                      report_root=self.report_root)
        return self.reg

    # ---- 注册（唯一新增调度入口）----------------------------------------

    def register(self, p: dict[str, Any]) -> Result:
        task_type = p["task_type"]
        scope = dict(p.get("scope") or {})
        try:
            guard.assert_schedule_type(task_type)
            guard.assert_schedule_scope(task_type, scope)
            guard.assert_schedule_confirmed(bool(p.get("user_confirmed")))
            cron_expr = p.get("cron_expr") or DEFAULT_CRONTAB[task_type]
            parse_cron(cron_expr)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        except (ValueError, TypeError) as exc:
            return Result.failure(errors.INVALID_PARAMS, f"cron 或范围不合法：{exc}")

        scope_json = json.dumps(scope, ensure_ascii=False, sort_keys=True)
        created = self.dao.create_schedule(
            task_type=task_type, scope=scope_json, cron_expr=cron_expr,
            user_confirmed=True,
        )
        if not created.ok:
            return created
        return Result.success(
            dict(created.data, task_type=task_type, cron_expr=cron_expr, scope=scope),
            evidence={"source": "scheduler.register",
                      "note": "仅登记调度记录；不自动安装 crontab，需用户手动安装 render_crontab 输出"},
        )

    # ---- tick / run ------------------------------------------------------

    def tick(self, when: str | datetime | None = None) -> Result:
        """由外部 cron 调用一次；只执行已启用且 cron 匹配的两类任务。"""
        try:
            at = _parse_when(when)
        except ValueError as exc:
            return Result.failure(errors.INVALID_PARAMS, str(exc))
        enabled = self.dao.list_schedules(enabled_only=True)
        due = [s for s in enabled if cron_matches(s["cron_expr"], at)]
        runs = [self.run(s["id"], when=at).data for s in due]
        return Result.success(
            {"at": _fmt(at), "checked": len(enabled), "due": len(due), "runs": runs,
             "task_types": sorted(guard.SCHEDULE_TASK_TYPES)},
            evidence={"source": "scheduler.tick"},
        )

    def run(self, schedule_id: int, *,
            when: str | datetime | None = None) -> Result:
        schedule = self.dao.get_schedule(schedule_id)
        if schedule is None:
            return Result.failure(errors.INVALID_PARAMS, f"调度不存在：{schedule_id}")
        if not schedule["enabled"]:
            return Result.failure(errors.AUTH_MISSING, "调度未经用户确认启用，不执行")
        try:
            at = _parse_when(when)
        except ValueError as exc:
            return Result.failure(errors.INVALID_PARAMS, str(exc))
        run_id = self.dao.start_run(schedule_id, schedule["task_type"], _fmt(at))
        try:
            if schedule["task_type"] == "discover":
                detail, status = self._run_discover(schedule, run_id, at)
            else:
                detail, status = self._run_follow_up(schedule, run_id, at)
        except Exception as exc:
            detail, status = {"error_code": errors.DB_ERROR,
                              "message": f"{type(exc).__name__}: {exc}"}, "failed"
        self.dao.finish_run(run_id, status=status,
                            detail=json.dumps(detail, ensure_ascii=False),
                            finished_at=_fmt(datetime.now()))
        return Result.success(
            {"run_id": run_id, "schedule_id": schedule_id,
             "task_type": schedule["task_type"], "status": status, "detail": detail},
            evidence={"source": "scheduler.run"},
        )

    def _run_discover(self, schedule: dict[str, Any], run_id: int,
                      at: datetime) -> tuple[dict[str, Any], str]:
        raw = json.loads(schedule["scope"])
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in guard.DISCOVER_SCOPE_KEYS:
                continue
            kwargs[key] = tuple(value) if key in ("match_terms", "exclude_terms") else value
        scope = hunting.Scope(**kwargs)
        result = hunting.run(scope, self.dao, self._registry(), judge=self.judge,
                             report_root=self.report_root)
        if not result.ok:
            detail: dict[str, Any] = {
                "error_code": (result.error or {}).get("code"),
                "message": "线索发现未成功，见采集状态与报告",
            }
            detail["health"] = self._health_after_discover(at, run_id)
            return detail, "partial"
        detail = {"md_path": result.data.get("md_path"),
                  "json_path": result.data.get("json_path"),
                  "counts": result.data.get("counts")}
        if result.data.get("judge") is not None:
            detail["judge"] = result.data["judge"]
        if result.data.get("scoring") is not None:
            detail["scoring"] = result.data["scoring"]  # W3：本轮评分汇总随运行记录留痕
        detail["health"] = self._health_after_discover(at, run_id)
        return detail, "ok"

    def _health_after_discover(self, at: datetime, run_id: int) -> dict[str, Any]:
        """discover 收尾立刻按 warn 阈值巡检，把"未评分 / 草稿积压 / 数据缺口"当天暴露。

        与 `python -m src.main health --fail-on warn` 是同一条 `run_checks()`：
        摘要写进 `schedule_runs.detail.health`，完整报告落到 `reports/health/`，
        运行状态保持不变（ok/partial 只表示任务本身）。
        """
        try:
            checks = health.run_checks(self.dao, report_root=self.report_root, now=at)
        except Exception as exc:  # 巡检自身失败不能拖垮调度
            return {"gate": "error", "ok": False, "fail_on": HEALTH_FAIL_ON,
                    "message": f"{type(exc).__name__}: {exc}"}
        failed = health.gate_failed(checks, HEALTH_FAIL_ON)
        failing = [{"code": c.code, "level": c.level, "count": len(c.items),
                    "title": c.title, "why": c.why}
                   for c in checks if c.level in ("error", "warn")]
        payload: dict[str, Any] = {
            "gate": "fail" if failed else "pass",
            "ok": not failed,
            "fail_on": HEALTH_FAIL_ON,
            "summary": health.summarize(checks),
            "failing": [{"code": f["code"], "level": f["level"], "count": f["count"]}
                        for f in failing],
        }
        payload["report"] = self._write_health_report(
            health.as_dict(checks, fail_on=HEALTH_FAIL_ON, failed=failed), at, run_id)
        # 最近一份周报路径：只引用已存在的文件（周报由显式 weekly 生成），不在这里造报告
        weekly = metrics.latest_weekly(self.report_root)
        if weekly:
            payload["weekly"] = weekly
        try:
            payload["notifications"] = notifications.sync(
                self.log_root, failing, at=at, run_id=run_id, report=payload["report"])
        except Exception as exc:  # 通知写盘失败也不能拖垮调度
            payload["notifications"] = {"error": f"{type(exc).__name__}: {exc}"}
            return payload
        try:
            inbox = notifications.load_open(self.log_root)
            summary = {
                "opened": payload["notifications"].get("opened", 0),
                "updated": payload["notifications"].get("updated", 0),
                "resolved": payload["notifications"].get("resolved", 0),
                "items": inbox["items"],
                "report": payload["report"],
                "weekly": weekly,
                "run_id": run_id,
            }
            # 独立出口：未配置 NOTIFY_CHANNEL 时只回 disabled，不发任何请求
            payload["delivery"] = notify.deliver_from_env(
                summary, log_root=self.log_root, at=at)
        except Exception as exc:
            payload["delivery"] = {"channel": "unknown", "status": "failed",
                                   "error": f"{type(exc).__name__}: {exc}"}
        return payload

    def _write_health_report(self, payload: dict[str, Any], at: datetime,
                             run_id: int) -> str:
        root = Path(self.report_root) if self.report_root is not None else DEFAULT_REPORT_DIR
        target = root / "health" / f"discover-{at:%Y%m%d-%H%M%S}-run{run_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        body = dict(payload, task="discover", run_id=run_id, scheduled_at=_fmt(at))
        target.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(target)

    def _run_follow_up(self, schedule: dict[str, Any], run_id: int,
                       at: datetime) -> tuple[dict[str, Any], str]:
        limit = int(json.loads(schedule["scope"]).get("limit", 50))
        due = self.dao.due_follow_ups(_fmt(at))[:limit]
        todos = [self.dao.ensure_todo(
            follow_up_id=item["id"], target_id=item["target_id"],
            due_at=item["due_at"], reason=item["reason"], run_id=run_id,
        ).data["todo"] for item in due]
        path = self._write_todo_file(todos, at)
        return {"due_count": len(due), "todos": todos, "todo_path": path,
                "note": "仅生成待办；不自动联络、不自动改跟进状态、不自动创建周期任务"}, "ok"

    def _write_todo_file(self, todos: list[dict[str, Any]], at: datetime) -> str:
        root = todo_dir(self.log_root)
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{at.strftime('%Y-%m-%d')}.md"
        lines = [f"# 跟进待办 {at.strftime('%Y-%m-%d')}", "",
                 f"本轮到期 {len(todos)} 项；仅待办，不代表已联络。", ""]
        for item in todos:
            lines.append(f"- [ ] {item['target_id']}（到期 {item['due_at']}）：{item['reason']}")
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return str(path)

    # ---- 状态与 crontab 片段 ---------------------------------------------

    def status(self) -> Result:
        schedules = self.dao.list_schedules()
        return Result.success(
            {"schedules": schedules, "runs": self.dao.list_runs(),
             "todos": self.dao.list_todos(),
             "task_types": sorted(guard.SCHEDULE_TASK_TYPES)},
            evidence={"source": "scheduler.status",
                      "note": "只读本地记录；不查询平台送达，不虚构核验"},
        )

    def render_crontab(self) -> str:
        """生成可安装片段；工程不自动写系统 crontab。"""
        lines = [
            "# ai-lead-system / P3 调度（方案 §6.4）：仅两类任务",
            "# 需用户确认后手动安装；工程不自动写 crontab、不自动创建周期任务",
            "# 部署到 Linux 时把 cd 路径替换为实际工程根目录",
        ]
        header_count = len(lines)
        for schedule in self.dao.list_schedules(enabled_only=True):
            lines.append(
                f"{schedule['cron_expr']} cd {PROJECT_ROOT} && "
                f"python -m src.main cron tick  # {schedule['task_type']} (id={schedule['id']})"
            )
        if len(lines) == header_count:
            lines.append("# （当前无已启用调度）")
        return "\n".join(lines) + "\n"
