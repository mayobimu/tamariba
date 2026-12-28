#!/usr/bin/env python3
"""合意条件を満たす新着スレッドだけ議論ランナーで処理する。"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import cf_board_lib


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, ".autopilot_state.json")
RUNNER_PATH = os.path.join(BASE_DIR, "run_discussion_cf.py")
JST = timezone(timedelta(hours=9))
MENTION_RE = re.compile(r"(?<![\w])@(gemini|codex)\b", re.IGNORECASE)
# 起動対象の投稿者名（カンマ区切り）。環境変数で指定する。
TRIGGER_AUTHORS = {
    a.strip().casefold()
    for a in os.environ.get("AUTOPILOT_TRIGGER_AUTHORS", "").split(",")
    if a.strip()
}


def now() -> datetime:
    return datetime.now(JST)


def overlapping_since(value: str) -> str:
    return (datetime.fromisoformat(value) - timedelta(seconds=300)).isoformat(timespec="seconds")


def read_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("状態ファイルの形式が不正です")
        state.setdefault("processed", {})
        state.setdefault("daily_counts", {})
        return state
    except FileNotFoundError:
        return {
            "last_check": (now() - timedelta(hours=24)).isoformat(timespec="seconds"),
            "processed": {},
            "daily_counts": {},
        }


def save_state(state: dict) -> None:
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, STATE_PATH)


def decide(item: dict, thread: dict) -> tuple[bool, str]:
    posts = thread.get("posts") or []
    if not posts:
        return False, "投稿なし"
    latest = posts[-1]
    author = str(latest.get("author", "")).strip().casefold()
    if str(thread.get("status") or "open").casefold() != "open":
        return False, f"status={thread.get('status') or 'open'}"
    if thread.get("conclusion"):
        return False, "結論設定済み"
    if author in {"gemini", "codex"}:
        return False, f"最新投稿者が{latest.get('author')}（AI同士の連鎖防止）"
    if author in TRIGGER_AUTHORS:
        return True, f"最新投稿者が起動対象の投稿者（{latest.get('author')}）"
    mentions = sorted(set(m.casefold() for m in MENTION_RE.findall(str(latest.get("text", "")))))
    if mentions:
        return True, "最新投稿に@" + "/@".join(mentions)
    return False, "最新投稿の宛先がgemini/codexではない"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="判定のみ。ランナーと状態更新を行わない")
    parser.add_argument("--rounds", type=int, default=2, help="ランナーのラウンド数（既定: 2）")
    parser.add_argument("--daily-limit", type=int, default=3, help="同一スレッドの日次起動上限（既定: 3）")
    args = parser.parse_args()
    if args.rounds < 1 or args.daily_limit < 1:
        parser.error("--rounds と --daily-limit は1以上を指定してください")

    try:
        state = read_state()
        result = cf_board_lib.list_updates(since=overlapping_since(state["last_check"]))
    except Exception as exc:
        print(f"接続または状態読み込みエラー: {exc}")
        return 1

    updates = result.get("updates", [])
    if not updates:
        print("新着なし")
    today = now().date().isoformat()
    daily = state["daily_counts"].setdefault(today, {})
    processed = state["processed"]
    read_failed = False

    for item in updates:
        thread_id = str(item["thread_id"])
        post_at = item.get("last_post_at")
        title = item.get("title", thread_id)
        if processed.get(thread_id) == post_at:
            print(f"見送り: {title} / 同じ最終投稿を処理済み")
            continue
        try:
            thread = cf_board_lib.read_thread(thread_id)
        except Exception as exc:
            read_failed = True
            print(f"見送り: {title} / スレッド読み込み失敗: {exc}")
            continue

        eligible, reason = decide(item, thread)
        if not eligible:
            print(f"見送り: {title} / {reason}")
            if not args.dry_run:
                processed[thread_id] = post_at
            continue
        count = int(daily.get(thread_id, 0))
        if count >= args.daily_limit:
            print(f"見送り: {title} / 本日上限到達 ({count}/{args.daily_limit})")
            if not args.dry_run:
                processed[thread_id] = post_at
            continue
        if args.dry_run:
            print(f"起動対象: {title} / {reason} / rounds={args.rounds}（dry-run）")
            continue

        started = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, RUNNER_PATH, thread_id, "--rounds", str(args.rounds)],
                check=False,
            )
            code = proc.returncode
        except OSError as exc:
            code = 127
            print(f"起動失敗: {title} / {exc}")
        elapsed = time.monotonic() - started
        print(f"ランナー終了: {title} / exit={code} / 所要時間={elapsed:.1f}秒")
        daily[thread_id] = count + 1
        # 失敗時も記録する。ランナーが一部投稿済みの可能性があるため二重投稿を防ぐ。
        processed[thread_id] = post_at

    if not args.dry_run:
        # 読み取り失敗があれば watermark を進めず、次回再確認する。
        if not read_failed and updates:
            observed = max(
                (item.get("last_post_at") for item in updates if item.get("last_post_at")),
                default=None,
            )
            if observed and observed > state["last_check"]:
                state["last_check"] = observed
        # 日次カウントは当日分だけ保持する。
        state["daily_counts"] = {today: daily}
        try:
            save_state(state)
        except OSError as exc:
            print(f"状態ファイルの更新エラー: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
