# 安全策略（SECURITY.md）

本文件说明 ai-lead-system 的安全边界、报告渠道与已知留白。当前口径：**0.6.1 / 密钥来源策略**。

## 1. 支持版本

| 版本 | 状态 |
|---|---|
| `0.6.1`（密钥来源策略及之后的 main 线） | 支持 |
| `0.6.0`（云端模型设置） | 支持 |
| 更早的演示快照 / 历史复核文档中的口径 | 不再维护，仅作存档 |

仓库不含任何公开发布渠道；发现问题请直接联系仓库维护者（**不要开公开 issue 描述可利用细节**）。报告时请给出：复现步骤、影响面（本地数据 / 面板 / 凭据 / 外部平台）、是否已在真实账号上验证。

## 2. 设计上的安全边界（红线）

- **不自动发送、不自动回复、不自动退订**：`contact.confirm` 永不暴露在面板白名单；SMTP 真实发送、平台写入、Relay 网关均为显式闸门，默认不启用。
- **凭据只在环境变量里**：IMAP 口令、SMTP 凭据、Relay 密钥等不进日志、不进 `Result`、不进证据、不进报告、不回显；错误文案会把口令替换成 `***`。
- **云端模型 API Key（0.6.0）**：设置页保存的密钥只落 `config/model_settings.json`（已加入 `.gitignore`、写入尽量限权 0600）；公开视图只给 `api_key_masked` / `has_api_key`，**明文永不回传浏览器、不进审计、不进错误体**（`[REDACTED]` 替换）。端点只允许 `https` 公网地址，拒绝 http / 回环 / 内网 / userinfo / 查询串，避免面板被当作内网代理；浏览器 CSP `connect-src 'self'` 不变，外部调用一律由面板进程代理。配置修改与探测在 strict 下仅 admin，均写 `audit_log`；探测不落盘、不写业务库。
- **环境变量不是内置 / 共享密钥（0.6.1）**：`LEAD_CLOUD_API_KEY` / `DEEPSEEK_API_KEY` / `SILICONFLOW_API_KEY` 是操作系统用户级环境变量，由用户自己设置，该账户下所有进程都能读取；项目不内置、不生成、不上传、不同步任何密钥，`config/model_settings.json` 已加入 `.gitignore`。`key_source` 策略可显式阻断自动继承：`auto`（环境变量优先，历史行为）/ `file`（完全忽略环境变量、只用落盘密钥）/ `env`（只读环境变量）。公开视图会标明 `key_source`、`key_env_name`、`env_key_present` 与 `api_key_source`，但绝不回传环境变量的值，只给 `api_key_masked`。
- **面板只监听回环**：`127.0.0.1`，不默认公网暴露；`X-Panel-Token` + 同源 `Origin` + JSON `Content-Type` + 回环 `Host` 四道闸门；`GET` 只读，写动作走唯一的 `POST /api/action` 白名单。
- **账号与审计**：B 档 PBKDF2-HMAC-SHA256（26 万次）、会话只存 `sha256(token)`；鉴权 / 越权 / 删除 / 未脱敏读取都写 `audit_log`，审计不记正文与凭据。
- **登录限速持久化**：10 分钟内 `auth.login` 失败 8 次即 429 `AUTH_THROTTLED`，计数在 `audit_log`（重启不归零、多进程共享），在 `authenticate` 之前拦截。
- **PII 与保留期**：读出口默认脱敏（`raw=1` 仅 admin 且写 `privacy.view_raw` 审计）；`prune` 默认 dry-run、`--apply` 才清理并按月归档审计；`lead.forget` 抹原文留哈希锚点、幂等。
- **只读回复入口**：IMAP 用 `SELECT (readonly)` + `BODY.PEEK[]`，不改已读标记、不删信、不移动；只取已知业务目标的邮件并按 `Message-ID` 幂等入库。
- **迁移完整性**：`schema_migrations` 按版本登记 `sql/NNN_*.sql` 的 sha256；`init_db` **先校验已登记 checksum 再做任何 DDL**，不匹配即报错停止、不静默覆盖台账。这只覆盖迁移文件，不等同于审计防篡改或字段级加密。

## 3. 已知留白（不是漏洞，是明确不做 / 待做）

| 留白 | 现状 |
|---|---|
| SSO / 二次验证 / 口令复杂度与轮换 / 自助注册 | 未做；账号由管理员通过 `operator.manage` 建 |
| 审计防篡改 | `audit_log` 可追加但不可防篡改，删除权限仍在 DBA 手里 |
| 字段级加密 | 库内昵称 / 证据 / 正文仍明文，靠**出口脱敏**与**保留期**控制，未做静态加密 |
| 多租户隔离 | 未做，单库单租户 |
| 平台私信 / 评论自动抓取与 Webhook 写入 | 未接，回复入口仅 IMAP 与本地 JSON 快照 |
| ~~mypy 类型门禁~~ | ✅ **已收口（2027-01-02）**：类型标注补齐后转为 CI 硬门禁（去掉 `continue-on-error`），本机 mypy 实测 0 错误 |
| 云端模型密钥静态加密 | 配置文件内为明文（本地单机、已忽略入仓），靠出口脱敏 + 环境变量优先控制；未做 OS 密钥环 / 字段级加密 |
| 云端草稿生成 | `draft generate` 仍走本地 Ollama；云端模型目前只挂判定器与连通性探测 |

## 4. 事件响应建议顺序

1. 停面板进程（`8765`）与外部定时任务（Windows 任务计划 / crontab）；
2. 吊销会话：`python -m src.main auth revoke ...` / 清 `operator_sessions`，必要时轮换 `INBOX_IMAP_*`、`LEAD_AUTH_TOKEN` 等环境变量；
3. 查审计：`python -m src.main auth audit --outcome denied --limit 50`，看越权与失败登录来源；
4. 跑只读巡检：`python -m src.main health --fail-on error`、`python -m src.main prune --dry-run`；
5. 需要抹除特定线索原文时用 `python -m src.main forget --lead-id <id> --confirm`（需 admin，留哈希锚点）；
6. 从 `backups/` 恢复前先确认备份未被污染（`backup` / `restore` 均为显式命令）。

## 5. 合规提示

本工程是本地自建的获客工作台，读 / 写适配器只按用户自己的账号与授权运行；使用者需自行确认目标平台的服务条款、数据来源合规性与个人信息处理要求。工程不提供绕过登录、验证码求解或批量骚扰能力。
