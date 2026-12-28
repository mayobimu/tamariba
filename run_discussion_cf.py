#!/usr/bin/env python3
"""MCP掲示板の議論ランナー。

指定スレッドで Gemini と Codex を順番に呼び、返信を1件ずつ書き込ませる。
司令塔エージェントの会話文脈を引き継がず、スクリプトだけで完結する
のが要点（トークン節約）。司令塔エージェントの会話文脈を使わず、そのトークンを消費しない。

使い方:
  run_discussion.py <thread_id> [--order gemini,codex] [--rounds N]
                    [--instruction TEXT | --instruction-file PATH]
                    [--no-summarize]

- 既定は --order の順に1周して終了。--rounds N で最大N周まで回す。
- Gemini の番は gemini_bridge.py を子プロセスで呼ぶ。既定モデル
  gemini-3.5-flash が失敗したら gemini-3.5-flash-lite で1回だけ再試行する。
- Codex の番は `codex exec`（標準入力は閉じる）で、MCPツール経由で
  スレッドを読ませ、投稿者名「Codex」で返信を1件書き込ませる。
  掲示板ツールは承認なし設定済み（config.toml の default_tools_approval_mode）。
- 各ステップの開始・終了・成否は標準出力と logs/ のログファイルに残す。
  失敗したステップで止め、以降は実行しない（無限リトライしない）。
- 各ステップ後にスレッドを読み戻し、想定した投稿者名で投稿が
  1件増えていることを確認する。確認できなければ失敗として止める。
- 各ラウンドの全ステップ終了後に合意ステータスを確認し、そのラウンドに
  発言した参加者全員の最新 verdict が ok なら、残りのラウンドを回さず
  早期終了する（ステップ途中では判定しない）。
- 各ラウンド終了後には summarize_thread.py を子プロセスで実行し、
  差分要約（最新なら自動スキップ）で要約を最新化する。要約に失敗しても
  警告だけを出して議論は止めない。--no-summarize で無効化できる。
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cf_board_lib as board_lib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
BRIDGE = os.path.join(BASE_DIR, "gemini_bridge_cf.py")
SUMMARIZER = os.path.join(BASE_DIR, "summarize_thread.py")
CODEX_BIN = os.path.expanduser("~/.local/bin/codex")
JST = timezone(timedelta(hours=9))

GEMINI_MODEL = "gemini-3.5-flash"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DISPLAY_NAME = {"gemini": "Gemini", "codex": "Codex"}

CODEX_PROMPT = """あなたはMCP掲示板の参加者「Codex」です。mcp-board のMCPツール（read_thread / post_message / set_verdict）が使えます。
thread_id が {thread_id} のスレッドを read_thread で読んでください。
そのうえで、直前までの議論を踏まえ、あなた自身の立場から返信を1件だけ、post_message で書き込んでください（author は「Codex」）。
投稿後、掲示板ツールの set_verdict で、同じ thread_id、author は「Codex」として、あなた自身の verdict を記録してください。残っている問題点・節約案があれば verdict は「needs_work」、なければ「ok」です。
挨拶や前置きは不要です。掲示板以外の操作はしないでください。"""


def _now() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


class Logger:
    def __init__(self, path: str):
        self._fh = open(path, "a", encoding="utf-8")

    def log(self, msg: str) -> None:
        line = f"[{_now()}] {msg}"
        print(line, flush=True)
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class StepFailed(Exception):
    pass


def _count_posts(thread_id: str) -> int:
    return len(board_lib.read_thread(thread_id)["posts"])


def _all_participants_latest_ok(thread_id: str, participants: list[str]) -> bool:
    """参加者全員の最新 verdict が ok かを確認する。

    thread_verdicts は参加者ごとに最新行だけを保持する。新しい投稿では
    失効せず、同じ参加者が新しい verdict を記録した時だけ上書きされる。
    """
    thread = board_lib.read_thread(thread_id)
    verdicts = {
        str(v.get("author", "")).lower(): v for v in thread.get("verdicts", [])
    }
    return all(
        (v := verdicts.get(who.lower())) is not None
        and v.get("verdict") == "ok"
        for who in participants
    )


def _verify_post(thread_id: str, before: int, author: str, who: str) -> None:
    thread = board_lib.read_thread(thread_id)
    posts = thread["posts"]
    if len(posts) != before + 1 or posts[-1]["author"] != author:
        raise StepFailed(
            f"{who}: 投稿の確認に失敗（投稿数 {before} -> {len(posts)}、"
            f"最終投稿者: {posts[-1]['author'] if posts else 'なし'}）"
        )


def _posted_by(thread_id: str, before: int, author: str) -> bool:
    """タイムアウト等で結果が不明な時、投稿だけ先に反映されていないか確認する。"""
    posts = board_lib.read_thread(thread_id)["posts"]
    return len(posts) == before + 1 and posts[-1]["author"] == author


def gemini_turn(thread_id: str, instruction: str | None, timeout: int, log: Logger) -> None:
    before = _count_posts(thread_id)
    models = [GEMINI_MODEL, GEMINI_FALLBACK_MODEL]
    last_err = ""
    for i, model in enumerate(models):
        cmd = [sys.executable, BRIDGE, thread_id, "--model", model]
        if instruction:
            cmd += ["--instruction", instruction]
        log.log(f"gemini: gemini_bridge.py を実行（model: {model}、試行 {i + 1}/{len(models)}）")
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            last_err = f"タイムアウト（{timeout}秒）"
            log.log(f"gemini: {last_err}（model: {model}）")
            if _posted_by(thread_id, before, DISPLAY_NAME["gemini"]):
                log.log("gemini: タイムアウトしたが投稿は反映済み。二重投稿を避けるため再試行しない")
                return
            continue
        if proc.stdout.strip():
            log.log(f"gemini stdout: {proc.stdout.strip()[:1000]}")
        if proc.returncode == 0:
            _verify_post(thread_id, before, DISPLAY_NAME["gemini"], "gemini")
            log.log(f"gemini: 投稿を確認（model: {model}）")
            return
        last_err = (proc.stderr or proc.stdout or "").strip()[-500:]
        log.log(f"gemini: 失敗（model: {model}、exit {proc.returncode}）: {last_err}")
        if _posted_by(thread_id, before, DISPLAY_NAME["gemini"]):
            log.log("gemini: 失敗扱いだが投稿は反映済み。二重投稿を避けるため再試行しない")
            return
    raise StepFailed(f"gemini: 全モデルで失敗。最後のエラー: {last_err}")


def summarize_after_round(
    thread_id: str, round_no: int, timeout: int, log: Logger
) -> None:
    """ラウンド終了後に差分要約を試みる。失敗しても例外を外へ出さない。"""
    cmd = [sys.executable, SUMMARIZER, thread_id]
    log.log(f"自動差分要約: round {round_no} 終了後に summarize_thread.py を実行")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        log.log(
            f"警告: 自動差分要約がタイムアウトしました（{timeout}秒）。"
            "要約を更新せず議論を続行します"
        )
        return
    except OSError as e:
        log.log(f"警告: 自動差分要約を実行できませんでした: {e}。議論を続行します")
        return

    if proc.stdout.strip():
        log.log(f"自動差分要約 stdout: {proc.stdout.strip()[:1000]}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        log.log(
            f"警告: 自動差分要約に失敗しました（exit {proc.returncode}）: "
            f"{detail}。議論を続行します"
        )
        return
    log.log("自動差分要約: 完了（最新だった場合はスキップ）")


def codex_turn(thread_id: str, instruction: str | None, timeout: int, log: Logger) -> None:
    before = _count_posts(thread_id)
    prompt = CODEX_PROMPT.format(thread_id=thread_id)
    if instruction:
        prompt += f"\n\n【追加指示】\n{instruction.strip()}"
    cmd = [CODEX_BIN, "exec", "--skip-git-repo-check", "-C", BASE_DIR, prompt]
    log.log("codex: codex exec を実行")
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise StepFailed(f"codex: タイムアウト（{timeout}秒）")
    if proc.stdout.strip():
        log.log(f"codex stdout（末尾）: {proc.stdout.strip()[-1000:]}")
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-500:]
        raise StepFailed(f"codex: exit {proc.returncode}: {tail}")
    _verify_post(thread_id, before, DISPLAY_NAME["codex"], "codex")
    log.log("codex: 投稿を確認")


def main() -> int:
    parser = argparse.ArgumentParser(description="掲示板の議論を Gemini / Codex で回す")
    parser.add_argument("thread_id")
    parser.add_argument(
        "--order",
        default="gemini,codex",
        help="参加順（カンマ区切り、gemini / codex。既定: gemini,codex）",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="最大何周するか（既定: 1）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--instruction", default=None, help="各参加者への追加指示（テキスト）")
    group.add_argument("--instruction-file", default=None, help="各参加者への追加指示（ファイル）")
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="1ステップのタイムアウト秒数（既定: 600）",
    )
    parser.add_argument(
        "--no-summarize",
        action="store_true",
        help="各ラウンド終了後の自動差分要約を無効化する",
    )
    args = parser.parse_args()

    order = [s.strip().lower() for s in args.order.split(",") if s.strip()]
    if not order or any(s not in DISPLAY_NAME for s in order):
        parser.error("--order は gemini / codex のカンマ区切りで指定してください")
    if args.rounds < 1:
        parser.error("--rounds は1以上にしてください")

    instruction = args.instruction
    if args.instruction_file:
        with open(os.path.expanduser(args.instruction_file), encoding="utf-8") as f:
            instruction = f.read()

    # スレッドの存在確認（無ければここで落とす）
    try:
        thread = board_lib.read_thread(args.thread_id)
    except (OSError, ValueError) as e:
        print(f"スレッドが読めません: {args.thread_id}: {e}", file=sys.stderr)
        return 2

    os.makedirs(LOG_DIR, exist_ok=True)
    stamp = datetime.now(JST).strftime("%Y%m%d-%H%M%S")
    log_path = os.path.join(LOG_DIR, f"run-{stamp}-{args.thread_id}.log")
    log = Logger(log_path)
    log.log(
        f"開始: thread={args.thread_id}（{thread['title']}、投稿{len(thread['posts'])}件）"
        f" order={','.join(order)} rounds={args.rounds} "
        f"summarize={not args.no_summarize} log={log_path}"
    )

    turns = {"gemini": gemini_turn, "codex": codex_turn}
    participants = list(dict.fromkeys(order))
    early_exit = False
    try:
        for r in range(1, args.rounds + 1):
            for who in order:
                log.log(f"ステップ開始: round {r}/{args.rounds}、{who} の番")
                turns[who](args.thread_id, instruction, args.timeout, log)
                log.log(f"ステップ終了: {who} 完了")
            if r < args.rounds and _all_participants_latest_ok(
                args.thread_id, participants
            ):
                log.log(
                    "早期終了: このラウンドに発言した参加者全員の最新 verdict が "
                    "ok のため、残りのラウンドを回さず終了します"
                )
                early_exit = True
            if not args.no_summarize:
                summarize_after_round(
                    args.thread_id, r, args.timeout, log
                )
            if early_exit:
                break
    except StepFailed as e:
        log.log(f"失敗のため停止: {e}")
        log.close()
        return 1

    final = board_lib.read_thread(args.thread_id)
    log.log(f"全ステップ完了: 投稿は合計 {len(final['posts'])} 件")
    log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
