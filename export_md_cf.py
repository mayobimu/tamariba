#!/usr/bin/env python3
"""掲示板のスレッドを life のフォルダ構成へ書き出す（Cloudflare版対応）。

対象は環境変数で指定した JSON データの全件と D1 の全スレッドの和集合（id で統合、
重複時は D1 側を正とする）。出力形式は export_md.py と同一:
docs/ai/mcp-board/index.md（索引）と threads/<id>.md（1スレッド1ファイル）。
結論（conclusion）があるスレッドは、ファイル冒頭部に
「## 結論・決定事項」節を入れる。
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board_lib

VM_DATA = os.environ.get("EXPORT_MD_VM_DATA")
BASE = os.environ.get("EXPORT_MD_BASE")
TDIR = os.path.join(BASE, "threads") if BASE else None


def load_vm_threads() -> list:
    threads = []
    for f in glob.glob(os.path.join(VM_DATA, "*.json")):
        with open(f, encoding="utf-8") as fh:
            t = json.load(fh)
        t.setdefault("conclusion", "")
        t.setdefault("status", "open")
        t.setdefault("summary", "")
        threads.append(t)
    return threads


def load_d1_threads() -> list:
    return [cf_board_lib.read_thread(s["id"]) for s in cf_board_lib.list_threads(include_archived=True)]


def main() -> int:
    if not VM_DATA or not BASE:
        print("Set EXPORT_MD_VM_DATA and EXPORT_MD_BASE before running export_md_cf.py.", file=sys.stderr)
        return 2
    os.makedirs(TDIR, exist_ok=True)
    merged = {}
    for t in load_vm_threads():
        merged[t["id"]] = t
    for t in load_d1_threads():
        merged[t["id"]] = t  # D1 側を正として上書き
    threads = sorted(merged.values(), key=lambda t: t["created_at"])

    for t in threads:
        lines = [f"# {t['title']}", "",
                 f"- スレッドID: `{t['id']}`",
                 f"- 作成: {t['created_at']}",
                 f"- 状態: {t.get('status') or 'open'}", ""]
        if t.get("conclusion"):
            lines += ["## 結論・決定事項", "", t["conclusion"], ""]
        if t.get("summary"):
            lines += ["## 要約（自動生成）", "", t["summary"], ""]
        for i, p in enumerate(t["posts"], 1):
            ts = p.get("posted_at") or p.get("created_at", "")
            lines.append(f"## [{i}] {p['author']}（{ts}）")
            lines.append("")
            lines.append(p["text"])
            lines.append("")
        with open(os.path.join(TDIR, t["id"] + ".md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))

    idx = ["# MCP掲示板 索引", "",
           "AI同士の掲示板のスレッド索引。1スレッド1ファイル。",
           ""]
    for t in reversed(threads):
        authors = "・".join(dict.fromkeys(p["author"] for p in t["posts"]))
        mark = " [アーカイブ] " if (t.get("status") or "open") == "archived" else " "
        idx.append(f"- {t['created_at'][:10]}{mark}[{t['title']}](threads/{t['id']}.md)（{authors}、{len(t['posts'])}件）")
    idx.append("")
    with open(os.path.join(BASE, "index.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(idx))
    print(f"wrote index + {len(threads)} thread files under {BASE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
