"""
make_auth.py — .env の X_AUTH_TOKEN / X_CT0 から Playwright 用 auth.json を作る

使い方（x-briefing フォルダで）:
    python make_auth.py            # auth.json を作って、Xにログインできるか確認
    python make_auth.py --no-check # 作るだけ（確認しない）

auth.json には秘密のCookieが入る。gitignore 済み。人に渡さないこと。
"""

import argparse
import json
import os
import sys
import time

from dotenv import load_dotenv

from x_auth import AUTH_PATH, BASE_DIR, AuthError, check_logged_in, new_x_context

COOKIE_LIFETIME_SEC = 400 * 24 * 3600  # Chrome のCookie上限と同じ400日


def read_env(name: str) -> str:
    value = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    if not value or value.startswith("ここに"):
        sys.exit(f"[NG] .env の {name} が空です。COOKIE_LOGIN.md の手順で値を貼り付けてください。")
    if any(ch.isspace() for ch in value) or ";" in value or "=" in value:
        sys.exit(f"[NG] .env の {name} に空白や ; = が混ざっています。値だけを貼り付けてください。")
    return value


def build_storage_state(auth_token: str, ct0: str) -> dict:
    expires = int(time.time()) + COOKIE_LIFETIME_SEC
    cookies = []
    for domain in (".x.com", ".twitter.com"):
        cookies.append({
            "name": "auth_token", "value": auth_token, "domain": domain, "path": "/",
            "expires": expires, "httpOnly": True, "secure": True, "sameSite": "None",
        })
        cookies.append({
            "name": "ct0", "value": ct0, "domain": domain, "path": "/",
            "expires": expires, "httpOnly": False, "secure": True, "sameSite": "Lax",
        })
    return {"cookies": cookies, "origins": []}


def main() -> None:
    parser = argparse.ArgumentParser(description="auth.json を .env のCookieから生成")
    parser.add_argument("--no-check", action="store_true", help="Xへのログイン確認をしない")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")
    auth_token = read_env("X_AUTH_TOKEN")
    ct0 = read_env("X_CT0")

    state = build_storage_state(auth_token, ct0)
    AUTH_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    try:
        os.chmod(AUTH_PATH, 0o600)
    except OSError:
        pass
    print(f"[OK] {AUTH_PATH.name} を作成しました")

    if args.no_check:
        return

    print("Xにログインできるか確認中…（20秒ほど）")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = new_x_context(browser, state)
        try:
            check_logged_in(context)
        except AuthError as e:
            print(f"[NG] {e}")
            print("  → Chromeで今もXにログインできているか確認し、値をコピーし直してください。")
            sys.exit(1)
        finally:
            browser.close()
    print("[OK] Xにログインできました。python main.py で動作確認してください。")


if __name__ == "__main__":
    main()
