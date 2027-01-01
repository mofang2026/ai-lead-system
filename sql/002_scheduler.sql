-- P3 调度（方案 §6.4）/ 迁移 002
-- 只加表不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version。
-- 仅两类任务：discover（按配置跑策略 A/B）、follow_up（读到期项生成待办）。

CREATE TABLE IF NOT EXISTS schedules (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  task_type      TEXT NOT NULL CHECK(task_type IN ('discover','follow_up')),
  scope          TEXT NOT NULL,                 -- JSON：明确范围，不含凭据
  cron_expr      TEXT NOT NULL,                 -- 标准 5 段 cron
  enabled        INTEGER NOT NULL DEFAULT 0,   -- 用户确认后才置 1
  user_confirmed INTEGER NOT NULL DEFAULT 0,
  confirmed_at   TEXT,
  created_at     TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  updated_at     TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(task_type, scope)
);
CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON schedules(enabled, task_type);

CREATE TABLE IF NOT EXISTS schedule_runs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  schedule_id INTEGER NOT NULL,
  task_type   TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'skipped'
              CHECK(status IN ('ok','partial','failed','skipped')),
  detail      TEXT,                            -- JSON 摘要：报告路径 / 待办 / 错误码
  started_at  TEXT,
  finished_at TEXT,
  FOREIGN KEY (schedule_id) REFERENCES schedules(id)
);
CREATE INDEX IF NOT EXISTS idx_schedule_runs ON schedule_runs(schedule_id, started_at);

CREATE TABLE IF NOT EXISTS todos (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  follow_up_id  INTEGER NOT NULL,
  target_id     TEXT NOT NULL,
  due_at        TEXT NOT NULL,
  reason        TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','done','cancelled')),
  run_id        INTEGER,
  created_at    TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(follow_up_id, due_at)                -- 同一到期项只生成一条待办
);
CREATE INDEX IF NOT EXISTS idx_todos_state ON todos(state, due_at);
