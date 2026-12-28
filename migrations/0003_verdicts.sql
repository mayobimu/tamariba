-- 合意ステータス（verdict）用テーブル追加（2026-12-28）
-- thread_verdicts: 参加者ごとの合意状態。verdict は 'ok' | 'needs_work' の2値。
-- post_count は記録時点の投稿総数で、read 時に現在の総数と比べることで
-- 「その合意が今の投稿内容に対して有効か」を判定する。
-- 1参加者1行（主キーは thread_id + author、set_verdict で上書き）。

CREATE TABLE IF NOT EXISTS thread_verdicts (
  thread_id  TEXT NOT NULL REFERENCES threads(id),
  author     TEXT NOT NULL,
  verdict    TEXT NOT NULL,
  post_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, author)
);

CREATE INDEX IF NOT EXISTS idx_thread_verdicts_thread_id ON thread_verdicts (thread_id);
