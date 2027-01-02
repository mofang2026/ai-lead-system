# ai-lead-system 使用文档

> 版本口径：`0.6.1 · 密钥来源策略`（2027-01-02）
> 验收口径：`unittest` 622/622、`selftest` 171/171、工具 41 个、`user_version=10`（22 表 + 4 视图）、`health` 18 项
> 仓库：https://github.com/mofang2026/ai-lead-system

---

## 1. 项目简介

单机、纯 Python、零第三方依赖的 **AI 获客工作台**（方案 A 流水线）：

```
发现(W1 RSS) → 判定(W2 规则/LLM) → 评分(W3) → 草稿(W4) → 人工审核(W5 面板)
→ 联络状态机(L1 邮件/L2 私信评论) → 回复回流(W6 IMAP 只读) → 转化登记 → 周报指标
```

**四条红线**（任何功能都不绕过）：

1. **读取 ≠ 发送**：系统只发现、判定、起草，绝不自动提交或发送。
2. **预览 ≠ 提交**：草稿必须人工审核 + 显式授权才能进入预览，预览不等于送达。
3. **已读 ≠ 回应**：回复只做检测与记录，不自动回复、不自动退订。
4. **凭据不进产物**：API Key / 口令 / 邮件凭据不进对话、不进报告、不进审计、不回显。

---

## 2. 功能列表

| 模块 | 功能 | 关键入口 |
|---|---|---|
| W1 线索发现 | 公开 RSS/Atom 订阅源抓取（只读、零凭据）、策略 A/B/AB、关键词与词表匹配、报告落盘 | `discover` / `--read-adapter rss` |
| W2 判定器 | 规则基线 + 本地 Ollama LLM 判定（`--judge llm`）+ 云端模型（`--judge cloud`），失败显式降级并上报 | `eval` / 双评测集 v1+v2 |
| W3 评分 | 五维评分、A/B/C/D 档位、优先级视图 | `scoring`（discover 内自动） |
| W4 草稿 | 按线索生成待审草稿（本地 Ollama）、失败报 `DRAFT_UNAVAILABLE` 不降级成模板 | `draft generate/list/review/preview` |
| W5 审核台 | 运行面板：8 视图、漏斗、审核闸门、写动作白名单 | `python demo/server.py` |
| L1/L2 联络 | 邮件 / 私信 / 评论状态机：`submitted → platform_ack → business_response → user_confirmed` | `contact` |
| W6 回复回流 | 收件箱轮询（fake/file/IMAP 只读）、意图分类、唯一匹配、转化登记与校准报告 | `reply` / `conversion` |
| A 档线上地基 | WAL、原子迁移（台账 checksum 校验）、写锁、备份恢复、定时任务 | `backup` / `restore` / `cron` |
| B 档账号审计 | 账号/角色（PBKDF2 派生）、会话令牌、审计日志、登录限速持久化 | `auth` |
| 隐私 | PII 六级脱敏读出口、`raw=1` 仅 admin 并审计、保留期 `prune`、删除权 `forget` | `prune` / `forget` |
| 指标告警 | ISO 周报（评分中位数/A 档转化率/回复率/首次联络时长）、趋势阈值巡检 | `weekly` / `health` |
| 云端模型设置 | DeepSeek / 硅基流动 / 自定义 OpenAI 兼容；`key_source` 密钥来源策略 | 面板「设置」页 / `model` |
| 巡检通知 | health 命中项回灌待办收件箱，邮件/IM 推送（默认 dry-run） | `health` / `notify` |

**明确不做**（既定取舍）：SSO、二次验证、口令复杂度策略、审计防篡改、多租户、云端密钥静态加密、W8 Agent 编排（待范围定义）。

---

## 3. 环境要求与安装

- Python ≥ 3.10（零第三方依赖，无 `pip install` 步骤）
- SQLite（Python 内置）
- 可选：本机 Ollama（LLM 判定与草稿）；可选：云端 API Key（云端模型）

```bash
git clone https://github.com/mofang2026/ai-lead-system.git
cd ai-lead-system
python -m src.main init-db          # 初始化/幂等升级 schema（user_version → 10）
python -m src.main selftest         # 171 项自检，确认环境正常
```

---

## 4. 快速开始（一条完整链路）

```bash
# 1) 发现一轮线索（默认意向源 V2EX；离线复现用 --rss-file tests/fixtures/v2ex-intent-rss.xml）
python -m src.main --read-adapter rss discover \
  --strategy A --keyword 求推荐 --match-terms "品牌,设计,求推荐,预算"

# 2) 生成待审草稿（本机 Ollama，约 10–15s/条）
python -m src.main draft generate --lead-id lead-xxxxx

# 3) 人工审核（approved 才能进入预览）
python -m src.main draft review --draft-id draft-xxxxx --state approved --operator alice

# 4) 预览并显式授权（停在授权闸门，不发送）
python -m src.main draft preview --draft-id draft-xxxxx --operator bob --authorized

# 5) 联络状态机推进（真实发送需另接 SMTP，默认不启用）
python -m src.main contact advance --request-id req-xxxxx --operator bob

# 6) 轮询回复 → 登记转化
python -m src.main reply poll --inbox file --inbox-file data/demo-inbox.json
python -m src.main conversion record --lead-id lead-xxxxx --outcome opportunity --operator bob

# 7) 周报与巡检
python -m src.main weekly
python -m src.main health --fail-on error
```

**启动面板**：`python demo/server.py`（或双击 `start-demo.bat`），访问 `http://127.0.0.1:8765`。

---

## 5. CLI 使用手册

### 5.1 全局参数（放在子命令前）

| 参数 | 说明 |
|---|---|
| `--db PATH` | SQLite 路径，默认 `data/lead.db`（可用 `LEAD_DB_PATH` 覆盖） |
| `--read-adapter {fake,rss}` | 读适配器：fake 验收基线 / rss 真实公开源 |
| `--rss-feed URL` | RSS/Atom 源，可重复；缺省内置公开源 |
| `--rss-file PATH` | 本地快照（离线复现） |
| `--rss-timeout N` | 单次拉取超时秒数（对应 `RSS_TIMEOUT`） |
| `--rss-proxy URL` | RSS 拉取专用 HTTP 代理（对应 `RSS_PROXY`）；缺省沿用系统代理环境变量 |
| `--auth {off,strict}` | off 默认只记审计；strict 写动作须登录账号 |
| `--auth-token TOKEN` | 会话令牌（缺省读 `LEAD_AUTH_TOKEN`；命令行参数会出现在进程列表，敏感场景用环境变量） |
| `--judge {rule,llm,cloud}` | discover/eval/cron 的判定器；cloud 读设置页配置，失败降级到规则并上报 |

### 5.1.1 意向源配置（默认源、可选清单与 creator 粒度）

默认源 `https://www.v2ex.com/index.xml` 是**意向源**：社区帖子里天然带「求推荐 / 哪家好 / 预算多少 / 想找团队 / 外包」等需求表达。内容型周刊（阮一峰 atom 等）没有采购意向，判定器再准也只能判「不合格」；它不再作为线上默认源，只以离线快照形式保留在 `tests/fixtures/ruanyifeng-atom.xml`，供解析回归与评测集真实语料使用。

可选意向源，按性价比排序：

| 档位 | 来源 | 说明 |
|---|---|---|
| 首选 | V2EX `/index.xml`、豆瓣 / 贴吧小组、垂直行业站 | 有公开订阅通道，帖子里天然带需求 |
| 次选 | 招标 / 采购公告的公开 feed、GitHub issue 的 `*.atom` | 外包需求、询价信息密度高 |
| 更强 | 官网表单、私信导出、转介绍 | 自有渠道，意向最强、合规最干净 |

覆盖方式（公开源可达性随网络环境变化，建议先探测再固化）：

```bash
# 多源：--rss-feed 可重复，或用 RSS_FEEDS=url1,url2
python -m src.main --read-adapter rss \
  --rss-feed https://www.v2ex.com/index.xml \
  --rss-feed https://example.org/tenders.xml \
  discover --strategy A --keyword 求推荐

# 先探测单源是否可达（不写库、不落报告）
python -m src.main --read-adapter rss --rss-feed URL \
  call hunter.search --params '{"platform":"rss","keyword":"","limit":3}'

# 离线复现 / 网络不通时改用本地快照
python -m src.main --read-adapter rss --rss-file tests/fixtures/v2ex-intent-rss.xml \
  discover --strategy A --keyword 求推荐
```

**代理与可达性**：`RssReadAdapter` 缺省沿用 `urllib` 读取的系统代理环境变量。若系统级 `HTTPS_PROXY` 不转发某个公开源（表现为 `CONNECTION_ERROR` 超时），用 `--rss-proxy` 或 `RSS_PROXY` 指定可达节点即可，例如：

```bash
python -m src.main --read-adapter rss --rss-proxy http://127.0.0.1:7897 \
  --rss-timeout 10 --db data/lead.db \
  discover --strategy A --keyword 预算 --match-terms "预算,设计,品牌"
```

这是**仅作用于 RSS 拉取**的显式覆盖，不改 `.gitconfig` / 系统代理，也不会自动猜测本机端口；本轮实际使用的代理会写进 `evidence.proxy`（未配置时为 `env`），便于在失败报告里核对走的是哪条链路。排查顺序：先 `call hunter.search` 探测源可达性，再区分「网络不可达」与「可达但 0 意向匹配」，两者在报告里是不同状态。

**多源容错**：单个源失败不再拖垮整轮，其余源照常出线索，失败明细写入 `evidence.source_errors`；只有全部源都失败才返回 `CONNECTION_ERROR` / `RATE_LIMITED` 等错误码，绝不折叠成「无潜客」。

**creator_id 粒度**：由 feed host + 条目稳定 ID（`<id>` / `<guid>` / `<link>` 原文）的 sha256 前 16 位派生，形如 `www.v2ex.com.item.43713e84ad737ec1`，可复核、跨轮稳定、不同帖子互不合并。旧口径把所有条目记成 host，撞上 `UNIQUE(platform, creator_id)` 后**一个源终身只出 1 条线索**；修完加多少源才有意义。用 `.` 而非 `/` 分隔，是因为 `guard.assert_recordable_creator` 拒绝含 `/` 的 creator_id（会被当成 URL / 短链）。

### 5.2 子命令速查（24 个）

| 子命令 | 作用 |
|---|---|
| `init-db` | 初始化 / 幂等升级 schema（迁移台账 checksum 校验） |
| `tools` | 列出 41 个工具的常驻描述 |
| `selftest` | P0–P3/L2 验收清单（171 项） |
| `call` | 按 name + params 调用工具（零路径拼接） |
| `route` | 演示薄路由与能力包按需加载 |
| `discover` | 跑一轮线索发现并落盘报告 |
| `eval` | 评测判定器（`--set`、`--compare` 双集对比） |
| `contact` | 端到端联络并留痕（L1 邮件 / L2 私信评论） |
| `draft` | 草稿 generate / list / review / preview |
| `reply` | 收件箱轮询 / 回复检测记录（`--inbox {fake,file,imap}`） |
| `conversion` | 成交/流失登记与回流校准报告 |
| `cron` | 两类调度任务（discover / follow_up）登记、触发、查看 |
| `daily` | 生成运营日报（显式调用） |
| `weekly` | ISO 周聚合指标周报 |
| `health` | 只读一致性巡检，`--fail-on error` 可当门禁 |
| `notify` | 巡检待办推送邮件/IM（唯一出网命令，默认 dry-run） |
| `prune` | 保留期清理（默认 dry-run，`--apply` 才写） |
| `forget` | 数据主体删除（抹原文留哈希锚点，需 `--confirm`） |
| `backup` / `restore` | 在线备份（sha256 + 保留策略）/ 恢复 |
| `auth` | 账号 / 会话 / 审计（init/add/list/passwd/disable/enable/login/logout/whoami/audit） |
| `followup` | 跟进表登记 / 查询 / 结案 |
| `verify` | #9 企业核验（额度展示 / 安装同意 / 登录 / 查询） |
| `platform` | L2 能力矩阵 / 会话引用 / 闸门登记 |
| `model` | 云端模型设置查看（settings）/ 连通性探测（test） |

### 5.3 常用命令示例

```bash
# 判定器评测：规则基线 vs 本地 LLM vs 云端
python -m src.main eval --judge rule
python -m src.main eval --judge llm --llm-model qwen3.5:4b
python -m src.main eval --judge cloud
python -m src.main eval --compare          # v1(冻结) + v2 双集对比

# 云端模型
python -m src.main model settings          # 只读查看脱敏配置
python -m src.main model test              # 一次真实云端 JSON 往返（唯一 CLI 出网动作）

# 调度（新增需 --confirm；tick 可用 --at 模拟时间）
python -m src.main cron register --task-type discover --cron "0 9 * * *" --confirm
python -m src.main cron tick --at "2026-12-28 09:00"

# 巡检与门禁
python -m src.main health --fail-on error --json
python -m src.main health --now "2026-12-28 09:00"   # 离线复现

# 保留期（先 dry-run 看计划，确认后 --apply）
python -m src.main prune --keep-days 90 --apply --operator alice

# 删除权（最高门槛：--confirm + admin）
python -m src.main forget --lead-id lead-xxxxx --confirm --operator admin --reason "用户请求"

# 备份与恢复
python -m src.main backup --keep 10
python -m src.main restore --from backups/2026-12-31 --force
```

### 5.4 账号与角色

```bash
python -m src.main auth init --name admin --role admin      # 首个管理员
python -m src.main auth add --name alice --role reviewer
python -m src.main auth login --name alice                  # 签发会话令牌
python -m src.main auth audit --operator alice --limit 50
```

| 角色 | 可读 | 代表权限 |
|---|---|---|
| viewer | 全部只读 | — |
| operator | 全部只读 | `draft.generate`、`contact.preview`、`conversion.record` |
| reviewer | 全部只读 | `draft.review`、`contact.advance`、`audit.read` |
| admin | 全部只读 | `contact.confirm`（提交/发送）、`schedule.register`、`forget`、`operator.manage`、`backup.run` 等 |

strict 模式下写动作必须携带会话令牌（`--auth-token` 或 `LEAD_AUTH_TOKEN`）；口令 PBKDF2-HMAC-SHA256 派生存库，会话令牌只存哈希。

---

## 6. 运行面板手册

启动：`python demo/server.py`（默认 8765，仅绑 127.0.0.1；`start-demo.bat` 双击即用）。

### 6.1 登录与安全闸门

- 一次性面板令牌随页面下发（不打印、不落盘，重启失效）。
- 四道闸门：面板令牌 + 同源 Origin + JSON Content-Type + 回环 Host。
- strict 模式需登录（reviewer / admin），会话令牌只存浏览器 sessionStorage。
- 登录限速按 `audit_log` 持久化计数（10 分钟内 8 次失败 → 429）。

### 6.2 八个视图

| 视图 | 内容 |
|---|---|
| 总览 | 获客漏斗、KPI、趋势、多日发现 |
| 线索池 | 线索表（排序/分页/导出 CSV）、详情抽屉、评分五维 |
| 审核台 | 草稿 master-detail、生成待审、人工审核闸门 |
| 联络与回复 | 联络请求轨迹抽屉、回复摘要、转化链路 |
| 数据健康 | 巡检结果（断链/积压/缺口，点条目直跳）、迁移台账卡片 |
| 评测 | 评测分组、双集对比、LLM vs 规则 |
| 运维与产物 | 日报、调度、表行数、CLI 控制台、落盘产物 |
| 设置 | 云端模型配置（见 §7） |

### 6.3 快照与分页

- `/api/snapshot` 默认**脱敏视图**；`?raw=1` 仅 admin 并写 `privacy.view_raw` 审计。
- 服务端分页：`?limit=&cursor=`（默认 100、上限 500），响应带 `page` 与全量 `aggregates`。
- 草稿/回复只下发摘要（excerpt + 长度/哈希），正文按需 `/api/draft/<id>`、`/api/reply/<id>`。

### 6.3.1 交互控制台与自定义关键词

「运维与产物 → 交互控制台 · 现场执行 CLI」把 **19 条白名单只读命令**做成按钮，命令参数由服务端
`demo/server.py` 的 `COMMANDS` 硬编码，点按钮返回真实 stdout（strict 模式下运行命令需 operator
及以上角色）。控制台提供「关键词」输入框，**只放行 `keyword` 这一个参数**：

- 仅 `discover` / `discover_software` 两条线索发现命令支持；填入即覆盖 `--keyword`，
  留空则沿用命令自带关键词（品牌设计 / 软件开发）。
- 服务端校验：必须是字符串、去空白后最长 60 字、不能以 `-` 开头（避免被 argparse 当成选项）、
  不含控制字符；命令名仍必须在白名单内，其它命令带 `keyword` 返回 400。
- argv 走 `subprocess` 参数列表、不拼 shell；`console.run` 审计只记动作 / 对象 / 结果，
  不记关键词正文。
- 面板内**不暴露**提交 / 发送类命令，也不接受 `--read-adapter`、`--judge` 等其它 CLI 参数。

### 6.4 面板写动作（4 条白名单，统一走注册表/guard）

| 动作 | 工具 | 权限 |
|---|---|---|
| 人工审核草稿 | `draft.review` | reviewer |
| 批量审核（逐条过 guard） | `draft.review` | reviewer |
| 按线索生成待审草稿 | `draft.generate` | operator（本地 Ollama） |
| 生成预览并显式授权 | `contact.preview` | operator |

不含提交与发送；`contact.confirm`（提交/发送）不进面板白名单。

---

## 7. 云端模型设置（0.6.0 / 0.6.1）

**三种配置路径**：面板「设置」页（推荐）、`config/model_settings.json`（面板写入，已 gitignore）、环境变量（`LEAD_CLOUD_API_KEY` / `DEEPSEEK_API_KEY` / `SILICONFLOW_API_KEY`）。

**三档预设**：DeepSeek（`https://api.deepseek.com`）、硅基流动（`https://api.siliconflow.cn`）、自定义（任意 OpenAI 兼容 https 端点）。

**当前生产配置（2027-01-02 定）**：`provider=siliconflow`、`model=Qwen/Qwen2.5-7B-Instruct`、`json_mode=true`、`key_source=file`。40 条标注集实测 40/40 调用成功、0 降级，准确率 85.0% / 精确率 100% / 召回率 53.8%（判定偏保守，宁漏不误报）。

> 已弃用：此前「自定义」档接入的 `apihub.agnes-ai.cn` / `agnes-3.0-flash`（免费档，单轮约 20 次后 `HTTP 429`，触发熔断降级）自 2027-01-02 起不再使用，设置页请勿回填该端点。

**密钥来源策略 `key_source`**（0.6.1，解决「环境变量被所有进程自动继承」）：

| 策略 | 行为 |
|---|---|
| `auto`（默认） | 环境变量优先 → 配置文件（历史行为） |
| `file` | **完全忽略环境变量**，只用落盘密钥 |
| `env` | 只读环境变量 |

公开视图给 `key_source` / `key_env_name` / `env_key_present` / `api_key_masked`，**环境变量值永不回传**。端点只允许 https 公网主机（拒绝 http/回环/内网/userinfo/查询串）；浏览器 CSP `connect-src 'self'`，外部调用由面板进程代理；保存与探测 strict 下仅 admin，均写审计。

**挂到判定器**：`python -m src.main eval --judge cloud`（discover / cron 同样支持），超时/不合规仍显式降级到规则并上报。`draft generate` 暂只走本地 Ollama。

---

## 8. 数据与安全

- **PII 脱敏**：读出口默认脱敏（六级规则），`raw=1` 仅 admin + 审计；审计不记密钥与模型输出。
- **保留期**：`prune --keep-days N --apply` 清理超期派生文件、按月归档审计、`inbound_replies` 超期正文抹为 `[已删除]`（保留哈希锚点）。
- **删除权**：`forget --lead-id ... --confirm`（admin）抹原文留锚点，幂等。
- **备份**：`backup` 在线备份（sha256 校验 + 保留份数）；`restore --from <目录> --force` 恢复。
- **迁移台账**：`schema_migrations(version, checksum)`，升级前校验已登记 checksum，篡改即停在任何 DDL 前。
- **单写者假设**：同一份库只应被本机一个面板 + 一个调度进程使用。

---

## 9. 运维手册

```bash
# 巡检（18 项：业务 13 + 趋势 2 + 账号/权限 3）
python -m src.main health --fail-on error

# 通知（默认 dry-run；--flush 重投失败队列）
python -m src.main notify --channel email

# Windows 定时任务：deploy/windows/install-task.ps1
# Linux crontab：deploy/linux/crontab.example
```

产物目录：`reports/`（daily/eval/eval-compare/eval-llm/conversion/weekly）、`logs/`（receipts/todos/verification/notifications）。

---

## 10. 配置项速查（`.env.example` 全量）

| 变量 | 用途 |
|---|---|
| `LEAD_DB_PATH` | 数据库路径 |
| `LOG_DIR` / `REPORT_DIR` | 回执 / 报告根目录 |
| `READ_ADAPTER` / `RSS_FEEDS` / `RSS_FILE` / `RSS_TIMEOUT` | W1 读适配器 |
| `LEAD_JUDGE` | `rule`（默认）/ `llm` / `cloud` |
| `LEAD_LLM_MODEL` / `LEAD_LLM_ENDPOINT` / `LEAD_LLM_TIMEOUT` | 本地 Ollama |
| `LEAD_CLOUD_API_KEY` / `DEEPSEEK_API_KEY` / `SILICONFLOW_API_KEY` | 云端密钥（用户级环境变量，该账户所有进程可读；`key_source=file` 可让本项目忽略） |
| `NOTIFY_CHANNEL` | 通知通道（未配置按 dry-run） |

---

## 11. 常见问题

| 现象 | 处理 |
|---|---|
| `draft generate` 报 `DRAFT_UNAVAILABLE` | 本机 Ollama 未启动/模型未拉取；草稿失败不降级成模板，属预期护栏 |
| 云端探测返回 402 | 账户余额不足（链路与密钥有效）；充值或换端点 |
| 端点报「只允许 https://」 | 端点须为 https 公网主机；本地 Ollama 走 `--judge llm` |
| 密钥「不用填就生效」 | 用户级环境变量自动继承；设置页「密钥来源策略」改 `file`，并在系统环境变量里删除同名变量 |
| `--auth-token` 出现在进程列表 | 敏感场景改用 `LEAD_AUTH_TOKEN` 环境变量 |
| health 注意项 | 多为演示数据（未评分线索、报告过期、调度未登记），按明细处理 |
| 面板 429 | 登录限速（10 分钟内 8 次失败），等窗口重置 |

---

## 12. 目录结构

```
sql/            001~010 迁移（幂等单事务 + 台账 checksum）
src/            门面 dao.py(142 行) + repositories/(6 领域 mixin)
                adapters/(fake/rss/llm/cloud_llm/imap_inbox/email/...)
                workflows/(6 编排) capabilities/(read/analyze/write)
demo/           server.py(面板) + index.html(8 视图) + seed.py
deploy/         OPERATIONS.md + windows/ + linux/
evals/          判定器标注评测集 v1/v2（只称量，不入库）
tests/          28 文件 612 条（全程离线，stub 充当外部服务）
config/         model_settings.json（明文 Key，gitignore，面板写入）
data/           lead.db(默认) demo-run.db(面板) archive/(脚手架归档)
docs/           本文档
.github/         CI（lint：ruff 硬门禁 + mypy 硬门禁；unit + acceptance + health gate）
```
