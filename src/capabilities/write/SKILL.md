# write 能力包

只做记录落库与已授权动作。读取 ≠ 发送；预览 ≠ 提交；受理 ≠ 送达；已读 ≠ 回应。

## 应该

- ✅ 写入前过护栏：`creator_id` 为完整平台 ID，`homepage_url` 为真实主页 URL。
- ✅ 用 upsert 去重键 `(platform, creator_id)`；重复写入返回 `updated` 而非新增行。
- ✅ 预览 → 用户授权且内容一致 → 才提交；用稳定 `request_id` 保持幂等。
- ✅ 状态与证据等级由 `guard.py` 依据工具回执推进。
- ✅ 留存真实目标、账号、动作、最终内容、时间、来源、请求编号、回执路径与结果。

## 不要

- ❌ 缺稳定 ID 或真实主页 URL 时不写 `lead_creators`；保留在报告「待核实」。
- ❌ 预览 / 失败 / 未知不得标 `replied=1`；无真实来源帖子时不编造 `source_url`。
- ❌ `submitting` / `unknown` 停止重发，不换 `request_id`、渠道、账号绕过保护。
- ❌ 不把 `platform-ack` 说成已送达，`business-response` 说成已读，`user-confirmed-app` 说成工具解析出了平台消息 ID。
- ❌ 不自动解验证码、不自动创建定时任务、不自动回复所有事件。
- ❌ 能力缺口显式报告，不临时补装、不改走浏览器补造。

## 工具（P0 已注册）

`lead.record_creator` / `lead.record_post`

## 工具（P1 / P2 已注册）

`report.write` / `contact.preview` / `contact.confirm` / `contact.status` / `schedule.register` / `schedule.run` / `schedule.status`

## 工具（P3 运营化已注册）

`report.daily` / `followup.add` / `followup.list` / `followup.resolve`

`contact.*` 状态机为 L1 邮件与 L2 平台私信/评论共用；`contact.status` 只读本地回执，不查平台送达。L2 提交前多一道 `preflight` 会话闸门。状态机全文见按需加载的 `workflows/interaction.md`。
调度只登记 `discover` / `follow_up` 两类且必须用户确认；`schedule.run` 是手动触发一次，不等于创建周期任务。调度全文见 `workflows/scheduler.md`。
日报与跟进表全文见 `workflows/operations.md`：日报只汇总本地事实、显式触发；跟进记录须显式登记且不自动创建周期任务。

## 工具（P3 #9 企业核验已注册）

`verify.quote` / `verify.install` / `verify.login` / `verify.query` / `verify.status`

核验是独立可选工具：先展示额度与计费、取得明确同意才安装，缺口标未完成、不算核验成功。全文见 `workflows/verification.md`。

## 工具（L2 平台私信/评论已注册）

`platform.capabilities` / `platform.prepare` / `platform.status`

L2 复用 `contact.*` 状态机，只多一道 `preflight` 闸门：用户确认后登记会话与签名材料**引用名**，缺前置分类报缺口、不临时补装。Relay 只算签名、平台请求留客户端；验证码/限频按工具返回停止，不换账号或渠道重试。全文见 `workflows/platform_write.md`。
