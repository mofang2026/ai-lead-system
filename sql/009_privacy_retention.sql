-- 第 1 步：PII 脱敏与保留期（迁移 009）
-- 只加表 / 列，不删列；由 DAO.init_db() 按序号幂等应用，推进 PRAGMA user_version 到 9。
--
-- 领域规则唯一事实来源：
--   src/privacy.py —— 脱敏清单（表.列 → 级别）、读出口脱敏、prune、lead.forget。
-- 本迁移只固化：
--   1. lead_creators.forgotten_at / forgotten_hash：数据主体删除的时间与「原文哈希锚点」
--      （哈希锚点在删除前由 nickname|evidence 派生，删除后只留锚点、不留原文）；
--   2. privacy_requests：数据主体删除请求留痕（抹了哪些表、多少行、操作人）；
--   3. audit_log(at) 索引：保留期按月归档与删除审计行时按时间扫描。
--
-- 护栏：
--   - 不删列、不回填历史原文：旧行 forgotten_at 为空即「未删除」；
--   - 不自动删除任何数据：必须显式 prune / lead.forget；
--   - 事件链（lead_events / contact_events）与转化骨架（conversions）保留，只有自由文本被抹。

ALTER TABLE lead_creators ADD COLUMN forgotten_at TEXT;
ALTER TABLE lead_creators ADD COLUMN forgotten_hash TEXT;

CREATE TABLE IF NOT EXISTS privacy_requests (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id  TEXT NOT NULL UNIQUE,           -- prv-<sha256(lead_id|ts)[:16]>，幂等
  lead_id     INTEGER,                        -- 目标线索 ID（保留骨架，便于反查）
  action      TEXT NOT NULL CHECK(action IN ('forget')),
  operator    TEXT,                            -- 发起人（strict 模式下为登录账号）
  reason      TEXT,                            -- 单行、限长；不含被删原文
  detail      TEXT,                            -- JSON：各表抹除行数 + 哈希锚点
  created_at  TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_privacy_lead ON privacy_requests(lead_id, action);
CREATE INDEX IF NOT EXISTS idx_privacy_created ON privacy_requests(created_at);

CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
