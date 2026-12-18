"""
Claude Code のセッション終了時に、その回の作業内容を要約して
Obsidian Vault の logs/ へ自動保存する。SessionEnd フックから呼ばれる。

「保存して」と言い忘れるとVaultに何も残らない、という問題を構造的に潰すための仕組み。

stdin から Claude Code のフック入力JSONを受け取る:
  { "session_id": "...", "transcript_path": "...", "cwd": "...", "reason": "..." }

設計上の約束:
- 絶対に落ちない。何があっても exit 0（セッション終了を妨げない）
- 短いセッションは保存しない（ノイズを増やさない）
- 同じセッションを二重に保存しない
- 失敗は output/session-to-obsidian.log に残す（黙って死なない）

手動実行（デバッグ用）:
  echo '{"transcript_path":"...","cwd":"..."}' | python session_to_obsidian.py
  python session_to_obsidian.py --last        # 直近のセッションを対象にする
"""

import sys
import io
import os
import re
import json
import time
import argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vault_config import VAULT, vault_problem  # 場所は x-briefing/.env の OBSIDIAN_VAULT_PATH
LOGS = VAULT / "logs"
SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)
LOG_FILE = OUTPUT_DIR / "session-to-obsidian.log"
SEEN_FILE = SCRIPT_DIR / "session_seen.json"

JST = timezone(timedelta(hours=9))
MODEL = "claude-sonnet-5"

# これ未満のやり取りしかないセッションは記録しない（挨拶や一問一答を貯めない）
MIN_USER_TURNS = 3
MIN_CHARS = 800
# 1発言あたり / 全体の投入上限（文字数）
PER_MSG_CHARS = 2500
TOTAL_CHARS = 100_000


def log(msg: str):
    line = f"{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line)


# ── 重複防止 ──────────────────────────────────────
def load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def mark_seen(session_id: str, note: str):
    seen = load_seen()
    seen[session_id] = {"note": note, "at": datetime.now(JST).isoformat()}
    # 増えすぎないよう直近300件だけ残す
    if len(seen) > 300:
        for k in sorted(seen, key=lambda k: seen[k].get("at", ""))[: len(seen) - 300]:
            seen.pop(k, None)
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")


# ── トランスクリプトの読み取り ─────────────────────
def blocks_to_text(content, keep_tool_result: bool = False) -> str:
    """message.content（文字列 or ブロック配列）から人が読む文字列を取り出す。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out = []
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            out.append(b.get("text", ""))
        elif t == "tool_use":
            out.append(f"[ツール: {b.get('name')}]")
        elif t == "tool_result" and keep_tool_result:
            out.append("[ツール結果]")
    return "\n".join(x for x in out if x)


def read_transcript(path: Path):
    """(ユーザー発言数, 会話テキスト, 開始時刻, cwd) を返す。"""
    turns, user_turns = [], 0
    started, cwd = None, None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        log(f"  トランスクリプトを読めません: {e}")
        return 0, "", None, None

    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("isSidechain"):      # サブエージェントの内部会話は除く
            continue
        if started is None and d.get("timestamp"):
            started = d["timestamp"]
        if cwd is None and d.get("cwd"):
            cwd = d["cwd"]

        t = d.get("type")
        msg = d.get("message") or {}
        if t == "user":
            # ツール結果だけの user エントリは「発言」ではないので数えない
            text = blocks_to_text(msg.get("content"))
            if text.strip():
                user_turns += 1
                turns.append(("あなた", text[:PER_MSG_CHARS]))
        elif t == "assistant":
            text = blocks_to_text(msg.get("content"))
            if text.strip():
                turns.append(("Claude", text[:PER_MSG_CHARS]))

    body, used = [], 0
    for who, text in turns:
        piece = f"\n【{who}】\n{text}"
        if used + len(piece) > TOTAL_CHARS:
            break
        body.append(piece)
        used += len(piece)
    return user_turns, "".join(body), started, cwd


# ── 要約 ──────────────────────────────────────────
PROMPT = """以下は Claude Code のセッションの記録です。作業ログとして Obsidian に残します。

===記録ここから===
{convo}
===ここまで===

次のJSONだけを返してください。説明や前置きは一切不要です。

{{
  "title": "20〜30文字程度。何をしたセッションか一目で分かる日本語。ファイル名になるので / \\\\ : * ? \\" < > | は使わない",
  "body": "Markdown本文"
}}

body には以下の見出しを、該当するものだけ書いてください:

## やったこと
箇条書き。成果物のファイルパスやコマンドは具体的に書く。

## 決まったこと
後から覆さないための判断と、その理由。「なぜそうしたか」が復元できる形で。

## つまずき
エラー・勘違い・手戻りと、その原因。同じ穴に落ちないために。

## 次にやること
未完了のタスク。無ければ見出しごと省略。

厳守事項:
- 記録に書かれていないことは書かない。推測で補わない。
- 雑談や挨拶だけで実作業が無いセッションなら、title を "SKIP" にして body は空にする。
"""


def summarize(convo: str) -> dict:
    from dotenv import load_dotenv
    load_dotenv(SCRIPT_DIR.parent / "x-briefing" / ".env")
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        log("  ANTHROPIC_API_KEY が無いので要約できません")
        return {}
    import anthropic
    r = anthropic.Anthropic(api_key=key).messages.create(
        model=MODEL,
        max_tokens=4000,
        messages=[{"role": "user", "content": PROMPT.format(convo=convo)}],
    )
    # thinking ブロックが混ざるので text だけ拾う
    raw = "\n".join(
        b.text for b in r.content if getattr(b, "type", None) == "text"
    ).strip()
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        log("  要約からJSONを取り出せませんでした")
        return {}
    try:
        return json.loads(m.group())
    except json.JSONDecodeError as e:
        log(f"  要約JSONの解析に失敗: {e}")
        return {}


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]', "", s).strip()
    s = re.sub(r"\s+", "_", s)
    return s[:60] or "作業ログ"


# ── メイン ────────────────────────────────────────
def resolve_input(args):
    """フック入力、または --last から対象トランスクリプトを決める。"""
    if args.last:
        root = Path.home() / ".claude" / "projects"
        files = sorted(root.rglob("*.jsonl"), key=lambda p: -p.stat().st_mtime)
        return (files[0], files[0].stem) if files else (None, None)

    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    try:
        d = json.loads(raw) if raw.strip() else {}
    except Exception:
        d = {}
    sid = d.get("session_id") or d.get("sessionId") or ""
    tp = d.get("transcript_path") or d.get("transcriptPath")
    if tp and Path(tp).exists():
        return Path(tp), sid or Path(tp).stem
    # transcript_path が来なかった場合は session_id から探す
    if sid:
        root = Path.home() / ".claude" / "projects"
        for p in root.rglob(f"{sid}.jsonl"):
            return p, sid
    return None, sid


QUEUE_FILE = SCRIPT_DIR / "session_queue.jsonl"
# drain が「今回分」として確保したキュー。処理中にフックが書き足す行は QUEUE_FILE に入る。
PROCESSING_FILE = SCRIPT_DIR / "session_queue.processing.jsonl"
# 何度やっても失敗するエントリの置き場（手で原因を見る用）
FAILED_FILE = SCRIPT_DIR / "session_failed_queue.jsonl"
MAX_ATTEMPTS = 3


def enqueue():
    """
    SessionEnd フックから呼ばれる経路。要約は15秒ほどかかるので、ここでは
    受け取ったJSONを書き捨てるだけにして即座に返す（セッション終了を待たせない）。
    実際の要約は毎晩 --drain でまとめて行う。
    """
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    try:
        d = json.loads(raw) if raw.strip() else {}
    except Exception:
        return
    if not (d.get("session_id") or d.get("transcript_path")):
        return
    d["_queued_at"] = datetime.now(JST).isoformat()
    with open(QUEUE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(d, ensure_ascii=False) + "\n")


def _append_lines(path: Path, entries: list):
    if not entries:
        return
    with open(path, "a", encoding="utf-8") as f:
        for d in entries:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")


def _claim_batch() -> bool:
    """QUEUE_FILE を PROCESSING_FILE へ rename して今回分を確保する。確保できたら True。

    Windows ではフックが書き込み中のファイルは rename できないので、少し待って数回試す。
    """
    for i in range(5):
        if not QUEUE_FILE.exists():
            return False
        try:
            os.replace(QUEUE_FILE, PROCESSING_FILE)
            return True
        except PermissionError:
            time.sleep(1 + i)
    log("  ⚠ キューを確保できませんでした（書き込み中のまま）。次回に回します。")
    return False


def _read_entries(path: Path) -> list:
    """キューファイルを読む。同じセッションの重複エントリは最後の1件だけ残す。"""
    entries, order, broken = {}, [], 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except Exception:
            broken += 1
            continue
        if not isinstance(d, dict):
            broken += 1
            continue
        key = d.get("session_id") or d.get("sessionId") or d.get("transcript_path") or line
        if key in entries:
            order.remove(key)
        entries[key] = d
        order.append(key)
    if broken:
        log(f"  ⚠ 読めない行を {broken} 行捨てました（{path.name}）")
    return [entries[k] for k in order]


def _drain_file(path: Path) -> list:
    """path の中身を処理し、[保存, スキップ, やり直し待ち, 断念] の件数を返す。

    成功（保存・スキップ）した行だけを済みにする。失敗した行は試行回数を増やして
    QUEUE_FILE に戻し、MAX_ATTEMPTS 回失敗したものは FAILED_FILE に移す。
    path を消すのは、戻すべき行を書き出したあと（途中で落ちても行は失われない）。
    """
    entries = _read_entries(path)
    saved = skipped = 0
    retry, give_up = [], []
    for d in entries:
        try:
            status = process(d)
            err = "要約が空・形が不正" if status == "failed" else ""
        except Exception as e:
            status, err = "failed", f"{type(e).__name__}: {e}"
            log(f"  ⚠ {err}")
        if status == "saved":
            saved += 1
        elif status == "skipped":
            skipped += 1
        else:
            d["_attempts"] = int(d.get("_attempts", 0)) + 1
            d["_last_error"] = err[:300]
            d["_last_failed_at"] = datetime.now(JST).isoformat()
            sid = (d.get("session_id") or d.get("sessionId") or "?")[:8]
            if d["_attempts"] >= MAX_ATTEMPTS:
                give_up.append(d)
                log(f"  ❌ {sid}: {MAX_ATTEMPTS}回失敗したので {FAILED_FILE.name} に移します（{err[:120]}）")
            else:
                retry.append(d)
                log(f"  ↻ {sid}: 次回やり直します（{d['_attempts']}/{MAX_ATTEMPTS}回目の失敗）")
    _append_lines(QUEUE_FILE, retry)
    _append_lines(FAILED_FILE, give_up)
    path.unlink(missing_ok=True)
    return [saved, skipped, len(retry), len(give_up)]


def drain():
    """キューに溜まったセッションをまとめて要約・保存する。"""
    problem = vault_problem()
    if problem:
        log(f"スキップ（キューは残します）: {problem}")
        return

    totals = [0, 0, 0, 0]
    worked = False

    # 前回が途中で落ちて残った「今回分」を先に片付ける
    if PROCESSING_FILE.exists():
        log("前回の処理途中のキューが残っていたので先に処理します。")
        totals = [a + b for a, b in zip(totals, _drain_file(PROCESSING_FILE))]
        worked = True

    if _claim_batch():
        log(f"キュー処理開始: {PROCESSING_FILE.name}")
        totals = [a + b for a, b in zip(totals, _drain_file(PROCESSING_FILE))]
        worked = True

    if not worked:
        log("キューは空です。")
        return
    saved, skipped, retry, give_up = totals
    log(f"キュー処理完了: {saved} 件保存 / {skipped} 件スキップ / {retry} 件やり直し待ち / {give_up} 件断念")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", action="store_true", help="直近のセッションを対象にする")
    ap.add_argument("--force", action="store_true", help="短くても重複でも保存する")
    ap.add_argument("--queue", action="store_true", help="要約せずキューに積むだけ（フック用）")
    ap.add_argument("--drain", action="store_true", help="キューをまとめて処理する")
    args = ap.parse_args()

    if args.queue:
        enqueue()
        return
    if args.drain:
        drain()
        return

    problem = vault_problem()
    if problem:
        log(f"スキップ: {problem}")
        return
    path, sid = resolve_input(args)
    process_path(path, sid, force=args.force)


def process(d: dict) -> str:
    """キューの1エントリ（フック入力JSON）を処理する。"""
    sid = d.get("session_id") or d.get("sessionId") or ""
    tp = d.get("transcript_path") or d.get("transcriptPath")
    path = Path(tp) if tp and Path(tp).exists() else None
    if path is None and sid:
        for p in (Path.home() / ".claude" / "projects").rglob(f"{sid}.jsonl"):
            path = p
            break
    return process_path(path, sid, force=False)


def process_path(path, sid: str, force: bool = False) -> str:
    """戻り値: "saved"（保存した）/ "skipped"（保存不要と判断）/ "failed"（やり直す価値あり）"""
    if path is None:
        log("対象のトランスクリプトが見つかりません。終了。")
        return "skipped"

    if not force and sid and sid in load_seen():
        log(f"保存済みのセッションです（{sid[:8]}）。終了。")
        return "skipped"

    user_turns, convo, started, cwd = read_transcript(path)
    if not force and (user_turns < MIN_USER_TURNS or len(convo) < MIN_CHARS):
        log(f"短いセッションなので保存しません（発言{user_turns}回 / {len(convo)}文字）")
        return "skipped"

    log(f"要約します: {path.name} / 発言{user_turns}回 / {len(convo):,}文字")
    s = summarize(convo)
    title = (s.get("title") or "").strip()
    body = (s.get("body") or "").strip()
    # SKIP はプロンプトの指示どおり body が空で返るので、空チェックより先に見る
    if title.upper() == "SKIP":
        log("  実作業が無いセッションと判定。保存しません。")
        if sid:
            mark_seen(sid, "(skip)")
        return "skipped"
    if not title or not body:
        log("  要約が空でした。終了。")
        return "failed"

    when = datetime.now(JST)
    if started:
        try:
            when = datetime.fromisoformat(started.replace("Z", "+00:00")).astimezone(JST)
        except ValueError:
            pass

    name = f"{when.strftime('%Y%m%d%H%M')}_対話履歴_{safe_name(title)}_Claude"
    doc = (
        f"---\ntitle: {title}\ntype: log\n"
        f"created: {when.strftime('%Y-%m-%d %H:%M')}\n"
        f"tags: [対話履歴, ClaudeCode, 自動生成]\n"
        f"cwd: {cwd or ''}\n---\n\n"
        f"# {title}\n\n"
        f"> Claude Code のセッション終了時に自動保存されたログです（発言{user_turns}回）。\n"
        f"> 作業場所: `{cwd or '不明'}`\n\n"
        f"{body}\n"
    )

    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"{name}.md"
    out.write_text(doc, encoding="utf-8")
    if sid:
        mark_seen(sid, out.name)
    log(f"  ✅ 保存: logs/{out.name}")
    return "saved"


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # セッション終了を妨げないため、何が起きても正常終了する
        log(f"⚠ 予期しないエラー: {type(e).__name__}: {e}")
    sys.exit(0)
