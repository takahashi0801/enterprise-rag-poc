"""ユニットテストではOllama/ChromaDBをスタブ化し、DB認可を高速に検証する。"""
from dataclasses import replace
import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.db import transaction, utcnow
from app.main import create_app
from app.security import hash_password
from app.engine import Hit


class FakeOllama:
    def embed(self, texts):
        return [[0.1, 0.9] for _ in texts]

    def answer(self, question, hits):
        return "テスト用回答 [資料1] " + hits[0].text[:90]


class FakeVector:
    def __init__(self):
        self.chunks = {}

    def add(self, chunks, embeddings):
        self.chunks.update({c["chunk_id"]: dict(c) for c in chunks})

    def search(self, embedding, accessible, top_k):
        allowed = {(p["doc_id"], p["version_id"]) for p in accessible}
        return [Hit(chunk_id=c["chunk_id"], doc_id=c["doc_id"],
                    version_id=c["version_id"], source_id=c["source_id"],
                    location=c["location"], text=c["text"], distance=0.15)
                for c in self.chunks.values()
                if (c["doc_id"], c["version_id"]) in allowed][:top_k]

    def get_document(self, chunk_id):
        value = self.chunks.get(chunk_id)
        return value["text"] if value else None

    def delete_version(self, version_id):
        self.chunks = {k:v for k,v in self.chunks.items() if v["version_id"] != version_id}

    def delete_doc(self, doc_id):
        self.chunks = {k:v for k,v in self.chunks.items() if v["doc_id"] != doc_id}


@pytest.fixture
def env(tmp_path):
    settings = replace(Settings(), data_dir=tmp_path / "runtime")
    app = create_app(settings)
    app.state.vector = FakeVector()
    app.state.ollama = FakeOllama()
    with transaction(settings.database) as db:
        for name, emp, role, dept in [("admin","9000","sys_admin","G001"),
                                      ("tech","1001","employee","G001"),
                                      ("hr","1002","employee","G002"),
                                      ("manager","1004","doc_admin","G001")]:
            c = db.execute("""INSERT INTO users(login_id,employee_id,password_hash,role,is_active,created_at)
                              VALUES(?,?,?,?,1,?)""",
                           (name,emp,hash_password("example-password-123"),role,utcnow()))
            db.execute("INSERT INTO memberships VALUES(?,?)", (c.lastrowid,dept))
    return TestClient(app), settings


def login(client, name):
    result = client.post("/api/login",json={"login_id":name,"password":"example-password-123"})
    assert result.status_code == 200, result.text
    info = client.get("/api/me")
    assert info.status_code == 200, info.text
    return info.json()["csrf_token"]


def upload(client, csrf, filename, content):
    answer = client.post("/api/documents", files={"file":(filename,content)},
                         headers={"X-CSRF-Token": csrf})
    assert answer.status_code == 201, answer.text
    return answer.json()
