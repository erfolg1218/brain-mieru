"""
Obsidian Vault 自動リンク更新スクリプト
- 新規・更新された .md ファイルを検出
- Claude API で関連ノートを判定
- 各ノート末尾の「## 関連ノート」セクションに [[リンク]] を追記（重複なし）
- 実行ログを output/obsidian-update.log に保存
"""

import sys
import io
import os
import re
import json
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv
import anthropic

# Windows コンソールで絵文字・日本語を正しく出力
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ── 設定 ──────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vault_config import EXCLUDE_DIRS, VAULT, remember_dates, save_note_counts, vault_problem  # 場所は x-briefing/.env の OBSIDIAN_VAULT_PATH
SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

STATE_FILE = SCRIPT_DIR / "state.json"
LOG_FILE = OUTPUT_DIR / "obsidian-update.log"
# watchdog.py が見る実行結果の印。ログの文言ではなくこれで成否を判定させる。
LAST_RUN_FILE = OUTPUT_DIR / "obsidian_last_run.json"        # 毎回（最後まで走れば）書く
LAST_SUCCESS_FILE = OUTPUT_DIR / "obsidian_last_success.txt"  # エラー0件のときだけ書く

JST = timezone(timedelta(hours=9))

env_path = Path(__file__).parent.parent / "x-briefing" / ".env"
load_dotenv(env_path)

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

# ── ログ設定 ──────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("obsidian-linker")


# ── ファイル探索 ─────────────────────────────────
def should_exclude(path: Path) -> bool:
    return any(part in EXCLUDE_DIRS for part in path.parts)


def get_all_md_files() -> list[Path]:
    return sorted(p for p in VAULT.rglob("*.md") if not should_exclude(p))


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def find_changed_files(all_files: list[Path], state: dict) -> list[Path]:
    """新規または更新されたファイルを返す（mtime比較）"""
    changed = []
    for path in all_files:
        rel = path.relative_to(VAULT).as_posix()
        mtime = path.stat().st_mtime
        prev = state.get(rel)
        if prev is None or abs(prev - mtime) > 1:
            changed.append(path)
    return changed


# ── 関連ノートセクションの読み書き ─────────────
RELATED_SECTION_RE = re.compile(
    r"\n*## 関連ノート\n(.*?)(?=\n## |\Z)",
    re.DOTALL,
)
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def extract_existing_links(content: str) -> tuple[list[str], str]:
    """既存「## 関連ノート」から [[リンク]] を抽出し、そのセクションを除いた本文を返す"""
    match = RELATED_SECTION_RE.search(content)
    if not match:
        return [], content.rstrip() + "\n"
    section_body = match.group(1)
    links = WIKILINK_RE.findall(section_body)
    # 末尾の空白 .md を除去
    links = [l.split("|")[0].strip().removesuffix(".md") for l in links]
    content_without = RELATED_SECTION_RE.sub("", content).rstrip() + "\n"
    return links, content_without


def write_related_section(path: Path, all_links: list[str], content_body: str):
    section = "\n## 関連ノート\n\n" + "\n".join(f"- [[{l}]]" for l in all_links) + "\n"
    new_content = content_body.rstrip() + "\n" + section
    path.write_text(new_content, encoding="utf-8")


# ── 使用量の集計 ──────────────────────────────────
# キャッシュが効いているかは cache_read が伸びているかで判断する。
# cache_read が常に0なら索引側に揺らぎが混じっている（＝毎回書き直している）。
USAGE = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}

# Haiku 4.5 の単価（$/1Mトークン）。キャッシュ書き込みは1.25倍、読み出しは0.1倍。
PRICE_IN, PRICE_OUT = 1.00, 5.00


def _record_usage(u):
    USAGE["input"] += getattr(u, "input_tokens", 0) or 0
    USAGE["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
    USAGE["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    USAGE["output"] += getattr(u, "output_tokens", 0) or 0


def usage_summary() -> str:
    cost = (
        USAGE["input"] * PRICE_IN
        + USAGE["cache_write"] * PRICE_IN * 1.25
        + USAGE["cache_read"] * PRICE_IN * 0.10
        + USAGE["output"] * PRICE_OUT
    ) / 1_000_000
    cached = USAGE["cache_read"]
    total_in = USAGE["input"] + USAGE["cache_write"] + cached
    rate = (cached / total_in * 100) if total_in else 0
    return (
        f"トークン: 入力{USAGE['input']:,} / キャッシュ書込{USAGE['cache_write']:,} / "
        f"キャッシュ読出{USAGE['cache_read']:,} / 出力{USAGE['output']:,} "
        f"（キャッシュ率 {rate:.0f}%） 概算 ${cost:.3f}"
    )


# ── Claude で関連ノート判定 ──────────────────────
# プロンプトキャッシュの都合上、Vault索引（約18,000文字）は system 側に置き、
# 全ノートで1バイトも変えない。索引から自分自身を除くと索引がノートごとに変わって
# キャッシュが毎回外れるので、索引には全ノートを載せ、自分自身は結果側で弾く。
def build_system_prompt(vault_index: list[str]) -> str:
    """全ノート共通の固定プレフィックス。1回組み立てて使い回す。"""
    index_lines = "\n".join(f"- {name}" for name in vault_index)
    return (
        "あなたはObsidian Vaultの司書です。"
        "渡されたノートと強く関連する他のノートを、以下の索引の中から最大5件選びます。\n\n"
        "判断基準：\n"
        "- 同じトピック・案件・プロジェクトを扱っている\n"
        "- 同じ人物・組織・製品が登場する\n"
        "- 設計書 ⇔ 実装ログ、サマリー ⇔ 詳細のような補完関係\n\n"
        "出力はJSON配列のみ。他の文章・説明・マークダウンは一切不要。\n"
        "渡されたノート自身は選ばないこと。関連ノートが無ければ空配列 [] を返す。\n"
        '例: ["ノート名1", "ノート名2"]\n\n'
        "=== Vault内の全ノート名 ===\n" + index_lines
    )


def suggest_related_notes(
    client: anthropic.Anthropic,
    self_stem: str,
    file_content: str,
    vault_index: list[str],
    system_prompt: str,
) -> list[str]:
    """Claude API にノート内容を渡して関連ノートを得る（索引はキャッシュ済み）"""
    content_preview = file_content[:3500]

    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=512,
        system=[{
            "type": "text",
            "text": system_prompt,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": (
            f"ノート名：{self_stem}\n\n"
            f"===ノート内容===\n{content_preview}\n===ここまで==="
        )}],
    )
    _record_usage(response.usage)
    # 現状のHaikuはthinkingブロックを返さないが、モデルを上げた瞬間に
    # AttributeError で黙って死ぬので、最初から text ブロックだけ拾っておく。
    raw = "\n".join(
        b.text for b in response.content if getattr(b, "type", None) == "text"
    ).strip()

    # JSON配列を抽出
    match = re.search(r"\[.*?\]", raw, re.DOTALL)
    if not match:
        return []
    try:
        candidates = json.loads(match.group())
    except json.JSONDecodeError:
        return []

    if not isinstance(candidates, list):
        return []

    vault_set = set(vault_index)
    return [c for c in candidates if isinstance(c, str) and c in vault_set and c != self_stem]


def write_run_marker(processed: int, errors: int, note: str = ""):
    """実行結果の印を書く。

    状態: ok = エラー0件（処理0件の正常終了を含む）/ partial = 一部エラー / failed = 全部エラー等
    """
    now = datetime.now(JST)
    if errors == 0 and note == "":
        status = "ok"
    elif processed > 0:
        status = "partial"
    else:
        status = "failed"
    info = {
        "at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "processed": processed,
        "errors": errors,
        "note": note,
    }
    try:
        LAST_RUN_FILE.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        if status == "ok":
            LAST_SUCCESS_FILE.write_text(
                f"{info['at']} 処理{processed}件 / エラー0件\n", encoding="utf-8"
            )
    except OSError as e:
        log.error(f"実行結果の印を書けませんでした: {e}")


# ── メイン ────────────────────────────────────────
def main():
    start = datetime.now(JST)
    log.info("")
    log.info(f"=== 実行開始 {start.strftime('%Y-%m-%d %H:%M:%S')} JST ===")

    if not ANTHROPIC_API_KEY:
        log.error("ANTHROPIC_API_KEY が見つかりません（.env 設定を確認）")
        write_run_marker(0, 0, note="ANTHROPIC_API_KEY が見つかりません")
        return

    # ノートを大量に整理したあとは --accept-count で1回実行すると、今の件数が新しい基準になる
    problem = vault_problem(complete="--accept-count" not in sys.argv[1:])
    if problem:
        log.warning(f"スキップ: {problem}")
        write_run_marker(0, 0, note=problem)
        return

    all_files = get_all_md_files()
    log.info(f"Vault内の .md ファイル: {len(all_files)} 件")

    try:
        # リンク追記で更新日時が変わる前に、移動前の日付を控える
        remembered = remember_dates(all_files)
        save_note_counts()
    except (OSError, ValueError) as e:
        problem = f"ノートの日付・件数を控えられないため中止: {type(e).__name__}: {e}"
        log.error(problem)
        write_run_marker(0, 0, note=problem)
        return
    if remembered:
        log.info(f"移動前の日付を控えました: {remembered} 件")

    state = load_state()
    changed = find_changed_files(all_files, state)
    log.info(f"新規・更新ファイル: {len(changed)} 件")

    if not changed:
        log.info("更新対象なし。終了。")
        write_run_marker(0, 0)
        return

    vault_index = [p.stem for p in all_files]
    system_prompt = build_system_prompt(vault_index)
    log.info(f"索引プレフィックス: {len(system_prompt):,} 文字（キャッシュ対象）")
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    processed = 0
    errors = 0
    added_total = 0

    for path in changed:
        rel = path.relative_to(VAULT).as_posix()
        try:
            content = path.read_text(encoding="utf-8")

            # 短すぎるファイルはスキップ（state は更新）
            if len(content.strip()) < 50:
                log.info(f"  ⏭ {rel}: 短すぎ（スキップ）")
                state[rel] = path.stat().st_mtime
                continue

            # Claude で関連ノートを取得
            new_links = suggest_related_notes(
                client, path.stem, content, vault_index, system_prompt
            )

            if new_links:
                existing, body = extract_existing_links(content)
                merged = list(existing)
                added_this = 0
                for link in new_links:
                    if link not in merged:
                        merged.append(link)
                        added_this += 1

                if added_this > 0:
                    write_related_section(path, merged, body)
                    log.info(f"  ✅ {rel}: +{added_this}件 {new_links}")
                    added_total += added_this
                else:
                    log.info(f"  ✓ {rel}: 変更なし（既存と同じ）")
            else:
                log.info(f"  – {rel}: 関連ノートなし")

            state[rel] = path.stat().st_mtime
            processed += 1

        except Exception as e:
            log.error(f"  ⚠ {rel}: {type(e).__name__}: {e}")
            errors += 1

    save_state(state)

    end = datetime.now(JST)
    duration = (end - start).total_seconds()
    log.info(f"  {usage_summary()}")
    log.info(
        f"=== 完了: 処理{processed}件 / エラー{errors}件 / "
        f"リンク追加{added_total}件 / {duration:.1f}秒 ==="
    )
    write_run_marker(processed, errors)


if __name__ == "__main__":
    main()
