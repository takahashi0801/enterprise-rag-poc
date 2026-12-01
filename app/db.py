"""SQLiteデータモデルと初期化。SQLの?プレースホルダで値を受け取る。"""
from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
from pathlib import Path
from typing import Iterator


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
    login_id TEXT NOT NULL UNIQUE,
    employee_id TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('employee', 'doc_admin', 'sys_admin')),
    is_active INTEGER NOT NULL CHECK(is_active IN (0,1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS departments (
    department_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    is_active INTEGER NOT NULL CHECK(is_active IN (0,1))
);
CREATE TABLE IF NOT EXISTS memberships (
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    department_id TEXT NOT NULL REFERENCES departments(department_id),
    PRIMARY KEY (user_id, department_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    session_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    csrf_token TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PUBLISHED','STOPPED','DELETED')),
    public_all INTEGER NOT NULL CHECK(public_all IN (0,1)),
    current_version_id TEXT REFERENCES document_versions(version_id),
    created_by INTEGER NOT NULL REFERENCES users(user_id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS document_acl (
    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    department_id TEXT NOT NULL REFERENCES departments(department_id),
    PRIMARY KEY(doc_id, department_id)
);
CREATE TABLE IF NOT EXISTS document_versions (
    version_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    stored_path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    index_state TEXT NOT NULL CHECK(index_state IN ('PENDING','READY','FAILED')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_refs (
    source_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES document_versions(version_id) ON DELETE CASCADE,
    chunk_id TEXT NOT NULL UNIQUE,
    location TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    request_id TEXT,
    action TEXT NOT NULL,
    target_id TEXT,
    outcome TEXT NOT NULL,
    happened_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_memberships_department ON memberships(department_id);
CREATE INDEX IF NOT EXISTS idx_acl_department ON document_acl(department_id);
CREATE INDEX IF NOT EXISTS idx_versions_doc ON document_versions(doc_id);
CREATE INDEX IF NOT EXISTS idx_source_version ON source_refs(version_id);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(happened_at);
"""


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), timeout=20, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=20000")
    return db


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def initialize(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (data_dir / "documents").mkdir(parents=True, exist_ok=True, mode=0o700)
    (data_dir / "chroma").mkdir(parents=True, exist_ok=True, mode=0o700)
    path = data_dir / "app.db"
    with transaction(path) as db:
        db.executescript(DDL)
        for did, name in (("G001", "技術部"), ("G002", "人事部"), ("G003", "開発部")):
            db.execute("INSERT OR IGNORE INTO departments VALUES (?, ?, 1)", (did, name))
    try:
        path.chmod(0o600)
    except OSError:
        pass


def audit(db: sqlite3.Connection, actor: int | None, request_id: str | None,
          action: str, target: str | None, outcome: str) -> None:
    """質問本文、パスワード、Cookie、生のトークンを保存しない。"""
    db.execute("""INSERT INTO audit_events(actor_user_id,request_id,action,target_id,outcome,happened_at)
                  VALUES(?,?,?,?,?,?)""", (actor, request_id, action, target, outcome, utcnow()))
