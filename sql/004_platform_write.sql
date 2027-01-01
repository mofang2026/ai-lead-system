-- L2 平台私信/评论（方案 §6.3 / §8 #7 #8 #10）/ 迁移 004
-- 只加表不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version。
-- 会话池、签名 Relay、ticket-guard 都是外部重资产：本表只存「引用名」与闸门审计，
-- 不存 Cookie / token / OFB_KEY 值、不存平台原始回包、不内嵌浏览器或签名算法。

CREATE TABLE IF NOT EXISTS platform_sessions (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  platform         TEXT NOT NULL,
  channel          TEXT NOT NULL CHECK(channel IN ('dm','comment')),
  session_ref      TEXT NOT NULL,          -- 当前动作的登录会话引用名，不是会话内容
  signing_ref      TEXT,                   -- Relay 签名材料引用；绝不本地计算签名
  ticket_guard_ref TEXT,                   -- 同次登录的 ticket-guard 引用（TikTok 写操作必需）
  ofb_key_ref      TEXT,                   -- 中转凭证引用名，不存值
  enabled          INTEGER NOT NULL DEFAULT 0,
  user_confirmed   INTEGER NOT NULL DEFAULT 0,
  confirmed_at     TEXT,
  created_at       TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  updated_at       TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  UNIQUE(platform, channel, session_ref)
);
CREATE INDEX IF NOT EXISTS idx_platform_sessions ON platform_sessions(platform, channel, enabled);

CREATE TABLE IF NOT EXISTS platform_write_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  action      TEXT NOT NULL CHECK(action IN ('prepare','preflight','send')),
  platform    TEXT,
  channel     TEXT,
  request_id  TEXT,                        -- 稳定幂等编号，禁止为绕过未知结果换号
  outcome     TEXT,                        -- 适配器结果分类；accepted 仅表示平台受理
  error_code  TEXT,                        -- 缺口分类，不折叠成「无结果」
  detail      TEXT,                        -- 脱敏摘要；不含凭据、正文全文或原始回包
  created_at  TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_platform_write_events ON platform_write_events(action, created_at);
