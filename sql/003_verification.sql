-- #9 企业核验（方案 §8 / §10）/ 迁移 003
-- 只加表不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version。
-- 核验记录与闸门事件分开：record 是结果口径，event 是「先展示额度再征求同意」的顺序审计。

CREATE TABLE IF NOT EXISTS verification_records (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  company           TEXT NOT NULL,             -- 已确认企业全称或统一社会信用代码
  credit_code       TEXT,
  dimension         TEXT NOT NULL CHECK(dimension IN ('registration','risk')),
  source            TEXT NOT NULL,             -- 天眼查及所用命令
  command           TEXT,
  status            TEXT NOT NULL CHECK(status IN ('ok','unfinished')),
  unfinished_reason TEXT,                     -- 白名单见 guard.VERIFY_UNFINISHED_REASONS
  result_ref        TEXT,                     -- 原始回包引用或摘要位置
  head              INTEGER,
  head_limited      INTEGER NOT NULL DEFAULT 1,  -- --head 只限展示，不是完整清单
  queried_at        TEXT,
  created_at        TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(company, dimension)                  -- 复用本轮已有结果，不重复消耗查询额度
);
CREATE INDEX IF NOT EXISTS idx_verification_status ON verification_records(status, created_at);

CREATE TABLE IF NOT EXISTS verification_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  action      TEXT NOT NULL CHECK(action IN ('quote','install','login','query')),
  company     TEXT,
  detail      TEXT,
  created_at  TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_verification_events ON verification_events(action, created_at);
