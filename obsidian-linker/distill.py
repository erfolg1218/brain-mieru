"""
logs → knowledge 昇華スクリプト

対話履歴（logs/）は溜まる一方で読み返されない。
そこから「後で効く知見」だけを抜き出して knowledge/ に置く。

使い方:
  python distill.py --week                  # 前回の続き〜昨日のログを週次ノートに昇華（定期実行用）
  python distill.py --days 30               # 期間を指定
  python distill.py --topic "サイドカー"     # トピックで検索して昇華
  python distill.py --week --dry-run        # 生成物を表示するだけ（書き込まない）

出力先: Obsidian Vault の knowledge/
"""

import sys
import io
import os
import re
import json
import argparse
import logging
from pathlib import Path
from datetime import date, datetime, timezone, timedelta

from dotenv import load_dotenv

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vault_config import VAULT, file_date, vault_problem  # 場所は x-briefing/.env の OBSIDIAN_VAULT_PATH
KNOWLEDGE = VAULT / "knowledge"
SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)
LOG_FILE = OUTPUT_DIR / "distill.log"
# --week で前回までに対象にした最終日（last_covered_date）。ログやファイルから推測せず、ここに記録する。
STATE_FILE = SCRIPT_DIR / "distill_state.json"

JST = timezone(timedelta(hours=9))
SOURCE_DIRS = ["logs", "dev", "memo"]
MODEL = "claude-sonnet-5"

# 1ログあたりの投入上限と、1回のリクエストに詰める合計上限（文字数）
PER_NOTE_CHARS = 3000
TOTAL_CHARS = 120_000

load_dotenv(SCRIPT_DIR.parent / "x-briefing" / ".env")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("distill")

DATE_IN_NAME = re.compile(r"(20\d{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])")


def read(p: Path) -> str:
    """読めないノートがあれば処理ごと中止する。

    Gドライブは一覧に見えていても中身を取得できないことがある。空のノートとして扱うと、
    そのノートを飛ばしたまま対象期間が「済み」になり、二度と昇華されない。
    """
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        log.error(f"ノートを読めないため中止（対象期間は進めません）: {rel(p)}: {type(e).__name__}: {e}")
        sys.exit(1)


def rel(p: Path) -> str:
    return p.relative_to(VAULT).as_posix()


def note_date(path: Path) -> datetime:
    """mtime はリンク付与で書き換わるので、ファイル名の日付を優先する。"""
    m = DATE_IN_NAME.search(path.stem)
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=JST)
        except ValueError:
            pass
    return file_date(path)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            log.warning(f"{STATE_FILE.name} を読めませんでした。初回扱いにします。")
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def week_range(today: date, last_covered: date | None, days: int = 7) -> tuple[date, date]:
    """--week の対象期間（両端を含む日付）。

    前回の対象最終日の翌日 〜 実行日の前日。初回は前日までの days 日間。
    実行日当日は対象にしない（当日の夜に後から書かれるノートを取りこぼさないため）。
    連続する実行で、すき間も重なりも出ない。start > end なら対象なし。
    """
    end = today - timedelta(days=1)
    start = last_covered + timedelta(days=1) if last_covered else end - timedelta(days=days - 1)
    return start, end


def collect_by_period(start: date, end: date):
    """note_date の日付が start〜end（両端を含む）のノート。

    ファイル名の日付は 0:00 扱いなので、時刻ではなく日付で比べる。
    """
    out = []
    for d in SOURCE_DIRS:
        for p in (VAULT / d).rglob("*.md"):
            nd = note_date(p)
            if start <= nd.date() <= end:
                out.append((p, nd))
    return sorted(out, key=lambda x: x[1])


def collect_by_topic(topic: str, limit: int = 25):
    hits = []
    for d in SOURCE_DIRS:
        for p in (VAULT / d).rglob("*.md"):
            t = read(p)
            score = p.stem.lower().count(topic.lower()) * 10 + t.lower().count(topic.lower())
            if score:
                hits.append((score, p, note_date(p)))
    hits.sort(key=lambda x: -x[0])
    return [(p, nd) for _, p, nd in hits[:limit]]


def build_corpus(notes, stop_on_overflow: bool = False):
    """(本文, 投入したノート, 短すぎて除いた件数, 上限で省いたノート) を返す。

    stop_on_overflow=True（期間モード）では、TOTAL_CHARS を超えた時点で打ち切る。
    さらに、最初に省いたノートと同じ日付の投入済みノートも省いた側へ戻し、日単位で次回に回す
    （ただし、それで投入が0件になる＝1日分だけで上限を超える場合は、その日を途中で区切る）。
    notes は日付の昇順であること。
    """
    pieces, used, too_short, overflow = [], 0, 0, []
    for i, (p, nd) in enumerate(notes):
        body = read(p).strip()
        if len(body) < 200:
            too_short += 1
            continue
        piece = f"\n\n===== ノート: {p.stem} ({nd.strftime('%Y-%m-%d')} / {rel(p)}) =====\n{body[:PER_NOTE_CHARS]}"
        if used + len(piece) > TOTAL_CHARS:
            if stop_on_overflow:
                overflow = list(notes[i:])
                break
            overflow.append((p, nd))
            continue
        pieces.append((p, nd, piece))
        used += len(piece)

    if stop_on_overflow and overflow:
        cut_day = overflow[0][1].date()
        keep = [x for x in pieces if x[1].date() < cut_day]
        if keep:
            back = [(p, nd) for p, nd, _ in pieces if nd.date() >= cut_day]
            overflow = back + overflow
            pieces = keep
    included = [(p, nd) for p, nd, _ in pieces]
    return "".join(x[2] for x in pieces), included, too_short, overflow


PROMPT = """あなたは、この人の仕事の記録を読んで「後で効く知見」だけを抜き出す編集者です。

以下は Obsidian Vault の対話履歴・設計書・メモです。{label}

===資料ここから==={corpus}
===資料ここまで===

これを読んで、**後から読み返す価値のある知見だけ**を Markdown で書き出してください。

## 絶対に守ること
- **経緯の要約は書かない。** 「〜を実施した」「〜が完了した」のような作業報告は不要。
- 抜き出すのは「**次に同じ場面が来たとき役に立つこと**」だけ。
- 資料に書いていないことは書かない。推測で補わない。
- 各項目の末尾に出典を `[[ノート名]]` の形で必ず付ける（ノート名は上の「ノート:」の値をそのまま使う）。
- 該当する内容が資料に無いセクションは、見出しごと省略してよい。

## 出力する見出し（該当するものだけ）

### 決まったこと
後から覆さないための決定と、その理由。「なぜそうしたか」が復元できる形で。

### 落とし穴・ハマりどころ
再発しうる失敗、原因、回避策。同じ穴に二度落ちないために。

### 効いたやり方
うまくいった手順・判断基準で、他の場面にも転用できるもの。

### 数字・固有値
実測値、閾値、ID、パス、コマンドなど、覚えておく必要のある具体値。

### 未解決・宿題
決着していない論点。放置すると後で困るもの。

冒頭の挨拶や締めの文は不要。見出しから始めてください。"""


def call_claude(corpus: str, label: str) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    r = client.messages.create(
        model=MODEL,
        max_tokens=8000,
        messages=[{"role": "user", "content": PROMPT.format(label=label, corpus=corpus)}],
    )
    if getattr(r, "stop_reason", None) == "max_tokens":
        # 途中で切れた知見を保存して期間を「済み」にすると、残りは二度と昇華されない。
        # 空を返して main() の空応答の扱い（書かない・state を進めない）に乗せる
        log.error("Claude の出力が max_tokens で途中で切れました。今回は保存しません。")
        return ""
    # Sonnet 5 は thinking ブロックを混ぜて返すので text ブロックだけ拾う
    parts = [b.text for b in r.content if getattr(b, "type", None) == "text"]
    return "\n".join(parts).strip()


def repair_links(body: str, notes):
    """
    LLMは長い日本語ノート名を稀に書き崩す（文字化け・脱字）。
    そのまま置くとリンク切れになるので、出典候補と突き合わせて直す。
    直せないものはリンク記法を外して素のテキストに落とす。
    """
    import difflib

    valid = {p.stem for p, _ in notes}
    all_stems = {p.stem for p in VAULT.rglob("*.md") if ".obsidian" not in p.parts}
    candidates = list(valid | all_stems)
    fixed, dropped = 0, 0

    def sub(m):
        nonlocal fixed, dropped
        name = m.group(1).split("|")[0].strip()
        if name in valid or name in all_stems:
            return m.group(0)
        close = difflib.get_close_matches(name, candidates, n=1, cutoff=0.75)
        if close:
            fixed += 1
            log.info(f"    リンク修復: {name[:40]} → {close[0][:40]}")
            return f"[[{close[0]}]]"
        dropped += 1
        log.warning(f"    リンク破棄（該当ノートなし）: {name[:60]}")
        return name

    out = re.sub(r"\[\[([^\]]+)\]\]", sub, body)
    if fixed or dropped:
        log.info(f"  リンク検証: 修復{fixed}件 / 破棄{dropped}件")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--week", action="store_true", help="前回の続き〜昨日（初回は昨日までの7日間）")
    ap.add_argument("--days", type=int)
    ap.add_argument("--topic")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not (a.week or a.days or a.topic):
        print(__doc__)
        return
    if not ANTHROPIC_API_KEY:
        log.error("ANTHROPIC_API_KEY が見つかりません（x-briefing/.env を確認）")
        sys.exit(1)

    start = datetime.now(JST)
    log.info("")
    log.info(f"=== 昇華 開始 {start.strftime('%Y-%m-%d %H:%M:%S')} JST ===")

    problem = vault_problem(complete=True)
    if problem:
        # 週1回しか動かないので、失敗コードで終えて watchdog に拾わせる。対象期間は進めない
        log.error(f"スキップ: {problem}")
        sys.exit(1)

    state = load_state()
    advance_state = False   # --week で、この期間を「済み」にしてよいか
    today = start.date()
    if a.topic:
        notes = collect_by_topic(a.topic)
        label = f"テーマ「{a.topic}」に関係するノートを集めたものです。"
        title = f"知見_{a.topic}_{start.strftime('%Y%m%d')}"
    else:
        if a.week:
            last = state.get("last_covered_date")
            try:
                last_covered = date.fromisoformat(last) if last else None
            except ValueError:
                log.warning(f"last_covered_date の値が不正です（{last!r}）。初回扱いにします。")
                last_covered = None
            p_start, p_end = week_range(today, last_covered)
            if p_start > p_end:
                log.info(f"{p_end} までは昇華済みです。終了。")
                return
            advance_state = not a.dry_run
        else:
            p_end = today - timedelta(days=1)
            p_start = p_end - timedelta(days=a.days - 1)
        notes = collect_by_period(p_start, p_end)
        n_days = (p_end - p_start).days + 1
        label = f"{p_start.strftime('%Y-%m-%d')}〜{p_end.strftime('%Y-%m-%d')}（{n_days}日間）の記録です。"
        span = f"{p_start.strftime('%m%d')}-{p_end.strftime('%m%d')}"
        title = f"知見_棚卸し_{start.strftime('%Y%m%d')}_{span}"
        log.info(f"対象期間: {p_start} 0:00 〜 {p_end} 23:59:59")

    def mark_done():
        if advance_state:
            state["last_covered_date"] = p_end.isoformat()
            save_state(state)

    if not notes:
        log.info("対象ノートなし。終了。")
        mark_done()
        return

    corpus, included, too_short, overflow = build_corpus(notes, stop_on_overflow=not a.topic)
    if not corpus:
        log.info("内容のあるノートがありません。終了。")
        mark_done()
        return
    log.info(
        f"対象 {len(notes)} 件（投入 {len(included)} / 短すぎ {too_short} / 上限で省略 {len(overflow)}）"
        f" / {len(corpus):,} 文字"
    )

    if overflow and not a.topic:
        # 省いたノートを次回に回すため、今回の扱いを「省いた最初の日の前日」までに縮める
        first_left = overflow[0][1].date()
        new_end = first_left - timedelta(days=1)
        if new_end < p_start:
            # 1日分だけで上限を超えた。ここで止めると永久に進まないので、その日で区切る
            new_end = first_left
            dropped = [p.stem for p, nd in overflow if nd.date() == first_left]
            log.warning(f"  {first_left} の1日分だけで上限を超えたため、次のノートは昇華されません: {dropped}")
        if new_end < p_end:
            log.info(f"  上限のため今回は {new_end} までを扱い、{new_end + timedelta(days=1)} 以降は次回に回します")
            p_end = new_end
            n_days = (p_end - p_start).days + 1
            label = f"{p_start.strftime('%Y-%m-%d')}〜{p_end.strftime('%Y-%m-%d')}（{n_days}日間）の記録です。"
            title = f"知見_棚卸し_{start.strftime('%Y%m%d')}_{p_start.strftime('%m%d')}-{p_end.strftime('%m%d')}"

    generated = call_claude(corpus, label)
    if not generated.strip():
        # 空の知見ノートを書いて期間を「済み」にすると、その分は二度と昇華されない
        log.error("Claude の応答が空でした。ノートを書かず、対象期間も進めずに終了します（次回やり直し）。")
        sys.exit(1)
    body = repair_links(generated, included)

    sources = "\n".join(
        f"- [[{p.stem}]] — {d.strftime('%Y-%m-%d')}（{rel(p).split('/')[0]}/）"
        for p, d in sorted(included, key=lambda x: -x[1].timestamp())
    )
    doc = (
        f"---\ntitle: {title}\ntype: knowledge\n"
        f"created: {start.strftime('%Y-%m-%d')}\ntags: [knowledge, 昇華, 自動生成]\n---\n\n"
        f"# {title}\n\n"
        f"> `distill.py` が logs/dev/memo から自動抽出した知見です。{label}\n"
        f"> 対象 {len(included)} ノート。事実の裏取りは出典ノートで行ってください。\n\n"
        f"{body}\n\n---\n\n## 出典ノート\n\n{sources}\n"
    )

    if a.dry_run:
        print("\n" + "=" * 60)
        print(doc)
        log.info("--dry-run のため書き込みなし")
        return

    KNOWLEDGE.mkdir(exist_ok=True)
    out = KNOWLEDGE / f"{title}.md"
    out.write_text(doc, encoding="utf-8")
    mark_done()
    dur = (datetime.now(JST) - start).total_seconds()
    log.info(f"  ✅ 生成: knowledge/{out.name}")
    log.info(f"=== 完了: {len(included)}ノート → 1件 / {dur:.1f}秒 ===")


if __name__ == "__main__":
    main()
