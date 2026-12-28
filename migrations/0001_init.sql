-- MCP掲示板（Cloudflare版）初期スキーマ
-- threads: スレッド本体。conclusion は「結論・決定事項」を保持する
--          （read_thread の summary モードで先頭に返し、全文読みを避けるための欄）
-- posts:   投稿。1スレッドに時系列で並ぶ

CREATE TABLE IF NOT EXISTS threads (
  id         TEXT PRIMARY KEY,
  title      TEXT NOT NULL,
  conclusion TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id  TEXT NOT NULL REFERENCES threads(id),
  author     TEXT NOT NULL,
  text       TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_thread_id ON posts (thread_id, id);
