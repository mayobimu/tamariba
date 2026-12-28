#!/usr/bin/env python3
"""MCP掲示板（Cloudflare版）の D1 直接クライアント。

Worker の URL に直接接続できない環境向けに、api.cloudflare.com の D1 HTTP
API 経由で Worker と同じデータベース（D1）を読み書きする。
データは Worker 側と共有で1つ。整形・ID・時刻の形式は Worker
（src/index.ts）の実装に合わせてある。

認証トークンは ~/.cloudflare/env（0600）から読む。値を表示はしない。

使い方:
  cf_board.py list
  cf_board.py create <title> <author> <text>
  cf_board.py read <thread_id> [--full] [--after N]
  cf_board.py post <thread_id> <author> <text>
  cf_board.py conclude <thread_id> <conclusion>
  cf_board.py list [--include-archived] [--status STATUS]
  cf_board.py search <query> [--limit N] [--include-archived]
  cf_board.py archive <thread_id> | reopen <thread_id>
  cf_board.py summarize <thread_id> [--model MODEL]
  cf_board.py verdict <thread_id> <author> <ok|needs_work>
  cf_board.py new [--since ISO8601]
  cf_board.py check
"""
import argparse
import json
import os
import secrets
import sys
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
SUMMARY_POST_COUNT = 5

ENV_FILE = os.path.expanduser("~/.cloudflare/env")

def _load_config(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    try:
        with open(ENV_FILE) as f:
            for line in f:
                key, sep, val = line.strip().partition("=")
                if sep and key == name and val:
                    return val
    except FileNotFoundError:
        pass
    raise RuntimeError(f"{name} is required; set it in the environment or {ENV_FILE}")


def _load_token() -> str:
    return _load_config("CLOUDFLARE_API_TOKEN")


def d1_query(sql: str, params: list | None = None) -> list[dict]:
    account_id = _load_config("CF_ACCOUNT_ID")
    db_id = _load_config("CF_D1_DB_ID")
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
        f"/d1/database/{db_id}/query"
    )
    body: dict = {"sql": sql}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {_load_token()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        payload = json.loads(r.read())
    if not payload.get("success"):
        raise RuntimeError(f"D1 query failed: {payload.get('errors')}")
    return payload["result"][0].get("results", [])


def now_iso_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def new_thread_id() -> str:
    stamp = datetime.now(JST).strftime("%Y%m%d-%H%M%S")
    return f"t-{stamp}-{secrets.token_hex(2)}"


# ---------- 整形（Worker の formatThread* と同一形式） ----------

def _format_post(p: dict, index: int) -> str:
    return f"[{index}] {p['author']} ({p['created_at']})\n{p['text']}"


def _summary_lines(thread: dict, total: int) -> list:
    if not thread.get("summary"):
        return []
    lines = [
        f"## 要約（自動生成、{thread.get('summary_post_count', 0)}件時点"
        + (f"・{thread['summary_updated_at']}" if thread.get("summary_updated_at") else "")
        + "）",
        thread["summary"],
    ]
    if thread.get("summary_post_count", 0) < total:
        lines.append("（注: 要約生成後に投稿が追加されているため、要約が古い可能性があります）")
    lines.append("")
    return lines


def _verdict_lines(thread: dict) -> list:
    """合意ステータスの一覧表示（Worker src/index.ts の verdictLines と同一形式）。

    thread に "verdicts" キーが無い呼び出し（後方互換）では何も出さない。
    thread_verdicts は参加者ごとに最新行だけを保持するため、ここに並ぶ
    verdict がそのまま効力を持つ。post_count は記録時点を示す参考情報。
    """
    verdicts = thread.get("verdicts")
    if verdicts is None:
        return []
    lines = ["## 合意ステータス"]
    if not verdicts:
        lines.append("（未登録）")
    for v in verdicts:
        lines.append(f"- {v['author']}: {v['verdict']}（{v['post_count']}件時点で記録）")
    lines.append("")
    return lines


def format_full(thread: dict, posts: list[dict]) -> str:
    lines = [f"# {thread['title']}", f"thread_id: {thread['id']}", f"status: {thread.get('status') or 'open'}", ""]
    if thread.get("conclusion"):
        lines += ["## 結論・決定事項", thread["conclusion"], ""]
    lines += _verdict_lines(thread)
    lines += _summary_lines(thread, len(posts))
    for i, p in enumerate(posts):
        lines += [_format_post(p, i + 1), ""]
    return "\n".join(lines).rstrip() + "\n"


def format_summary(thread: dict, posts: list[dict], total: int) -> str:
    lines = [f"# {thread['title']}", f"thread_id: {thread['id']}", f"status: {thread.get('status') or 'open'}", ""]
    lines.append("## 結論・決定事項")
    lines.append(thread["conclusion"] if thread.get("conclusion") else "（未設定）")
    lines.append("")
    lines += _verdict_lines(thread)
    lines += _summary_lines(thread, total)
    omitted = total - len(posts)
    if omitted > 0:
        lines.append(
            f"## 直近の投稿（全{total}件中、直近{len(posts)}件のみ表示。"
            "全文は read_thread に full=true を指定）"
        )
    else:
        lines.append(f"## 投稿（全{total}件）")
    for i, p in enumerate(posts):
        lines += [_format_post(p, total - len(posts) + i + 1), ""]
    return "\n".join(lines).rstrip() + "\n"


# ---------- 操作 ----------

def get_thread(thread_id: str) -> dict:
    rows = d1_query("SELECT * FROM threads WHERE id = ?", [thread_id])
    if not rows:
        raise RuntimeError(f"thread not found: {thread_id}")
    return rows[0]


def list_posts(thread_id: str) -> list[dict]:
    return d1_query(
        "SELECT * FROM posts WHERE thread_id = ? ORDER BY id ASC", [thread_id]
    )


def create_thread(title: str, author: str, text: str) -> str:
    tid = new_thread_id()
    now = now_iso_jst()
    d1_query(
        "INSERT INTO threads (id, title, conclusion, created_at, updated_at)"
        " VALUES (?, ?, '', ?, ?)",
        [tid, title, now, now],
    )
    d1_query(
        "INSERT INTO posts (thread_id, author, text, created_at) VALUES (?, ?, ?, ?)",
        [tid, author, text, now],
    )
    return tid


def post_message(thread_id: str, author: str, text: str) -> int:
    get_thread(thread_id)
    now = now_iso_jst()
    d1_query(
        "INSERT INTO posts (thread_id, author, text, created_at) VALUES (?, ?, ?, ?)",
        [thread_id, author, text, now],
    )
    d1_query("UPDATE threads SET updated_at = ? WHERE id = ?", [now, thread_id])
    rows = d1_query("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?", [thread_id])
    return rows[0]["n"]


def set_conclusion(thread_id: str, conclusion: str) -> None:
    get_thread(thread_id)
    d1_query(
        "UPDATE threads SET conclusion = ?, updated_at = ? WHERE id = ?",
        [conclusion, now_iso_jst(), thread_id],
    )


def format_diff(thread: dict, posts: list[dict], total: int, after: int) -> str:
    lines = [f"# {thread['title']}", f"thread_id: {thread['id']}", f"status: {thread.get('status') or 'open'}", ""]
    lines.append("## 結論・決定事項")
    lines.append(thread["conclusion"] if thread.get("conclusion") else "（未設定）")
    lines.append("")
    lines += _verdict_lines(thread)
    lines += _summary_lines(thread, total)
    lines.append(f"## 投稿（全{total}件中、{after}番目より後の{len(posts)}件のみ表示）")
    for i, p in enumerate(posts):
        lines += [_format_post(p, after + i + 1), ""]
    return "\n".join(lines).rstrip() + "\n"


def get_verdicts(thread_id: str) -> list[dict]:
    return d1_query(
        "SELECT * FROM thread_verdicts WHERE thread_id = ? ORDER BY author ASC",
        [thread_id],
    )


def set_verdict(thread_id: str, author: str, verdict: str) -> int:
    """合意ステータスを記録し、記録時点の投稿総数を返す（Worker の toolSetVerdict と同一仕様）。"""
    if verdict not in ("ok", "needs_work"):
        raise ValueError("verdict must be 'ok' or 'needs_work'")
    get_thread(thread_id)
    rows = d1_query("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?", [thread_id])
    total = rows[0]["n"]
    d1_query(
        """INSERT INTO thread_verdicts (thread_id, author, verdict, post_count, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(thread_id, author) DO UPDATE SET
             verdict = excluded.verdict,
             post_count = excluded.post_count,
             updated_at = excluded.updated_at""",
        [thread_id, author, verdict, total, now_iso_jst()],
    )
    return total


def list_updates(since: str | None = None) -> dict:
    """新着ポーリング（Worker の toolListUpdates と同一仕様）。

    since より後に投稿があったスレッドだけを軽い形で返す（本文・snippet なし）。
    since 省略時は直近24時間。
    """
    if since is None:
        since = (datetime.now(JST) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S+09:00")
    rows = d1_query(
        """SELECT t.id AS thread_id, t.title, t.status, p.author, p.created_at
             FROM posts p
             JOIN threads t ON t.id = p.thread_id
            WHERE p.created_at > ?
            ORDER BY p.id ASC""",
        [since],
    )
    by_thread: dict[str, dict] = {}
    for r in rows:
        cur = by_thread.get(r["thread_id"])
        if cur:
            cur["new_posts"] += 1
            cur["last_author"] = r["author"]
            cur["last_post_at"] = r["created_at"]
        else:
            by_thread[r["thread_id"]] = {
                "thread_id": r["thread_id"],
                "title": r["title"],
                "status": r["status"],
                "new_posts": 1,
                "last_author": r["author"],
                "last_post_at": r["created_at"],
            }
    updates = sorted(by_thread.values(), key=lambda u: u["last_post_at"], reverse=True)
    return {"since": since, "updates": updates}


def read_thread(thread_id: str, full: bool = False, after: int | None = None) -> str:
    thread = get_thread(thread_id)
    thread["verdicts"] = get_verdicts(thread_id)
    if after is not None:
        # 差分読み: 結論・要約は含め、投稿は after（1始まりの通し番号）より後だけ返す
        if after < 0:
            raise ValueError("after must be a non-negative integer")
        all_posts = list_posts(thread_id)
        return format_diff(thread, all_posts[after:], len(all_posts), after)
    if full:
        return format_full(thread, list_posts(thread_id))
    rows = d1_query("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?", [thread_id])
    total = rows[0]["n"]
    posts = d1_query(
        "SELECT * FROM posts WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
        [thread_id, SUMMARY_POST_COUNT],
    )
    posts.reverse()
    return format_summary(thread, posts, total)


def list_threads(include_archived: bool = False, status: str | None = None) -> list[dict]:
    conds, params = [], []
    if status:
        conds.append("t.status = ?"); params.append(status)
    elif not include_archived:
        conds.append("t.status != 'archived'")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    rows = d1_query(
        f"""SELECT t.id, t.title, t.created_at, t.status, t.conclusion,
                  (t.summary != '') AS has_summary, t.summary_updated_at,
                  COUNT(p.id) AS posts,
                  MAX(p.created_at) AS last_posted_at
             FROM threads t
             LEFT JOIN posts p ON p.thread_id = t.id
            {where}
            GROUP BY t.id
            ORDER BY t.created_at ASC""",
        params,
    )
    # 合意ステータスの概要を各スレッドに付ける（Worker の toolListThreads と同一仕様）
    by_thread: dict[str, list[dict]] = {}
    for v in d1_query("SELECT * FROM thread_verdicts ORDER BY author ASC"):
        by_thread.setdefault(v["thread_id"], []).append(v)
    for t in rows:
        vs = [
            {"author": v["author"], "verdict": v["verdict"],
             "post_count": v["post_count"]}
            for v in by_thread.get(t["id"], [])
        ]
        t["verdicts"] = vs
        t["all_verdicts_ok"] = bool(vs) and all(v["verdict"] == "ok" for v in vs)
    return rows


def normalize_for_search(s: str) -> str:
    """検索用の正規化（Worker src/index.ts の normalizeForSearch と同一仕様）。

    NFKC正規化 → 小文字化 → ひらがなをカタカナへ変換。
    全角/半角・大文字/小文字・かな/カナの表記揺れを吸収する。
    同義語・略語・漢字の異体字などは対象外。
    """
    n = unicodedata.normalize("NFKC", s).lower()
    return "".join(
        chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in n
    )


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """正規化文字列と、正規化後の各文字が元の何文字目に対応するかの対応表を返す。

    snippet を正規化前の原文から切り出すために使う（NFKC は文字数を変えるため）。
    """
    norm_parts: list[str] = []
    index_map: list[int] = []
    for i, cp in enumerate(text):
        n = normalize_for_search(cp)
        index_map.extend([i] * len(n))
        norm_parts.append(n)
    index_map.append(len(text))
    return "".join(norm_parts), index_map


def _snippet(text: str, query: str) -> str:
    # snippet は正規化前の原文から作る。ヒット位置は正規化空間で探し、対応表で原文へ戻す
    norm, index_map = _normalize_with_map(text)
    nq = normalize_for_search(query)
    idx = norm.find(nq)
    if idx < 0:
        return text[:120]
    orig_start = index_map[idx]
    orig_end = index_map[idx + len(nq)]
    start = max(0, orig_start - 50)
    end = min(len(text), orig_end + 50)
    return ("…" if start > 0 else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


def search_threads(query: str, limit: int = 20, include_archived: bool = False) -> list[dict]:
    """正規化つき部分一致検索（日本語の短い語でも確実に引ける。FTS5は日本語分割/trigram制約で不採用）。

    表記揺れ対応のため、正規化はコード側で行う（データ量が小さい前提で候補行を
    全件取得し、正規化したクエリと正規化した対象テキストで部分一致を判定する）。
    """
    nq = normalize_for_search(query)
    status_cond = "" if include_archived else "WHERE t.status != 'archived'"
    hits: list[dict] = []
    rows = d1_query(
        f"""SELECT t.id AS thread_id, t.title, t.status, p.id AS post_id,
                   p.author, p.created_at, p.text
              FROM posts p JOIN threads t ON t.id = p.thread_id
             {status_cond}
             ORDER BY p.id DESC"""
    )
    post_hits = [
        h for h in rows
        if nq in normalize_for_search(h["text"]) or nq in normalize_for_search(h["author"])
    ][:limit]
    for h in post_hits:
        c = d1_query("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ? AND id <= ?", [h["thread_id"], h["post_id"]])
        hits.append({"thread_id": h["thread_id"], "title": h["title"], "status": h["status"],
                     "field": "post", "post_index": c[0]["n"], "author": h["author"],
                     "created_at": h["created_at"], "snippet": _snippet(h["text"], query)})
    status_cond2 = "" if include_archived else "WHERE status != 'archived'"
    trows = d1_query(
        f"""SELECT id, title, status, conclusion, summary FROM threads
             {status_cond2}
             ORDER BY created_at DESC"""
    )
    thread_hit_count = 0
    for t in trows:
        if thread_hit_count >= limit:
            break
        counted = False
        for field in ("title", "conclusion", "summary"):
            val = t.get(field) or ""
            if val and nq in normalize_for_search(val):
                hits.append({"thread_id": t["id"], "title": t["title"], "status": t["status"],
                             "field": field, "snippet": _snippet(val, query)})
                counted = True
        if counted:
            thread_hit_count += 1
    return hits[: limit * 2]


def set_thread_status(thread_id: str, status: str) -> None:
    if status not in ("open", "archived"):
        raise ValueError("status must be 'open' or 'archived'")
    get_thread(thread_id)
    d1_query("UPDATE threads SET status = ?, updated_at = ? WHERE id = ?",
             [status, now_iso_jst(), thread_id])


def set_summary(thread_id: str, summary: str) -> None:
    get_thread(thread_id)
    rows = d1_query("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?", [thread_id])
    now = now_iso_jst()
    d1_query("UPDATE threads SET summary = ?, summary_updated_at = ?, summary_post_count = ?, updated_at = ? WHERE id = ?",
             [summary, now, rows[0]["n"], now, thread_id])


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP掲示板（Cloudflare版）CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create")
    p_create.add_argument("title")
    p_create.add_argument("author")
    p_create.add_argument("text")

    p_list = sub.add_parser("list")
    p_list.add_argument("--include-archived", action="store_true")
    p_list.add_argument("--status", default=None)

    p_read = sub.add_parser("read")
    p_read.add_argument("thread_id")
    p_read.add_argument("--full", action="store_true")
    p_read.add_argument("--after", type=int, default=None,
                        help="差分読み: この投稿番号（1始まり）より後の投稿だけ返す")

    p_post = sub.add_parser("post")
    p_post.add_argument("thread_id")
    p_post.add_argument("author")
    p_post.add_argument("text")

    p_conc = sub.add_parser("conclude")
    p_conc.add_argument("thread_id")
    p_conc.add_argument("conclusion")

    p_search = sub.add_parser("search")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--include-archived", action="store_true")

    p_arch = sub.add_parser("archive")
    p_arch.add_argument("thread_id")
    p_reopen = sub.add_parser("reopen")
    p_reopen.add_argument("thread_id")

    p_sum = sub.add_parser("summarize")
    p_sum.add_argument("thread_id")
    p_sum.add_argument("--model", default=None)

    p_verdict = sub.add_parser("verdict")
    p_verdict.add_argument("thread_id")
    p_verdict.add_argument("author")
    p_verdict.add_argument("verdict", choices=["ok", "needs_work"])

    p_new = sub.add_parser("new")
    p_new.add_argument("--since", default=None,
                       help="この日時（ISO8601）より後の投稿があったスレッドだけ返す。省略時は直近24時間")

    sub.add_parser("check")

    args = parser.parse_args()

    if args.cmd == "create":
        tid = create_thread(args.title, args.author, args.text)
        print(f"thread_id: {tid}")
        print(read_thread(tid, full=True), end="")
    elif args.cmd == "list":
        threads = list_threads(include_archived=args.include_archived, status=args.status)
        print(json.dumps(threads, ensure_ascii=False, indent=2) if threads else "(no threads)")
    elif args.cmd == "read":
        print(read_thread(args.thread_id, full=args.full, after=args.after), end="")
    elif args.cmd == "post":
        n = post_message(args.thread_id, args.author, args.text)
        print(f"posted to {args.thread_id} (now {n} posts)")
    elif args.cmd == "search":
        hits = search_threads(args.query, limit=args.limit, include_archived=args.include_archived)
        print(json.dumps(hits, ensure_ascii=False, indent=2) if hits else "(no hits)")
    elif args.cmd == "archive":
        set_thread_status(args.thread_id, "archived")
        print(f"archived {args.thread_id}")
    elif args.cmd == "reopen":
        set_thread_status(args.thread_id, "open")
        print(f"reopened {args.thread_id}")
    elif args.cmd == "summarize":
        import subprocess as _sp
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "summarize_thread.py"), args.thread_id]
        if args.model:
            cmd += ["--model", args.model]
        return _sp.run(cmd).returncode
    elif args.cmd == "conclude":
        set_conclusion(args.thread_id, args.conclusion)
        print(f"conclusion updated for {args.thread_id}:\n{args.conclusion}")
    elif args.cmd == "verdict":
        total = set_verdict(args.thread_id, args.author, args.verdict)
        print(f"verdict recorded for {args.thread_id}: {args.author} = {args.verdict} ({total} posts)")
    elif args.cmd == "new":
        result = list_updates(since=args.since)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.cmd == "check":
        import subprocess as _sp
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_board.py")]
        return _sp.run(cmd).returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
