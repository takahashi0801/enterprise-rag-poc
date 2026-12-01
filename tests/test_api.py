"""v3.0 T01〜T15主要ケースの自動テスト。社内実データは使わない。"""
from io import BytesIO
import pytest
from fastapi.testclient import TestClient
from app.db import transaction
from .conftest import login, upload


def create_doc(env, kind="tech"):
    client, settings = env
    token = login(client, "admin")
    name = "pod.txt" if kind=="tech" else "hr.txt"
    content = "Pod起動失敗: kubectl describe pod でイベントを確認してください。" if kind=="tech" else "人事評価は直属の上長が行います。"
    data = upload(client, token, name, content.encode())
    acl = {"public_all":False, "department_ids":["G001" if kind=="tech" else "G002"]}
    r=client.put(f"/api/documents/{data['doc_id']}/acl",json=acl,headers={"X-CSRF-Token":token})
    assert r.status_code==200, r.text
    return data


def test_login_csrf_logout(env):
    client, _ = env
    wrong=client.post("/api/login",json={"login_id":"admin","password":"incorrect"})
    assert wrong.status_code==401
    csrf=login(client,"tech")
    assert client.get("/api/me").json()["employee_id"]=="1001"
    assert client.post("/api/logout").status_code==403
    assert client.post("/api/logout",headers={"X-CSRF-Token":csrf}).status_code==200
    assert client.get("/api/me").status_code==401


def test_permissions_and_sources(env):
    client, _ = env
    tech = create_doc(env,"tech")
    hr = create_doc(env,"hr")
    csrf=login(client,"tech")
    result=client.post("/api/questions",json={"question":"Pod起動失敗"},headers={"X-CSRF-Token":csrf})
    assert result.status_code==200, result.text
    body=result.json()
    assert body["status"]=="answered"
    assert [x["doc_id"] for x in body["sources"]] == [tech["doc_id"]]
    sid=body["sources"][0]["source_id"]
    assert client.get(f"/api/sources/{sid}").status_code==200
    assert client.get(f"/api/documents/{tech['doc_id']}/file").status_code==200
    hr_chunk=next(v for v in client.app.state.vector.chunks.values() if v["doc_id"]==hr["doc_id"])
    assert client.get(f"/api/sources/{hr_chunk['source_id']}").status_code==404
    assert client.get(f"/api/documents/{hr['doc_id']}/file").status_code==404
    assert client.get("/api/documents").status_code==403


def test_acl_change_is_immediate(env):
    client, _ = env
    doc=create_doc(env,"tech")
    techcsrf=login(client,"tech")
    answered=client.post("/api/questions",json={"question":"Pod?"},headers={"X-CSRF-Token":techcsrf})
    assert answered.json()["status"]=="answered"
    sid=answered.json()["sources"][0]["source_id"]
    admincsrf=login(client,"admin")
    r=client.put(f"/api/documents/{doc['doc_id']}/acl",json={"public_all":False,"department_ids":["G002"]},headers={"X-CSRF-Token":admincsrf})
    assert r.status_code==200
    techcsrf=login(client,"tech")
    assert client.get(f"/api/sources/{sid}").status_code==404
    empty=client.post("/api/questions",json={"question":"Pod?"},headers={"X-CSRF-Token":techcsrf})
    assert empty.json()["status"]=="insufficient_evidence"
    hrcsrf=login(client,"hr")
    answered=client.post("/api/questions",json={"question":"Pod?"},headers={"X-CSRF-Token":hrcsrf})
    assert answered.json()["status"]=="answered"


def test_unpublish_delete_and_versions(env):
    client, _ = env
    doc=create_doc(env)
    csrf=login(client,"admin")
    rev=client.post(f"/api/documents/{doc['doc_id']}/versions",
                    files={"file":("update.txt",b"Revised pod manual")},headers={"X-CSRF-Token":csrf})
    assert rev.status_code==201
    assert rev.json()["version_id"] != doc["version_id"]
    stopped=client.post(f"/api/documents/{doc['doc_id']}/unpublish",headers={"X-CSRF-Token":csrf})
    assert stopped.json()["status"]=="STOPPED"
    techcsrf=login(client,"tech")
    assert client.get(f"/api/documents/{doc['doc_id']}/file").status_code==404
    csrf=login(client,"admin")
    deleted=client.delete(f"/api/documents/{doc['doc_id']}",headers={"X-CSRF-Token":csrf})
    assert deleted.status_code==200, deleted.text
    assert doc["doc_id"] not in [d["doc_id"] for d in client.get("/api/documents").json()["items"]]


def test_users_change_memberships_and_revoke(env):
    client, _ = env
    token=login(client,"admin")
    new=client.post("/api/users",json={"login_id":"new001","employee_id":"1100",
        "password":"a-password-for-demo", "role":"employee", "department_ids":["G001"]},headers={"X-CSRF-Token":token})
    assert new.status_code==201, new.text
    uid=new.json()["user_id"]
    created = client.get("/api/users").json()["items"]
    assert any(x["user_id"]==uid for x in created)
    token=login(client,"tech")
    result=client.post("/api/questions",json={"question":"test"},headers={"X-CSRF-Token":token})
    assert result.status_code==200
    token=login(client,"admin")
    updated=client.patch("/api/users/2",json={"department_ids":["G002"]},headers={"X-CSRF-Token":token})
    assert updated.status_code==200
    # 同じtechセッションでの検証はadminへのログインでcookieが置き換わるので、別のTestClientを使用。
    second=TestClient(client.app)
    techcsrf=login(second,"tech")
    token=login(client,"admin")
    changed=client.patch("/api/users/2",json={"is_active":False},headers={"X-CSRF-Token":token})
    assert changed.status_code==200
    assert second.get("/api/me").status_code==401


def test_access_check_and_csrf(env):
    client, _ = env
    doc=create_doc(env)
    csrf=login(client,"admin")
    assert client.get(f"/api/documents/{doc['doc_id']}/access-check?employee_id=1001").json()["allowed"]
    assert not client.get(f"/api/documents/{doc['doc_id']}/access-check?employee_id=1002").json()["allowed"]
    assert client.put(f"/api/documents/{doc['doc_id']}/acl",json={"public_all":True}).status_code==403
    assert client.put(f"/api/documents/{doc['doc_id']}/acl",json={"public_all":True},headers={"X-CSRF-Token":csrf}).status_code==200


def test_file_validation(env):
    client, _ = env
    csrf=login(client,"admin")
    bad=client.post("/api/documents",files={"file":("fake.pdf",b"not really a PDF")},headers={"X-CSRF-Token":csrf})
    assert bad.status_code==422
    huge=client.post("/api/documents",files={"file":("big.txt",b"x"*(11*1024*1024))},headers={"X-CSRF-Token":csrf})
    assert huge.status_code==413
    invalid=client.post("/api/questions",json={"question":""},headers={"X-CSRF-Token":csrf})
    assert invalid.status_code==422


def test_model_mismatch_rejected(env):
    client, settings = env
    doc=create_doc(env)
    with transaction(settings.database) as db:
        db.execute("UPDATE system_settings SET value='another-model' WHERE key='embedding_model'")
    csrf=login(client,"tech")
    r=client.post("/api/questions",json={"question":"Pod起動"},headers={"X-CSRF-Token":csrf})
    assert r.status_code==409


def test_all_roles_cannot_bypass_acl(env):
    client,_=env
    doc=create_doc(env,"hr")
    token=login(client,"admin")
    assert client.get(f"/api/documents/{doc['doc_id']}/file").status_code==404
    assert client.get(f"/api/documents/{doc['doc_id']}/access-check?employee_id=9000").json()["allowed"] is False


def test_extract_excel_cell_range():
    from openpyxl import Workbook
    from app.extract import extract
    book=Workbook();sheet=book.active;sheet.title="検証";sheet["A1"]="項目";sheet["B1"]="Pod";sheet["A2"]="処理";sheet["B2"]="再起動"
    output=BytesIO();book.save(output)
    passages=extract(output.getvalue(),"sample.xlsx")
    assert passages[0].location == "検証!A1:B1"
    assert "B2=再起動" in passages[1].text


def test_unpublish_cannot_be_bypassed_by_updating_version(env):
    client, _ = env
    doc = create_doc(env)
    admincsrf = login(client, "admin")
    client.post(f"/api/documents/{doc['doc_id']}/unpublish",headers={"X-CSRF-Token":admincsrf})
    revision = client.post(f"/api/documents/{doc['doc_id']}/versions",
                           files={"file":("revised.txt",b"new pod instruction")},
                           headers={"X-CSRF-Token":admincsrf})
    assert revision.status_code == 201
    techcsrf = login(client, "tech")
    assert client.get(f"/api/documents/{doc['doc_id']}/file").status_code == 404
    admincsrf = login(client, "admin")
    published=client.post(f"/api/documents/{doc['doc_id']}/publish",headers={"X-CSRF-Token":admincsrf})
    assert published.status_code==200
    techcsrf = login(client, "tech")
    assert client.get(f"/api/documents/{doc['doc_id']}/file").status_code == 200


def test_frontend_present(env):
    client, _ = env
    assert client.get("/").status_code == 200
    assert "社内ナレッジ検索AI" in client.get("/").text
    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/assets/styles.css").status_code == 200
