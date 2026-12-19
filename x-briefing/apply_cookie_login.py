"""
apply_cookie_login.py — main.py を Cookie ログイン方式（COOKIE_LOGIN.md 4章）に書き換える

x-briefing フォルダで:
    python apply_cookie_login.py

やること:
  1. main.py を main.py.bak にバックアップ（既に .bak があれば上書きしない）
  2. browser.new_context(storage_state=...) の行を open_x_context(...) ＋ LINE通知に置き換え
  3. import sys / from x_auth import ... を追加
  4. リポジトリの .gitignore に auth.json が無ければ追記
置き換え箇所が見つからない・複数ある場合は何も変更せずに止まる。
"""

import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAIN = HERE / "main.py"
BAK = HERE / "main.py.bak"
IMPORT_LINE = "from x_auth import open_x_context, AuthError, notify_auth_error"

# パターンB: ctx_options["storage_state"] = ...  →  ctx = browser.new_context(**ctx_options)
KW_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<ctx>\w+)\s*=\s*(?P<browser>\w+)\.new_context\(\*\*(?P<opts>\w+)\)\s*$"
)
CTX_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<ctx>\w+)\s*=\s*(?P<browser>\w+)\.new_context\((?P<args>.*storage_state.*)\)\s*$"
)


def main() -> None:
    if not MAIN.exists():
        sys.exit(f"[NG] {MAIN} が見つかりません。x-briefing フォルダで実行してください。")

    raw = MAIN.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        sys.exit("[NG] main.py が UTF-8 ではありません。変更していません。")
    if "open_x_context(" in text:
        print("[OK] main.py は既に Cookie 方式になっています（変更なし）")
        return

    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines) if CTX_RE.match(line)]
    path_arg = ""
    if not hits:
        kw_hits = [i for i, line in enumerate(lines) if KW_RE.match(line)]
        if len(kw_hits) == 1:
            opts = KW_RE.match(lines[kw_hits[0]])["opts"]
            ss_re = re.compile(rf"""^\s*{opts}\[["']storage_state["']\]\s*=\s*(?P<expr>.+?)\s*$""")
            exprs = [ss_re.match(l)["expr"] for l in lines if ss_re.match(l)]
            if len(exprs) == 1:
                hits = kw_hits
                path_arg = f", {exprs[0]}"
    if len(hits) != 1:
        print(f"[NG] 置き換える行が {len(hits)} か所見つかりました（1か所のはず）。main.py は変更していません。")
        for i, line in enumerate(lines):
            if "new_context" in line or "storage_state" in line:
                print(f"  {i + 1}行目: {line.strip()}")
        sys.exit(1)

    # 1. バックアップ
    if BAK.exists():
        print(f"[i] {BAK.name} は既にあるので上書きしません")
    else:
        shutil.copy2(MAIN, BAK)
        print(f"[OK] {BAK.name} にバックアップしました")

    # 2. 置き換え
    i = hits[0]
    m = CTX_RE.match(lines[i]) or KW_RE.match(lines[i])
    ind, ctx, br = m["indent"], m["ctx"], m["browser"]
    step = "    " if "\t" not in ind else "\t"
    lines[i:i + 1] = [
        f"{ind}try:",
        f"{ind}{step}{ctx} = open_x_context({br}{path_arg})  # auth.json を読む＋ログイン確認",
        f"{ind}except AuthError as e:",
        f"{ind}{step}notify_auth_error(str(e))  # LINE に「Cookieを更新して make_auth.py を実行」",
        f"{ind}{step}{br}.close()",
        f"{ind}{step}sys.exit(1)",
    ]
    print(f"[OK] {i + 1}行目を open_x_context に置き換えました")

    # 3. import 追加（先頭のトップレベル import 群の最後の行の後ろ）
    last_import = -1
    for j, line in enumerate(lines):
        if line.startswith(("import ", "from ")):
            last_import = j
        elif last_import >= 0 and line.strip() and not line.startswith(("#", " ", "\t", ")")):
            break
    add = []
    if not any(re.match(r"^import sys\b|^import .*\bsys\b", l) for l in lines):
        add.append("import sys")
    add.append(IMPORT_LINE)
    lines[last_import + 1:last_import + 1] = add
    print(f"[OK] import を追加しました: {', '.join(add)}")

    newline = "\r\n" if "\r\n" in text else "\n"
    out = (newline.join(lines) + newline).encode("utf-8")
    MAIN.write_bytes((b"\xef\xbb\xbf" if bom else b"") + out)

    if "load_dotenv" not in text:
        print("[!] main.py に load_dotenv() が見当たりません。LINE通知に .env が必要です。")

    # 4. .gitignore に auth.json
    gi = HERE.parent / ".gitignore"
    if gi.exists() and "auth.json" not in gi.read_text(encoding="utf-8"):
        with gi.open("a", encoding="utf-8") as f:
            f.write("\n# X ログイン状態（Cookie入り・コミット禁止）\nauth.json\n")
        print("[OK] .gitignore に auth.json を追加しました")

    print("\n完了。元に戻すときは main.py.bak を main.py に名前変更してください。")


if __name__ == "__main__":
    main()
