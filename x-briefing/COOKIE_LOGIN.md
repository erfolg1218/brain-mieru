# X ログイン（Cookie方式）の手順

Chrome for Testing でのログインは X に「ログインを一時的に制限」されるため、
**普段使いの Chrome でログイン済みの Cookie（auth_token と ct0）を借りる方式**に変えた。

```
普段のChrome（ログイン済み）
   ↓ auth_token と ct0 をコピー
.env（X_AUTH_TOKEN / X_CT0）
   ↓ python make_auth.py
auth.json（Playwright 用のログイン状態）
   ↓
main.py が毎回読み込む。ダメならLINEに「Cookieを更新して」と通知
```

| ファイル | 役割 | git |
|---|---|---|
| `.env` | Cookieの値を保存 | 上げない（gitignore済み） |
| `auth.json` | make_auth.py が作るログイン状態 | 上げない（gitignore済み） |
| `make_auth.py` | .env → auth.json を作る＋ログイン確認 | 上げる |
| `x_auth.py` | main.py / make_auth.py 共通の部品 | 上げる |

---

## 1. 普段の Chrome から auth_token と ct0 をコピーする

> 作業時間 5分。**この2つの値はパスワードと同じ**。LINE・メール・チャット（Claudeとの会話も含む）に貼らないこと。

1. **普段使いの Chrome** で <https://x.com> を開く。
   自分のホーム画面（タイムライン）が出ていればログイン済み。出ていなければ普通にログインする。
2. キーボードで **F12** を押す（または `Ctrl` + `Shift` + `I`）。
   画面の右か下に「デベロッパーツール」という英語だらけの枠が出る。
3. 枠の上の方にあるタブから **「Application」**（日本語表示なら **「アプリケーション」**）をクリック。
   見当たらないときはタブ列の右端の **`>>`** を押すと出てくる。
4. 左の一覧で **「Storage」→「Cookies」** の左の三角 ▶ を押して開き、
   **`https://x.com`** をクリック。
   右側に Cookie の表（Name / Value / Domain …）が出る。
5. 表の上の **「Filter」** 欄に `auth_token` と入力する。1行だけ残る。
6. その行の **Value** 欄（英数字40文字くらい）を **ダブルクリック** → `Ctrl` + `A` → `Ctrl` + `C` でコピー。
7. x-briefing フォルダの **`.env` をメモ帳で開き**、次の行に貼り付ける。
   ```
   X_AUTH_TOKEN=ここに貼り付け
   ```
8. Filter 欄を `ct0` に変えて、同じように Value（英数字160文字くらい）をコピーし、
   ```
   X_CT0=ここに貼り付け
   ```
9. `.env` を上書き保存する。
   - メモ帳で「名前を付けて保存」になった場合は、**ファイルの種類を「すべてのファイル」** にして `.env` で保存（`.env.txt` にならないように）。
   - 値を `" "` で囲む必要はない。前後にスペースを入れない。
10. F12 の枠は × で閉じてOK。

> **注意：Chrome で X から「ログアウト」しないこと。** ログアウトすると auth_token が無効になり、もう一度この手順が必要になる。
> タブを閉じる・Chromeを終了するのは問題なし。

`.env` の X 部分はこうなる（値はダミー）：

```env
X_AUTH_TOKEN=0123456789abcdef0123456789abcdef01234567
X_CT0=abcdef0123456789...（長い）
```

---

## 2. auth.json を作る

PowerShell で x-briefing フォルダに移動して実行：

```powershell
cd C:\Users\taisei10\Desktop\brain-mieru\x-briefing
python make_auth.py
```

| 表示 | 意味 |
|---|---|
| `[OK] Xにログインできました。` | 完了。`python main.py` で動作確認 |
| `[NG] .env の X_AUTH_TOKEN が空です` | 手順1の7〜9をやり直す（保存漏れ・`.env.txt` になっていないか） |
| `[NG] Xのログインが切れています` | Chrome側でログインし直してから値をコピーし直す |
| `[NG] Xアカウントがロック/制限されています` | 普段のChromeでXを開き、表示される案内に従って解除 |

ネット確認をせず作るだけなら `python make_auth.py --no-check`。

---

## 3. LINE に「Xにログインできません」が来たら

main.py は毎回、最初に auth.json でログインできるか確認する。
ダメなとき（auth.json が無い・壊れている・期限切れ・ログアウトされた）は LINE にこう届き、その回の巡回は中止する：

```
⚠️ Xブリーフィング：Xにログインできません

理由：Xのログインが切れています（ログイン画面に飛ばされました）。

対処：普段のChromeでXを開き、auth_token と ct0 をコピーして .env を更新 → x-briefing フォルダで python make_auth.py を実行してください。
```

→ **手順1 → 手順2 をもう一度やるだけ**。

---

## 4. main.py への組み込み（初回だけ）

`python apply_cookie_login.py` を実行すると、以下の書き換えを自動で行う（先に main.py.bak へバックアップ）。手で直す場合は次のとおり。

main.py の中で `browser.new_context(storage_state="auth.json")` のように auth.json を読んでいる行を、次のように置き換える。

```python
# ファイル先頭の import に追加
import sys
from x_auth import open_x_context, AuthError, notify_auth_error
```

```python
# 変更前
browser = p.chromium.launch(headless=True)
context = browser.new_context(storage_state="auth.json")

# 変更後
browser = p.chromium.launch(headless=True)
try:
    context = open_x_context(browser)   # auth.json を読む＋ログイン確認
except AuthError as e:
    notify_auth_error(str(e))           # LINE に「Cookieを更新して make_auth.py を実行」
    browser.close()
    sys.exit(1)
```

- `open_x_context` は auth.json を読み、x.com/home でログインできているかを確認してからコンテキストを返す。
- 確認に成功すると、Xから更新された最新の Cookie を auth.json に書き戻す（ct0 の入れ替わり対策）。
- `load_dotenv()` は main.py で今まで通り先に呼んでおくこと（LINE のトークンを読むため）。

---

## 補足

- Cookie の寿命は X 側次第。普段の Chrome でログアウトしなければ、通常は数か月〜年単位で持つ。
- 1日2回（08:00 / 20:00）程度の巡回なら問題になりにくいが、巡回間隔を極端に短くするとアカウント制限の原因になる。
- headless のままだと X に弾かれる場合は、普段の Chrome のアドレス欄に `chrome://version` と入れ、「ユーザー エージェント」の値を `.env` の `X_USER_AGENT=` に貼ると、より普段の Chrome に近づく。
