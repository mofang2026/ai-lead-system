# Scheduler 调度工作流（P3）

只支持两类 cron 任务：`discover`（按配置跑策略 A/B）与 `follow_up`（读 `follow_ups` 到期项生成待办）。由外部 cron 调 `python -m src.main cron tick`，工程不做常驻守护进程。

## 应该

- ✅ 新增调度必须有明确范围与用户确认：`schedule.register` 需 `user_confirmed=true`，`scope` 走字段白名单，`cron_expr` 为合法 5 段表达式。
- ✅ `discover` 复用 `workflows/lead_hunting.py` 与 `report.write`，运行记录写 `schedule_runs`（含报告路径与四项计数）。
- ✅ `follow_up` 只读到期的 `pending` 项，生成 `todos` 与 `logs/todos/YYYY-MM-DD.md` 待办；同一到期项只生成一条。
- ✅ `render_crontab` 只产出可安装片段，由用户手动安装；工程不自动写系统 crontab。
- ✅ 每轮 `tick` 只执行已启用且 cron 匹配的调度，留 `schedule_runs` 记录。

## 不要

- ❌ 不因某次联络顺手创建持续监听、自动回复或周期跟进任务；单次联络后调度表不得新增记录。
- ❌ 不注册 `discover` / `follow_up` 之外的任务类型；`scope` 不得塞入凭据或任意动作。
- ❌ 待办不等于已联络：不自动发送消息、不自动改 `follow_ups.state`、不自动创建周期任务。
- ❌ 不猜测 cron 表达式或范围；非法输入返回 `INVALID_PARAMS`，未确认返回 `AUTH_MISSING`。
- ❌ 不自动解验证码、不自动回复所有事件。

## 工具

`schedule.register` / `schedule.run` / `schedule.status`

## 调用

```bash
python -m src.main cron register --task-type discover --strategy A --cron "0 9 * * *" --confirm
python -m src.main cron register --task-type follow_up --confirm
python -m src.main cron crontab          # 打印可安装片段，需用户手动安装
python -m src.main cron tick --at "2026-12-28 09:00"
python -m src.main cron run --id 1
python -m src.main cron status
```
