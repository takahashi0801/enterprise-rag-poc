"""認証、セッション、CSRF。社員IDはクライアントから信用せず、DBで復元する。"""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import sqlite3
from fastapi import HTTPException, Request
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from .db import utcnow

HASHER = PasswordHasher(time_cost=2, memory_cost=32768, parallelism=2)
SESSION_COOKIE = "rag_session"
ROLES = {"employee", "doc_admin", "sys_admin"}


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_password(value: str) -> str:
    if len(value) < 12:
        raise ValueError("パスワードは12文字以上必要です")
    return HASHER.hash(value)


def verify_password(stored: str, attempted: str) -> bool:
    try:
        return HASHER.verify(stored, attempted)
    except (VerifyMismatchError, VerificationError):
        return False


def make_session(db: sqlite3.Connection, user_id: int, hours: int) -> tuple[str, str]:
    raw_session = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    expiry = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    db.execute("INSERT INTO sessions VALUES(?,?,?,?,NULL,?)",
               (hash_secret(raw_session), user_id, csrf, expiry, utcnow()))
    return raw_session, csrf


def require_user(request: Request, db: sqlite3.Connection) -> dict:
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        raise HTTPException(401, detail="ログインが必要です")
    record = db.execute("""SELECT s.session_hash,s.csrf_token,s.expires_at,s.revoked_at,
                         u.user_id,u.login_id,u.employee_id,u.role,u.is_active
                         FROM sessions s JOIN users u ON s.user_id=u.user_id
                         WHERE s.session_hash=?""", (hash_secret(cookie),)).fetchone()
    if (record is None or record["revoked_at"] is not None or not record["is_active"]
            or datetime.fromisoformat(record["expires_at"]) <= datetime.now(timezone.utc)):
        raise HTTPException(401, detail="セッションが無効または期限切れです")
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        given = request.headers.get("X-CSRF-Token", "")
        if not hmac.compare_digest(given, record["csrf_token"]):
            raise HTTPException(403, detail="CSRFトークンが正しくありません")
    return dict(record)


def require_role(user: dict, *roles: str) -> None:
    if user["role"] not in roles:
        raise HTTPException(403, detail="この操作を実行する権限がありません")


def departments_for_user(db: sqlite3.Connection, user_id: int) -> list[str]:
    return [r["department_id"] for r in db.execute("""
        SELECT m.department_id FROM memberships m
        JOIN departments d ON d.department_id=m.department_id
        WHERE m.user_id=? AND d.is_active=1 ORDER BY m.department_id
        """, (user_id,)).fetchall()]


def allowed_versions(db: sqlite3.Connection, user_id: int) -> list[dict]:
    """F-03: memberships→departments→document_acl→documents を照合する。
    全社公開も対象。管理者ロールによるACLバイパスは一切しない。
    """
    rows = db.execute("""
        SELECT d.doc_id, d.current_version_id AS version_id
        FROM documents d
        JOIN document_versions v ON v.version_id=d.current_version_id AND v.doc_id=d.doc_id
        WHERE d.status='PUBLISHED' AND v.index_state='READY'
          AND (d.public_all=1 OR EXISTS (
              SELECT 1 FROM document_acl a
              JOIN memberships m ON m.department_id=a.department_id
              JOIN departments dep ON dep.department_id=a.department_id
              WHERE a.doc_id=d.doc_id AND m.user_id=? AND dep.is_active=1
          ))
        ORDER BY d.doc_id
    """, (user_id,)).fetchall()
    return [dict(r) for r in rows]


def can_read(db: sqlite3.Connection, user_id: int, doc_id: str) -> bool:
    return any(row["doc_id"] == doc_id for row in allowed_versions(db, user_id))


def revoke_user_sessions(db: sqlite3.Connection, user_id: int) -> None:
    db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
               (utcnow(), user_id))
