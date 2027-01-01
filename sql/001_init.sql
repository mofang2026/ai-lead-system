-- 方案 §4 数据模型 / P0 骨架
-- 只加列不删列；启动时由 DAO.init_db() 幂等执行
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lead_creators (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  platform      TEXT NOT NULL,
  creator_id    TEXT NOT NULL,
  nickname      TEXT,
  homepage_url  TEXT NOT NULL,
  strategy      TEXT NOT NULL CHECK(strategy IN ('A','B')),
  qualified     INTEGER NOT NULL DEFAULT 0,
  evidence      TEXT,
  source_url    TEXT,
  source_id     TEXT,
  notes         TEXT,
  first_seen_at TEXT,
  created_at    TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(platform, creator_id)
);
CREATE INDEX IF NOT EXISTS idx_leads_platform_qualified ON lead_creators(platform, qualified);
CREATE INDEX IF NOT EXISTS idx_leads_strategy ON lead_creators(strategy, created_at);

CREATE TABLE IF NOT EXISTS comment_posts (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  platform        TEXT NOT NULL,
  post_title      TEXT,
  post_url        TEXT NOT NULL,
  strategy        TEXT NOT NULL CHECK(strategy IN ('A','B')),
  replied         INTEGER NOT NULL DEFAULT 0,
  reply_content   TEXT,
  reply_target_id TEXT,
  created_at      TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(platform, post_url, strategy)
);

CREATE TABLE IF NOT EXISTS contact_requests (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id     TEXT NOT NULL UNIQUE,
  platform       TEXT NOT NULL,
  account_id     TEXT NOT NULL,
  target_id      TEXT NOT NULL,
  target_type    TEXT NOT NULL CHECK(target_type IN ('creator','comment','conversation','email')),
  channel        TEXT NOT NULL CHECK(channel IN ('comment','dm','email','manual')),
  content_hash   TEXT NOT NULL,
  content        TEXT NOT NULL,
  source_url     TEXT,
  state          TEXT NOT NULL DEFAULT 'preview'
                 CHECK(state IN ('preview','authorized','preparing','prepared',
                                 'submitting','unknown','platform_ack',
                                 'business_response','user_confirmed','rejected')),
  evidence_level TEXT NOT NULL DEFAULT 'none'
                 CHECK(evidence_level IN ('none','platform-ack','business-response','user-confirmed-app')),
  receipt_path   TEXT,
  error_code     TEXT,
  authorized_at  TEXT,
  submitted_at   TEXT,
  created_at     TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  updated_at     TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_contact_target ON contact_requests(platform, target_id, state);
CREATE INDEX IF NOT EXISTS idx_contact_state ON contact_requests(state, updated_at);

CREATE TABLE IF NOT EXISTS collection_runs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  platform        TEXT NOT NULL,
  strategy        TEXT NOT NULL,
  keyword         TEXT,
  requested_count INTEGER NOT NULL DEFAULT 0,
  returned_count  INTEGER NOT NULL DEFAULT 0,
  status          TEXT NOT NULL CHECK(status IN ('ok','partial','rate_limited',
                                                'blocked','insufficient_sample')),
  error_code      TEXT,
  started_at      TEXT,
  finished_at     TEXT
);

CREATE TABLE IF NOT EXISTS follow_ups (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id   TEXT,
  target_id    TEXT NOT NULL,
  due_at       TEXT NOT NULL,
  reason       TEXT NOT NULL,
  state        TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','done','cancelled')),
  created_at   TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);

CREATE VIEW IF NOT EXISTS v_contactable AS
SELECT l.* FROM lead_creators l
WHERE l.qualified = 1
  AND NOT EXISTS (
    SELECT 1 FROM contact_requests c
    WHERE c.platform = l.platform AND c.target_id = l.creator_id
      AND c.state IN ('submitting','unknown','platform_ack','business_response','user_confirmed')
  );
