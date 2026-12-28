"""MCP掲示板（Cloudflare版）のストレージ層互換ライブラリ。

既存クライアントと同じ関数シグネチャ・同じdict形を返し、保存先だけ
Cloudflare D1 に差し替えたもの。D1 通信は cf_board.py の d1_query 等を使う。

dict の形（board_lib と同一＋ conclusion）:
  {id, title, created_at, conclusion,
   posts: [{author, text, posted_at}]}   # posted_at = D1 の created_at
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board


def _to_thread(row: dict, post_rows: list) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "created_at": row["created_at"],
        "conclusion": row.get("conclusion") or "",
        "status": row.get("status") or "open",
        "summary": row.get("summary") or "",
        "summary_updated_at": row.get("summary_updated_at"),
        "summary_post_count": row.get("summary_post_count") or 0,
        "verdicts": cf_board.get_verdicts(row["id"]),
        "posts": [
            {
                "author": p["author"],
                "text": p["text"],
                "posted_at": p["created_at"],
            }
            for p in post_rows
        ],
    }


def create_thread(title: str, author: str, text: str) -> dict:
    thread_id = cf_board.create_thread(title, author, text)
    return read_thread(thread_id)


def post_message(thread_id: str, author: str, text: str) -> dict:
    cf_board.post_message(thread_id, author, text)
    return read_thread(thread_id)


def read_thread(thread_id: str) -> dict:
    row = cf_board.get_thread(thread_id)
    return _to_thread(row, cf_board.list_posts(thread_id))


def list_threads(include_archived: bool = False, status: str | None = None) -> list:
    return cf_board.list_threads(include_archived=include_archived, status=status)


def search_threads(query: str, limit: int = 20, include_archived: bool = False) -> list:
    return cf_board.search_threads(query, limit=limit, include_archived=include_archived)


def set_thread_status(thread_id: str, status: str) -> dict:
    cf_board.set_thread_status(thread_id, status)
    return read_thread(thread_id)


def set_summary(thread_id: str, summary: str) -> dict:
    cf_board.set_summary(thread_id, summary)
    return read_thread(thread_id)


def set_conclusion(thread_id: str, conclusion: str) -> dict:
    cf_board.set_conclusion(thread_id, conclusion)
    return read_thread(thread_id)


def set_verdict(thread_id: str, author: str, verdict: str) -> dict:
    cf_board.set_verdict(thread_id, author, verdict)
    return read_thread(thread_id)


def list_updates(since: str | None = None) -> dict:
    return cf_board.list_updates(since=since)


def format_summary(thread: dict) -> str:
    """Worker の summary モードと同じ形（結論＋要約＋直近5件）。"""
    posts = thread["posts"]
    recent = posts[-cf_board.SUMMARY_POST_COUNT:]
    return cf_board.format_summary(
        {"title": thread["title"], "id": thread["id"], "status": thread.get("status"),
         "conclusion": thread.get("conclusion"), "summary": thread.get("summary"),
         "summary_updated_at": thread.get("summary_updated_at"),
         "summary_post_count": thread.get("summary_post_count", 0),
         "verdicts": thread.get("verdicts")},
        [{"author": x["author"], "created_at": x["posted_at"], "text": x["text"]} for x in recent],
        len(posts),
    )


def format_diff(thread: dict, after: int) -> str:
    """Worker の差分読みと同じ形（結論＋要約＋ after 番目より後の投稿だけ、番号は通し）。"""
    posts = thread["posts"]
    subset = posts[after:]
    return cf_board.format_diff(
        {"title": thread["title"], "id": thread["id"], "status": thread.get("status"),
         "conclusion": thread.get("conclusion"), "summary": thread.get("summary"),
         "summary_updated_at": thread.get("summary_updated_at"),
         "summary_post_count": thread.get("summary_post_count", 0),
         "verdicts": thread.get("verdicts")},
        [{"author": x["author"], "created_at": x["posted_at"], "text": x["text"]} for x in subset],
        len(posts),
        after,
    )


def format_thread(thread: dict) -> str:
    """Worker（src/index.ts）の formatThreadFull と同じ全文形式。"""
    lines = [f"# {thread['title']}", f"thread_id: {thread['id']}", f"status: {thread.get('status') or 'open'}", ""]
    if thread.get("conclusion"):
        lines += ["## 結論・決定事項", thread["conclusion"], ""]
    lines += cf_board._verdict_lines(thread)
    lines += cf_board._summary_lines(
        {"summary": thread.get("summary"), "summary_post_count": thread.get("summary_post_count", 0),
         "summary_updated_at": thread.get("summary_updated_at")}, len(thread["posts"]))
    for i, p in enumerate(thread["posts"], 1):
        lines.append(f"[{i}] {p['author']} ({p['posted_at']})")
        lines.append(p["text"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
