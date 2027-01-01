-- W6 回复检测与转化回流（方案 §6.3 / §8 #1 / §10）/ 迁移 007
-- 只加表/列不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version 到 7。
--
-- 领域规则唯一事实来源：
--   src/replies.py    —— 稳定 reply_id、确定性意图分类、收件箱匹配（唯一才匹配）
--   src/conversion.py —— 稳定 conversion_id、阶段只进不退、校准分桶与候选样本
-- 本迁移只「固化边界」，不判断匹配、不计算校准。
--
-- 护栏：
--   1. `platform_ack → business_response` 只能由真实回复回执驱动：
--      inbound_replies 必须带外部消息 ID（external_id）与来源引用（evidence_ref），
--      contact_requests 的推进与 inbound_replies 的插入在同一次 DAO 事务内完成，
--      并写 contact_events 留痕；不接受人工直接 UPDATE。
--   2. `business_response → user_confirmed` 必须显式用户确认 + 操作人；
--      成交登记（conversions）触发的 user_confirmed 也写同一 leave 留痕。
--   3. 成交结果必须能反查到来源线索：conversions.lead_id 外键到 lead_creators，
--      可选 request_id / reply_id 串起 请求 → 草稿 → 回复；v_conversion_trace 提供反查视图。
--   4. 不回填历史分数：conversions 记录登记当时的 score/grade/score_version 快照，
--      成交回流只产出校准报告与判定器候选样本，不自动修改 evals、不改 score-v1 公式。
--   5. 回复正文属业务内容，落库供人工复核；报告/工具列表不把它当原始回包或凭据写入。
--   6. 历史数据：本迁移新增表初始为空，旧行不补造回复/事件，不回填。

-- 收件箱检测到的回复（真实回执的本地证据行）。
-- reply_id = rpl- + sha256(platform|account_id|channel|external_id)[:20]，同一条回复幂等。
CREATE TABLE IF NOT EXISTS inbound_replies (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  reply_id      TEXT NOT NULL UNIQUE,
  platform      TEXT NOT NULL,
  account_id    TEXT NOT NULL DEFAULT '',
  channel       TEXT NOT NULL CHECK(channel IN ('comment','dm','email','manual')),
  external_id   TEXT NOT NULL,                 -- 收件箱侧消息 ID（真实回执凭据）
  request_id    TEXT,                          -- 匹配到的 contact_requests.request_id；NULL = 未匹配
  target_id     TEXT NOT NULL,                 -- 回复方（对方）ID/地址
  match_status  TEXT NOT NULL DEFAULT 'unmatched'
                CHECK(match_status IN ('matched','unmatched','ambiguous')),
  body          TEXT NOT NULL,                 -- 回复正文（业务内容，仅落库供复核）
  body_hash     TEXT NOT NULL,                 -- sha256(body)，防改文
  intent        TEXT NOT NULL DEFAULT 'unknown'
                CHECK(intent IN ('positive','neutral','negative',
                                 'unsubscribe','auto_reply','unknown')),
  evidence_ref  TEXT,                          -- 收件箱来源引用（文件名/批次），不含凭据
  received_at   TEXT,
  created_at    TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  FOREIGN KEY (request_id) REFERENCES contact_requests(request_id)
);
CREATE INDEX IF NOT EXISTS idx_replies_request ON inbound_replies(request_id, created_at);
CREATE INDEX IF NOT EXISTS idx_replies_status ON inbound_replies(match_status, intent);

-- 联络状态推进留痕：回复驱动 / 人工确认 / 成交回流每次转移都写一行。
CREATE TABLE IF NOT EXISTS contact_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id    TEXT NOT NULL,
  from_state    TEXT NOT NULL,
  to_state      TEXT NOT NULL,
  operator      TEXT,
  reply_id      TEXT,
  conversion_id TEXT,
  note          TEXT,                          -- 单行、限长；不塞原始回包或凭据
  created_at    TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  FOREIGN KEY (request_id) REFERENCES contact_requests(request_id)
);
CREATE INDEX IF NOT EXISTS idx_contact_events_request ON contact_events(request_id, created_at);

-- 转化结果回流：opportunity（商机）/ won（成交）/ lost（流失）。
-- conversion_id = cnv- + sha256(lead_id|outcome|occurred_at)[:20]，同一条登记幂等。
CREATE TABLE IF NOT EXISTS conversions (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  conversion_id          TEXT NOT NULL UNIQUE,
  lead_id                INTEGER NOT NULL,     -- 反查来源线索的唯一必需锚点
  request_id             TEXT,                 -- 关联联络请求（线下成交可空）
  reply_id               TEXT,                 -- 关联回复（可空）
  outcome                TEXT NOT NULL CHECK(outcome IN ('opportunity','won','lost')),
  amount                 REAL CHECK(amount IS NULL OR amount >= 0),
  currency               TEXT NOT NULL DEFAULT 'CNY',
  note                   TEXT,                 -- 单行、限长
  evidence_ref           TEXT,                 -- 外部证据引用（合同号/回执路径）
  operator               TEXT NOT NULL,
  occurred_at            TEXT NOT NULL,
  -- 登记当时的预测快照：校准按「当时的档位」统计，不受后续重评分影响，不回填历史
  score_at_record        INTEGER,
  grade_at_record        TEXT CHECK(grade_at_record IS NULL OR grade_at_record IN ('A','B','C','D')),
  score_version_at_record TEXT,
  created_at             TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  FOREIGN KEY (lead_id) REFERENCES lead_creators(id)
);
CREATE INDEX IF NOT EXISTS idx_conversions_lead ON conversions(lead_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_conversions_request ON conversions(request_id);
CREATE INDEX IF NOT EXISTS idx_conversions_outcome ON conversions(outcome, occurred_at);

-- 成交反查视图：conversion → 线索 → 联络请求 → 草稿 → 回复，一屏可追溯来源。
CREATE VIEW IF NOT EXISTS v_conversion_trace AS
SELECT c.id AS id, c.conversion_id, c.lead_id, c.request_id, c.reply_id,
       c.outcome, c.amount, c.currency, c.note, c.evidence_ref, c.operator,
       c.occurred_at, c.score_at_record, c.grade_at_record, c.score_version_at_record,
       c.created_at,
       l.platform, l.creator_id, l.nickname, l.strategy, l.source_url, l.source_id,
       l.evidence, l.attribution, l.stage AS lead_stage,
       l.score AS current_score, l.grade AS current_grade, l.owner,
       r.channel, r.target_id, r.draft_id, r.state AS request_state,
       d.reviewed_by AS draft_reviewed_by, d.review_state AS draft_review_state,
       rp.intent AS reply_intent
FROM conversions c
JOIN lead_creators l ON l.id = c.lead_id
LEFT JOIN contact_requests r ON r.request_id = c.request_id
LEFT JOIN contact_drafts d ON d.draft_id = r.draft_id
LEFT JOIN inbound_replies rp ON rp.reply_id = c.reply_id;
