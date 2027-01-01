# Operations 运营工作流（P3）

日报与跟进表工具入口。日报只汇总本地运行态事实；跟进记录只由显式调用登记。两者都**不新增第三类 cron 任务**（§6.4 仅 `discover` / `follow_up`），也不因某次联络自动产生。

## 应该

- ✅ 日报用 `report.daily`（或 `python -m src.main daily --date YYYY-MM-DD`）显式触发，落盘 `reports/daily/YYYY-MM-DD.md`。
- ✅ 日报各段按状态分列且补零值：限频 / 不可访问 / 采样不足单独报告，不折叠成线索结论（#3）。
- ✅ 联络段注明「按当前状态口径」；`platform_ack` 只写「平台受理」，不写送达或回应；证据等级只能由状态推导。
- ✅ 跟进登记用 `followup.add`，必须给出 `target_id` / `due_at` / `reason`；理由单行且不超过 200 字，不塞凭据或原始回包（#10）。
- ✅ 跟进状态只由 `followup.resolve` 显式推进到 `done` / `cancelled`；`followup.list` 只读。

## 不要

- ❌ 不查询平台送达、不虚构企业核验（#9 为独立可选项，本轮未启用）、不把凭据或正文写进日报。
- ❌ 不因单次联络顺手写 `follow_ups` 或创建周期任务（#5、§10 反向必测）。
- ❌ 不自动把待办标为已完成、不自动联络、不自动改 `todos.state`；跟进终态与待办是两条独立记录。
- ❌ 不把日报注册为调度任务；不猜日期或范围，非法输入返回 `INVALID_PARAMS`。
- ❌ 不在日报里写「无潜客」一类结论词；四项计数以线索报告为准。

## 工具

`report.daily` / `followup.add` / `followup.list` / `followup.resolve`

## 调用

```bash
python -m src.main daily --date 2026-12-28
python -m src.main followup add --target-id lead-20001 --due-at "2026-12-29 09:00" --reason "客户说明天再买"
python -m src.main followup list --state pending
python -m src.main followup resolve --id 1 --state done
```
