#!/usr/bin/env python3
"""架空文書6件×架空ユーザー15人のACLを、管理者用の既存APIで照合する。"""
from __future__ import annotations

import getpass
import sys

try:
    import httpx
except ImportError:
    print("httpxが必要です。RAGの.venvを有効にしてください。", file=sys.stderr)
    raise SystemExit(2)

from create_users import SetupError, api, fetch_users, load_manifest, local_url

# 文書100件セットの最初の10件に含まれる、ACL試験向け6ファイル。
DOC_CASES = [
    ("RAGT001", "RAGT001_Pod_Pendingの初動調査.txt", True, []),
    ("RAGT006", "RAGT006_CrashLoopBackOffのログ採取.docx", False, ["G001"]),
    ("RAGT007", "RAGT007_FastAPI_API入力検証.txt", False, ["G003"]),
    ("RAGT008", "RAGT008_入社アカウント発行.pdf", False, ["G004"]),
    ("RAGT009", "RAGT009_遅刻早退の申告.docx", False, ["G002"]),
    ("RAGT010", "RAGT010_貸与備品返却.txt", False, ["G005"]),
]


def run(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="サンプル15ユーザー×6文書のACLを既存APIでテストします")
    p.add_argument("--url", default="http://127.0.0.1:8000")
    args = p.parse_args(argv)
    try:
        url = local_url(args.url)
        records = load_manifest()["users"]
        login = input("システム管理者のログインID: ").strip()
        password = getpass.getpass("システム管理者のパスワード: ")
        if not login or not password:
            raise SetupError("管理者アカウントが必要です")
        with httpx.Client(base_url=url, timeout=httpx.Timeout(30,connect=10), trust_env=False) as client:
            api(client, "POST", "/api/login", json={"login_id": login, "password": password})
            if api(client, "GET", "/api/me").get("role") != "sys_admin":
                raise SetupError("sys_admin権限が必要です")
            users = fetch_users(client)[0]
            docs = {}
            page = 1
            while True:
                items = api(client, "GET", "/api/documents", params={"page": page})["items"]
                for row in items:
                    if row["display_name"] in docs:
                        raise SetupError(f"同名文書が複数あります: {row['display_name']}")
                    docs[row["display_name"]] = row
                if len(items) < 50:
                    break
                page += 1
            tested = failed = missing_users = missing_docs = 0
            for corpus_id, name, public, dept_ids in DOC_CASES:
                doc = docs.get(name)
                if not doc:
                    print(f"[未登録文書] {corpus_id} {name}")
                    missing_docs += 1
                    continue
                if doc["status"] != "PUBLISHED" or not doc.get("current_version_id"):
                    print(f"[文書未公開] {corpus_id}")
                    failed += 1
                    continue
                # ACL設定自体が期待値と一致するか先に確認する。
                if bool(doc["public_all"]) != public or set(doc["department_ids"]) != set(dept_ids):
                    print(f"[ACL設定不一致] {corpus_id}")
                    failed += 1
                for u in records:
                    server_user = users.get(u["login_id"])
                    if not server_user:
                        missing_users += 1
                        continue
                    if server_user["employee_id"] != u["employee_id"]:
                        print(f"[社員ID不一致] {u['login_id']}")
                        failed += 1
                        continue
                    expected = bool(u["is_active"]) and (public or bool(set(u["department_ids"]) & set(dept_ids)))
                    actual = api(client, "GET", f'/api/documents/{doc["doc_id"]}/access-check',
                                 params={"employee_id":u["employee_id"]})["allowed"]
                    tested += 1
                    if actual != expected:
                        failed += 1
                        print(f"[不一致] {corpus_id} / {u['login_id']}: 期待={expected}, 実際={actual}")
                print(f"[確認] {corpus_id}")
            print(f"ACLテスト：照合={tested}組、不一致={failed}、文書未登録={missing_docs}件、ユーザー未登録によるスキップ={missing_users}組")
            if tested == 0 or failed > 0 or missing_docs > 0 or missing_users > 0:
                print("全件一致ではありません。未登録の文書やユーザーがあれば登録後に再検証してください。")
                return 1
            print("OK：6文書×15ユーザー=90通りのACLが期待値と一致しました。")
            return 0
    except (SetupError, KeyError, OSError, ValueError, TypeError) as exc:
        print(f"エラー：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
