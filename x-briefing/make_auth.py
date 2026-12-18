"""
普段使いの Chrome から X のログインcookieをコピーして auth.json を作るスクリプト
（Playwrightの窓でログインできない・制限された場合のバイパス搬入路）

事前準備（普段のChromeで）:
    1. Chrome で https://x.com を開く（ログイン済みであること）
    2. F12 キーで開発者ツールを開く
    3. 上のタブから「アプリケーション」(Application) を選ぶ
    4. 左メニュー「Cookie」→「https://x.com」をクリック
    5. 一覧から次の2つの「値」をコピーしておく:
         - auth_token  （英数字40文字くらい）
         - ct0         （長い英数字）

使い方:
    cd C:\\Users\\taisei10\\Desktop\\brain-mieru\\x-briefing
    python make_auth.py
    → 聞かれたら auth_token と ct0 を貼り付けて Enter

※ 値はこのPC内の auth.json に保存されるだけで、外部には送信しない
※ auth.json は .gitignore 済み。GitHubにpushしないこと
※ 普段のChromeでXから「ログアウト」するとこのcookieも失効するので注意
  （ログアウトせずブラウザを閉じるだけならOK）
"""

import json
from pathlib import Path

AUTH_STATE = Path(__file__).parent / "auth.json"


def build_cookie(name: str, value: str) -> dict:
    return {
        "name": name,
        "value": value,
        "domain": ".x.com",
        "path": "/",
        "expires": -1,          # セッション扱い（Playwrightはこれで送信する）
        "httpOnly": name == "auth_token",
        "secure": True,
        "sameSite": "None",
    }


def main():
    print("=" * 50)
    print("普段のChromeからコピーした値を貼り付けてください")
    print("（F12 → アプリケーション → Cookie → https://x.com）")
    print("=" * 50)

    auth_token = input("auth_token の値: ").strip().strip('"')
    ct0 = input("ct0 の値: ").strip().strip('"')

    if not auth_token or not ct0:
        print("⚠ 両方の値が必要です。もう一度実行してください。")
        return

    state = {
        "cookies": [
            build_cookie("auth_token", auth_token),
            build_cookie("ct0", ct0),
        ],
        "origins": [],
    }

    AUTH_STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(f"✅ 保存しました: {AUTH_STATE}")
    print("動作テスト: run.bat をダブルクリック → last_run.log と LINE通知を確認")


if __name__ == "__main__":
    main()
