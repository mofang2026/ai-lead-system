# 运维手册（A 档：单机线上地基）

适用范围：单机、单库、一名运维 + 少量审核人。多用户/多租户/对外 SLA 不在本手册范围。

## 1. 前置

- Python 3.12+，零第三方依赖（`pyproject.toml` `dependencies = []`）；
- 磁盘：`data/`（SQLite，WAL 会额外产生 `-wal`/`-shm`）、`reports/`、`logs/`、`backups/`；
- 时区：所有时间戳取本机时区；跨时区部署前先统一 `TZ`。

## 2. 首次部署

```bash
python -m src.main init-db                      # 幂等建库/升级，失败整体回滚
python -m src.main tools | head                 # 确认 41 个工具已注册
python -m src.main auth init --name admin --role admin   # B 档：首个管理员（口令只回显一次）
python -m src.main health --fail-on error       # 空库只会有 info 级提示
python -m src.main selftest                     # 171 项从零建库验收（实现已抽到 src/selftest.py）
python demo/server.py --port 8765 --no-browser  # 面板（只绑 127.0.0.1；有账号即要求登录）
```

> 不建账号也能跑：鉴权默认 `off`，只是写动作的 `operator` 仍是自由文本、审计追不到具体人。
> 建了第一个启用账号后，面板 `--auth auto` 会自动切到 `strict`（未登录 401 → 弹登录框）。

## 3. 定时任务

| 平台 | 做法 |
|---|---|
| Windows | `deploy\windows\install-task.ps1 -Time 09:05` 注册每日任务；`start-demo.bat` 仅用于演示，不要当守护进程 |
| Linux | `deploy/linux/run-daily.sh` + `deploy/linux/crontab.example` |

每日链路（两个平台同口径）：

```
cron tick → daily → weekly --week last + weekly → backup --keep 14 → health --fail-on error
```

`health` 放最后，它的退出码就是任务结果：`0` 通过 / `1` 命中门禁 / `2` 参数或环境错误。

## 4. 备份与恢复

```bash
# 备份：在线快照（不锁库），写 manifest（sha256 / user_version / 表数 / integrity）
python -m src.main backup --out backups --keep 14 --json

# 校验任意一份备份（恢复前也可单独跑）
python -m src.main backup --help   # restore 会先自动校验

# 恢复：目标存在必须显式 --force；恢复期间持写锁
python -m src.main restore --from backups/20270101-090500 --db data/lead.db --force
```

口径：

- 备份用 SQLite 在线备份 API，不是文件复制；WAL 模式下也能拿到一致快照；
- 恢复前重算 sha256，不一致直接拒绝，不做「尽力恢复」；
- 恢复会清掉残留的 `-wal`/`-shm`，避免旧日志重放；
- 建议把 `backups/` 同步到另一块盘或对象存储（本仓库只负责本地备份）。

## 5. 巡检与告警

```bash
python -m src.main health --fail-on error --json     # CI / 定时门禁
python -m src.main health --fail-on warn             # 更严格（需先清掉积压）
```

- 调度每次 discover 收尾会自动巡检，结论进 `schedule_runs.detail.health` 与 `reports/health/`；
- 命中项回灌到 `logs/notifications/open.json`（24h 冷却、失败进 `queue.json` 下轮重投）；
- 外部推送默认关闭，需配置 `NOTIFY_CHANNEL`；排障用 `notify --flush`（dry-run 只预览）；
- `retention-overdue`：`reports/` / `backups/` 超保留期未清理，或 `inbound_replies` 回复正文超期时报 `warn`，按 §10 跑 `prune` 消项；
- 共 18 项：业务 13 项（面板镜像）+ 趋势 2 项 + 账号/权限 3 项（仅 CLI）；趋势项见下「趋势阈值」。

### 指标与周报（第 2 步）

```bash
python -m src.main weekly --week 2026-W53       # 指定 ISO 周，落 reports/weekly/2026-W53.md
python -m src.main weekly --week last           # 上一完整周
python -m src.main weekly                       # 当前周（未结束标「部分周」）
python -m src.main weekly --json                # 机器可读（含 snapshot）
```

- 周 = ISO 周（周一 ~ 周日），文件名 `YYYY-Www.md`；同一周重复生成覆盖同一文件；
- 四项指标：评分中位数、A 档转化率、回复率、平均首次联络时长；**样本为 0 一律写「无样本」，不写 0**；
- 只聚合本地事实，不查平台、不推断因果、不写 PII；周报是显式调用，不是第三类调度；
- 每日任务脚本（`deploy/linux/run-daily.sh` / `deploy/windows/run-daily.ps1`）已含
  `weekly --week last` 与 `weekly` 两行，随日更滚动刷新；
- 通知摘要（`notify` / 调度收尾）在有周报时附 `周报：<最新 reports/weekly/*.md>`。

### 趋势阈值

| 检查项 | 触发 | 级别 |
|---|---|---|
| `trend-unscored` | 最近两轮巡检报告（`reports/health/discover-*.json`）都命中 `unscored` | error（单轮仍 warn） |
| `backlog-overdue` | `unknown` >3 天未核对 / 待办到期 >7 天未结 / A·B 档评分后 >7 天仍停在 `new`·`scored` | warn |

- 趋势只读 `reports/health/` 里已有的巡检报告，**不新增状态表**；历史不足两轮判 `ok`；
- 连续两轮命中后把 `unscored` 从「单次提醒」升级为 `error`（`--fail-on error` 会被拦），
  清掉未评分线索后（或第三轮不再命中）自动恢复；
- 阈值常量在 `src/health.py` 顶部（`_UNSCORED_STREAK` / `_OVERDUE_*_DAYS`），调整后同步改 `tests/test_step2_metrics.py`。

### 真实回复入口（第 3 步，只读 IMAP）

```bash
# 凭据只读环境变量，先 export / .env 注入后再轮询；缺配置会返回 CAPABILITY_MISSING，不连接
export INBOX_IMAP_HOST=imap.example.com
export INBOX_IMAP_USER=me@example.com
export INBOX_IMAP_PASSWORD='应用专用密码'      # 勿写入仓库、勿贴进对话
python -m src.main reply poll --inbox imap --operator alice
python -m src.main reply list --request-id <id>
```

| 环境变量 | 说明 | 缺省 |
|---|---|---|
| `INBOX_IMAP_HOST` / `INBOX_IMAP_USER` / `INBOX_IMAP_PASSWORD` | 主机 / 账号 / 口令（应用专用密码） | 必填 |
| `INBOX_IMAP_PORT` | 端口 | `993` |
| `INBOX_IMAP_SSL` | `1/0` 是否 TLS | `1` |
| `INBOX_IMAP_FOLDER` | 收件箱目录 | `INBOX` |
| `INBOX_IMAP_SINCE_DAYS` | `SINCE` 回溯天数 | `7` |
| `INBOX_IMAP_TIMEOUT` | 超时秒 | `15` |
| `INBOX_IMAP_ACCOUNT` | 写入 `account_id`，须与 `contact_requests.account_id` 一致 | 同 `INBOX_IMAP_USER` |
| `INBOX_IMAP_PLATFORM` | 写入 `platform`，须与已发请求的 `platform` 一致 | `email` |

- **只读**：`SELECT (readonly)` + `BODY.PEEK[]`，不改已读标记、不删信、不移动、不发送、不自动回复；
- **发件人过滤**：只取 `contact_requests`（`channel='email'`）目标地址发来的邮件，未命中计 `sender_filtered`，不入库；
- **只取业务字段**：正文优先 text/plain、无纯文本回退 text/html，跳过附件；正文超 2000 字截断标注 `…[截断]`；
- **凭据安全**：口令不进日志 / 结果 / 证据 / 报告，错误文案做 `***` 替换；
- **幂等**：`Message-ID` 作 `external_id`（缺失用 `uid:<n>`），重复轮询只记 `existing`；
- 平台私信/评论等非邮件回复仍用 `reply poll --inbox-file <json>`（外部导出快照）。面板不暴露 `reply.poll`。

**保留期**：`prune` 的 `--replies` 范围把超期 `inbound_replies.body` 抹为 `[已删除]`（保留 `body_hash`
与匹配骨架、不删行），dry-run 只统计；`overdue_summary` / 巡检 / 面板 `retention` 卡同步提示。

## 6. 日志与轮转

| 目录 | 内容 | 建议 |
|---|---|---|
| `logs/ops/` | 每日任务与面板日志（按天/次命名） | 保留 30 天，脚本已自动清理 |
| `logs/receipts/` | 脱敏联络回执 | 按业务要求保留，勿提交仓库 |
| `logs/notifications/` | 收件箱/冷却/队列/outbox | 排障用；`outbox.jsonl` 可定期归档 |
| `logs/audit/` | 超期 `audit_log` 归档（`YYYY-MM.jsonl`，按月） | 由 `prune --apply --audit` 生成；按合规要求另行留存 |
| `reports/weekly/` | 周报 `YYYY-Www.md` | 由 `weekly` 生成；按周自然归档，`prune` 按 `--keep-days` 清理 |
| `reports/` | 线索报告、日报、评测、巡检 | 按需归档；面板只读最新若干条 |

## 7. 升级与回滚

1. 升级前先 `backup`，并确认 `backups/<最新>` 的 `manifest.json` 存在；
2. 拉新代码 → `python -m src.main init-db`（迁移按序号幂等、单份事务）；
3. 跑 `python -m unittest discover -s tests -q` 与 `health --fail-on error`；
4. 回滚：停服务 → `restore --from <升级前备份> --force` → 回到旧代码版本。

迁移失败时（例如新迁移中途报错），事务整体回滚、`user_version` 不推进，修好 SQL 后可直接重跑。

工程化第 2 批起：`init-db` 还会维护 `schema_migrations` 台账（每份 `sql/NNN_*.sql` 的 sha256）。**每次启动先校验已登记 checksum 再做任何 DDL**；报「迁移文件校验和不匹配」时说明已有迁移文件被改动，此时 `user_version` 不变、不会静默覆盖台账，须人工核对文件来源后再恢复，**不要用改文件的方式修 bug**。第 10 份及以后的迁移与台账登记同事务；`001~009` 是升级时补登记的 `backfill` 行。面板快照的 `migrations` 字段可直接查看 10 行台账。

## 8. 排障

| 现象 | 含义 / 处理 |
|---|---|
| 工具返回 `LOCKED` | 另一个写动作正在进行（面板连点 / 调度 tick / CLI）；等几秒重试，不要绕过 |
| `database is locked` | 已设 `busy_timeout=5000`；若仍出现，检查是否有进程长期占用（通常是外部脚本直接开库写） |
| LLM 判定/草稿报 `DRAFT_UNAVAILABLE` | 本机 Ollama 未启动或模型未拉取；按错误分类处理，不会静默降级成模板 |
| 投递 `failed` / `expired` | 看 `logs/notifications/outbox.jsonl`，修复网关后 `notify --flush` |
| 面板 403 / 415 | 缺 token 或 Content-Type 不对；刷新页面拿新 token，写请求必须是 `application/json` |
| 面板登录 429 `AUTH_THROTTLED` | 10 分钟内 `auth.login` 失败达 8 次（计数在 `audit_log`，重启不清）；等窗口过去或修好口令，`auth audit --outcome denied` 可查来源 |
| 快照 400（`limit`/`cursor`/`cursor 无法解码`） | `limit` 须为正整数、游标须是服务端返回的 `page.next`；不带 `limit` 默认 100、上限 500 |
| 巡检 `warn` 但不想被拦 | 先清理积压（评分/审核/报告），再考虑 `--fail-on error` |

## 9. 账号、角色与审计（B 档）

```bash
python -m src.main auth init  --name admin --role admin   # admin / reviewer / operator / viewer
python -m src.main auth add   --name alice --role reviewer
python -m src.main auth list                              # 角色 / 状态 / 最近登录
python -m src.main auth login --name alice --json         # 打印会话令牌（12h，最长 7d）
python -m src.main auth whoami                            # 用 LEAD_AUTH_TOKEN 自检
python -m src.main auth audit --limit 50 --outcome denied # 只看越权尝试
python -m src.main auth passwd --name alice               # 重置口令并吊销其全部会话
python -m src.main auth disable --name alice              # 离职即停用（历史留痕保留）
python -m src.main auth logout --token <token>
```

三条运维要点：

1. **至少留一个 admin**：巡检 `auth-no-admin` 在有启用账号但无 admin 时报 `error`，
   已接进 CI 与调度收尾门禁。真锁死了就在本机 `auth init` 建新管理员（本地文件即授权）。
2. **令牌等价于身份**：只经环境变量传递（面板子进程用 `LEAD_AUTH_TOKEN` 继承同一会话），
   不要写进脚本、工单或聊天记录；`--auth-token` 会出现在进程列表里，仅限本机排障。
3. **审计只记动作不记内容**：`audit_log` 一行含 时间 / 账号 / 角色快照 / 工具名 /
   对象 ID / 结果与错误码 / 参数名与 sha256；正文、口令、凭据一律不入审计。
   保留期见 §10：`audit_log` 超期按月归档到 `logs/audit/YYYY-MM.jsonl` 后删除，
   其余派生文件（reports / logs / backups）按 `prune --keep-days` 一并清理。

## 10. PII 脱敏、保留期与删除权（第 1 步）

**脱敏出口**：读出口默认脱敏，PII 清单唯一事实来源在 `src/privacy.py::COLUMN_RULES`
（六级：`name` / `email` / `url` / `text` / `target` / `keep`），面板快照、面板文件接口、
通知正文（`notify` 的 subject/text）都会先过脱敏；`raw=1` 只对 admin 开放并写
`privacy.view_raw` 审计，其余角色 403。

**保留期清理**（默认 dry-run，显式 `--apply` 才删；删除前先归档审计）：

```bash
python -m src.main prune --dry-run                       # 预览：哪些会被删/归档
python -m src.main prune --apply --keep-days 30          # 全范围清理（reports/logs/backups/audit/replies）
python -m src.main prune --apply --reports --logs        # 只清指定范围
python -m src.main prune --apply --replies               # 只抹超期 inbound_replies 正文（保留 body_hash）
python -m src.main health --fail-on error                # 清理后确认 retention-overdue 消项
```

- 范围开关：`--reports` / `--logs` / `--backups` / `--audit` / `--replies`（不指定 = 全选）；
- `notifications/open.json` 与 `logs/audit/` 永不被 `prune` 误删；`data/*.db` 只提示不删；
- `inbound_replies` 超期只把 `body` 抹为 `[已删除]`、**不删行**，`body_hash`、`match_status`、`request_id` 保留可追溯；
- `--apply` 自身会写一行 `privacy.prune` 审计（含 `replies_scrubbed`）；`audit_log` 按月写 `logs/audit/YYYY-MM.jsonl` 后再分批删。

**删除权（`lead.forget`，需 admin，须 `--confirm`）**：

```bash
python -m src.main forget --lead-id 1 --confirm --operator admin --reason "用户要求删除"
```

- 抹除范围：`lead_creators` 的昵称/证据/备注/链接、`contact_drafts` 正文与审核备注、
  `contact_requests` 正文、`contact_events.note`、`inbound_replies.body`、`conversions.note`、
  `follow_ups.reason`、`todos.reason` → 统一替换为 `[已删除]`；
- **保留锚点**：`forgotten_at` + `forgotten_hash`（`sha256("nickname|evidence")[:16]`）与
  各 `*_hash` 列保留，事件/转化骨架不删，所以去重与审计链条不断；
- 幂等：已删过的线索再跑返回 `ok=true, already=true`；写 `privacy_requests`（`request_id = prv-*`）；
- 找不到线索 → `NO_DATA`；没带 `--confirm` → `INVALID_PARAMS`。

## 11. 面板容量与登录限速（第 4 步）

**登录限速持久化**：阈值与窗口收敛在 `src/auth.py`（`LOGIN_WINDOW_MINUTES = 10`、`LOGIN_MAX_FAILS = 8`），
计数读 `audit_log` 的 `auth.login` + `denied` 行——**重启不归零、多进程共享**，窗口滑动。
达到阈值后 `/api/auth/login` 直接 429 `AUTH_THROTTLED`（在 `authenticate` 之前拦截，正确口令同样被挡）。

- 排查：`python -m src.main auth audit --outcome denied --limit 20`（只看 `auth.login` 行即可定位来源账号）；
- 成功登录与工具越权（`outcome='denied'` 但 action 是工具名）不计入失败次数；
- 不要为了让某账号立刻解锁去改 `audit_log` 的 `at`；要么等窗口滑过，要么本机建新管理员；
- 审计超期归档（`prune --audit`）只删 `keep_days` 之前的行，不影响 10 分钟窗口计数。

**服务端分页与按需正文**（`/api/snapshot`）：

```bash
curl -H "X-Panel-Token: <面板令牌>" -H "X-Operator-Token: <会话令牌>" \
     "http://127.0.0.1:8765/api/snapshot?limit=50"            # 每页 50，响应带 page.next
curl ... "http://127.0.0.1:8765/api/snapshot?limit=50&cursor=<page.next>"
curl ... "http://127.0.0.1:8765/api/draft/<draft_id>"          # 单条草稿正文（默认脱敏）
curl ... "http://127.0.0.1:8765/api/reply/<reply_id>?raw=1"    # 仅 admin，写 privacy.view_raw 审计
```

- `limit` 默认 100、上限 500；`cursor` 为不透明 `page.next`（非法值 400，不静默回第一页）；
- `page.totals` 是各字段全量条数；`aggregates` 是服务端全量计数（KPI / 漏斗 / 状态格口径），
  前端不再用「已加载的列表」推算总量；
- 列表只带摘要 `excerpt`（脱敏后的正文前缀），正文只在详情接口返回；详情默认脱敏，
  `?raw=1` 仅 admin 且写 `privacy.view_raw` 审计；
- 列表明细排查以 `health` 与 `auth audit` 为准；前端「加载更多」只做 cursor 翻页 + 按主键去重。

## 12. 云端模型设置（0.6.0）

面板「设置」页可配 DeepSeek / 硅基流动 / 自定义 OpenAI 兼容服务；配置落在
`config/model_settings.json`（**已 `.gitignore`，含明文 API Key，绝不入仓**）。

```bash
python -m src.main model settings          # 只读查看脱敏配置与三档预设
python -m src.main model test              # 命令行发起一次真实云端探测（唯一 CLI 出网动作）
python -m src.main eval --judge cloud      # 把云端模型挂到判定器（失败降级到规则并上报）
curl -H "X-Panel-Token: <令牌>" -H "X-Operator-Token: <会话令牌>" \
     "http://127.0.0.1:8765/api/settings/model"
```

- 密钥优先级（`key_source=auto` 时）：`LEAD_CLOUD_API_KEY` > 预设声明的 `DEEPSEEK_API_KEY` / `SILICONFLOW_API_KEY` > 配置文件；环境变量适合不落盘使用。保存时 API Key 留空表示沿用已存值，「清除已存密钥」走 `clear_key`。
- **密钥来源策略（0.6.1）**：设置页「密钥来源策略」对应 `key_source` = `auto` / `file` / `env`。`auto` 是历史默认行为；`file` 完全忽略环境变量、只用落盘密钥；`env` 只读环境变量。公开视图额外给 `key_env_name` / `env_key_present`，但**不回传环境变量的值**。
- 排查「密钥不用填就自动生效」：这是操作系统**用户级环境变量**（Windows 在 `HKCU\Environment`，Linux/macOS 在 shell profile）造成的，该账户下所有进程都能继承，不是项目内置或共享密钥。到系统环境变量设置里删除同名变量才是彻底移除；本项目只能选择不继承（`key_source=file`）。若怀疑密钥被分发到多台机器，去服务商平台核查调用记录并轮换 Key。
- 端点只允许 `https` 公网主机（可带端口），**拒绝 http、回环 / 内网 / 保留 IP、userinfo、查询串、带路径**；补全路径单独填。若报「端点只允许 https://」或「不能指向内网」，先检查是否被代理软件改成了本地地址——本地 Ollama 请继续用 `--judge llm`。
- 面板 `POST /api/settings/model/test` 可用表单临时配置探测，**不落盘**、30 秒上限；`POST /api/settings/model` 才写文件。两者都写 `audit_log`（`settings.model.save` / `settings.model.test`），审计不记密钥与模型输出；strict 下仅 admin 可操作。
- 探测失败看 `result.kind`：`config`（缺密钥 / 未启用）、`timeout`、`connection`、`http_error`（上游错误体已擦除凭据）、`invalid_response` / `empty_content` / `invalid_json`。`json_mode` 关闭时靠提示词 + JSON 解析兜底，某些服务不认 `response_format` 时需要关掉。
- 面板重启后配置仍在（文件在磁盘）；一次性面板令牌会失效，与设置无关。明文密钥不进日志、不回显、不进错误信息；浏览器 CSP 仍是 `connect-src 'self'`，外部请求由面板进程代理。

## 13. 已知边界（A 档之后才解决）

- 单写者假设：同一份库只应被本机一个面板 + 一个调度进程使用；多机共享需换数据库；
- 账号体系是单机最小实现：无 SSO / 无二次验证 / 无口令复杂度与轮换策略 / 无账号自助注册；
- 审计可追加但不可防篡改（未接外部只写存储），删除权限仍在 DBA 手里；
- PII：库内仍为明文存储，读出口（面板快照 / 文件 / CLI 的 `raw` 之外）默认脱敏，
  `?raw=1` 只对 admin 开放并写 `privacy.view_raw` 审计；保留期由 `prune` 管理、
  删除权走 `lead.forget`（抹原文留哈希锚点）；字段级加密未做（独立决策项）；
- 真实平台写入仍缺；回复入口已支持只读 IMAP（第 3 步）与本地 JSON 快照（W6），平台私信/评论的自动回复入口未接，仍不自动回复或自动退订；
- `mypy` 已由提示性门禁转为 CI 硬门禁（2027-01-02：主体类型标注补齐，本机 mypy 实测 0 错误，`continue-on-error` 已去掉）；`ruff` 硬门禁只覆盖致命规则子集（`E9/F63/F7/F82`，见 `pyproject.toml`）；合规说明见 `SECURITY.md`，许可证见 `LICENSE`（MIT，如不开源可替换）。
