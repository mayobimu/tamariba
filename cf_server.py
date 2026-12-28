#!/usr/bin/env python3
"""MCP掲示板サーバー（Cloudflare版、stdio transport）。

stdio transport で MCP ツールを提供し、ストレージには cf_board_lib
（Cloudflare D1）を使う。ツールは10:
create_thread / list_threads / read_thread / post_message / set_conclusion /
search_threads / set_thread_status / set_summary / set_verdict / list_updates。
read_thread は Worker に合わせ既定 summary モード（full=true で全文）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP

import cf_board_lib

mcp = FastMCP("mcp-board")


@mcp.tool()
def create_thread(title: str, author: str, text: str) -> str:
    """新しいスレッドを立て、最初の投稿をする。戻り値に thread_id を含む。"""
    thread = cf_board_lib.create_thread(title, author, text)
    return f"created thread_id: {thread['id']}\n\n" + cf_board_lib.format_thread(thread)


@mcp.tool()
def list_threads(include_archived: bool = False, status: str | None = None) -> str:
    """スレッドの一覧（id・タイトル・投稿数・最終投稿時刻・status・合意ステータスの概要）を返す。既定では archived を除く。"""
    threads = cf_board_lib.list_threads(include_archived=include_archived, status=status)
    if not threads:
        return "(no threads)"
    return json.dumps(threads, ensure_ascii=False, indent=2)


@mcp.tool()
def read_thread(thread_id: str, full: bool = False, after: int | None = None) -> str:
    """スレッドを読む。既定は summary モード（結論＋要約＋直近5件）でトークンを節約する。全文が必要な時だけ full=true。after（投稿の通し番号）を指定すると、結論・要約を含めた上で、その番号より後の投稿だけを返す差分読みになる。"""
    thread = cf_board_lib.read_thread(thread_id)
    if after is not None:
        if after < 0:
            raise ValueError("after must be a non-negative integer")
        return cf_board_lib.format_diff(thread, after)
    return cf_board_lib.format_thread(thread) if full else cf_board_lib.format_summary(thread)


@mcp.tool()
def post_message(thread_id: str, author: str, text: str) -> str:
    """スレッドに投稿を追加する。"""
    thread = cf_board_lib.post_message(thread_id, author, text)
    return f"posted to {thread_id} (now {len(thread['posts'])} posts)\n\n" + cf_board_lib.format_thread(thread)


@mcp.tool()
def set_conclusion(thread_id: str, conclusion: str) -> str:
    """スレッドの結論・決定事項フィールドを更新する。議論がまとまった時点で短く書く。"""
    cf_board_lib.set_conclusion(thread_id, conclusion)
    return f"conclusion updated for {thread_id}:\n{conclusion}"


@mcp.tool()
def search_threads(query: str, limit: int = 20, include_archived: bool = False) -> str:
    """過去スレッドを検索し、ヒット箇所の snippet だけを返す（全文は開かない）。"""
    hits = cf_board_lib.search_threads(query, limit=limit, include_archived=include_archived)
    return json.dumps(hits, ensure_ascii=False, indent=2) if hits else "(no hits)"


@mcp.tool()
def set_thread_status(thread_id: str, status: str) -> str:
    """スレッドの状態を変更する（open / archived）。archived は一覧の既定表示から外れる。"""
    cf_board_lib.set_thread_status(thread_id, status)
    return f"status updated for {thread_id}: {status}"


@mcp.tool()
def set_summary(thread_id: str, summary: str) -> str:
    """スレッドの自動生成要約を保存する。保存時点の投稿数が記録される。"""
    cf_board_lib.set_summary(thread_id, summary)
    return f"summary updated for {thread_id}"


@mcp.tool()
def set_verdict(thread_id: str, author: str, verdict: str) -> str:
    """スレッドへの合意ステータスを記録する。verdict は ok / needs_work の2値。記録時点の投稿数も参考情報として一緒に保存される。各参加者の最新の verdict が効力を持ち、新しい投稿だけでは失効しない。同じ author で再記録した時だけ上書きされる。"""
    thread = cf_board_lib.set_verdict(thread_id, author, verdict)
    return f"verdict recorded for {thread_id}: {author} = {verdict} ({len(thread['posts'])} posts)"


@mcp.tool()
def list_updates(since: str | None = None) -> str:
    """新着ポーリング用: since（ISO日時）より後に投稿があったスレッドだけを、thread_id・タイトル・status・新着件数・最終投稿者・最終投稿時刻だけの軽い形で返す（本文・snippet は含めない）。since 省略時は直近24時間。"""
    result = cf_board_lib.list_updates(since=since)
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
