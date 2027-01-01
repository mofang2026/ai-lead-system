# Platform Write 平台私信/评论工作流（L2，独立决策项启用）

按需对已接入平台的潜客发送私信或作品评论。**复用 P2 联络状态机**：`contact.preview` →（用户授权）→ `contact.confirm` → `contact.status`；L2 只在提交链之前多一道 `preflight` 会话闸门。默认 `fake` 适配器零外部动作，`relay` 适配器需显式选择并提供外部网关环境变量。

## 应该

- ✅ 顺序固定：`platform.capabilities` 看已接入组合 → 用户确认后 `platform.prepare` 登记**引用名** → `contact.preview` → `contact.confirm`（内部 `preflight` → 适配器一次发送）→ `platform.status` / `contact.status` 只读回执。
- ✅ 只做基线已接入组合：`douyin`(dm/comment)、`xhs`(dm)、`tiktok`(dm)。快手、微博、YouTube 无私信能力，X 不支持发送；未接入组合显式报告 `CAPABILITY_MISSING`，**不改走浏览器或其他账号补发**。
- ✅ 前置条件分列报告：登录会话池引用、Relay 签名材料引用、ticket-guard（TikTok 与评论写操作）、OFB_KEY 中转凭证引用。缺任一项按对应错误码停止，不切本地签名、不把 Relay 错误当作登出。
- ✅ **Relay 只计算签名，平台请求仍由客户端发出**；工程内不实现签名算法、不内嵌 Camoufox/Chromium、不建浏览器缓存。
- ✅ 抖音私信收件人使用真实数字 UID；其他平台按工具说明使用正确的稳定 ID，缺稳定 ID 列「待核实」。
- ✅ 每次授权任务沿用稳定 `--request-id`；目标和内容未变的续接沿用原编号，不为绕过 `unknown` 结果换号。
- ✅ 只准备当前动作需要的会话与安全材料，不混用 Creator Cookie、不从其他账号拼凭据；凭据值、Cookie、token 与原始敏感回包不进对话、不入报告、不写回执，原始回包只留 `raw_ref`。

## 不要

- ❌ 读到 `accepted` / `platform_ack` 只表示**平台受理**，不等于送达、已读或对方回应；`business_response` 也不等于已读，只有用户从 App 核实结案才写 `replied=1`。
- ❌ 验证码、限频、账号限制、连接异常、额度不足、无权限按工具返回停止：不自动解验证码、不换账号或渠道重试、不引入视觉识别/OpenCV/ONNX 模型；`unknown`/`submitting` 停止重发，`rejected` 本任务不自动重试。
- ❌ 不得因单次联络顺手创建持续监听、自动回复、周期跟进或新的调度；§6.4 仍只允许 `discover` / `follow_up` 两类 cron 任务。
- ❌ 不手工拼接会话文件、身份票据或上传中间状态；不把 `status` 本地查询完成解释成平台送达查询。
- ❌ 不把「无权限」「额度不足」「无数据」「采样不足」折叠成「无潜客」或「核验通过」。

## 工具

`platform.capabilities` / `platform.prepare` / `platform.status`（L2 专用）
`contact.preview` / `contact.confirm` / `contact.status`（与 L1 共用状态机）

## 调用

```bash
python -m src.main platform capabilities
python -m src.main platform prepare --platform douyin --channel dm \
  --session-ref douyin-main-01 --signing-ref relay-sign-01 --ofb-key-ref ofb-ref-01 --confirm
python -m src.main platform status
python -m src.main --db data/demo.db contact --platform douyin --channel dm \
  --target-type creator --target-id 12345678901
python -m src.main --db data/demo.db contact --platform douyin --channel dm \
  --target-id 12345678902 --platform-outcome captcha   # 验证码停止分支
```
