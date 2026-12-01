"""FastAPIアプリ本体（開発設計書v3.0のF-01～F-15 / UI-01～07）。

学習ポイント:
- DB上のFK→PKは『関係の定義』、SQLの検索は『処理でたどる順番』。
- ログイン中のユーザーはCookie→sessions→usersで確定し、リクエストの社員IDは信用しない。
- SQLで閲覧可能なdoc_id+現行version_idを取得してからChromaDB検索する。
- 検索後と出典表示時にも最新ACLを再検査する。
"""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from typing import Iterator

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .config import Settings
from .db import audit, connect, initialize, utcnow
from .engine import ChromaStore, LocalOllama
from .extract import EXTENSIONS, extract, chunk_passages
from .schemas import AclIn, DepartmentIn, LoginIn, QuestionIn, UserIn, UserPatch
from .security import (SESSION_COOKIE, allowed_versions, can_read, departments_for_user,
                       hash_password, hash_secret, make_session, require_role,
                       require_user, revoke_user_sessions, verify_password)


# 起動時に読む設定。RAG_DEBUG=1で詳細ログ、0で非表示。
# 質問・文書・LLMの本文は通常ログに出さず、専用スイッチもONのときだけ出す。
_RAG_DEBUG = os.getenv("RAG_DEBUG", "0").strip().lower() in ("1", "on", "true")
_RAG_DEBUG_CONTENT = (_RAG_DEBUG and os.getenv("RAG_DEBUG_CONTENT", "0").strip() == "1")
_rag_logger = logging.getLogger("rag.learning")
_rag_logger.propagate = False
if not _rag_logger.handlers:
    _handler = logging.StreamHandler()  # Uvicorn実行中のターミナルへ出力
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [RAG] %(message)s"))
    _rag_logger.addHandler(_handler)
_rag_logger.setLevel(logging.DEBUG if _RAG_DEBUG else logging.WARNING)


def _rag_debug(request: Request, stage: str, **values: object) -> None:
    """同じリクエストIDで処理段階を記録する。reprで改行をエスケープする。"""
    if not _RAG_DEBUG:
        return
    details = " ".join(f"{key}={value!r}" for key, value in values.items())
    _rag_logger.debug("request_id=%s stage=%s %s", request.state.request_id, stage, details)


def _is_insufficient_answer(answer: str) -> bool:
    """LLMの回答全文が根拠不足メッセージのときだけ根拠不足と判定する。

    本文の途中に同じ文言が引用された場合には、正常な回答まで消さない。
    """
    normalized = re.sub(r"[。．.!！\s]+$", "", answer.strip())
    return normalized == "参照できる社内資料では確認できません"


def _cited_hit_numbers(answer: str, number_of_hits: int) -> tuple[list[int], bool]:
    """回答の[資料N]を、認可済みhitsの1始まりの番号へ変換する。

    出典IDそのものはLLM出力から取得しない。LLM出力は信頼できないため、
    資料番号が範囲外なら「不正な引用あり」として検出する。
    """
    matches = re.findall(r"\[資料\s*(\d+)\]", answer)
    numbers: list[int] = []
    has_invalid = False
    for raw in matches:
        number = int(raw)
        if not 1 <= number <= number_of_hits:
            has_invalid = True
            continue
        if number not in numbers:
            numbers.append(number)
    return numbers, has_invalid


class TooManyRequests(HTTPException):
    def __init__(self):
        super().__init__(429, "ログイン試行が多すぎます。時間を置いて再試行してください")


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:20].upper()


def _display_name(name: str) -> str:
    # ブラウザ側はtextContentで挿入する。ファイル保存パスには名前を使わない。
    name = Path(name or "").name.strip().replace("\x00", "")
    if not name or len(name) > 180:
        raise HTTPException(422, "ファイル名が不正です")
    return name


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    initialize(settings.data_dir)
    app = FastAPI(title="社内ナレッジ検索AI", version="1.0.1", docs_url="/api/docs")
    app.state.settings = settings
    app.state.ollama = LocalOllama(settings.ollama_url, settings.embed_model, settings.llm_model)
    app.state.vector = None  # 最初の索引/検索時にChromaDBを初期化する
    app.state.login_trials = defaultdict(deque)  # PoC単一プロセスでの簡易レート制限

    assets = Path(__file__).parent / "static"
    app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    def get_db() -> Iterator[sqlite3.Connection]:
        db = connect(settings.database)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def auth(request: Request, db: sqlite3.Connection = Depends(get_db)) -> dict:
        return require_user(request, db)

    def doc_admin(user: dict = Depends(auth)) -> dict:
        require_role(user, "doc_admin", "sys_admin")
        return user

    def sys_admin(user: dict = Depends(auth)) -> dict:
        require_role(user, "sys_admin")
        return user

    def vector() -> ChromaStore:
        if app.state.vector is None:
            app.state.vector = ChromaStore(settings.chroma_dir)
        return app.state.vector

    def require_embed_compatibility(db: sqlite3.Connection) -> None:
        row = db.execute("SELECT value FROM system_settings WHERE key='embedding_model'").fetchone()
        if row and row["value"] != settings.embed_model:
            raise HTTPException(409, "Embeddingモデルが登録時と異なります。既存索引を再作成してください")
        if not row:
            db.execute("INSERT INTO system_settings VALUES ('embedding_model',?)", (settings.embed_model,))

    def _login_limit(request: Request) -> None:
        address = request.client.host if request.client else "unknown"
        now = time.monotonic()
        hits = app.state.login_trials[address]
        while hits and hits[0] < now - 60:
            hits.popleft()
        if len(hits) >= 8:
            raise TooManyRequests()
        hits.append(now)

    def _assert_valid_depts(db: sqlite3.Connection, ids: list[str]) -> list[str]:
        unique = list(dict.fromkeys(ids))
        for did in unique:
            row = db.execute("SELECT is_active FROM departments WHERE department_id=?", (did,)).fetchone()
            if not row or not row["is_active"]:
                raise HTTPException(422, f"部門IDが存在しないか無効です: {did}")
        return unique

    def _user_view(db: sqlite3.Connection, u: dict) -> dict:
        return {"user_id": u["user_id"], "login_id": u["login_id"],
                "employee_id": u["employee_id"], "role": u["role"],
                "is_active": bool(u["is_active"]),
                "department_ids": departments_for_user(db, u["user_id"])}

    def _doc_row(db: sqlite3.Connection, did: str) -> sqlite3.Row:
        d = db.execute("SELECT * FROM documents WHERE doc_id=? AND status!='DELETED'", (did,)).fetchone()
        if not d:
            raise HTTPException(404, "文書が見つかりません")
        return d

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        http_started = time.perf_counter()
        request.state.request_id = "REQ" + uuid.uuid4().hex[:16].upper()
        # 他サイトからのログイン要求を防ぐ。非ブラウザクライアントはOriginなしの場合あり。
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlparse
                parsed = urlparse(origin)
                if parsed.scheme not in ("http", "https") or parsed.netloc != request.headers.get("host"):
                    return JSONResponse(status_code=403, content={"error": {
                        "code": "INVALID_ORIGIN", "message": "許可されていない送信元です"},
                        "request_id": request.state.request_id})
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        _rag_debug(request, "http_complete", method=request.method, path=request.url.path,
                   status=response.status_code,
                   total_ms=round((time.perf_counter() - http_started) * 1000, 1))
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, err: HTTPException):
        return JSONResponse(status_code=err.status_code, content={"error": {
            "code": {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                     409: "CONFLICT", 413: "TOO_LARGE", 422: "INVALID_INPUT",
                     429: "RATE_LIMIT", 503: "SERVICE_UNAVAILABLE"}.get(err.status_code, "ERROR"),
            "message": str(err.detail)}, "request_id": request.state.request_id})

    @app.exception_handler(RequestValidationError)
    async def input_error(request: Request, err: RequestValidationError):
        return JSONResponse(status_code=422, content={"error": {"code": "INVALID_INPUT",
            "message": "入力内容が不正です"}, "request_id": request.state.request_id})

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(assets / "index.html")

    @app.get("/api/health", include_in_schema=False)
    def health(request: Request, user: dict = Depends(sys_admin)):
        return {"status": "ok", "version": "1.0.1", "request_id": request.state.request_id}

    # F-01 ログイン。ログイン時はまだセッションが無いためCSRFヘッダは不要。
    @app.post("/api/login")
    def login(body: LoginIn, request: Request, db: sqlite3.Connection = Depends(get_db)):
        _login_limit(request)
        candidate = db.execute("SELECT * FROM users WHERE login_id=?", (body.login_id,)).fetchone()
        if not candidate or not candidate["is_active"] or not verify_password(candidate["password_hash"], body.password):
            audit(db, candidate["user_id"] if candidate else None,
                  request.state.request_id, "login", None, "DENIED")
            db.commit()  # HTTPExceptionによるrollbackで失敗監査が消えないよう確定する。
            raise HTTPException(401, "ログインIDまたはパスワードが違います")
        raw, _ = make_session(db, candidate["user_id"], settings.session_hours)
        audit(db, candidate["user_id"], request.state.request_id, "login", None, "SUCCESS")
        # FastAPIのyield依存関係の終了処理はHTTP応答送信後になる場合がある。
        # Cookieを返す前にセッションを確定しないと、直後の/api/meが401になる。
        db.commit()
        response = JSONResponse({"message": "ログインしました", "user": _user_view(db, candidate)})
        response.set_cookie(SESSION_COOKIE, raw, httponly=True, secure=settings.cookie_secure,
                            samesite="lax", max_age=settings.session_hours * 3600, path="/")
        return response

    @app.get("/api/me")
    def me(user: dict = Depends(auth), db: sqlite3.Connection = Depends(get_db)):
        view = _user_view(db, user)
        view["csrf_token"] = user["csrf_token"]
        return view

    # F-14 ログアウト: Cookieは破棄するだけでなくDB側セッションも失効させる。
    @app.post("/api/logout")
    def logout(request: Request, user: dict = Depends(auth), db: sqlite3.Connection = Depends(get_db)):
        db.execute("UPDATE sessions SET revoked_at=? WHERE session_hash=?", (utcnow(), user["session_hash"]))
        audit(db, user["user_id"], request.state.request_id, "logout", None, "SUCCESS")
        db.commit()
        response = JSONResponse({"message": "ログアウトしました"})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # F-02～06, F-10 質問→SQL権限判定→Chroma類似検索→LLM。
    @app.post("/api/questions")
    def question(body: QuestionIn, request: Request, user: dict = Depends(auth),
                 db: sqlite3.Connection = Depends(get_db)):
        question_text = body.question.strip()
        if not question_text:
            raise HTTPException(422, "質問を入力してください")
        _rag_debug(request, "question_received", user_id=user["user_id"],
                   question_chars=len(question_text), top_k=settings.top_k,
                   distance_limit=settings.max_cosine_distance)
        if _RAG_DEBUG_CONTENT:
            _rag_debug(request, "question_content", preview=question_text[:300])
        started = time.perf_counter()
        accessible = allowed_versions(db, user["user_id"])
        _rag_debug(request, "acl_pre_filter", accessible_versions=len(accessible),
                   elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        if not accessible:
            audit(db, user["user_id"], request.state.request_id, "question", None, "NO_ACCESSIBLE_DOCS")
            db.commit()
            return {"status": "insufficient_evidence", "answer": "参照できる社内資料では確認できません",
                    "sources": [], "request_id": request.state.request_id}
        require_embed_compatibility(db)
        started = time.perf_counter()
        query_vector = app.state.ollama.embed([question_text])[0]
        _rag_debug(request, "embedding", model=settings.embed_model,
                   dimensions=len(query_vector),
                   elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        started = time.perf_counter()
        candidates = vector().search(query_vector, accessible, settings.top_k)
        _rag_debug(request, "vector_search", requested_top_k=settings.top_k,
                   candidates=len(candidates),
                   elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        for rank, hit in enumerate(candidates, 1):
            _rag_debug(request, "vector_candidate", rank=rank, chunk_id=hit.chunk_id,
                       doc_id=hit.doc_id, distance=round(hit.distance, 4))
            if _RAG_DEBUG_CONTENT:
                _rag_debug(request, "chunk_content", rank=rank, preview=hit.text[:200])

        accessible_pairs = {(d["doc_id"], d["version_id"]) for d in accessible}
        hits = []
        for hit in candidates:
            # F-03: ベクトルDBのメタデータだけでは信用しない。SQLiteの最新版/ACLで再照合。
            if (hit.doc_id, hit.version_id) not in accessible_pairs:
                _rag_debug(request, "chunk_excluded", chunk_id=hit.chunk_id,
                           reason="not_in_current_acl")
                continue
            if hit.distance > settings.max_cosine_distance:
                _rag_debug(request, "chunk_excluded", chunk_id=hit.chunk_id,
                           reason="distance_limit", distance=round(hit.distance, 4))
                continue
            src = db.execute("""SELECT s.source_id FROM source_refs s
                                JOIN document_versions v ON s.version_id=v.version_id
                                WHERE s.source_id=? AND s.chunk_id=? AND v.doc_id=? AND v.version_id=?""",
                             (hit.source_id, hit.chunk_id, hit.doc_id, hit.version_id)).fetchone()
            if not src:
                _rag_debug(request, "chunk_excluded", chunk_id=hit.chunk_id,
                           reason="source_reference_mismatch")
            elif not can_read(db, user["user_id"], hit.doc_id):
                _rag_debug(request, "chunk_excluded", chunk_id=hit.chunk_id,
                           reason="acl_denied")
            else:
                hits.append(hit)
                _rag_debug(request, "chunk_accepted", chunk_id=hit.chunk_id,
                           distance=round(hit.distance, 4))
        _rag_debug(request, "context_selected", chunks=len(hits))
        if not hits:
            audit(db, user["user_id"], request.state.request_id, "question", None, "INSUFFICIENT")
            db.commit()
            return {"status": "insufficient_evidence", "answer": "参照できる社内資料では確認できません",
                    "sources": [], "request_id": request.state.request_id}

        # 推論時間は回答生成処理だけを計測する。
        started = time.perf_counter()
        answer = app.state.ollama.answer(question_text, hits)
        _rag_debug(request, "llm_generate", model=settings.llm_model, attempt=1,
                   answer_chars=len(answer),
                   elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        # 本文は別スイッチONのときだけ表示する。
        if _RAG_DEBUG_CONTENT:
            _rag_debug(request, "llm_content", attempt=1, preview=answer[:1000])

        # LLMに渡した全候補ではなく、回答文で引用された[資料N]のみを出典にする。
        # 出典IDはLLM出力を信用せず、認可済みhitsからサーバ側で解決する。
        cited_numbers, has_invalid_citation = _cited_hit_numbers(answer, len(hits))
        insufficient = _is_insufficient_answer(answer)
        # 「根拠のある回答」と「根拠不足の定型文」の混在は矛盾した出力。
        # 文字列の有無だけで判定せず、回答全文と比較して区別する。
        mixed_insufficient = ("参照できる社内資料では確認できません" in answer
                              and not insufficient)
        _rag_debug(request, "citation_check", attempt=1, cited_numbers=cited_numbers,
                   invalid=has_invalid_citation, insufficient=insufficient,
                   contradictory=mixed_insufficient)

        # 小型LLMが資料番号を付け忘れる場合があるため、同じ許可済み資料で1回だけ再生成。
        # Pythonが推測で[資料1]を付けると誤った出典になるため、絶対に補完しない。
        if not insufficient and (not cited_numbers or has_invalid_citation or mixed_insufficient):
            _rag_debug(request, "llm_retry_triggered", reason="citation_or_answer_format")
            retry_instruction = (
                "\n\n【回答形式を再確認】上記の質問に再回答してください。"
                "根拠がある場合は、回答冒頭に必ず実在する[資料1]等を記載し、"
                "その資料の内容だけで回答してください。無関係な資料は使わないでください。"
                "根拠がある回答には『参照できる社内資料では確認できません』を併記しないでください。"
                "根拠が一切なければ、その定型文1行だけを出力してください。"
                "存在しない資料番号は書かないでください。"
            )
            started = time.perf_counter()
            answer = app.state.ollama.answer(question_text + retry_instruction, hits)
            _rag_debug(request, "llm_generate", model=settings.llm_model, attempt=2,
                       answer_chars=len(answer),
                       elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
            if _RAG_DEBUG_CONTENT:
                _rag_debug(request, "llm_content", attempt=2, preview=answer[:1000])
            cited_numbers, has_invalid_citation = _cited_hit_numbers(answer, len(hits))
            insufficient = _is_insufficient_answer(answer)
            mixed_insufficient = ("参照できる社内資料では確認できません" in answer
                                  and not insufficient)
            _rag_debug(request, "citation_check", attempt=2, cited_numbers=cited_numbers,
                       invalid=has_invalid_citation, insufficient=insufficient,
                       contradictory=mixed_insufficient)

        if insufficient or has_invalid_citation or not cited_numbers or mixed_insufficient:
            # 引用がない / 存在しない番号を引用 / 根拠不足の場合は出典を付けない。
            # 不正な引用を根拠があるかのように画面へ表示しない。
            status = "insufficient_evidence" if insufficient else "citation_unverified"
            _rag_debug(request, "question_result", status=status, sources=0)
            visible_answer = ("参照できる社内資料では確認できません" if insufficient else
                              "回答に有効な出典番号がありません。再度質問するか、資料を確認してください。")
            audit(db, user["user_id"], request.state.request_id, "question", None, status.upper())
            db.commit()
            return {"status": status, "answer": visible_answer, "sources": [],
                    "request_id": request.state.request_id}

        sources = []
        for number in cited_numbers:
            h = hits[number - 1]  # LLMの[資料1]はhits[0]に対応
            # 回答生成中に公開範囲が変わっていないか、返却直前にも確認する。
            if not can_read(db, user["user_id"], h.doc_id):
                continue
            row = db.execute("""SELECT d.display_name FROM documents d
                                WHERE d.doc_id=? AND d.status='PUBLISHED'
                                  AND d.current_version_id=?""",
                             (h.doc_id, h.version_id)).fetchone()
            if not row:
                continue
            sources.append({"label": f"資料{number}", "source_id": h.source_id,
                            "doc_id": h.doc_id, "document": row["display_name"],
                            "location": h.location, "distance": round(h.distance, 3)})
        if len(sources) != len(cited_numbers):
            _rag_debug(request, "question_result", status="citation_unverified",
                       reason="citation_acl_recheck_failed", sources=0)
            # 1件でも閲覧権限を再確認できなければ、回答と全出典を返さない。
            audit(db, user["user_id"], request.state.request_id, "question", None, "CITATIONS_REVOKED")
            db.commit()
            return {"status": "citation_unverified", "answer":
                    "出典を確認できなかったため回答を表示できません。再度質問してください。",
                    "sources": [], "request_id": request.state.request_id}

        _rag_debug(request, "question_result", status="answered", sources=len(sources),
                   cited_numbers=cited_numbers)
        audit(db, user["user_id"], request.state.request_id, "question", None, "ANSWERED")
        db.commit()
        return {"status": "answered", "answer": answer, "sources": sources,
                "request_id": request.state.request_id}

    # F-05 出典を開くたびに権限/公開状態/現行版を再検証。
    @app.get("/api/sources/{source_id}")
    def source(source_id: str, user: dict = Depends(auth), db: sqlite3.Connection = Depends(get_db)):
        row = db.execute("""SELECT s.source_id,s.chunk_id,s.location,v.doc_id,v.version_id,
                                  d.display_name,d.current_version_id,d.status
                            FROM source_refs s
                            JOIN document_versions v ON v.version_id=s.version_id
                            JOIN documents d ON d.doc_id=v.doc_id
                            WHERE s.source_id=?""", (source_id,)).fetchone()
        if (not row or row["status"] != "PUBLISHED" or row["current_version_id"] != row["version_id"]
                or not can_read(db, user["user_id"], row["doc_id"])):
            raise HTTPException(404, "出典が見つかりません")
        text = vector().get_document(row["chunk_id"])
        if text is None:
            raise HTTPException(404, "出典が見つかりません")
        return {"source_id": row["source_id"], "doc_id": row["doc_id"],
                "document": row["display_name"], "location": row["location"],
                "excerpt": text}

    @app.get("/api/documents/{doc_id}/file")
    def original(doc_id: str, user: dict = Depends(auth), db: sqlite3.Connection = Depends(get_db)):
        if not can_read(db, user["user_id"], doc_id):
            raise HTTPException(404, "文書が見つかりません")
        row = db.execute("""SELECT d.display_name,v.stored_path,v.mime_type FROM documents d
                            JOIN document_versions v ON d.current_version_id=v.version_id AND v.doc_id=d.doc_id
                            WHERE d.doc_id=? AND d.status='PUBLISHED' AND v.index_state='READY'""",
                         (doc_id,)).fetchone()
        if not row:
            raise HTTPException(404, "文書が見つかりません")
        path = Path(row["stored_path"]).resolve()
        if not path.is_relative_to(settings.documents_dir.resolve()) or not path.is_file():
            raise HTTPException(404, "文書が見つかりません")
        return FileResponse(path, filename=row["display_name"], media_type=row["mime_type"])

    def _index_file(data: bytes, filename: str, doc_id: str, request: Request,
                    user: dict, db: sqlite3.Connection, *,
                    precomputed: list | None = None, keep_stopped: bool = False) -> dict:
        index_started = time.perf_counter()
        _rag_debug(request, "index_start", doc_id=doc_id, extension=Path(filename).suffix,
                   bytes=len(data))
        if len(data) > settings.max_file_mb * 1024 * 1024:
            raise HTTPException(413, "ファイルサイズの上限を超えました")
        passages = precomputed if precomputed is not None else chunk_passages(
            extract(data, filename), settings.chunk_size, settings.chunk_overlap)
        if len(passages) > 2000:
            raise HTTPException(422, "チャンク数が上限を超えました")
        _rag_debug(request, "index_chunked", doc_id=doc_id, chunks=len(passages))
        require_embed_compatibility(db)
        ext = Path(filename).suffix.lower()
        version_id = _new_id("V")
        stored = settings.documents_dir / (version_id + ext)
        if stored.exists():
            raise HTTPException(409, "保存先IDが競合しました")
        stored.write_bytes(data)
        stored.chmod(0o600)
        digest = hashlib.sha256(data).hexdigest()
        now = utcnow()
        db.execute("""INSERT INTO document_versions(version_id,doc_id,stored_path,mime_type,sha256,index_state,created_at)
                      VALUES(?,?,?,?,?,'PENDING',?)""",
                   (version_id, doc_id, str(stored), EXTENSIONS[ext], digest, now))
        chunks = [{"chunk_id": _new_id("C"), "doc_id": doc_id, "version_id": version_id,
                   "source_id": _new_id("SRC"), "location": p.location, "text": p.text}
                  for p in passages]
        for chunk in chunks:
            db.execute("""INSERT INTO source_refs(source_id,version_id,chunk_id,location,created_at)
                          VALUES(?,?,?,?,?)""", (chunk["source_id"], version_id, chunk["chunk_id"],
                                                chunk["location"], now))
        # ステージング中はcurrent_version_idを変更しない。検索結果に未完成版を混ぜない。
        db.commit()
        try:
            started = time.perf_counter()
            embeddings = app.state.ollama.embed([c["text"] for c in chunks])
            _rag_debug(request, "index_embedding", doc_id=doc_id,
                       vectors=len(embeddings),
                       elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
            started = time.perf_counter()
            vector().add(chunks, embeddings)
            _rag_debug(request, "index_vector_write", doc_id=doc_id,
                       chunks=len(chunks),
                       elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        except Exception:
            _rag_debug(request, "index_failed", doc_id=doc_id)
            db.execute("UPDATE document_versions SET index_state='FAILED' WHERE version_id=?", (version_id,))
            db.commit()
            try:
                vector().delete_version(version_id)
            except Exception:
                pass  # FAILEDは公開対象外。運用時には失敗ログと手動整合性確認が必要。
            raise
        db.execute("UPDATE document_versions SET index_state='READY' WHERE version_id=?", (version_id,))
        if keep_stopped:
            # 公開停止中の文書を版更新しても自動公開しない。
            db.execute("UPDATE documents SET current_version_id=? WHERE doc_id=?", (version_id, doc_id))
        else:
            db.execute("UPDATE documents SET current_version_id=?,status='PUBLISHED' WHERE doc_id=?",
                       (version_id, doc_id))
        audit(db, user["user_id"], request.state.request_id, "document_index", doc_id, "SUCCESS")
        db.commit()  # 新しい公開版をHTTP応答前に確定する
        _rag_debug(request, "index_complete", doc_id=doc_id, chunks=len(chunks),
                   total_ms=round((time.perf_counter() - index_started) * 1000, 1))
        return {"doc_id": doc_id, "version_id": version_id, "index_state": "READY",
                "chunk_count": len(chunks)}

    def _read_upload(file: UploadFile) -> tuple[bytes, str]:
        name = _display_name(file.filename)
        data = file.file.read(settings.max_file_mb * 1024 * 1024 + 1)
        if len(data) > settings.max_file_mb * 1024 * 1024:
            raise HTTPException(413, "ファイルサイズが上限を超えました")
        return data, name

    # F-07 新規登録。未設定のACLは空(=非公開)であり、公開権限の設定をUI-05で行う。
    @app.post("/api/documents", status_code=201)
    def upload_document(request: Request, file: UploadFile = File(...),
                        user: dict = Depends(doc_admin), db: sqlite3.Connection = Depends(get_db)):
        data, name = _read_upload(file)
        # 先にファイルの正当性を検証し、不正ファイルだけで空の文書行を残さない。
        precomputed = chunk_passages(extract(data, name), settings.chunk_size, settings.chunk_overlap)
        doc_id = _new_id("D")
        db.execute("""INSERT INTO documents(doc_id,display_name,status,public_all,current_version_id,created_by,created_at)
                      VALUES(?,?,'STOPPED',0,NULL,?,?)""",
                   (doc_id, name, user["user_id"], utcnow()))
        db.commit()
        return _index_file(data, name, doc_id, request, user, db, precomputed=precomputed)

    @app.post("/api/documents/{doc_id}/versions", status_code=201)
    def upload_version(doc_id: str, request: Request, file: UploadFile = File(...),
                       user: dict = Depends(doc_admin), db: sqlite3.Connection = Depends(get_db)):
        doc = _doc_row(db, doc_id)
        data, name = _read_upload(file)
        return _index_file(data, name, doc_id, request, user, db,
                           keep_stopped=(doc["status"] == "STOPPED"))

    # F-12 文書一覧。管理者のみ利用可能。
    @app.get("/api/documents")
    def list_documents(status: str | None = None, page: int = Query(default=1, ge=1),
                       user: dict = Depends(doc_admin), db: sqlite3.Connection = Depends(get_db)):
        where, values = "WHERE d.status!='DELETED'", []
        if status:
            if status not in ("PUBLISHED", "STOPPED"):
                raise HTTPException(422, "statusが不正です")
            where += " AND d.status=?"
            values.append(status)
        rows = db.execute(f"""SELECT d.*,v.index_state FROM documents d
                          LEFT JOIN document_versions v ON v.version_id=d.current_version_id
                          {where} ORDER BY d.created_at DESC LIMIT 50 OFFSET ?""",
                          (*values, (page-1)*50)).fetchall()
        result = []
        for row in rows:
            obj = dict(row)
            obj["public_all"] = bool(obj["public_all"])
            obj["department_ids"] = [r["department_id"] for r in db.execute(
                "SELECT department_id FROM document_acl WHERE doc_id=? ORDER BY department_id", (obj["doc_id"],))]
            result.append(obj)
        return {"items": result, "page": page}

    # F-11 公開先を更新。既存の文書に対して部門IDをセットで置換する。
    @app.put("/api/documents/{doc_id}/acl")
    def update_acl(doc_id: str, body: AclIn, request: Request, user: dict = Depends(doc_admin),
                   db: sqlite3.Connection = Depends(get_db)):
        _doc_row(db, doc_id)
        departments = _assert_valid_depts(db, body.department_ids)
        db.execute("DELETE FROM document_acl WHERE doc_id=?", (doc_id,))
        for did in departments:
            db.execute("INSERT INTO document_acl(doc_id,department_id) VALUES(?,?)", (doc_id, did))
        db.execute("UPDATE documents SET public_all=? WHERE doc_id=?", (int(body.public_all), doc_id))
        audit(db, user["user_id"], request.state.request_id, "acl_update", doc_id, "SUCCESS")
        db.commit()
        return {"doc_id": doc_id, "public_all": body.public_all, "department_ids": departments}

    # F-13 誰が閲覧できるかをテスト（このAPIだけは対象employee_idを管理者が入力する）。
    @app.get("/api/documents/{doc_id}/access-check")
    def access_check(doc_id: str, employee_id: str, user: dict = Depends(doc_admin),
                     db: sqlite3.Connection = Depends(get_db)):
        d = _doc_row(db, doc_id)
        tested = db.execute("SELECT user_id,is_active FROM users WHERE employee_id=?", (employee_id,)).fetchone()
        if not tested:
            raise HTTPException(404, "対象社員が見つかりません")
        permitted = bool(tested["is_active"]) and can_read(db, tested["user_id"], doc_id)
        return {"doc_id": doc_id, "employee_id": employee_id,
                "department_ids": departments_for_user(db, tested["user_id"]),
                "allowed": permitted,
                "reason": "現在の文書ACLで許可" if permitted else "未公開、無効アカウント、または閲覧許可なし"}

    # F-08 公開停止→出典も即時404。インデックスは残して再公開可能にする。
    @app.post("/api/documents/{doc_id}/unpublish")
    def unpublish(doc_id: str, request: Request, user: dict = Depends(doc_admin),
                  db: sqlite3.Connection = Depends(get_db)):
        _doc_row(db, doc_id)
        db.execute("UPDATE documents SET status='STOPPED' WHERE doc_id=?", (doc_id,))
        audit(db, user["user_id"], request.state.request_id, "document_unpublish", doc_id, "SUCCESS")
        db.commit()
        return {"doc_id": doc_id, "status": "STOPPED"}

    # 便利機能: 明示的な再公開。設計書v3.0のAPI一覧には無いPoC補助API。
    @app.post("/api/documents/{doc_id}/publish")
    def publish(doc_id: str, request: Request, user: dict = Depends(doc_admin),
                db: sqlite3.Connection = Depends(get_db)):
        d = _doc_row(db, doc_id)
        v = db.execute("SELECT index_state FROM document_versions WHERE version_id=?",
                       (d["current_version_id"],)).fetchone()
        if not v or v["index_state"] != "READY":
            raise HTTPException(409, "索引が完成していないため公開できません")
        db.execute("UPDATE documents SET status='PUBLISHED' WHERE doc_id=?", (doc_id,))
        audit(db, user["user_id"], request.state.request_id, "document_publish", doc_id, "SUCCESS")
        db.commit()
        return {"doc_id": doc_id, "status": "PUBLISHED"}

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str, request: Request, user: dict = Depends(doc_admin),
                        db: sqlite3.Connection = Depends(get_db)):
        _doc_row(db, doc_id)
        paths = [r["stored_path"] for r in db.execute(
            "SELECT stored_path FROM document_versions WHERE doc_id=?", (doc_id,))]
        # 削除途中でも検索/原本から見えないよう、DBで公開停止を先行コミット。
        db.execute("UPDATE documents SET status='DELETED', current_version_id=NULL WHERE doc_id=?", (doc_id,))
        db.commit()
        try:
            vector().delete_doc(doc_id)
            for raw in paths:
                path = Path(raw).resolve()
                if path.is_relative_to(settings.documents_dir.resolve()):
                    path.unlink(missing_ok=True)
            db.execute("DELETE FROM document_acl WHERE doc_id=?", (doc_id,))
            db.execute("DELETE FROM document_versions WHERE doc_id=?", (doc_id,))
        except Exception as exc:
            audit(db, user["user_id"], request.state.request_id, "document_delete", doc_id, "PARTIAL")
            raise HTTPException(503, "公開停止しましたが、データ削除が未完了です") from exc
        audit(db, user["user_id"], request.state.request_id, "document_delete", doc_id, "SUCCESS")
        db.commit()
        return {"doc_id": doc_id, "status": "DELETED"}

    # F-15 部門とユーザー管理。ここで変更した所属は次の質問で即反映。
    @app.get("/api/departments")
    def list_departments(user: dict = Depends(doc_admin), db: sqlite3.Connection = Depends(get_db)):
        return {"items": [dict(r) for r in db.execute(
            "SELECT * FROM departments ORDER BY department_id")]}

    @app.post("/api/departments", status_code=201)
    def create_department(body: DepartmentIn, request: Request, user: dict = Depends(sys_admin),
                          db: sqlite3.Connection = Depends(get_db)):
        try:
            db.execute("INSERT INTO departments VALUES(?,?,1)", (body.department_id, body.name))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "部門IDまたは部門名がすでに登録されています") from exc
        audit(db, user["user_id"], request.state.request_id, "department_create", body.department_id, "SUCCESS")
        db.commit()
        return {"department_id": body.department_id, "name": body.name}

    @app.get("/api/users")
    def list_users(page: int = Query(default=1, ge=1), user: dict = Depends(sys_admin),
                   db: sqlite3.Connection = Depends(get_db)):
        people = db.execute("""SELECT user_id,login_id,employee_id,role,is_active FROM users
                               ORDER BY user_id LIMIT 50 OFFSET ?""", ((page-1)*50,)).fetchall()
        return {"items": [_user_view(db, p) for p in people], "page": page}

    @app.post("/api/users", status_code=201)
    def create_user(body: UserIn, request: Request, user: dict = Depends(sys_admin),
                    db: sqlite3.Connection = Depends(get_db)):
        depts = _assert_valid_depts(db, body.department_ids)
        try:
            cursor = db.execute("""INSERT INTO users(login_id,employee_id,password_hash,role,is_active,created_at)
                                  VALUES(?,?,?,?,1,?)""",
                (body.login_id, body.employee_id, hash_password(body.password), body.role, utcnow()))
            new_user_id = cursor.lastrowid
            for did in depts:
                db.execute("INSERT INTO memberships(user_id,department_id) VALUES(?,?)", (new_user_id, did))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "ログインIDまたは社員IDが重複しています") from exc
        audit(db, user["user_id"], request.state.request_id, "user_create", str(new_user_id), "SUCCESS")
        db.commit()
        return {"user_id": new_user_id}

    @app.patch("/api/users/{user_id}")
    def modify_user(user_id: int, body: UserPatch, request: Request, user: dict = Depends(sys_admin),
                    db: sqlite3.Connection = Depends(get_db)):
        current = db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not current:
            raise HTTPException(404, "対象ユーザーが見つかりません")
        depts = None if body.department_ids is None else _assert_valid_depts(db, body.department_ids)
        new_role = body.role if body.role is not None else current["role"]
        is_active = bool(body.is_active) if body.is_active is not None else bool(current["is_active"])
        if user["user_id"] == user_id and (not is_active or new_role != "sys_admin"):
            raise HTTPException(409, "自分自身の管理者権限・有効状態は解除できません")
        if current["role"] == "sys_admin" and (new_role != "sys_admin" or not is_active):
            remaining = db.execute("""SELECT COUNT(*) AS n FROM users
                                      WHERE role='sys_admin' AND is_active=1 AND user_id!=?""", (user_id,)).fetchone()["n"]
            if not remaining:
                raise HTTPException(409, "最後のシステム管理者は無効にできません")
        change_sensitive = (body.role is not None or body.is_active is not None
                            or body.password is not None or depts is not None)
        db.execute("UPDATE users SET role=?,is_active=? WHERE user_id=?", (new_role, int(is_active), user_id))
        if body.password is not None:
            db.execute("UPDATE users SET password_hash=? WHERE user_id=?", (hash_password(body.password), user_id))
        if depts is not None:
            db.execute("DELETE FROM memberships WHERE user_id=?", (user_id,))
            for did in depts:
                db.execute("INSERT INTO memberships(user_id,department_id) VALUES(?,?)", (user_id, did))
        if change_sensitive:
            revoke_user_sessions(db, user_id)
        audit(db, user["user_id"], request.state.request_id, "user_update", str(user_id), "SUCCESS")
        updated = db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        view = _user_view(db, updated)
        db.commit()
        return view

    return app


app = create_app()

