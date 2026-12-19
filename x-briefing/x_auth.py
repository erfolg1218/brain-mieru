"""
x_auth.py — X（旧Twitter）のログイン状態（auth.json）を扱う共通部品

make_auth.py と main.py の両方から使う。
  - auth.json（Playwright の storage_state）を読み込んで中身をチェック
  - そのCookieで本当にXにログインできているかを確認
  - ダメなら LINE に「Cookieを更新して make_auth.py を実行」と通知

秘密情報（トークン類）は全て .env から os.getenv() で読む。コードに直書きしない。
"""

import json
import os
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
AUTH_PATH = BASE_DIR / "auth.json"

REQUIRED_COOKIES = ("auth_token", "ct0")

# headless Chromium の既定UAには "HeadlessChrome" が入りXに弾かれやすいので、
# 普通の Windows 版 Chrome のUAに差し替える。.env の X_USER_AGENT で上書き可。
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

FIX_HINT = (
    "普段のChromeでXを開き、auth_token と ct0 をコピーして .env を更新 → "
    "x-briefing フォルダで python make_auth.py を実行してください。"
)


class AuthError(Exception):
    """auth.json が使えない（無い・壊れている・期限切れ・ログアウト済み）"""


# ---------------------------------------------------------------------------
# auth.json の読み込み・チェック（ネット接続なしでできる確認）
# ---------------------------------------------------------------------------
def load_storage_state(path=AUTH_PATH) -> dict:
    """auth.json を読み込み、必要なCookieが揃っていて期限内かを確認して返す。"""
    path = Path(path)
    if not path.exists():
        raise AuthError(f"{path.name} が見つかりません。")

    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise AuthError(f"{path.name} が読めません（{e.__class__.__name__}）。")

    cookies = {c.get("name"): c for c in state.get("cookies", []) if isinstance(c, dict)}
    now = time.time()
    for name in REQUIRED_COOKIES:
        c = cookies.get(name)
        if not c or not c.get("value"):
            raise AuthError(f"{path.name} に {name} がありません。")
        expires = c.get("expires", -1)
        if isinstance(expires, (int, float)) and 0 < expires < now:
            raise AuthError(f"{path.name} の {name} が期限切れです。")
    return state


# ---------------------------------------------------------------------------
# Playwright でログイン状態を確認
# ---------------------------------------------------------------------------
def new_x_context(browser, storage_state):
    """storage_state（dict かパス）付きでXを開くためのブラウザコンテキストを作る。"""
    return browser.new_context(
        storage_state=storage_state,
        user_agent=os.getenv("X_USER_AGENT") or DEFAULT_USER_AGENT,
        locale="ja-JP",
        timezone_id="Asia/Tokyo",
        viewport={"width": 1280, "height": 900},
    )


_LOGGED_IN_SELECTOR = (
    '[data-testid="SideNav_AccountSwitcher_Button"], '
    '[data-testid="AppTabBar_Profile_Link"]'
)


def check_logged_in(context, timeout_sec: float = 25) -> None:
    """x.com/home を開いてログインできているか確認する。ダメなら AuthError。"""
    page = context.new_page()
    try:
        try:
            page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=30_000)
        except Exception as e:  # ネットワーク不通など
            raise AuthError(f"x.com に接続できませんでした（{e.__class__.__name__}）。")

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            url = page.url
            if "/account/access" in url:
                raise AuthError("Xアカウントがロック/制限されています。普段のChromeでXを開いて解除してください。")
            if "/login" in url or "/i/flow/login" in url or url.rstrip("/") in ("https://x.com", "https://twitter.com"):
                raise AuthError("Xのログインが切れています（ログイン画面に飛ばされました）。")
            if page.locator(_LOGGED_IN_SELECTOR).count() > 0:
                break
            page.wait_for_timeout(500)
        else:
            raise AuthError("Xのホーム画面が表示されず、ログインを確認できませんでした。")

        # Xが無効なトークンを消しに来た場合は Cookie から auth_token が消える
        names = {c["name"] for c in context.cookies("https://x.com")}
        if "auth_token" not in names:
            raise AuthError("Xに auth_token を無効化されました（期限切れ/ログアウト済み）。")
    finally:
        page.close()


def open_x_context(browser, path=AUTH_PATH, verify: bool = True, save_back: bool = True):
    """
    main.py 用：auth.json を読み、ログイン済みのコンテキストを返す。
    使えない場合は AuthError を投げる。
    save_back=True なら確認後の最新Cookie（ct0の更新など）を auth.json に書き戻す。
    """
    path = Path(path)
    state = load_storage_state(path)
    context = new_x_context(browser, state)
    if verify:
        try:
            check_logged_in(context)
        except AuthError:
            context.close()
            raise
        if save_back:
            context.storage_state(path=str(path))
    return context


# ---------------------------------------------------------------------------
# LINE 通知
# ---------------------------------------------------------------------------
def notify_auth_error(reason: str) -> bool:
    """LINE に Cookie 更新のお願いを送る。送れたら True。"""
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    user_id = os.getenv("LINE_USER_ID")
    text = f"⚠️ Xブリーフィング：Xにログインできません\n\n理由：{reason}\n\n対処：{FIX_HINT}"
    print(text)
    if not token or not user_id:
        print("[x_auth] LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID が .env にないため LINE 通知はスキップ")
        return False
    try:
        r = requests.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"to": user_id, "messages": [{"type": "text", "text": text}]},
            timeout=15,
        )
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        print(f"[x_auth] LINE 通知に失敗: {e}")
        return False
