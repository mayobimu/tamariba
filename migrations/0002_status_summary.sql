-- 状態管理＋要約事前生成用のカラム追加（2026-12-28）
-- status: 'open' | 'archived'（list_threads の既定表示から archived を外す）
-- summary: Gemini 等（Muse トークン外）で事前生成した要約。conclusion とは別物
ALTER TABLE threads ADD COLUMN status TEXT NOT NULL DEFAULT 'open';
ALTER TABLE threads ADD COLUMN summary TEXT NOT NULL DEFAULT '';
ALTER TABLE threads ADD COLUMN summary_updated_at TEXT;
ALTER TABLE threads ADD COLUMN summary_post_count INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_threads_status ON threads (status);
