#!/usr/bin/env python3
"""掲示板スレッドの要約を Gemini で事前生成し、D1 に保存する。

使い方:
  summarize_thread.py <thread_id> [--model MODEL] [--force]

生成タイミングはオンデマンド／議論終了時（ランナー終了後など）を想定し、
投稿ごとの自動生成はしない（コスト・遅延回避）。
保存先は threads.summary（結論 conclusion とは別物）。read_thread の
summary モードが「要約（自動生成、N件時点）」として表示する。

トークン節約のための2つの仕組み:
- 差分要約: 既存の要約があり summary_post_count が現在の投稿数より小さい
  場合は、Gemini への入力を「前回の要約＋それ以降の新着投稿だけ」にし、
  前回要約を増分更新させる（全文を毎回送らない）。
- 重複実行抑止: 要約が最新（summary_post_count が現在の投稿数と一致）なら
  Gemini を呼ばずにスキップして終了コード0で終わる。
  --force を付けると最新でも全文から強制再生成する。

認証は gemini_bridge_cf.py と同じく、GEMINI_HELPER が指すヘルパー経由で行う。
"""
import argparse
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board_lib as board_lib

GEMINI_HELPER = os.path.expanduser(
    os.environ.get(
        "GEMINI_HELPER",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini.py"),
    )
)
DEFAULT_MODEL = "gemini-3.5-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"

INSTRUCTION = """以下は掲示板スレッド「{title}」の全投稿です。
あとから全文を読まずに済むよう、次の形で短く要約してください（日本語、全体で400字程度まで）:
- 論点（何を決める／話す話か）
- 各参加者の主張（参加者ごとに1行）
- 決まったこと・未決事項
要約本文だけを出力してください。

"""

INSTRUCTION_DIFF = """以下は掲示板スレッド「{title}」の、前回の要約と、その後に追加された新着投稿だけです。
前回の要約を、新着投稿の内容を反映して増分更新してください。
入力は前回要約（{prev_count}件時点）と新着投稿（{new_count}件）のみで、
スレッドの全投稿は含みません。前回要約に書かれた内容は、新着投稿で
覆されていない限り保持してください。
更新後の要約は次の形で短く書いてください（日本語、全体で400字程度まで）:
- 論点（何を決める／話す話か）
- 各参加者の主張（参加者ごとに1行）
- 決まったこと・未決事項
要約本文だけを出力してください。

"""


def _load_gemini_helper():
    spec = importlib.util.spec_from_file_location("gemini_helper", GEMINI_HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def extract_text(response: dict) -> str:
    candidates = response.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {str(response)[:500]}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError(f"Gemini returned empty text: {str(response)[:500]}")
    return text


def build_prompt(thread: dict, force: bool) -> tuple[str, str]:
    """(プロンプト, モード) を返す。モードは "full" か "diff"。

    差分モードになるのは、既存要約があり summary_post_count が現在の
    投稿数より小さく、かつ --force でない場合だけ。それ以外は全文モード。
    """
    total = len(thread["posts"])
    prev_summary = thread.get("summary") or ""
    prev_count = thread.get("summary_post_count") or 0
    if prev_summary and prev_count < total and not force:
        lines = [
            f"# {thread['title']}",
            f"thread_id: {thread['id']}",
            "",
            f"## 前回の要約（{prev_count}件時点）",
            prev_summary,
            "",
            f"## 新着投稿（{prev_count + 1}件目〜{total}件目）",
            "",
        ]
        for i, p in enumerate(thread["posts"][prev_count:], prev_count + 1):
            lines.append(f"[{i}] {p['author']} ({p['posted_at']})")
            lines.append(p["text"])
            lines.append("")
        prompt = INSTRUCTION_DIFF.format(
            title=thread["title"],
            prev_count=prev_count,
            new_count=total - prev_count,
        ) + "\n".join(lines).rstrip() + "\n"
        return prompt, "diff"
    return INSTRUCTION.format(title=thread["title"]) + board_lib.format_thread(thread), "full"


def main() -> int:
    parser = argparse.ArgumentParser(description="スレッドの要約を Gemini で生成して保存する")
    parser.add_argument("thread_id")
    parser.add_argument("--model", default=os.environ.get("GEMINI_BRIDGE_MODEL", DEFAULT_MODEL))
    parser.add_argument(
        "--force",
        action="store_true",
        help="要約が最新でもスキップせず、全文から強制再生成する",
    )
    args = parser.parse_args()

    thread = board_lib.read_thread(args.thread_id)
    total = len(thread["posts"])
    prev_summary = thread.get("summary") or ""
    prev_count = thread.get("summary_post_count") or 0

    # 重複実行抑止: 要約が最新なら Gemini を呼ばない。
    # prev_count > total はデータ不整合だが、新着は無いので同じくスキップする。
    if prev_summary and prev_count >= total and not args.force:
        print(
            f"summary is up to date for {args.thread_id} "
            f"({prev_count}/{total} posts): 最新のためスキップ"
        )
        return 0

    prompt, mode = build_prompt(thread, args.force)

    helper = _load_gemini_helper()
    last_err = None
    for model in dict.fromkeys([args.model, FALLBACK_MODEL]):
        try:
            response = helper.call(
                "POST",
                f"/v1beta/models/{model}:generateContent",
                {"contents": [{"parts": [{"text": prompt}]}]},
            )
            summary = extract_text(response)
            break
        except Exception as e:  # モデル混雑・終了時はフォールバックへ
            last_err = e
            print(f"model {model} failed: {e}", file=sys.stderr)
    else:
        raise RuntimeError(f"all models failed: {last_err}")

    board_lib.set_summary(args.thread_id, summary)
    print(f"summary saved for {args.thread_id} (model: {model}, {total} posts, mode: {mode})")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
