"""
Obsidian Vault の場所を1か所で管理する共通モジュール。

場所は x-briefing/.env の OBSIDIAN_VAULT_PATH で決まる（同名の環境変数があればそちらを優先）。
Vault は Google ドライブ上にあるので、使う前に必ず vault_problem() で見えているか確かめること。
Vault のフォルダ自体は絶対に自動作成しない（別の場所に空の Vault が生えるのを防ぐため）。
"""

import json
import os
import sys
import time
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parent / "x-briefing" / ".env"
ENV_KEY = "OBSIDIAN_VAULT_PATH"
JST = timezone(timedelta(hours=9))

# この日に Vault を G ドライブへ移したため、全ファイルの作成日時がこの日になっている
MIGRATED_ON = date(2026, 12, 18)
UNKNOWN_DATE = datetime(2000, 1, 1, tzinfo=JST)
# 移動前の更新日時の控え {Vault内の相対パス: mtime}
DATES_FILE = Path(__file__).resolve().parent / "obsidian-linker" / "vault_dates.json"
_dates = None  # file_date() が初回に読み込む
_dates_failed = False  # 控えが壊れていて読めなかった（空や未作成とは区別する）

EXCLUDE_DIRS = {".obsidian", ".claude", ".smtcmp_json_db"}
# 前回見えたノート数 {Vault直下のフォルダ: 件数}。これより大きく減っていたら G ドライブ同期中とみなす
COUNTS_FILE = Path(__file__).resolve().parent / "obsidian-linker" / "visible_counts.json"
MIN_VISIBLE_RATIO = 0.8  # フォルダの件数が前回のこの割合を下回り、
MIN_LOST = 5             # かつこの件数以上減ったら「揃っていない」とみなす
ACCEPT_HINT = "自分で整理した結果なら obsidian-linker/main.py --accept-count を1回実行"


def _configured_path() -> str:
    value = os.environ.get(ENV_KEY)
    if not value and ENV_FILE.exists():
        # .env は BOM 付き UTF-8
        value = dotenv_values(ENV_FILE, encoding="utf-8-sig").get(ENV_KEY)
    return (value or "").strip()


_value = _configured_path()
VAULT = Path(_value) if _value else Path(f"{ENV_KEY}_未設定")


def _check_once() -> str:
    if not _value:
        return f"{ENV_KEY} が設定されていません（{ENV_FILE}）"
    try:
        if not VAULT.is_dir():
            return f"Vault が見えません（Gドライブ未マウントの可能性）: {VAULT}"
        if not (VAULT / ".obsidian").is_dir():
            return f"Vault に .obsidian がありません（同期中か、場所の間違い）: {VAULT}"
        if next(VAULT.rglob("*.md"), None) is None:
            return f"Vault にノートが1件も見えません（同期中の可能性）: {VAULT}"
    except OSError as e:
        return f"Vault を読めません: {type(e).__name__}: {e}"
    return ""


def count_notes() -> dict:
    """今見えているノート数を Vault 直下のフォルダごとに数える（直下のノートは "."）"""
    counts = {}
    for path in VAULT.rglob("*.md"):
        parts = path.relative_to(VAULT).parts
        if EXCLUDE_DIRS.intersection(parts):
            continue
        top = parts[0] if len(parts) > 1 else "."
        counts[top] = counts.get(top, 0) + 1
    return counts


def save_note_counts():
    """今の件数を、次回からの同期判定の基準にする（obsidian-linker/main.py が毎日呼ぶ）"""
    tmp = COUNTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(count_notes(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, COUNTS_FILE)


def _check_complete() -> str:
    """前回よりノートが大きく減ったフォルダがあれば、同期途中とみなして理由を返す"""
    if not COUNTS_FILE.exists():
        return ""  # 初回は比べる基準が無い
    try:
        before = {k: int(n) for k, n in json.loads(COUNTS_FILE.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, TypeError, AttributeError) as e:
        return f"{COUNTS_FILE.name} を読めません（{type(e).__name__}）。{ACCEPT_HINT}"
    try:
        now = count_notes()
    except OSError as e:
        return f"Vault を読めません: {type(e).__name__}: {e}"
    short = [
        f"{k} {now.get(k, 0)}件/前回{n}件"
        for k, n in before.items()
        if n - now.get(k, 0) >= MIN_LOST and now.get(k, 0) < n * MIN_VISIBLE_RATIO
    ]
    if short:
        return f"見えるノートが減っています（{'、'.join(short)}）。同期中の可能性。{ACCEPT_HINT}"
    return ""


def vault_problem(retries: int = 3, wait: float = 20, complete: bool = False) -> str:
    """Vault が使えるなら空文字、使えないなら理由を返す。

    PC起動直後はマウントが遅れるので、少し待って確かめ直す。
    complete=True なら、ノートが前回どおり揃っているかも確かめる。
    既存ノートを集計する・書き換える・処理済み期間を進める処理は、必ず complete=True にすること。
    """
    def check():
        return _check_once() or (_check_complete() if complete else "")

    problem = check()
    for _ in range(retries):
        if not problem or not _value:
            break
        time.sleep(wait)
        problem = check()
    return problem


def _load_dates() -> dict:
    """控えを読む。無ければ空。壊れていれば ValueError（上書きして失わないよう、呼び出し側で止める）。"""
    if not DATES_FILE.exists():
        return {}
    data = json.loads(DATES_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{DATES_FILE.name} の形式が不正です")
    return data


def remember_dates(paths) -> int:
    """移動前の更新日時が残っているノートの日付を控える。新しく控えた件数を返す。

    ノートを書き換えると更新日時が変わり、日付の手がかりが消える。
    既存ノートを書き換える処理は、書き換える前に必ずこれを呼ぶこと。
    控えの読み書きに失敗したら例外を投げる（そのときは書き換えないこと）。
    """
    dates = _load_dates()
    added = 0
    for path in paths:
        rel = path.relative_to(VAULT).as_posix()
        if rel in dates:
            continue
        st = path.stat()
        if datetime.fromtimestamp(st.st_ctime, JST).date() != MIGRATED_ON:
            continue
        if datetime.fromtimestamp(st.st_mtime, JST).date() < MIGRATED_ON:
            dates[rel] = st.st_mtime
            added += 1
    if added:
        tmp = DATES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dates, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DATES_FILE)
    return added


def file_date(path: Path) -> datetime:
    """ファイル名や frontmatter に日付が無いノートの日付。

    作成日時を使う。ただし移動日のものは、移動してきたノートなら本当の作成日ではないので、
    控えておいた移動前の更新日時、無ければ今の更新日時（移動前のものに限る）で代用する。
    どちらにも当たらなければ、移動日に新しく作られたノートとみなす。
    控えが読めず見分けられないときだけ「日付不明」（＝最近のノートとして扱わない）とする。
    """
    global _dates, _dates_failed
    st = path.stat()
    created = datetime.fromtimestamp(st.st_ctime, JST)
    if created.date() != MIGRATED_ON:
        return created
    if _dates is None:
        try:
            _dates = _load_dates()
        except (OSError, ValueError) as e:
            print(f"⚠ {DATES_FILE.name} を読めません: {e}", file=sys.stderr)
            _dates, _dates_failed = {}, True
    saved = _dates.get(path.relative_to(VAULT).as_posix())
    if saved is not None:
        return datetime.fromtimestamp(saved, JST)
    modified = datetime.fromtimestamp(st.st_mtime, JST)
    if modified.date() < MIGRATED_ON:
        return modified
    return UNKNOWN_DATE if _dates_failed else created
