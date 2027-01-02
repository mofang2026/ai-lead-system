# ai-lead-system 完整度核查（2027-01-02 凌晨）

核查方式：对代码、数据库、迁移台账、测试、文档、CLI、面板做**实跑验证**，文档口径与运行时逐一比对，不采信自述。

## 一、总评

**整体完成度：高（约 90%）。** 核心管线（发现 → 评分 → 草稿 → 审核 → 联络 → 回复 → 转化 → 周报）全链路闭环，安全与隐私地基扎实，测试与文档口径与运行时一致。剩余缺口集中在**工程化收尾**（git、mypy 转硬）与**两个明确留白项**（云端草稿、Agent 编排），外加若干卫生级问题。

## 二、硬指标实测（全部为本次实跑结果）

| 指标 | 实测 | 结论 |
|---|---|---|
| 全量单测 | **612/612 OK**（107s） | 与 README 口径一致 |
| selftest 验收 | **171/171 通过** | P0–P3/L2 验收清单全绿 |
| 工具注册表 | **41 个** | 与 README 一致 |
| CLI 子命令 | **24 个**（init-db…model） | 与 README 文档一致 |
| `user_version` | **10**，22 表 + 4 视图 | 与 README 一致 |
| 迁移台账 | 10 行，**checksum 与 sql 文件逐一比对零失配**，无缺失版本 | 台账机制真实生效 |
| health 门禁 | lead.db 18 项（0 异常/3 注意）、demo-run.db PASS | `--fail-on error` 可用 |
| 面板 | PID 13768 监听 8765，`0.6.1 · 密钥来源策略`，strict | 在线且口径正确 |
| 密钥策略 | `key_source=file` 生效，公开视图无明文 | 环境变量继承已阻断 |
| CI | ruff 硬门禁 + mypy 硬门禁（同日由提示性转入），触发覆盖 push/PR | 配置完整；本轮已用 `uv tool run` 在本机实跑：`ruff` 全过、`mypy` 0 错误 |

## 三、完整性分项

1. **架构**：`src/dao.py` 142 行门面 + `repositories/` 6 个领域 mixin（leads/outreach/drafts/replies/operations/platform），调用方零改动；`adapters/` 11 个（fake/rss/llm/cloud_llm/imap_inbox/email/platform_write/verification）；`workflows/` 6 个编排。分层清晰，无循环依赖迹象。
2. **数据**：迁移 001–010 幂等单事务；台账可检测篡改；备份/恢复、WAL、写锁、调度齐备；`reports/`（daily/eval/eval-compare/eval-llm/conversion/weekly）与 `logs/`（receipts/todos/verification）产物真实落盘。
3. **安全**：四道面板闸门、strict 登录、角色权限、PBKDF2 派生、会话撤销、登录限速持久化、PII 六级脱敏 + `raw=1` 仅 admin 并审计、保留期 `prune`、删除权 `forget`、审计不记密钥——抽查全部属实。`.env.example` 完整列出全部变量名（云端三键 + 0.6.1 策略说明在内）。
4. **测试**：28 个测试文件 612 条，分布健康（auth 27 / 云端设置 41 / 隐私 23 / IMAP 34 / 面板 37 / 草稿 36 等），新模块（model_settings、cloud_llm、repositories 拆分、台账）均有专测。
5. **文档**：README 当前交付口径（612/612、41 工具、user_version=10、0.6.1）与实测一致；SECURITY、OPERATIONS、GAP 均已同步到 0.6.1；历史文档（REVIEW-2026-12-31.md）保留为记录不复用。
6. **CLI/面板**：24 子命令与文档一致；面板 12 个端点（health/snapshot/file/draft|reply 详情/settings×3/action/run/auth×3）全部实现，白名单与 405/403/400 语义正确。

## 四、缺口与风险（按优先级）

### 需要处理（本轮发现）
| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| 1 | ~~**未做 git 初始化**~~ → ✅ **已完成 2027-01-02**：`git init -b main` + 首个提交（123 文件 / 669 KiB）并已推送 GitHub（`origin/main` = `46a311c`，仓库公开），暂存清单经敏感文件审查（明文 Key、db、locks、.workbuddy 均未入库） | 版本历史与回滚能力已具备；CI 随 push 自动触发（lint + unit + acceptance + health gate） |
| 2 | ~~**`data/` 13 个历史脚手架库**~~ → ✅ **已完成 2027-01-02**：15 个脚手架库（l2-smoke/p1/p2/p3/verify/w1/w3-wiring 等，1.6MB）已**移动**至 `data/archive/`（非删除，可还原）；`data/` 只留 `demo-run.db`（面板演示库）、`lead.db`（默认库）、`demo-inbox.json` 与 `locks/`；`.gitignore` 补 `data/archive/`，README 示例命令 `--db data/w1.db` 改为 `--db data/lead.db` | 目录噪声消除，生产库不再易混淆 |
| 3 | **配置文件存在外部写入**（23:37 面板保存、23:42 直接覆写 chat_path，`updated_at` 未变） | 说明有进程/同步机制绕过 `save_settings` 读写 `config/model_settings.json` | 排查同步来源；必要时加文件写者锁或机器绑定 |
| 4 | **DeepSeek Key 疑似被多台机器共用**（用户反馈 + 402 余额不足） | 密钥暴露面大于预期 | 用户侧：平台核查调用记录、轮换 Key、清理其它机器同名环境变量（代码侧 0.6.1 已阻断本项目继承） |

### 可延后（工程化收尾）
| # | 问题 | 说明 |
|---|---|---|
| 5 | ~~mypy 仍为提示性门禁~~ → ✅ **已完成 2027-01-02**：`_RepositoryMixin` 混入基类声明 connect/_guard/get_lead 等、Optional 收窄（assert / `or {}` / bool 包裹）、args 联合类型、payload 标注等；本机 mypy 实测 0 错误；CI 去掉 `continue-on-error` 转硬门禁 |
| 6 | `src/main.py` 1402 行偏大 | cmd_* 25 个函数同文件；可再拆 commands/ 包，非紧急 |
| 7 | ~~三处 "replies" 命名~~ → ✅ **已完成 2027-01-02**：`src/replies.py`→`src/inbox.py`（收件箱适配与归一化）、`repositories/replies.py`→`repositories/inbound_replies.py`（表对齐）、`workflows/reply_conversion.py`→`workflows/reply_flow.py`（编排）；全部导入、属性引用、模块自述、README 当前口径同步，历史变更记录保留原文 |
| 8 | 面板 `HEAD /` 返回 501 | 探活噪音，无功能影响；可补 do_HEAD 返回 200 |

### 明确留白（既定取舍，非缺陷）
- 云端草稿生成：`draft generate` 仍走本地 Ollama（已验证 `make_draft_generator` 不支持 cloud，`--judge cloud` 只覆盖 discover/eval/cron）。
- W8 Agent 编排：未做，需先定范围（MCP/HTTP 暴露或 route→call→observe 循环）。
- SSO / 2FA / 口令策略 / 审计防篡改 / 多租户 / 密钥静态加密：明确不做。

## 五、结论

项目从 P0 骨架走到 0.6.1，**功能面已闭环、安全面经得起抽查、测试与文档口径可信**。真正卡住「完整度」的不是功能，而是 **#1 git 初始化**（没有它，CI 与历史都无从谈起）和 **#3/#4 密钥治理**（用户侧动作 + 同步来源排查）。建议下一步顺序：git init → 清理 data/ 脚手架 → 排查配置文件写入来源 → 视情况补 do_HEAD / main.py 拆分。

> 注：本段写于各项收口之前。#1 git、#2 data/ 清理、#5 mypy 硬门禁、#7 三处命名均已于同日完成，现状见 §三 指标表、§四 各行的删除线与 §六。

## 六、追加：云端 provider 定版（2027-01-02 17:35）

| 项 | 结果 |
|---|---|
| 原配置 | 「自定义」档接 `apihub.agnes-ai.cn` / `agnes-3.0-flash`（免费档） |
| 弃用原因 | 40 条评测中第 21–22 条 `HTTP 429 ... rate limit for free users`，熔断跳过余下 18 条 → 20/40 降级为规则判定，指标被污染 |
| 现配置 | `provider=siliconflow`、`model=Qwen/Qwen2.5-7B-Instruct`、`json_mode=true`、`key_source=file` |
| 复测（同一 40 条集） | **40/40 调用成功、0 降级**，77s；准确率 **85.0%** / 精确率 **100%** / 召回 **53.8%** / F1 **70.0**（规则基线 50.0/31.6/46.2/37.5） |
| 行为变化 | 由「宁错杀」变「宁漏不误报」（FP 0 / FN 6）；`literal_match` 召回 33.3%，待补 few-shot |
| 结论 | agnes **自 2027-01-02 起不再使用**，不写进任何配置与文档；批量任务改走本机 `qwen3.5:4b`，云端只留单条交互 |

口径同步：README「云端模型设置落地」、`docs/USER-GUIDE.md` §7、`AI-WORKBENCH-GAP.md`「云端 provider 定版」三处均已更新，无代码与测试改动（项目预设本就只有 deepseek / siliconflow / custom 三档，agnes 属自定义档的填值）。
