#!/usr/bin/env python3
"""社内RAG向け架空ユーザー15人を、既存FastAPIを通して一括登録する。

- dry-runはHTTPアクセスもファイル変更もしない。
- 管理者ログインとCSRFトークンを使用する。SQLiteを直接書き換えない。
- パスワードはWSL内で生成・0600保存。ネットワークへ送るのはローカルAPIだけ。
- 既存ユーザーと衝突したら停止。既存の設定を黙って修正しない。
- 途中失敗からの再実行は既登録をスキップし、無効化だけ未完了なら再試行する。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path
from urllib.parse import urlparse

try:
    import httpx
except ImportError:
    print("httpxが必要です。RAGの .venv を有効にしてください。", file=sys.stderr)
    raise SystemExit(2)

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "users.json"
SECRETS = HERE / "credentials.local.json"
DATASET = "rag_demo_users_15_v1"


class SetupError(Exception):
    """安全に処理を中断するための例外。"""


def local_url(value: str) -> str:
    """管理者資格情報を誤って外部サーバへ送信しないよう制限。"""
    u = urlparse(value)
    if (u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1")
            or u.username or u.password or u.query or u.fragment or u.path not in ("", "/")):
        raise SetupError("接続先はローカルのみ対応です: http://127.0.0.1:8000")
    return value.rstrip("/")


def load_manifest() -> dict:
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    users = data["users"]
    if data.get("dataset") != DATASET or len(users) != 15:
        raise SetupError("ユーザー一覧の識別子または件数が不正です")
    names = [u["login_id"] for u in users]
    employee_ids = [u["employee_id"] for u in users]
    if len(names) != len(set(names)) or len(employee_ids) != len(set(employee_ids)):
        raise SetupError("ユーザー一覧のログインIDまたは社員IDが重複しています")
    depts = data["departments"]
    for u in users:
        if (not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", u["login_id"])
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", u["employee_id"])
                or u["role"] not in ("employee", "doc_admin")
                or not isinstance(u["is_active"], bool)
                or any(d not in depts for d in u["department_ids"])):
            raise SetupError(f"不正なユーザー定義: {u['login_id']}")
    return data


def api(client: httpx.Client, method: str, path: str, expected: int = 200, **kwargs) -> dict:
    try:
        resp = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise SetupError(f"{method} {path}: 通信に失敗しました: {exc}") from exc
    if resp.status_code != expected:
        # パスワードやCookie、CSRF値を出力しない。
        try:
            obj = resp.json()
            detail = (obj.get("error") or {}).get("message") or obj.get("detail") or "APIエラー"
        except (ValueError, AttributeError):
            detail = "APIエラー"
        raise SetupError(f"{method} {path}: HTTP {resp.status_code}: {str(detail)[:160]}")
    try:
        return resp.json()
    except ValueError as exc:
        raise SetupError(f"{method} {path}: JSON形式ではありません") from exc


def fetch_users(client: httpx.Client) -> tuple[dict, dict]:
    """50件ずつ全ページ取得。ログインID/社員IDの衝突を防止する。"""
    by_login, by_employee = {}, {}
    page = 1
    while True:
        rows = api(client, "GET", "/api/users", params={"page": page})["items"]
        for item in rows:
            by_login[item["login_id"]] = item
            by_employee[item["employee_id"]] = item
        if len(rows) < 50:
            break
        page += 1
        if page > 2000:
            raise SetupError("ユーザー一覧のページ上限を超えました")
    return by_login, by_employee


def validate_existing(records: list[dict], existing: tuple[dict, dict]) -> list[tuple[dict, dict]]:
    """該当する既存アカウントを特定。元の設定に差があれば停止する。"""
    by_login, by_employee = existing
    found = []
    for user in records:
        row = by_login.get(user["login_id"])
        conflict = by_employee.get(user["employee_id"])
        if conflict and (not row or conflict["user_id"] != row["user_id"]):
            raise SetupError(f"社員ID {user['employee_id']} が別アカウントで使用されています")
        if row:
            if row["employee_id"] != user["employee_id"]:
                raise SetupError(f"ログインID {user['login_id']} は別の社員IDで使用されています")
            if row["role"] != user["role"] or set(row["department_ids"]) != set(user["department_ids"]):
                raise SetupError(f"{user['login_id']} の既存ロール/所属部門が異なります。自動変更せず停止します")
            if user["is_active"] and not row["is_active"]:
                raise SetupError(f"{user['login_id']} は既存DBで無効です。自動有効化はしません")
            found.append((user, row))
    return found


def read_credentials(path: Path, records: list[dict]) -> dict[str, str] | None:
    """既存のパスワードを再利用する。秘密ファイルの不適切な権限は拒否する。"""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise SetupError(f"認証情報ファイルが通常ファイルではありません: {path}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SetupError(f"認証情報ファイルの権限が広すぎます: chmod 600 {path}")
    obj = json.loads(path.read_text(encoding="utf-8"))
    if obj.get("dataset") != DATASET:
        raise SetupError("認証情報のデータセット識別子が一致しません")
    stored = obj.get("users", {})
    expected = {u["login_id"]: u["employee_id"] for u in records}
    if set(stored) != set(expected):
        raise SetupError("認証情報のユーザー数またはログインIDが異なります")
    for login, emp_id in expected.items():
        entry = stored[login]
        if entry.get("employee_id") != emp_id or len(entry.get("password", "")) < 12:
            raise SetupError(f"認証情報ファイルの内容が一致しません: {login}")
    return {login: stored[login]["password"] for login in expected}


def create_credentials(path: Path, records: list[dict]) -> dict[str, str]:
    """生成して永続化するまで、サンプルアカウントをAPIで作成しない。"""
    values = {u["login_id"]: secrets.token_urlsafe(24) for u in records}
    payload = {"dataset": DATASET, "note": "ローカルRAG学習用・秘密情報。Gitに登録しないこと",
               "users": {u["login_id"]: {"employee_id": u["employee_id"], "password": values[u["login_id"]]}
                         for u in records}}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        # linkはファイルが存在していた場合に上書きしない。生成中断時にも再実行安全。
        try:
            os.link(tmp, path, follow_symlinks=False)
        except FileExistsError as exc:
            raise SetupError("認証情報ファイルが同時に作成されました。再実行してください") from exc
    finally:
        if fd is not None:
            os.close(fd)
        tmp.unlink(missing_ok=True)
    return values


def ensure_departments(client: httpx.Client, headers: dict, targets: dict[str, str]) -> None:
    existing = {row["department_id"]: row for row in api(client, "GET", "/api/departments")["items"]}
    for did, name in targets.items():
        if did in existing:
            if existing[did]["name"] != name or not existing[did]["is_active"]:
                raise SetupError(f"既存の部門 {did} の名前/有効状態が異なります。変更せず停止します")
        else:
            api(client, "POST", "/api/departments", expected=201,
                json={"department_id": did, "name": name}, headers=headers)
            print(f"[部門追加] {did}: {name}", flush=True)


def apply_users(client: httpx.Client, headers: dict, records: list[dict],
                current: tuple[dict, dict], passwords: dict[str, str], limit: int) -> tuple[int, int, int]:
    by_login, _ = current
    new_count, skipped, disabled_fixed = 0, 0, 0
    for user in records:
        login = user["login_id"]
        previous = by_login.get(login)
        if previous:
            if not user["is_active"] and previous["is_active"]:
                api(client, "PATCH", f'/api/users/{previous["user_id"]}',
                    json={"is_active": False}, headers=headers)
                disabled_fixed += 1
                print(f"[無効化完了] {login}", flush=True)
            else:
                skipped += 1
                print(f"[既登録スキップ] {login}", flush=True)
            continue
        if new_count >= limit:
            continue
        body = {"login_id": login, "employee_id": user["employee_id"],
                "password": passwords[login], "role": user["role"],
                "department_ids": user["department_ids"]}
        created = api(client, "POST", "/api/users", expected=201, json=body, headers=headers)
        new_count += 1
        print(f"[新規登録] {login}: user_id={created['user_id']}", flush=True)
        if not user["is_active"]:
            api(client, "PATCH", f'/api/users/{created["user_id"]}',
                json={"is_active": False}, headers=headers)
            print(f"[無効化完了] {login}", flush=True)
    return new_count, skipped, disabled_fixed


def verify_all(client: httpx.Client, records: list[dict]) -> tuple[int, int]:
    current = fetch_users(client)
    found = validate_existing(records, current)
    missing = [u["login_id"] for u in records if u["login_id"] not in current[0]]
    incorrect = [u["login_id"] for u, row in found if bool(row["is_active"]) != u["is_active"]]
    for name in incorrect:
        print(f"[未完了] {name}: 有効状態が想定と異なります")
    print(f"確認結果：存在={len(found)}/15、未登録={len(missing)}、有効状態の不一致={len(incorrect)}")
    if missing:
        print("未登録ユーザー: " + ", ".join(missing))
    return len(missing), len(incorrect)


def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="RAG学習用ユーザー15人を既存APIで一括登録します")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--limit", type=int, help="この実行で新規作成する最大人数。まず5人を推奨")
    group.add_argument("--all", action="store_true", help="未登録者をすべて登録")
    group.add_argument("--verify-only", action="store_true", help="DB内の登録状況だけを確認し、変更しない")
    parser.add_argument("--dry-run", action="store_true", help="一覧表示のみ。通信もDB変更もなし")
    args = parser.parse_args(argv)
    try:
        url = local_url(args.url)
        manifest = load_manifest()
        records = manifest["users"]
        if args.limit is not None and args.limit < 1:
            raise SetupError("--limitは1以上にしてください")
        print(f"対象：{len(records)}人。部門：{len(manifest['departments'])}。", flush=True)
        if args.dry_run:
            for user in records:
                print(f"{user['login_id']:<12} {user['employee_id']:<8} {user['role']:<10} "
                      f"部門={','.join(user['department_ids']) or '(なし)'} "
                      f"{'有効' if user['is_active'] else '無効'}")
            print("※ dry-runでは通信・DB変更・パスワード生成を行いません。")
            return 0
        login = input("システム管理者のログインID: ").strip()
        password = getpass.getpass("システム管理者のパスワード: ")
        if not login or not password:
            raise SetupError("管理者ログインIDとパスワードが必要です")
        with httpx.Client(base_url=url, timeout=httpx.Timeout(30.0, connect=10.0), trust_env=False) as client:
            api(client, "POST", "/api/login", json={"login_id": login, "password": password})
            session = api(client, "GET", "/api/me")
            if session.get("role") != "sys_admin":
                raise SetupError("sys_adminロールの管理者で実行してください")
            headers = {"X-CSRF-Token": session["csrf_token"]}
            existing = fetch_users(client)
            found = validate_existing(records, existing)
            creds = read_credentials(SECRETS, records)
            if args.verify_only:
                missing, incorrect = verify_all(client, records)
                return 0 if missing == 0 and incorrect == 0 else 1
            if creds is None:
                if found:
                    raise SetupError("該当するアカウントがDBに存在しますが認証情報ファイルがありません。"
                                     "以前のcredentials.local.jsonを復元してください。新しいパスワードは生成しません")
                creds = create_credentials(SECRETS, records)
                print(f"[認証情報作成] {SECRETS.name}（パーミッション600、Git管理対象外）", flush=True)
            ensure_departments(client, headers, manifest["departments"])
            limit = len(records) if args.all else (args.limit if args.limit is not None else 5)
            new_count, skipped, fixed = apply_users(client, headers, records, existing, creds, limit)
            print(f"登録処理結果：新規={new_count}人、既登録スキップ={skipped}人、無効化補完={fixed}人")
            verify_all(client, records)
            print("個別のテスト用パスワードは show_credentials.py で確認できます")
            return 0
    except (SetupError, OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"エラー：{exc}", file=sys.stderr)
        print("途中停止した場合は原因を確認して再実行できます。既存ユーザーは自動削除しません。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
