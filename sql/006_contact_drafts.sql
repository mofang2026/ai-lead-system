-- W4 联络草稿与审核闸门 / 迁移 006
-- 只加表/列不删列；由 DAO.init_db() 按序号幂等应用，并推进 PRAGMA user_version 到 6。
--
-- 规则唯一事实来源：src/drafting.py（DRAFT_PROMPT_VERSION = draft-v1）。
-- 本迁移只「固化边界」，不生成、不审核草稿：内容由 DraftGenerator 产出，
-- 经 validate_draft_payload() 确定性验收后，由 DAO.create_draft() 具名写入。
--
-- 护栏（延续 P2 状态机 / W3 评分契约 / 源项目 expert-bd interaction.md）：
--   1. 草稿停在审核闸门：review_state pending → approved / rejected，终态不可回退；
--      审核必须记录操作人（reviewed_by）与时间，不自动审核、不自动发送。
--   2. 草稿不创作 evidence：basis 必须是 lead_creators.evidence 的逐字片段，
--      evidence_hash 记生成时的证据快照；证据漂移后草稿在授权闸门失效。
--   3. 「预览 ≠ 提交」：contact_requests 只登记 draft_id 与 authorized_by，
--      状态与证据等级仍由 guard/DAO 依据回执推进，草稿不构成联络授权。
--   4. 历史行 draft_id / authorized_by 为 NULL，表示旧的手工内容路径，不回填、不覆盖。
--   5. 只存脱敏的 checks / basis / 引用名，不存凭据、原始回包或模型思考过程。

ALTER TABLE contact_requests ADD COLUMN draft_id TEXT;     -- 草稿来源；NULL = 手工内容（旧路径）
ALTER TABLE contact_requests ADD COLUMN authorized_by TEXT; -- 授权操作人；绑定草稿的授权必填
CREATE INDEX IF NOT EXISTS idx_contact_draft ON contact_requests(draft_id);

CREATE TABLE IF NOT EXISTS contact_drafts (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  draft_id       TEXT NOT NULL UNIQUE,   -- 稳定幂等键：lead + prompt + model + evidence + content
  lead_id        INTEGER NOT NULL,
  content        TEXT NOT NULL,          -- 待审草稿正文（20–400 字，纯文本）
  content_hash   TEXT NOT NULL,          -- preview 必须提交同一 hash，防「审 A 发 B」
  basis          TEXT NOT NULL,          -- JSON 数组：evidence 的逐字片段，供人工复核
  evidence_hash  TEXT NOT NULL,          -- 生成时 evidence 的哈希，防证据漂移
  model          TEXT,                   -- 模型名（引用名，不含凭据）
  prompt_version TEXT NOT NULL,          -- draft-v1；换版本生成新草稿，不覆盖历史
  degraded       INTEGER NOT NULL DEFAULT 0 CHECK(degraded IN (0,1)),
  checks         TEXT,                   -- JSON 数组：通过的确定性验收项
  review_state   TEXT NOT NULL DEFAULT 'pending'
                 CHECK(review_state IN ('pending','approved','rejected')),
  reviewed_by    TEXT,
  reviewed_at    TEXT,
  review_note    TEXT,                   -- 单行、限长；不塞原始回包或凭据
  created_by     TEXT NOT NULL,          -- 触发生成的流程/操作人标签
  created_at     TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
  FOREIGN KEY (lead_id) REFERENCES lead_creators(id)
);
CREATE INDEX IF NOT EXISTS idx_drafts_lead ON contact_drafts(lead_id, created_at);
CREATE INDEX IF NOT EXISTS idx_drafts_review ON contact_drafts(review_state, created_at);
