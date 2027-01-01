# Interaction 联络工作流（P2）

预览 → 用户授权且内容一致 → 提交 → 按回执推进证据等级。状态机为 L1 邮件与 L2 平台私信/评论共用；L2 只在提交链之前多一道 `preflight` 会话闸门，全文见 `workflows/platform_write.md`。

## 状态机（方案 §6.3）

```
preview → authorized → preparing → prepared → submitting
submitting → platform_ack | unknown | rejected
platform_ack → business_response → user_confirmed
unknown / rejected → 停止，本任务不自动重试
```

`state` 与 `evidence_level` 只能由 `guard.py` 依据工具回执推进，模型不得直接改。证据等级不可互相替代：

| 等级 | 含义 | 不能说成 |
|---|---|---|
| `none` | 仅预览，未提交 | 已联系 |
| `platform-ack` | 平台受理 | 已送达 / 已公开可见 |
| `business-response` | 业务层回应 | 对方已读 |
| `user-confirmed-app` | 用户从 App 核实结案 | 工具解析出了平台消息 ID |

## 应该

- ✅ `contact.preview` 先出稳定 `request_id` + `content_hash`；`authorized=true` 表示用户已授权，仍不发送。
- ✅ `contact.confirm` 必须带 `request_id` + `content_hash`；内容或目标变化 → `PREVIEW_MISMATCH`，重新预览。
- ✅ `preparing` / `prepared` 按原目标、原内容、原编号续接；`submitting` / `unknown` 停止重发。
- ✅ 回执写到 `logs/receipts/`，脱敏：不写凭据、原始回包或正文全文。
- ✅ 联络前查 `lead.check_post` / `v_contactable` 与 `logs/` 回执。
- ✅ 只有 `user_confirmed` 可写 `replied=1`；`platform_ack` 不代表送达。

## 不要

- ❌ 不换 `request_id`、换作品目录、换渠道、换账号绕过保护；不删除未知收据再发送。
- ❌ 不自动解验证码、不自动创建定时任务、不自动回复所有事件。
- ❌ 无真实来源帖子时不编造 `source_url`；`has_real_source=false` 时 `source_url` 必须为 NULL。
- ❌ 不用社交私信授权自动扩成邮件授权；不混用账号凭据。
- ❌ 不把未接入的 L2 组合或会话/签名材料缺口降级成浏览器补造；分类返回 `CAPABILITY_MISSING` / `SESSION_REQUIRED` / `SIGNING_MATERIAL_MISSING` 等并停止。

## 工具

`contact.preview` / `contact.confirm` / `contact.status`

## 调用

```bash
python -m src.main contact --target-id ops@example.com --content "您好，看到您在找品牌设计服务……"
python -m src.main call contact.preview --params '{"platform":"fake","account_id":"me@example.com","target_id":"ops@example.com","channel":"email","content":"您好","authorized":true}'
python -m src.main call contact.confirm --params '{"request_id":"req-...","content_hash":"..."}'
python -m src.main call contact.status --params '{"request_id":"req-..."}'
```
