"""
X ログインセッション保存スクリプト（一回きり・手動実行用）改良版

使い方:
    cd C:\\Users\\taisei10\\Desktop\\brain-mieru\\x-briefing
    python login_x.py

1. ブラウザが開くので X にログインする
   ★重要★「Googleで続ける」は使わないこと！
   （Googleが自動操作ブラウザを弾くため、ほぼ確実に失敗します）
   → 電話番号 / メールアドレス / ユーザー名 ＋ パスワード でログインする
   → Xのパスワードを持っていない場合は、先にスマホ等の普段の環境で
     X の「設定 → セキュリティとアカウントアクセス → パスワード」から設定しておく

2. ログインが完了すると自動で検知して auth.json を保存する（Enter不要）
   最大10分待つので、認証コード入力などもゆっくりでOK

※ auth.json はログイン情報そのものなので GitHub に push しないこと（.gitignore設定済み）
※ セッションが失効すると LINE に警報が来るので、その時はこれを再実行
"""

import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

AUTH_STATE = Path(__file__).parent / "auth.json"
TIMEOUT_SEC = 600  # ログイン完了を最大10分待つ


def has_auth_token(ctx) -> bool:
    """auth_token cookie（ログイン済みの証跡）があるか確認"""
    try:
        return any(c.get("name") == "auth_token" for c in ctx.cookies())
    except Exception:
        return False


with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    ctx = browser.new_context(locale="ja-JP", viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    page.goto("https://x.com/login")

    print("=" * 50)
    print("ブラウザで X にログインしてください。")
    print("★「Googleで続ける」は使わず、ユーザー名＋パスワードで！")
    print("ログイン完了を自動検知します（Enter不要・最大10分待機）...")
    print("=" * 50)

    ok = False
    for i in range(TIMEOUT_SEC):
        if has_auth_token(ctx):
            ok = True
            break
        time.sleep(1)
        if i % 30 == 29:
            print(f"  ...待機中（{(i + 1) // 60}分{(i + 1) % 60}秒経過）")

    if not ok:
        print("⚠ タイムアウト：ログインを確認できませんでした。auth.json は保存していません。")
        print("  もう一度実行し、ユーザー名＋パスワードでログインしてください。")
        browser.close()
        sys.exit(1)

    # ログイン直後のcookie確定を少し待ってから保存
    time.sleep(3)
    ctx.storage_state(path=str(AUTH_STATE))
    browser.close()

print(f"✅ ログインを確認し、保存しました: {AUTH_STATE}")
print("次回の main.py 実行から自動でこのセッションを使います。")
print("動作テスト: run.bat をダブルクリック → last_run.log と LINE通知を確認")
