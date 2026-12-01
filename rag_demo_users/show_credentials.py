#!/usr/bin/env python3
"""WSL内に保存した学習用アカウントの認証情報を、指定ユーザー1件だけ表示する。"""
import argparse
from create_users import SECRETS, load_manifest, read_credentials, SetupError


def run():
    p = argparse.ArgumentParser(description="指定したテストユーザーのIDとパスワードを表示します")
    p.add_argument("login_id", help="例: tech01, hr01, multi01, guest01, disabled01")
    args = p.parse_args()
    users = load_manifest()["users"]
    record = next((u for u in users if u["login_id"] == args.login_id), None)
    if record is None:
        p.error("指定したログインIDはサンプルに存在しません")
    try:
        values = read_credentials(SECRETS, users)
    except (SetupError, ValueError) as exc:
        p.error(str(exc))
    if values is None:
        p.error("認証情報がありません。先にcreate_users.pyを実行してください")
    print(f"ログインID: {args.login_id}")
    print(f"パスワード: {values[args.login_id]}")
    if not record["is_active"]:
        print("注意：このアカウントは無効化されているためログインできません")


if __name__ == "__main__":
    run()
