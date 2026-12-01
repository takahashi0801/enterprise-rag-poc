"""初期設定用CLI。パスワードは対話入力し、ソースコードへ埋め込まない。"""
import argparse
import getpass
import secrets
import sqlite3
from .config import Settings
from .db import initialize, transaction, utcnow
from .security import hash_password


def init_admin(settings: Settings) -> None:
    with transaction(settings.database) as db:
        exists = db.execute("SELECT 1 FROM users WHERE role='sys_admin' LIMIT 1").fetchone()
        if exists:
            print("システム管理者は既に登録されています。追加作成はWeb管理画面で行ってください。")
            return
    login_id = input("初期管理者のログインID [admin]: ").strip() or "admin"
    employee_id = input("初期管理者の社員ID [9000]: ").strip() or "9000"
    password = getpass.getpass("管理者パスワード（12文字以上）: ")
    confirm = getpass.getpass("パスワード（確認）: ")
    if password != confirm:
        raise SystemExit("パスワードが一致しません")
    try:
        digest = hash_password(password)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    with transaction(settings.database) as db:
        db.execute("""INSERT INTO users(login_id,employee_id,password_hash,role,is_active,created_at)
                      VALUES(?,?,?,'sys_admin',1,?)""", (login_id, employee_id, digest, utcnow()))
    print("管理者アカウントを作成しました。ブラウザからログインできます。")


def seed_demo(settings: Settings) -> None:
    print("練習用の架空ユーザーを作成します（本番の社員データは使用しないでください）。")
    users = [("user001", "1001", "G001"), ("user002", "1002", "G002"),
             ("user003", "1003", "G003")]
    with transaction(settings.database) as db:
        for login, employee, dept in users:
            if db.execute("SELECT 1 FROM users WHERE login_id=?", (login,)).fetchone():
                print(f"{login}: 登録済みのため変更しません")
                continue
            secret = secrets.token_urlsafe(18)
            cur = db.execute("""INSERT INTO users(login_id,employee_id,password_hash,role,is_active,created_at)
                                VALUES(?,?,?,'employee',1,?)""",
                             (login, employee, hash_password(secret), utcnow()))
            db.execute("INSERT INTO memberships VALUES (?,?)", (cur.lastrowid, dept))
            print(f"{login} ({dept}) の初期パスワード: {secret}")
    print("パスワードを安全な場所に控え、実験後は変更してください。")


def main():
    parser = argparse.ArgumentParser(description="社内ナレッジ検索AIのDB初期化/デモアカウント")
    parser.add_argument("command", choices=["init", "seed-demo"])
    opts = parser.parse_args()
    settings = Settings()
    initialize(settings.data_dir)
    if opts.command == "init":
        init_admin(settings)
    else:
        seed_demo(settings)


if __name__ == "__main__":
    main()
