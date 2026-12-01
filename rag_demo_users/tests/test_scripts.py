import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import create_users as cu
import verify_acl as va


class Server:
    def __init__(self):
        self.departments = {
            'G001': {'department_id':'G001','name':'技術部','is_active':1},
            'G002': {'department_id':'G002','name':'人事部','is_active':1},
            'G003': {'department_id':'G003','name':'開発部','is_active':1},
        }
        self.users = [{'user_id':1,'login_id':'admin','employee_id':'A001','role':'sys_admin',
                       'is_active':True,'department_ids':[]}]
        self.post_count = 0
        self.patch_count = 0
        self.docs = []
        self.requests = []

    def handler(self, req: httpx.Request):
        path = req.url.path
        method = req.method
        self.requests.append((method, path))
        body = {}
        if req.content:
            import json
            body = json.loads(req.content)
        if path == '/api/login' and method == 'POST':
            return httpx.Response(200,json={'message':'ok'})
        if path == '/api/me' and method == 'GET':
            return httpx.Response(200,json={'role':'sys_admin','csrf_token':'test-csrf'})
        if path == '/api/departments':
            if method == 'GET':
                return httpx.Response(200,json={'items':list(self.departments.values())})
            assert req.headers['X-CSRF-Token'] == 'test-csrf'
            self.departments[body['department_id']] = {**body,'is_active':1}
            return httpx.Response(201,json=body)
        if path == '/api/users' and method == 'GET':
            page = int(req.url.params.get('page',1))
            return httpx.Response(200,json={'items':self.users[(page-1)*50:page*50]})
        if path == '/api/users' and method == 'POST':
            assert req.headers['X-CSRF-Token'] == 'test-csrf'
            assert len(body['password']) >= 12
            self.post_count += 1
            row = {'user_id':len(self.users)+1,'login_id':body['login_id'],'employee_id':body['employee_id'],
                   'role':body['role'],'is_active':True,'department_ids':body['department_ids']}
            self.users.append(row)
            return httpx.Response(201,json={'user_id':row['user_id']})
        if path.startswith('/api/users/') and method == 'PATCH':
            assert req.headers['X-CSRF-Token'] == 'test-csrf'
            self.patch_count += 1
            uid = int(path.split('/')[-1])
            row = next(r for r in self.users if r['user_id']==uid)
            row['is_active'] = body['is_active']
            return httpx.Response(200,json=row)
        if path == '/api/documents' and method == 'GET':
            page = int(req.url.params.get('page',1))
            return httpx.Response(200,json={'items':self.docs[(page-1)*50:page*50]})
        if path.endswith('/access-check') and method == 'GET':
            did = path.split('/')[3]
            doc = next(d for d in self.docs if d['doc_id']==did)
            employee_id = req.url.params['employee_id']
            u = next(u for u in self.users if u['employee_id']==employee_id)
            allowed = bool(u['is_active']) and (doc['public_all'] or bool(
                set(doc['department_ids']) & set(u['department_ids'])))
            return httpx.Response(200,json={'allowed':allowed})
        raise AssertionError(f'unexpected request {method} {path}')

    def client(self):
        return httpx.Client(base_url='http://127.0.0.1:8000',transport=httpx.MockTransport(self.handler))


def test_manifest_15_correct():
    m = cu.load_manifest()
    assert len(m['users']) == 15
    assert len(set(u['employee_id'] for u in m['users'])) == 15
    assert any(u['login_id']=='multi01' and len(u['department_ids'])==2 for u in m['users'])
    assert next(u for u in m['users'] if u['login_id']=='guest01')['department_ids']==[]
    assert next(u for u in m['users'] if u['login_id']=='disabled01')['is_active'] is False
    assert next(u for u in m['users'] if u['login_id']=='docadmin01')['role']=='doc_admin'


def test_local_urls_only():
    assert cu.local_url('http://localhost:8000') == 'http://localhost:8000'
    for url in ['http://example.com:8000','https://localhost:8000','http://127.0.0.1:8000/path',
                'http://user:pass@localhost:8000','http://127.0.0.1:8000/?x=1']:
        with pytest.raises(cu.SetupError): cu.local_url(url)


def test_credentials_secure_idempotent(tmp_path):
    records = cu.load_manifest()['users']
    path = tmp_path / 'credentials.local.json'
    vals = cu.create_credentials(path,records)
    assert len(vals) == 15
    assert len(set(vals.values())) == 15
    assert path.stat().st_mode & 0o077 == 0
    assert cu.read_credentials(path,records) == vals
    with pytest.raises(cu.SetupError): cu.create_credentials(path,records)
    path.chmod(0o644)
    with pytest.raises(cu.SetupError, match='chmod 600'):cu.read_credentials(path,records)


def test_create_skip_and_deactivate(tmp_path):
    server = Server()
    records = cu.load_manifest()['users']
    passwords = cu.create_credentials(tmp_path / 'secrets.json', records)
    with server.client() as client:
        headers={'X-CSRF-Token':'test-csrf'}
        cu.ensure_departments(client,headers,cu.load_manifest()['departments'])
        assert len(server.departments)==5
        existing = cu.fetch_users(client)
        assert len(cu.validate_existing(records,existing))==0
        new, skipped, fixed = cu.apply_users(client,headers,records,existing,passwords,5)
        assert (new,skipped,fixed)==(5,0,0)
        assert server.post_count==5
        existing = cu.fetch_users(client)
        assert len(cu.validate_existing(records,existing))==5
        new,skipped,fixed=cu.apply_users(client,headers,records,existing,passwords,15)
        assert (new,skipped,fixed)==(10,5,0)
        assert server.post_count==15
        assert server.patch_count==1
        assert next(x for x in server.users if x['login_id']=='disabled01')['is_active'] is False
        assert cu.verify_all(client,records)==(0,0)
        existing = cu.fetch_users(client)
        new,skipped,fixed=cu.apply_users(client,headers,records,existing,passwords,15)
        assert (new,skipped,fixed)==(0,15,0)
        assert server.post_count==15


def test_partial_inactive_recovery_and_collision(tmp_path):
    server=Server()
    records=cu.load_manifest()['users']
    target=next(u for u in records if u['login_id']=='disabled01')
    server.users.append({'user_id':2,'login_id':target['login_id'],'employee_id':target['employee_id'],
                         'role':'employee','is_active':True,'department_ids':['G001']})
    with server.client() as client:
        current=cu.fetch_users(client)
        assert len(cu.validate_existing(records,current))==1
        new,skipped,fixed=cu.apply_users(client,{'X-CSRF-Token':'test-csrf'},records,current,{},0)
        assert (new,skipped,fixed)==(0,0,1)
        assert server.users[1]['is_active'] is False
        server.users[1]['role']='doc_admin'
        with pytest.raises(cu.SetupError,match='ロール/所属部門'):
            cu.validate_existing(records,cu.fetch_users(client))


def test_acl_90_pairs():
    server=Server()
    records=cu.load_manifest()['users']
    for i,u in enumerate(records,2):
        server.users.append({'user_id':i,**u})
    for cid, filename, public, deps in va.DOC_CASES:
        server.docs.append({'doc_id':'D'+cid, 'display_name':filename,'public_all':public,
                            'department_ids':deps,'status':'PUBLISHED','current_version_id':'V'+cid})
    with server.client() as client:
        tested=0
        for _,name,public,depts in va.DOC_CASES:
            doc=next(d for d in server.docs if d['display_name']==name)
            for u in records:
                expected=u['is_active'] and (public or bool(set(u['department_ids']) & set(depts)))
                actual=cu.api(client,'GET',f'/api/documents/{doc["doc_id"]}/access-check',
                              params={'employee_id':u['employee_id']})['allowed']
                assert actual == expected
                tested+=1
        assert tested == 90


def test_full_cli_5_then_all_then_verify(tmp_path, monkeypatch, capsys):
    server = Server()
    original_client_type = httpx.Client
    monkeypatch.setattr(cu, 'SECRETS', tmp_path / 'credentials.local.json')
    monkeypatch.setattr('builtins.input', lambda _: 'admin')
    monkeypatch.setattr(cu.getpass, 'getpass', lambda _: 'secret-admin-value')
    monkeypatch.setattr(cu.httpx, 'Client', lambda **kwargs: original_client_type(
        base_url=kwargs.get('base_url'), transport=httpx.MockTransport(server.handler)))
    assert cu.run(['--dry-run']) == 0
    assert not cu.SECRETS.exists()
    assert cu.run(['--limit', '5']) == 0
    assert len(server.users) == 6
    assert cu.SECRETS.exists()
    assert cu.run(['--all']) == 0
    assert len(server.users) == 16
    assert cu.run(['--verify-only']) == 0
    assert cu.run(['--all']) == 0
    assert len(server.users) == 16
    output = capsys.readouterr().out
    assert 'secret-admin-value' not in output
    for pwd in cu.read_credentials(cu.SECRETS,cu.load_manifest()['users']).values():
        assert pwd not in output
