"""
brain-mieru 見張り — 自動処理が黙って死んでいないか毎朝確認し、異常だけLINEに流す。

2026-04-18から4ヶ月、obsidian-linkerは毎晩起動しては2秒で落ち続けたが誰も気づかなかった。
2026-09-02からはx-briefingが同じように落ち続けた。どちらも「落ちたことを誰にも言わない」
のが原因。これはそれを塞ぐための仕組み。

設計方針:
- **異常が無ければ何も送らない。** 毎日鳴る警報は無視され、無視される警報は無いのと同じ。
- **「読めなかった」と「異常なし」を混ぜない。** 確認できなかった項目はそう書く。
- 見張り自身が落ちたら元も子もないので、各チェックは独立して例外を飲む。

使い方:
  python watchdog.py           # 確認して、異常があればLINE送信
  python watchdog.py --dry-run # 送信せず結果だけ表示
  python watchdog.py --test    # LINE疎通確認（必ず1通送る）
"""

import sys
import io
import os
import re
import json
import argparse
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vault_config import VAULT, file_date, vault_problem  # 場所は x-briefing/.env の OBSIDIAN_VAULT_PATH
SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)
LOG_FILE = OUTPUT_DIR / "watchdog.log"
JST = timezone(timedelta(hours=9))

# タスクスケジューラの「失敗ではない」結果コード
# 267009 = SCHED_S_TASK_RUNNING（実行中） / 267011 = まだ実行されていない
# 267014 = 利用者により終了。迷ったら入れない（警報は早めに鳴る側へ倒す）
OK_TASK_CODES = {0, 267009, 267011}

# スクリプトの不具合ではなく「起動できなかった」系のコード。
# 毎回❌で鳴らすと誤報が増えて警報全体が無視されるので、警告として分けて出す。
# 全タスクに StartWhenAvailable を入れてあるので、本来は次の起動時に自動で追いつく。
LAUNCH_FAIL_CODES = {
    2147946720: "PCが起動していなかった可能性（ERROR_NO_SUCH_LOGON_SESSION）",
    2147943726: "保存された資格情報が古い可能性（ERROR_LOGON_FAILURE）",
    267014: "実行が途中で終了されました",
    3221225786: "実行が途中で打ち切られました（スリープ復帰直後など。コードの不具合ではない）",
}

TASKS = [
    "brain-mieru-obsidian",
    "brain-mieru-moc",
    "brain-mieru-distill",
    "brain-mieru-morning",
    "brain-mieru-evening",
    "brain-mieru-hojokin",
]

# 最後に成功してからこれ以上経っていたら異常とみなす（時間）
# obsidian-linker（main.py）は実行結果の印ファイルで、MOC はログの「=== 完了」で判定する。
STALE_HOURS = {"moc-update.log": 30}
OBSIDIAN_STALE_HOURS = 30
OBSIDIAN_LAST_RUN = OUTPUT_DIR / "obsidian_last_run.json"
OBSIDIAN_LAST_SUCCESS = OUTPUT_DIR / "obsidian_last_success.txt"

# 人間由来のノートが、この日数のあいだに MIN_HUMAN_NOTES 件未満なら「入力が枯れている」
# と警告する。0件ではなく件数で見るのは、月に1件だけ入って「ゼロではない」状態を
# 正常と誤認しないため（実際2026-09-29の1件だけで検知をすり抜けた）。
INPUT_STARVE_DAYS = 14
MIN_HUMAN_NOTES = 3
HUMAN_DIRS = ["logs", "dev", "memo", "knowledge", "sales"]


def log(msg: str):
    line = f"{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line)


# ── 各チェック（戻り値: 異常メッセージのリスト） ──────────────
def check_tasks() -> list:
    """タスクスケジューラの前回結果を見る。"""
    # LastRunTime はロケール依存の文字列になるので、必ず並べ替え可能な形式で出させる
    ps = (
        "Get-ScheduledTask | Where-Object { $_.TaskName -like 'brain-mieru-*' } | "
        "ForEach-Object { $i = $_ | Get-ScheduledTaskInfo; "
        "[PSCustomObject]@{ name=$_.TaskName; state=[string]$_.State; "
        "result=$i.LastTaskResult; "
        "last=$(if ($i.LastRunTime) { $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '' }) } } "
        "| ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=60,
        )
        out = r.stdout.decode("utf-8", errors="replace").strip()
        if not out:
            return ["⚠ タスクの状態を取得できませんでした（結果が空）"]
        data = json.loads(out)
        if isinstance(data, dict):
            data = [data]
    except Exception as e:
        return [f"⚠ タスクの状態を確認できませんでした: {type(e).__name__}"]

    found = {d["name"]: d for d in data}
    now = datetime.now(JST)
    issues = []
    for name in TASKS:
        d = found.get(name)
        if d is None:
            issues.append(f"❌ {name} が登録されていません")
            continue

        # 「いつの結果か」を必ず添える。見張りが流れる時刻によっては、結果コードが
        # 前日のものであることがある（実際 07:45 の見張りは 08:00 の朝タスクより先に動く）。
        # 古い結果を今日の失敗として鳴らすと、それこそ誤報になる。
        age_h, when = None, d.get("last") or ""
        if when:
            try:
                age_h = (now - datetime.strptime(when, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)).total_seconds() / 3600
            except ValueError:
                pass
        stamp = when or "実行記録なし"
        if age_h is not None and age_h >= 20:
            stamp += f"＝{age_h:.0f}時間前・まだ今回の実行前の可能性"

        code = d.get("result")
        if code in LAUNCH_FAIL_CODES:
            issues.append(f"⚠ {name} が起動できませんでした（{LAUNCH_FAIL_CODES[code]} / 前回 {stamp}）")
        elif code not in OK_TASK_CODES:
            issues.append(f"❌ {name} が失敗（結果コード {code} / 前回 {stamp}）")
        if d.get("state") == "Disabled":
            issues.append(f"❌ {name} が無効化されています")
    return issues


def check_api() -> list:
    """APIが使えるか（残高切れで黙って止まっていないか）。"""
    try:
        from dotenv import load_dotenv
        load_dotenv(SCRIPT_DIR.parent / "x-briefing" / ".env")
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            return ["❌ ANTHROPIC_API_KEY が設定されていません"]
        import anthropic
        anthropic.Anthropic(api_key=key).messages.create(
            model="claude-haiku-4-5", max_tokens=5,
            messages=[{"role": "user", "content": "ok"}],
        )
        return []
    except Exception as e:
        s = str(e)
        if "credit balance" in s:
            return ["❌ APIクレジットが尽きています。console.anthropic.com で入金してください"]
        if "authentication" in s.lower():
            return ["❌ APIキーが無効です"]
        return [f"⚠ APIを確認できませんでした: {type(e).__name__}"]


def _parse_stamp(s: str):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", s or "")
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)


def check_obsidian_run(now=None) -> list:
    """obsidian-linker（main.py）の実行結果の印を見る。

    - 前回の実行が全部エラー → ❌ / 一部エラー → ⚠
    - エラー0件の成功（処理0件の正常終了を含む）が OBSIDIAN_STALE_HOURS 以上ない → ❌
      ただし、その間に一部エラーで動いていて上の ⚠ を出しているなら二重に鳴らさない
    """
    now = now or datetime.now(JST)
    issues = []

    last_run, last_run_at = None, None
    if OBSIDIAN_LAST_RUN.exists():
        try:
            last_run = json.loads(OBSIDIAN_LAST_RUN.read_text(encoding="utf-8"))
            last_run_at = _parse_stamp(last_run.get("at", ""))
        except (OSError, ValueError, AttributeError):
            issues.append(f"⚠ {OBSIDIAN_LAST_RUN.name} を読めませんでした")
            last_run = None

    partial_recent = False
    if last_run:
        st = last_run.get("status")
        when = last_run_at.strftime("%m/%d %H:%M") if last_run_at else "日時不明"
        detail = f"処理{last_run.get('processed', '?')}件 / エラー{last_run.get('errors', '?')}件"
        if last_run.get("note"):
            detail += f" / {last_run['note']}"
        if st == "failed":
            issues.append(f"❌ obsidian-linker の前回実行が失敗（{when} / {detail}）")
        elif st == "partial":
            issues.append(f"⚠ obsidian-linker の前回実行で一部エラー（{when} / {detail}）")
            partial_recent = bool(
                last_run_at and (now - last_run_at).total_seconds() / 3600 <= OBSIDIAN_STALE_HOURS
            )

    if not OBSIDIAN_LAST_SUCCESS.exists():
        if not partial_recent:
            issues.append(f"⚠ {OBSIDIAN_LAST_SUCCESS.name} がありません（一度も成功していない可能性）")
        return issues
    try:
        last_ok = _parse_stamp(OBSIDIAN_LAST_SUCCESS.read_text(encoding="utf-8"))
    except OSError:
        issues.append(f"⚠ {OBSIDIAN_LAST_SUCCESS.name} を読めませんでした")
        return issues
    if last_ok is None:
        issues.append(f"⚠ {OBSIDIAN_LAST_SUCCESS.name} の日時を読み取れませんでした")
        return issues
    hours = (now - last_ok).total_seconds() / 3600
    if hours > OBSIDIAN_STALE_HOURS and not partial_recent:
        issues.append(
            f"❌ obsidian-linker が {hours:.0f}時間 成功していません（最後の成功: {last_ok.strftime('%m/%d %H:%M')}）"
        )
    return issues


def check_staleness() -> list:
    """各ログの最後の成功からの経過時間を見る。"""
    issues = check_obsidian_run()
    now = datetime.now(JST)
    for fname, limit in STALE_HOURS.items():
        p = OUTPUT_DIR / fname
        if not p.exists():
            issues.append(f"⚠ {fname} がありません（一度も動いていない可能性）")
            continue
        last = None
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=== 完了" in line:
                    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                    if m:
                        last = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
        except OSError:
            issues.append(f"⚠ {fname} を読めませんでした")
            continue
        if last is None:
            issues.append(f"⚠ {fname} に成功記録がありません")
        else:
            hours = (now - last).total_seconds() / 3600
            if hours > limit:
                issues.append(f"❌ {fname} が {hours:.0f}時間 成功していません（最後: {last.strftime('%m/%d %H:%M')}）")
    return issues


def check_input_starvation() -> list:
    """Vaultに人間由来のノートが入っているか（配管が動いていても水が無い状態の検知）。"""
    problem = vault_problem(complete=True)
    if problem:
        return [f"❌ {problem}"]
    try:
        cutoff = datetime.now(JST) - timedelta(days=INPUT_STARVE_DAYS)
        pat = re.compile(r"(20\d{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])")
        count = 0
        for d in HUMAN_DIRS:
            folder = VAULT / d
            if not folder.exists():
                continue
            for p in folder.rglob("*.md"):
                m = pat.search(p.stem)
                when = None
                if m:
                    try:
                        when = datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=JST)
                    except ValueError:
                        when = None
                if when is None:
                    when = file_date(p)
                if when >= cutoff:
                    count += 1
        if count < MIN_HUMAN_NOTES:
            return [
                f"⚠ 直近{INPUT_STARVE_DAYS}日の人のノートが {count}件しかありません"
                f"（目安 {MIN_HUMAN_NOTES}件以上）。"
                "自動処理は動いていますが材料が足りません（知見の昇華も止まります）"
            ]
        return []
    except Exception as e:
        return [f"⚠ Vaultの入力状況を確認できませんでした: {type(e).__name__}"]


# ── LINE通知 ──────────────────────────────────────
def send_line(text: str) -> bool:
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    to = os.environ.get("LINE_USER_ID")
    if not token or not to:
        log("LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID が環境変数にありません")
        return False
    import requests
    try:
        r = requests.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"to": to, "messages": [{"type": "text", "text": text[:4900]}]},
            timeout=20,
        )
        # 投げっぱなしにしない。200以外は本文込みで残す
        if r.status_code != 200:
            log(f"LINE送信失敗 HTTP {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        log(f"LINE送信失敗: {type(e).__name__}: {e}")
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true", help="LINE疎通確認")
    a = ap.parse_args()

    if a.test:
        ok = send_line("🔔 brain-mieru 見張りの疎通確認です。これが届いていれば通知経路は生きています。")
        log("テスト送信: " + ("成功" if ok else "失敗"))
        sys.exit(0 if ok else 1)

    log("=== 見張り開始 ===")
    issues = []
    for name, fn in [
        ("タスク", check_tasks),
        ("API", check_api),
        ("鮮度", check_staleness),
        ("入力", check_input_starvation),
    ]:
        try:
            found = fn()
        except Exception as e:
            found = [f"⚠ {name}の確認自体に失敗: {type(e).__name__}"]
        for i in found:
            log(f"  {i}")
        issues += found

    if not issues:
        log("異常なし。通知しません。")
        return

    body = (
        f"🚨 brain-mieru 異常検知 ({datetime.now(JST).strftime('%m/%d %H:%M')})\n\n"
        + "\n\n".join(issues)
        + "\n\nログ: brain-mieru\\obsidian-linker\\output\\"
    )
    if a.dry_run:
        log("--dry-run のため送信しません。送る予定の内容:")
        print("\n" + body)
        return
    log("LINE送信: " + ("成功" if send_line(body) else "失敗"))


if __name__ == "__main__":
    main()
