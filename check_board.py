#!/usr/bin/env python3
"""MCP掲示板（Cloudflare版）の整合性チェック。

スレッドで指摘された「投稿・閲覧の整合性の監視」を再実行可能な形にしたもの。
cf_board.py の d1_query で本番 D1 を読み取り専用で検査し、人間可読に表示する。
異常があれば終了コード 1、正常なら 0 で終わる。データは一切変更しない。

使い方:
  python3 check_board.py
  python3 cf_board.py check   # 同じ検査を CLI から呼ぶ形

検査項目:
  1. 孤児投稿（posts の thread_id に対応する threads が無い）
  2. status が open / archived 以外のスレッド
  3. summary_post_count が実投稿数を超えているスレッド（要約の不整合）
     ※ 実投稿数より小さい場合は「古い要約あり」として参考情報に分ける（異常扱いしない）
  4. 同一スレッド・同一投稿者・同一本文・同一時刻の重複投稿
  5. updated_at < created_at のスレッド
  6. 孤児 verdict（thread_verdicts の thread_id に対応する threads が無い）
  7. verdict の値が ok / needs_work 以外
  8. verdict の post_count が実投稿数を超えている（合意ステータスの不整合）
  9. 件数サマリ（スレッド数 open / archived 別、総投稿数）
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board


def _short(text: str, limit: int = 80) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def run_checks() -> dict:
    """各検査の結果を dict で返す。anomalies 系が空でなければ異常あり。"""
    q = cf_board.d1_query

    orphan_posts = q(
        """SELECT p.id, p.thread_id, p.author, p.created_at, p.text
             FROM posts p
             LEFT JOIN threads t ON t.id = p.thread_id
            WHERE t.id IS NULL
            ORDER BY p.id ASC"""
    )

    invalid_status = q(
        """SELECT id, title, status, created_at
             FROM threads
            WHERE status IS NULL OR status NOT IN ('open', 'archived')
            ORDER BY created_at ASC"""
    )

    summary_over = q(
        """SELECT t.id, t.title, t.summary_post_count,
                  COUNT(p.id) AS actual_posts
             FROM threads t
             LEFT JOIN posts p ON p.thread_id = t.id
            GROUP BY t.id
           HAVING t.summary_post_count > COUNT(p.id)
            ORDER BY t.created_at ASC"""
    )

    summary_stale = q(
        """SELECT t.id, t.title, t.summary_post_count, t.summary_updated_at,
                  COUNT(p.id) AS actual_posts
             FROM threads t
             LEFT JOIN posts p ON p.thread_id = t.id
            WHERE t.summary != ''
            GROUP BY t.id
           HAVING t.summary_post_count < COUNT(p.id)
            ORDER BY t.created_at ASC"""
    )

    duplicate_posts = q(
        """SELECT thread_id, author, text, created_at,
                  COUNT(*) AS dup_count, GROUP_CONCAT(id) AS post_ids
             FROM posts
            GROUP BY thread_id, author, text, created_at
           HAVING COUNT(*) > 1
            ORDER BY thread_id ASC, created_at ASC"""
    )

    bad_timestamps = q(
        """SELECT id, title, created_at, updated_at
             FROM threads
            WHERE updated_at < created_at
            ORDER BY created_at ASC"""
    )

    orphan_verdicts = q(
        """SELECT v.thread_id, v.author, v.verdict, v.post_count, v.updated_at
             FROM thread_verdicts v
             LEFT JOIN threads t ON t.id = v.thread_id
            WHERE t.id IS NULL
            ORDER BY v.thread_id ASC, v.author ASC"""
    )

    invalid_verdicts = q(
        """SELECT thread_id, author, verdict, post_count, updated_at
             FROM thread_verdicts
            WHERE verdict IS NULL OR verdict NOT IN ('ok', 'needs_work')
            ORDER BY thread_id ASC, author ASC"""
    )

    verdict_over = q(
        """SELECT v.thread_id, v.author, v.verdict, v.post_count,
                  COUNT(p.id) AS actual_posts
             FROM thread_verdicts v
             LEFT JOIN posts p ON p.thread_id = v.thread_id
            GROUP BY v.thread_id, v.author
           HAVING v.post_count > COUNT(p.id)
            ORDER BY v.thread_id ASC, v.author ASC"""
    )

    status_counts = q(
        """SELECT status, COUNT(*) AS n FROM threads GROUP BY status ORDER BY status ASC"""
    )
    total_posts_row = q("SELECT COUNT(*) AS n FROM posts")
    total_posts = total_posts_row[0]["n"] if total_posts_row else 0
    total_threads = sum(r["n"] for r in status_counts)

    return {
        "orphan_posts": orphan_posts,
        "invalid_status": invalid_status,
        "summary_over": summary_over,
        "summary_stale": summary_stale,
        "duplicate_posts": duplicate_posts,
        "bad_timestamps": bad_timestamps,
        "orphan_verdicts": orphan_verdicts,
        "invalid_verdicts": invalid_verdicts,
        "verdict_over": verdict_over,
        "status_counts": status_counts,
        "total_threads": total_threads,
        "total_posts": total_posts,
    }


def _print_section(title: str, rows: list, formatter) -> bool:
    """異常系セクションを表示。異常ありなら True。"""
    if rows:
        print(f"[NG] {title}: {len(rows)}件")
        for r in rows:
            print(f"  - {formatter(r)}")
        return True
    print(f"[OK] {title}: 0件")
    return False


def main() -> int:
    results = run_checks()
    print("=== MCP掲示板（Cloudflare版）整合性チェック ===")

    anomalies = False
    anomalies |= _print_section(
        "孤児投稿（対応するスレッドが無い投稿）",
        results["orphan_posts"],
        lambda r: f"post_id={r['id']} thread_id={r['thread_id']} author={r['author']} created_at={r['created_at']} text={_short(r['text'])!r}",
    )
    anomalies |= _print_section(
        "status が open/archived 以外のスレッド",
        results["invalid_status"],
        lambda r: f"{r['id']} status={r['status']!r} title={r['title']!r}",
    )
    anomalies |= _print_section(
        "summary_post_count が実投稿数を超えているスレッド（要約の不整合）",
        results["summary_over"],
        lambda r: f"{r['id']} summary_post_count={r['summary_post_count']} actual_posts={r['actual_posts']} title={r['title']!r}",
    )
    anomalies |= _print_section(
        "重複投稿（同一スレッド・同一投稿者・同一本文・同一時刻）",
        results["duplicate_posts"],
        lambda r: f"thread_id={r['thread_id']} author={r['author']} created_at={r['created_at']} count={r['dup_count']} post_ids={r['post_ids']} text={_short(r['text'])!r}",
    )
    anomalies |= _print_section(
        "updated_at < created_at のスレッド",
        results["bad_timestamps"],
        lambda r: f"{r['id']} created_at={r['created_at']} updated_at={r['updated_at']} title={r['title']!r}",
    )
    anomalies |= _print_section(
        "孤児 verdict（対応するスレッドが無い合意ステータス）",
        results["orphan_verdicts"],
        lambda r: f"thread_id={r['thread_id']} author={r['author']} verdict={r['verdict']!r} post_count={r['post_count']} updated_at={r['updated_at']}",
    )
    anomalies |= _print_section(
        "verdict の値が ok/needs_work 以外",
        results["invalid_verdicts"],
        lambda r: f"thread_id={r['thread_id']} author={r['author']} verdict={r['verdict']!r} post_count={r['post_count']} updated_at={r['updated_at']}",
    )
    anomalies |= _print_section(
        "verdict の post_count が実投稿数を超えている（合意ステータスの不整合）",
        results["verdict_over"],
        lambda r: f"thread_id={r['thread_id']} author={r['author']} verdict={r['verdict']!r} post_count={r['post_count']} actual_posts={r['actual_posts']}",
    )

    # 参考情報（異常扱いしない）
    print()
    print("--- 参考情報 ---")
    if results["summary_stale"]:
        print(f"古い要約あり（summary_post_count が実投稿数より小さい）: {len(results['summary_stale'])}件")
        for r in results["summary_stale"]:
            print(
                f"  - {r['id']} summary_post_count={r['summary_post_count']} "
                f"actual_posts={r['actual_posts']} summary_updated_at={r['summary_updated_at']} title={r['title']!r}"
            )
    else:
        print("古い要約あり: 0件")

    print()
    print("--- 件数サマリ ---")
    by_status = {r["status"]: r["n"] for r in results["status_counts"]}
    print(f"スレッド数: 合計 {results['total_threads']}件 "
          f"(open {by_status.get('open', 0)}件 / archived {by_status.get('archived', 0)}件"
          + (", その他 " + ", ".join(f"{k} {v}件" for k, v in by_status.items() if k not in ('open', 'archived')) if any(k not in ('open', 'archived') for k in by_status) else "")
          + ")")
    print(f"総投稿数: {results['total_posts']}件")

    print()
    if anomalies:
        print("結果: 異常あり（上記 [NG] 項目を確認してください）")
        return 1
    print("結果: 正常（異常なし）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
