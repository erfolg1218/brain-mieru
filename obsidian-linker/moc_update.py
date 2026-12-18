"""
MOC（地図）自動更新スクリプト

- Vault内のノートをプロジェクト別に分類し、各MOCの「最近の動き」欄を自動生成する
- 手書き部分は絶対に触らない（AUTOマーカーで囲まれた範囲だけ書き換える）
- 全体タイムライン MOC/_最近の動き.md も生成する

使い方:
  python moc_update.py            # 直近60日分でMOCを更新
  python moc_update.py --days 90  # 期間を変える
  python moc_update.py --dry-run  # 書き込まずに分類結果だけ表示
"""

import sys
import io
import os
import re
import json
import hashlib
import argparse
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

from dotenv import load_dotenv

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vault_config import VAULT, file_date, vault_problem  # 場所は x-briefing/.env の OBSIDIAN_VAULT_PATH
MOC_DIR = VAULT / "MOC"
SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)
LOG_FILE = OUTPUT_DIR / "moc-update.log"

EXCLUDE_DIRS = {".obsidian", ".claude", ".smtcmp_json_db", "old", "MOC"}
JST = timezone(timedelta(hours=9))

load_dotenv(SCRIPT_DIR.parent / "x-briefing" / ".env")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

AUTO_START = "<!-- AUTO:最近の動き START — moc_update.py が書き換えます。この範囲は手で編集しないでください -->"
AUTO_END = "<!-- AUTO:最近の動き END -->"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("moc-update")


# ── プロジェクト定義 ──────────────────────────────
# weight を掛けたキーワードスコアで分類する。MOCファイル名は実在のものと一致させること。
PROJECTS = [
    {
        "moc": "Erfolg-Holdings_社内システム",
        "keywords": {
            "サイドカー": 5, "通電": 4, "検電": 5, "申し送り": 5, "本社視点": 4,
            "総務課": 4, "経理課": 4, "経理部": 4, "工事部": 4, "開発部": 4,
            "営業部": 3, "CEO層": 5, "SNS発信部": 4, "安全監査室": 4,
            "無信号": 4, "定刻": 3, "鼓動": 4, "操作盤": 4, "カナリア": 4,
            "handoffs": 4, "office_v2": 4, "holdings": 3, "ホールディングス": 4,
            "竣工": 3, "第3期": 3, "第2期": 3, "第4期": 3, "検収": 2,
            "erfolg": 3, "suzu": 2, "kaihatsu": 3, "soumu": 3, "keiri": 3, "koji": 3,
        },
    },
    {
        "moc": "ULTIMA_建機レンタルDX",
        "keywords": {
            "ULTIMA": 6, "AXIS": 5, "MCP-Engine": 5, "建機": 5, "レンタル": 3,
            "perse": 4, "building-face": 4, "DRS": 3, "OEM": 4, "井出": 4,
            "林聖也": 4, "課金": 3, "部屋ビュー": 4,
        },
    },
    {
        "moc": "営業エージェント",
        "keywords": {
            "営業RANK": 6, "営業エージェント": 6, "親エージェント": 5, "鈴": 4,
            "商談": 4,
        },
    },
    {
        "moc": "Instagram・SNS自動化",
        "keywords": {
            "Instagram": 6, "インスタ": 5, "SNS": 4, "note": 3, "Agent-Teams": 5,
            "投稿": 3, "番頭コンテンツ": 5, "画風": 4, "見立てくん": 5,
            "Skill021": 4, "リール": 4, "フォロワー": 3,
        },
    },
    {
        "moc": "アニメ制作DX",
        "keywords": {"アニメ": 6, "制作工程": 4, "作画": 4, "コンテ": 4, "声優": 3},
    },
    {
        "moc": "JRA・競馬",
        "keywords": {"JRA": 6, "競馬": 6, "ダンネスト": 5, "DANEST": 5, "Remotion": 4},
    },
    {
        "moc": "脳の可視化・brain-mieru",
        "keywords": {
            "brain-mieru": 6, "補助金": 5, "hojokin": 5, "助成金": 4, "公募": 3,
            "ブリーフィング": 4, "LINE通知": 4, "Obsidian": 5, "x-briefing": 5,
            "スクレイピング": 3,
        },
    },
    {
        "moc": "インフラ・基盤・その他",
        "keywords": {
            "TESI": 5, "風速": 4, "小澤": 5, "ファイナンス": 3, "womens": 5,
            "リノベーション": 4, "リノベ": 4, "計測": 3, "gitattributes": 3,
            "AIプロパティ": 5, "Codex": 3,
        },
    },
]

# フォルダ自体がプロジェクトを確定させるケース（キーワードより優先）
FOLDER_RULES = {
    "hojokin": "脳の可視化・brain-mieru",
}

FALLBACK = "インフラ・基盤・その他"

# キーワードスコアがこれ未満のノートは「たまたま勝った」だけなのでLLMに判定させる
MIN_SCORE = 12


# ── ノートの「本当の日付」 ────────────────────────
# mtime は obsidian-linker のリンク付与で今日に書き換わるため当てにならない。
# ファイル名の日付 → frontmatter → 作成日時(ctime) の順で解決する。
DATE_IN_NAME = re.compile(r"(20\d{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])")
DATE_IN_FM = re.compile(
    r"^(?:date|updated|created|作成日)\s*:\s*[\"']?(20\d{2})[-/](\d{1,2})[-/](\d{1,2})",
    re.MULTILINE | re.IGNORECASE,
)


def note_date(path: Path, text: str = "") -> datetime:
    m = DATE_IN_NAME.search(path.stem)
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=JST)
        except ValueError:
            pass
    m = DATE_IN_FM.search(text[:600])
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=JST)
        except ValueError:
            pass
    return file_date(path)


def iter_notes():
    for p in VAULT.rglob("*.md"):
        if any(part in EXCLUDE_DIRS for part in p.parts):
            continue
        yield p


def read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def rel(p: Path) -> str:
    return p.relative_to(VAULT).as_posix()


def classify(path: Path, text: str):
    """(MOC名, スコア) を返す。スコアが MIN_SCORE 未満なら確信度が低い。"""
    folder = rel(path).split("/")[0]
    if folder in FOLDER_RULES:
        return FOLDER_RULES[folder], 999
    name = path.stem
    head = text[:1500]
    best, best_score = None, 0
    for proj in PROJECTS:
        score = 0
        for kw, w in proj["keywords"].items():
            lk = kw.lower()
            if lk in name.lower():
                score += w * 3          # ファイル名ヒットは強い
            if lk in head.lower():
                score += w
        if score > best_score:
            best, best_score = proj["moc"], score
    return best, best_score


def match_project(answer: str, names) -> str:
    """LLMの回答を既知のMOC名に寄せる。表記ゆれで取りこぼさないため。"""
    if answer in names:
        return answer
    for n in names:
        if n in answer or answer in n:
            return n
    head = answer.split("_")[0].split("・")[0].strip()
    for n in names:
        if head and head in n:
            return n
    return FALLBACK


CACHE_FILE = SCRIPT_DIR / "moc_classify_cache.json"
# LLM に見せる範囲（ノート名＋冒頭）。キャッシュの指紋もこの範囲で取る。
# 全文で取ると、obsidian-linker が毎晩末尾に関連リンクを足すたびに再判定になってしまう。
LLM_HEAD_CHARS = 1200


# obsidian-linker が末尾に足す「## 関連ノート」欄。短いノートでは冒頭の範囲に入るので指紋から除く。
RELATED_SECTION_RE = re.compile(r"\n*## 関連ノート\n.*?(?=\n## |\Z)", re.DOTALL)


def note_fingerprint(path: Path, text: str) -> str:
    body = RELATED_SECTION_RE.sub("", text)
    return hashlib.sha256(f"{path.stem}\n{body[:LLM_HEAD_CHARS]}".encode("utf-8")).hexdigest()


def load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(c: dict):
    CACHE_FILE.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")


def classify_with_llm(unclassified):
    """スコア0のノートだけ Haiku に投げて振り分ける。"""
    if not unclassified or not ANTHROPIC_API_KEY:
        return {}
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    names = [p["moc"] for p in PROJECTS]
    cache = load_cache()
    out = {}
    todo = []
    stale = 0
    for path, text in unclassified:
        key = rel(path)
        hit = cache.get(key)
        # 古い形式（値が文字列だけ）や、内容が変わったノートは判定し直す
        if isinstance(hit, dict) and hit.get("hash") == note_fingerprint(path, text) and hit.get("moc") in names:
            out[key] = hit["moc"]
        else:
            if hit is not None:
                stale += 1
            todo.append((path, text))
    if out:
        log.info(f"  キャッシュ流用: {len(out)}件 / 新規判定: {len(todo)}件（うち内容変更・旧形式 {stale}件）")
    for path, text in todo:
        prompt = (
            f"次のノートを、以下のプロジェクトのどれか1つに分類してください。\n\n"
            f"プロジェクト一覧:\n" + "\n".join(f"- {n}" for n in names) +
            f"\n\nノート名: {path.stem}\n"
            f"冒頭:\n{text[:LLM_HEAD_CHARS]}\n\n"
            f"プロジェクト名だけを1行で返してください。判断できなければ「{FALLBACK}」。"
        )
        try:
            r = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=64,
                messages=[{"role": "user", "content": prompt}],
            )
            parts = [b.text for b in r.content if getattr(b, "type", None) == "text"]
            ans = "\n".join(parts).strip().strip("「」\"'` ")
            out[rel(path)] = match_project(ans, names)
        except Exception as e:
            # API障害・クレジット切れは一時的な失敗。キャッシュに焼き付けず次回やり直す。
            log.warning(f"  LLM分類失敗 {rel(path)}: {type(e).__name__}: {str(e)[:120]}")
            out[rel(path)] = FALLBACK
            continue
        cache[rel(path)] = {"moc": out[rel(path)], "hash": note_fingerprint(path, text)}
    save_cache(cache)
    return out


def render_section(notes, days: int = 60) -> str:
    """ノート一覧を月ごとに束ねた markdown を返す。0件なら「更新なし」と書く。"""
    if not notes:
        return f"\n直近{days}日の更新なし"
    by_month = defaultdict(list)
    for p, d in notes:
        by_month[d.strftime("%Y-%m")].append((p, d))
    lines = []
    for month in sorted(by_month, reverse=True):
        lines.append(f"\n### {month}")
        for p, d in sorted(by_month[month], key=lambda x: -x[1].timestamp()):
            folder = rel(p).split("/")[0]
            folder = folder if "/" in rel(p) else "root"
            lines.append(f"- [[{p.stem}]] — {d.strftime('%m/%d')}（{folder}/）")
    return "\n".join(lines)


def upsert_auto_section(path: Path, body: str, heading: str = "## 🕒 最近の動き（自動更新）"):
    """AUTOマーカー間だけを置き換える。無ければ末尾に追加する。手書き部分は不変。"""
    block = f"{AUTO_START}\n\n{heading}\n{body}\n\n{AUTO_END}"
    if path.exists():
        # read() は失敗時に空を返す。ここで使うと手書き部分を消して上書きしてしまう
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            log.error(f"MOCを読めないため中止（書き換えません）: {path.name}: {type(e).__name__}: {e}")
            sys.exit(1)
    else:
        content = f"---\ntitle: {path.stem}\ntype: MOC\n---\n\n# {path.stem}\n"
    pattern = re.compile(
        re.escape(AUTO_START) + r".*?" + re.escape(AUTO_END), re.DOTALL
    )
    if pattern.search(content):
        new = pattern.sub(lambda _: block, content)
    else:
        new = content.rstrip() + "\n\n---\n\n" + block + "\n"
    if new != content:
        path.write_text(new, encoding="utf-8")
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    start = datetime.now(JST)
    log.info("")
    log.info(f"=== MOC更新 開始 {start.strftime('%Y-%m-%d %H:%M:%S')} JST (直近{a.days}日) ===")

    problem = vault_problem(complete=True)
    if problem:
        # 「=== 完了」を出さないので、続けば watchdog が気づく
        log.warning(f"スキップ: {problem}")
        return

    cutoff = start - timedelta(days=a.days)
    recent = []
    for p in iter_notes():
        d = note_date(p, read(p))
        if d >= cutoff:
            recent.append((p, d))
    log.info(f"対象ノート: {len(recent)} 件")

    buckets = defaultdict(list)
    unclassified = []
    for p, d in recent:
        text = read(p)
        moc, score = classify(p, text)
        if score < MIN_SCORE:
            unclassified.append((p, text))
        else:
            buckets[moc].append((p, d))

    if unclassified:
        log.info(f"キーワード判定が弱い（score<{MIN_SCORE}）: {len(unclassified)} 件 → Haikuで分類")
        llm = classify_with_llm(unclassified)
        dmap = {rel(p): d for p, d in recent}
        for p, _ in unclassified:
            moc = llm.get(rel(p), FALLBACK)
            buckets[moc].append((p, dmap[rel(p)]))

    for moc in sorted(buckets, key=lambda m: -len(buckets[m])):
        log.info(f"  {moc}: {len(buckets[moc])}件")

    if a.dry_run:
        log.info("--dry-run のため書き込みなし")
        return

    updated = 0
    # 0件になったプロジェクトも自動欄を書き直す（古いノートが「最近の動き」に残り続けないように）。
    # ただし MOC ファイルが無いプロジェクトに空のファイルを新しく作ることはしない。
    all_mocs = [p["moc"] for p in PROJECTS] + [m for m in buckets if m not in {p["moc"] for p in PROJECTS}]
    for moc in all_mocs:
        notes = buckets.get(moc, [])
        path = MOC_DIR / f"{moc}.md"
        if not notes and not path.exists():
            continue
        if upsert_auto_section(path, render_section(notes, a.days)):
            updated += 1
            log.info(f"  ✅ 更新: MOC/{moc}.md ({len(notes)}件)")

    # 全体タイムライン
    timeline = MOC_DIR / "_最近の動き（全体）.md"
    all_body = []
    for moc in sorted(buckets, key=lambda m: -len(buckets[m])):
        all_body.append(f"\n## [[{moc}]] — {len(buckets[moc])}件")
        for p, d in sorted(buckets[moc], key=lambda x: -x[1].timestamp())[:15]:
            all_body.append(f"- [[{p.stem}]] — {d.strftime('%m/%d')}")
    header = (
        f"---\ntitle: 最近の動き（全体）\ntype: MOC-auto\n"
        f"updated: {start.strftime('%Y-%m-%d')}\n---\n\n"
        f"# 🕒 最近の動き（全体・直近{a.days}日）\n\n"
        f"> このノートは `moc_update.py` が毎晩自動生成します。手で編集しないでください。\n"
        f"> 全 {len(recent)} 件。各プロジェクトの詳細は [[000_Home（全体マップ）]] から。\n"
    )
    timeline.write_text(header + "\n".join(all_body) + "\n", encoding="utf-8")
    log.info(f"  ✅ 生成: MOC/{timeline.name}")

    dur = (datetime.now(JST) - start).total_seconds()
    log.info(f"=== 完了: MOC {updated}件更新 / 対象{len(recent)}件 / {dur:.1f}秒 ===")


if __name__ == "__main__":
    main()
