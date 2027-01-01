-- B 档：账号 / 角色 / 审计（迁移 008）
-- 只加表不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version 到 8。
--
-- 领域规则唯一事实来源：
--   src/auth.py —— 口令派生、会话签发与校验、角色→权限点映射、审计写入
-- 本迁移只「固化边界」，不判断权限、不生成令牌。
--
-- 护栏：
--   1. 口令只存派生值（pbkdf2_sha256$迭代数$盐$摘要），不存明文、不存可逆编码；
--      会话只存 sha256(token)，令牌原文只在签发时回显一次，不落库、不进日志。
--   2. 角色只有四档（viewer < operator < reviewer < admin），不允许自定义越级角色；
--      权限点 → 最低角色由 src/auth.py 的 PERMISSION_ROLE 单一维护。
--   3. 审计只记「谁 / 何时 / 做了什么 / 对象 ID / 结果与错误码 / 参数摘要」，
--      不记正文、不记凭据、不记完整参数值（detail 里只有 sha256 与参数名列表）。
--   4. 停用账号不改历史：operators.status 置 disabled，历史审计与留痕照旧保留；
--      operator_sessions 由 revoked_at 标记，不物理删除（保留审计链）。
--   5. 历史数据：本迁移新增表初始为空，旧库的 operator 自由文本不回填成账号，
--      避免把不可信的旧标签伪装成已验证身份。

CREATE TABLE IF NOT EXISTS operators (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT NOT NULL UNIQUE COLLATE NOCASE,   -- 登录名，大小写不敏感去重
  display_name  TEXT NOT NULL DEFAULT '',
  role          TEXT NOT NULL DEFAULT 'viewer'
                CHECK(role IN ('viewer','operator','reviewer','admin')),
  password_hash TEXT NOT NULL,                         -- pbkdf2_sha256$iter$salt$hash
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','disabled')),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  last_seen_at  TEXT                                   -- 最近一次口令登录成功的时间
);

CREATE TABLE IF NOT EXISTS operator_sessions (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  token_hash   TEXT NOT NULL UNIQUE,                   -- sha256(token)，原文不落库
  operator_id  INTEGER NOT NULL REFERENCES operators(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,                          -- 'YYYY-MM-DD HH:MM:SS' 本地时间，可字典序比较
  revoked_at   TEXT,                                   -- 非空 = 已登出/被吊销
  note         TEXT
);

CREATE INDEX IF NOT EXISTS idx_operator_sessions_operator
  ON operator_sessions(operator_id, expires_at);

CREATE TABLE IF NOT EXISTS audit_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         TEXT NOT NULL,
  operator   TEXT NOT NULL DEFAULT '',                 -- 账号名；未鉴权时为空串
  role       TEXT NOT NULL DEFAULT '',                 -- 当时的角色快照，角色变更后仍可复盘
  action     TEXT NOT NULL,                            -- 工具名 / auth.login / auth.logout ...
  target     TEXT NOT NULL DEFAULT '',                 -- 对象 ID（draft_id=...），不含正文
  outcome    TEXT NOT NULL DEFAULT 'ok'
             CHECK(outcome IN ('ok','failed','denied')),
  error_code TEXT,                                     -- Result.error.code，成功时为 NULL
  detail     TEXT                                      -- JSON：参数名列表 + 参数 sha256，不含值
);

CREATE INDEX IF NOT EXISTS idx_audit_log_at ON audit_log(at);
CREATE INDEX IF NOT EXISTS idx_audit_log_operator ON audit_log(operator, at);

-- 只读视图：最近的越权尝试，供巡检与面板「运维」视图直接查
CREATE VIEW IF NOT EXISTS v_audit_denied AS
  SELECT at, operator, role, action, target, error_code
  FROM audit_log
  WHERE outcome = 'denied'
  ORDER BY id DESC;
