-- W3 线索评分与分级（方案 §4 / §8）/ 迁移 005
-- 只加表/列不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version 到 5。
--
-- 评分规则唯一事实来源：src/scoring.py（SCORE_VERSION = score-v1）。
-- 本迁移只「固化边界」，不计算分数：分数由 scoring.score_lead() 按 5 个可复核维度
-- 确定性算出（demand 30 / match 25 / evidence 20 / identity 15 / completeness 10），
-- 再由 grade_of() 分档 A>=80 / B>=60 / C>=40 / D<40；逐维度理由写进 score_reason。
--
-- 护栏：
--   1. score 与 qualified 解耦；v_contactable 仍只认 qualified=1，评分不改变联络闸门。
--   2. 评分不创作 evidence：只新增评分列与事件表，不改 evidence / source_url 口径。
--   3. stage 变更必须写 lead_events（event_type / from_value / to_value / operator）。
--   4. suggested_action 是「建议动作」，最远只到「生成待审草稿并人工审核」，不自动发送。
--   5. 历史数据：老行 score=0 / grade=D / stage=new / score_version=score-v1，
--      表示「未评分」，与「评了 0 分」由 scored_at 是否为 NULL 区分，不回填、不覆盖。
--   6. 写入契约（借鉴源项目 xiaobei 的 bd-record「只走具名脚本、不给原子 SQL」）：
--      评分列由 DAO 具名方法写入，且必须与 lead_events 的 scored 事件同一次落库；
--      列值契约见 src/scoring.py 的 ScoreResult.to_columns() 与 score_event()。
--
-- 移植背景：本项目 sql/001_init.sql 源自 xiaobei 的 expert-bd/tools/bd-record/
-- scripts/init-db.sh，当时只有 lead_creators.qualified 0/1；本迁移补的评分/分级/事件
-- 是子项目独立演进的部分，不改变源项目的「保存画像不表示已联系」口径。

ALTER TABLE lead_creators ADD COLUMN score
  INTEGER NOT NULL DEFAULT 0 CHECK(score BETWEEN 0 AND 100);
ALTER TABLE lead_creators ADD COLUMN grade
  TEXT NOT NULL DEFAULT 'D' CHECK(grade IN ('A','B','C','D'));
ALTER TABLE lead_creators ADD COLUMN tags
  TEXT;                                    -- JSON 数组文本，白名单见 scoring.TAG_WHITELIST
ALTER TABLE lead_creators ADD COLUMN stage
  TEXT NOT NULL DEFAULT 'new'
  CHECK(stage IN ('new','scored','reviewing','contacted','responded','won','lost'));
ALTER TABLE lead_creators ADD COLUMN owner
  TEXT;                                    -- 人工指派，评分不自动分配负责人
ALTER TABLE lead_creators ADD COLUMN attribution
  TEXT;                                    -- platform:strategy:source_id 来源归因
ALTER TABLE lead_creators ADD COLUMN scored_at
  TEXT;                                    -- NULL 表示未评分（历史行）
ALTER TABLE lead_creators ADD COLUMN score_version
  TEXT NOT NULL DEFAULT 'score-v1';        -- 换规则时以版本区分，不回填历史分数
ALTER TABLE lead_creators ADD COLUMN score_reason
  TEXT;                                    -- JSON：各维度分数 + 逐条理由 + 动作，可追溯

CREATE INDEX IF NOT EXISTS idx_leads_score ON lead_creators(score DESC, grade, stage);
CREATE INDEX IF NOT EXISTS idx_leads_stage ON lead_creators(stage, scored_at);

-- 线索事件留痕：评分、改阶段、改档、指派负责人、备注。
-- stage 变更不得直接 UPDATE 而不留事件；operator 供后续审核台记录操作人。
CREATE TABLE IF NOT EXISTS lead_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  lead_id       INTEGER NOT NULL,
  event_type    TEXT NOT NULL
                CHECK(event_type IN ('scored','restage','regraded','owner_set','note')),
  from_value    TEXT,
  to_value      TEXT,
  score_version TEXT,
  operator      TEXT,
  detail        TEXT,                      -- 脱敏摘要：评分 breakdown 或变更原因，不含凭据/正文全文
  created_at    TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  FOREIGN KEY (lead_id) REFERENCES lead_creators(id)
);
CREATE INDEX IF NOT EXISTS idx_lead_events_lead ON lead_events(lead_id, created_at);
CREATE INDEX IF NOT EXISTS idx_lead_events_type ON lead_events(event_type, created_at);

-- 优先级视图：只给排序与建议动作，不构成授权、不产生任何写操作。
-- 排除条件与 v_contactable 完全一致（已有成功或未知结果的目标不再排队）。
CREATE VIEW IF NOT EXISTS v_lead_priority AS
SELECT l.id, l.platform, l.creator_id, l.nickname, l.homepage_url,
       l.strategy, l.score, l.grade, l.stage, l.owner, l.tags,
       l.attribution, l.score_version, l.scored_at,
       l.evidence, l.source_url, l.source_id, l.notes,
       CASE l.grade
         WHEN 'A' THEN '优先：生成待审草稿并人工审核'
         WHEN 'B' THEN '本轮：生成待审草稿并人工审核'
         WHEN 'C' THEN '先补信息缺口，暂不联络'
         ELSE '暂缓观察，不联络'
       END AS suggested_action
FROM lead_creators l
WHERE l.qualified = 1
  AND NOT EXISTS (
    SELECT 1 FROM contact_requests c
    WHERE c.platform = l.platform AND c.target_id = l.creator_id
      AND c.state IN ('submitting','unknown','platform_ack','business_response','user_confirmed')
  )
ORDER BY l.score DESC, l.id;
