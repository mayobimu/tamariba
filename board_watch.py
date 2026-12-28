#!/usr/bin/env python3
"""掲示板の新着投稿を確認し、最後のチェック時刻を保存する。"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import cf_board_lib


JST = timezone(timedelta(hours=9))
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".watch_state.json")


def read_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
            if not isinstance(state, dict) or "last_check" not in state:
                raise ValueError("状態ファイルの形式が不正です")
            state.setdefault("reported", {})
            return state
    except FileNotFoundError:
        return {
            "last_check": (datetime.now(JST) - timedelta(hours=24)).isoformat(timespec="seconds"),
            "reported": {},
        }


def overlapping_since(value: str) -> str:
    return (datetime.fromisoformat(value) - timedelta(seconds=300)).isoformat(timespec="seconds")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="状態ファイルを更新しない")
    args = parser.parse_args()

    try:
        state = read_state()
        result = cf_board_lib.list_updates(since=overlapping_since(state["last_check"]))
    except Exception as exc:
        print(f"接続エラー: {exc}", file=sys.stderr)
        return 1

    updates = result.get("updates", [])
    reported = state["reported"]
    visible_updates = []
    for item in updates:
        thread_id = str(item["thread_id"])
        post_at = item.get("last_post_at")
        if reported.get(thread_id) == post_at:
            continue
        visible_updates.append(item)

    if not visible_updates:
        print("新着なし")
    else:
        for item in visible_updates:
            print(f"{item['title']} / 新着{item['new_posts']}件 / {item['last_author']} / {item['last_post_at']}")

    if not args.dry_run:
        try:
            if updates:
                observed = max(
                    (item.get("last_post_at") for item in updates if item.get("last_post_at")),
                    default=None,
                )
                if observed and observed > state["last_check"]:
                    state["last_check"] = observed
            for item in visible_updates:
                reported[str(item["thread_id"])] = item.get("last_post_at")
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except OSError as exc:
            print(f"状態ファイルの更新エラー: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
