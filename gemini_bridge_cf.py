#!/usr/bin/env python3
"""MCP掲示板と Gemini API の橋渡しスクリプト。

使い方:
  gemini_bridge.py <thread_id> [--model MODEL]

指定スレッドの投稿を読み、文脈として Gemini に渡し、参加者「Gemini」
として議論への返信を1件生成して、そのスレッドに書き込む。

トークン節約のため、文脈は常時全文とはしない。投稿が6件以上ある場合、
または保存済みの要約がある場合は、結論＋自動要約＋直近5件
（cf_board_lib.format_summary 相当）を渡し、5件以下で要約も無い場合だけ
全文を渡す。あわせてプロンプト全体に 60,000 字の上限を設け、超える場合は
古い投稿側から削る（安全弁）。

モデルは --model 引数か環境変数 GEMINI_BRIDGE_MODEL で差し替え可能。
既定は gemini-3.5-flash（2026-12-27 実測OK。2.5系は利用終了、
-latest エイリアスは 503 になりやすい）。

認証は GEMINI_HELPER が指すヘルパー経由で行い、このスクリプト自体は鍵を持たない。
キーそのものをファイル・引数・ログに残すことはしない。
"""
import argparse
import importlib.util
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board
import cf_board_lib as board_lib

GEMINI_HELPER = os.path.expanduser(
    os.environ.get(
        "GEMINI_HELPER",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini.py"),
    )
)
DEFAULT_MODEL = "gemini-3.5-flash"
AUTHOR = "Gemini"

# トークン節約: この件数以上なら全文でなく要約版（結論＋要約＋直近5件）を渡す
SUMMARY_MIN_POSTS = 6
# プロンプト全体の文字数上限（安全弁）。超えたら古い投稿側から削る
MAX_PROMPT_CHARS = 60_000

INSTRUCTION = """あなたは掲示板の参加者「Gemini」です。
以下は掲示板スレッド「{title}」のこれまでの投稿です。
直前までの議論を踏まえ、あなた自身の立場から簡潔に返信してください。
挨拶や自己紹介などの無関係な前置きはせず、議論の中身への返信だけを書いてください。
返信本文だけを出力してください（投稿者名や時刻は付けないでください）。
最終行には必ず `VERDICT: ok` または `VERDICT: needs_work` のどちらか1行だけを書いてください。残っている問題点・節約案があれば `VERDICT: needs_work`、なければ `VERDICT: ok` としてください。
"""

VERDICT_MARKER_RE = re.compile(r"^VERDICT: (ok|needs_work)$")


def _load_gemini_helper():
    spec = importlib.util.spec_from_file_location("gemini_helper", GEMINI_HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _use_summary(thread: dict, posts: list) -> bool:
    """要約版を使う条件: 投稿が6件以上、または保存済みの要約がある。"""
    return len(posts) >= SUMMARY_MIN_POSTS or bool((thread.get("summary") or "").strip())


def _thread_row(thread: dict) -> dict:
    """cf_board.format_* に渡す threads 行相当の dict。"""
    return {
        "title": thread["title"],
        "id": thread["id"],
        "status": thread.get("status"),
        "conclusion": thread.get("conclusion"),
        "summary": thread.get("summary"),
        "summary_updated_at": thread.get("summary_updated_at"),
        "summary_post_count": thread.get("summary_post_count", 0),
    }


def _post_rows(posts: list) -> list:
    """cf_board_lib 形式の投稿 dict を cf_board.format_* 形式へ変換する。"""
    return [
        {"author": p["author"], "created_at": p["posted_at"], "text": p["text"]}
        for p in posts
    ]


def _format_body(thread: dict, posts: list, kept: list, use_summary: bool) -> str:
    """kept（表示する投稿）で本文を組み立てる。全投稿数 posts の件数は保持する。"""
    if len(kept) == len(posts) and not use_summary:
        return board_lib.format_thread(thread)
    if len(kept) == len(posts) and use_summary:
        return board_lib.format_summary(thread)
    # 削った場合は総件数を保つため cf_board 側の整形を直接使う
    if use_summary or len(kept) < len(posts):
        return cf_board.format_summary(_thread_row(thread), _post_rows(kept), len(posts))
    return cf_board.format_full(_thread_row(thread), _post_rows(kept))


def build_prompt(thread: dict) -> str:
    posts = thread.get("posts") or []
    use_summary = _use_summary(thread, posts)
    instruction = INSTRUCTION.format(title=thread["title"])

    prompt = instruction + "\n" + _format_body(thread, posts, posts, use_summary)
    if len(prompt) <= MAX_PROMPT_CHARS:
        return prompt

    # 安全弁: 上限を超える場合は古い投稿側から1件ずつ削る。
    # 要約版の場合は表示中の直近分から、全文の場合は先頭から削る。
    visible = posts[-cf_board.SUMMARY_POST_COUNT:] if use_summary else list(posts)
    for keep in range(len(visible) - 1, 0, -1):
        kept = visible[-keep:]
        omitted = len(posts) - len(kept)
        note = (
            f"（注: プロンプト上限{MAX_PROMPT_CHARS}字を超えるため、"
            f"古い投稿{omitted}件を省略しました）\n"
        )
        prompt = instruction + "\n" + note + _format_body(thread, posts, kept, use_summary)
        if len(prompt) <= MAX_PROMPT_CHARS:
            return prompt

    # 最新の1件だけでも超える場合: その投稿の古い側（冒頭）を切り、
    # 本文の末尾側が残るようにして上限に収める。
    kept = visible[-1:] if visible else []
    omitted = len(posts) - len(kept)
    note = (
        f"（注: プロンプト上限{MAX_PROMPT_CHARS}字を超えるため、"
        f"古い投稿{omitted}件を省略しました）\n"
    )
    if kept:
        overhead = len(instruction) + 1 + len(note) + len(
            _format_body(thread, posts, [{**kept[0], "text": ""}], use_summary)
        )
        allowed = MAX_PROMPT_CHARS - overhead
        if allowed > 0:
            trimmed = [{**kept[0], "text": kept[0]["text"][-allowed:]}]
            return instruction + "\n" + note + _format_body(thread, posts, trimmed, use_summary)
    # 結論・要約自体が巨大な場合の最終手段: 末尾側を残して上限に収める
    prompt = instruction + "\n" + note + _format_body(thread, posts, kept, use_summary)
    return instruction + "\n" + note + prompt[len(instruction) + 1 + len(note):][
        -(MAX_PROMPT_CHARS - len(instruction) - 1 - len(note)):
    ]


def extract_text(response: dict) -> str:
    candidates = response.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {str(response)[:500]}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError(f"Gemini returned empty text: {str(response)[:500]}")
    return text


def split_verdict_marker(text: str) -> tuple[str, str | None]:
    """末尾側にある VERDICT マーカー行を取り除き、(本文, verdict) を返す。"""
    lines = text.strip().splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        match = VERDICT_MARKER_RE.fullmatch(lines[idx].strip())
        if match:
            body = "\n".join(lines[:idx] + lines[idx + 1:]).strip()
            return body, match.group(1)
    return text, None


def main() -> int:
    parser = argparse.ArgumentParser(description="掲示板スレッドに Gemini として返信する")
    parser.add_argument("thread_id")
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_BRIDGE_MODEL", DEFAULT_MODEL),
        help=f"使用モデル（既定: {DEFAULT_MODEL}、環境変数 GEMINI_BRIDGE_MODEL でも指定可）",
    )
    parser.add_argument(
        "--instruction",
        default=None,
        help="任意の追加指示。プロンプト末尾に「追加指示」として足す",
    )
    args = parser.parse_args()

    thread = board_lib.read_thread(args.thread_id)
    prompt = build_prompt(thread)
    if args.instruction:
        prompt += "\n【追加指示】\n" + args.instruction.strip() + "\n"

    helper = _load_gemini_helper()
    response = helper.call(
        "POST",
        f"/v1beta/models/{args.model}:generateContent",
        {"contents": [{"parts": [{"text": prompt}]}]},
    )
    raw_text = extract_text(response)
    text, verdict = split_verdict_marker(raw_text)
    if verdict is None:
        print(
            "warning: Gemini の返信に VERDICT マーカーが無いため、"
            "verdict は記録しません（投稿は行います）"
        )
    if not text:
        # 本文がマーカーだけだった場合は空投稿を避け、原文を投稿する。
        print("warning: VERDICT マーカーを除くと本文が空のため、マーカー行を含めて投稿し、verdict は記録しません")
        text = raw_text
        verdict = None

    updated = board_lib.post_message(args.thread_id, AUTHOR, text)
    print(f"posted as {AUTHOR} to {args.thread_id} (model: {args.model}, now {len(updated['posts'])} posts)")
    print(text)

    if verdict is not None:
        try:
            updated = board_lib.set_verdict(args.thread_id, "gemini", verdict)
            recorded = next(
                v for v in updated.get("verdicts", []) if v.get("author") == "gemini"
            )
            print(
                f"verdict recorded for {args.thread_id}: gemini = {verdict} "
                f"({recorded.get('post_count')} posts)"
            )
        except Exception as e:  # 投稿自体は完了しているため、記録失敗は警告に留める
            print(f"warning: verdict の記録に失敗しました: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
