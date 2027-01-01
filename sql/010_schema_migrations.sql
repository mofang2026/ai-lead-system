-- 工程化清单第 2 批：迁移台账（迁移 010）
-- 只加表，不删列；由 DAO.init_db() 按序号幂等应用，推进 PRAGMA user_version 到 10。
--
-- 解决什么：此前只有 PRAGMA user_version 一个标量记录「迁移到第几份」，
-- 无法发现「已经应用过的 sql/00X_*.sql 被改动」——这会让同一 user_version 的
-- 两个库拥有不同 schema，却都自称是同一版本。
--
-- 本迁移只固化台账表本身；写入与校验逻辑在 src/dao.py::init_db()：
--   1. 每份迁移在自身事务里登记 (version, name, checksum, applied_at, source='migration')；
--   2. 早于本表存在的 001~009 由 init_db 补登记为 source='backfill'（按当前文件 checksum）；
--   3. 每次 init_db 先比对已登记行与磁盘文件 checksum，不一致直接报错，不做任何 DDL；
--   4. checksum = sha256(迁移文件 UTF-8 原文)，不含路径、时间戳等环境相关因素。
--
-- 护栏：
--   - 台账只记文件名与哈希，不记凭据、不记库路径、不回显原文；
--   - source 只有 migration / backfill 两种，区分「随迁移同事务登记」与「事后补登记」；
--   - 不自动修复不一致：发现 checksum 不匹配时停止并交人工核对，不静默覆盖台账。

CREATE TABLE IF NOT EXISTS schema_migrations (
  version     INTEGER PRIMARY KEY,             -- 与 sql/NNN_*.sql 的序号、user_version 一致
  name        TEXT NOT NULL,                   -- 文件名，便于人工定位
  checksum    TEXT NOT NULL,                   -- sha256(文件 UTF-8 原文)，64 位 hex
  applied_at  TEXT NOT NULL,                   -- 本地时间 '%Y-%m-%d %H:%M:%S'
  source      TEXT NOT NULL DEFAULT 'migration'
              CHECK(source IN ('migration', 'backfill'))
);
