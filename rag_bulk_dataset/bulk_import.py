#!/usr/bin/env python3
"""社内RAG: 架空文書を既存API経由で一括登録するローカルWSL用スクリプト。

特徴:
- SQLite/ChromaDBを直接触らず、アプリと同じAPIを通す。
- 管理者でログインし、/api/meのCSRFトークンを各更新APIへ付ける。
- 文書名から既登録を判定し、再実行時は重複作成しない。
- 登録済みの文書でACL更新に失敗した場合は、次回実行時にACLだけ修復する。
- 途中でエラーになったら中断。自動で失敗データを消さない。
"""
from __future__ import annotations
import argparse
import csv
import getpass
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

try:
    import httpx
except ImportError:
    print('httpxが必要です。RAGプロジェクトの .venv を有効にしてください。', file=sys.stderr)
    raise SystemExit(2)

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / 'manifest.json'
DOCUMENTS = HERE / 'documents'
RESULTS = HERE / 'import_results.csv'


class ImportErrorDetail(RuntimeError):
    pass


def check_url(url: str) -> str:
    """学習用なので外部ホストへ管理者パスワードを送信しない。"""
    u = urlparse(url)
    if u.scheme != 'http' or u.hostname not in {'localhost', '127.0.0.1', '::1'} or u.username or u.password:
        raise ImportErrorDetail('URLはローカルHTTPのみ対応: http://127.0.0.1:8000')
    return url.rstrip('/')


def api(client: httpx.Client, method: str, path: str, *, expected: int = 200, **kwargs) -> dict:
    try:
        resp = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise ImportErrorDetail(f'{method} {path}: HTTP通信に失敗: {exc}') from exc
    if resp.status_code != expected:
        # パスワード、Cookie、CSRF値はエラー表示しない。
        try:
            data=resp.json()
            message=(data.get('error') or {}).get('message') or data.get('detail') or str(data)[:180]
        except ValueError:
            message=resp.text[:180]
        raise ImportErrorDetail(f'{method} {path}: HTTP {resp.status_code}: {message}')
    try:
        return resp.json()
    except ValueError as exc:
        raise ImportErrorDetail(f'{method} {path}: JSONでない応答です') from exc


def all_documents(client: httpx.Client) -> dict[str, dict]:
    """既存文書の重複判定はサーバ側を正とし、全ページを取得。"""
    result={}
    page=1
    while True:
        rows=api(client, 'GET', '/api/documents',params={'page':page})['items']
        for row in rows:
            filename=row['display_name']
            if filename in result:
                raise ImportErrorDetail(f'既存DBに同名文書が複数件あります: {filename}。管理画面で整理してください。')
            result[filename]=row
        if len(rows)<50: break
        page+=1
    return result


def ensure_departments(client: httpx.Client, headers: dict, target: dict):
    """足りない部門だけ追加する。既存の部門名が違うときは勝手に変更しない。"""
    existing={d['department_id']:d for d in api(client,'GET','/api/departments')['items']}
    for did, name in target.items():
        if did in existing:
            d=existing[did]
            if d['name'] != name or not d['is_active']:
                raise ImportErrorDetail(f'部門 {did} の既存設定が異なります。変更しないで停止します。')
            continue
        api(client,'POST','/api/departments',expected=201,json={'department_id':did,'name':name},headers=headers)
        print(f'[部門追加] {did} {name}', flush=True)


def acl_matches(server: dict, desired: dict) -> bool:
    return bool(server['public_all']) == bool(desired['public_all']) and set(server['department_ids']) == set(desired['department_ids'])


def write_receipts(receipts: list[dict]) -> None:
    """サーバで取得できた実際のdoc_id/version_idをローカルCSVへ控える（パスワードは含めない）。"""
    columns=['corpus_id','filename','doc_id','version_id','action','status']
    with RESULTS.open('w',newline='',encoding='utf-8-sig') as out:
        w=csv.DictWriter(out,fieldnames=columns)
        w.writeheader();w.writerows(receipts)


def import_docs(client: httpx.Client, headers: dict, records: list[dict], *, limit: int, pause: float) -> tuple[int,int]:
    known=all_documents(client)
    created=skipped=repaired=0
    receipts=[]
    done_in_this_run=0
    for record in records:
        path=DOCUMENTS/record['filename']
        if not path.is_file() or path.name != record['filename']:
            raise ImportErrorDetail(f'文書ファイルが見つかりません: {record["filename"]}')
        desired={'public_all': bool(record['public_all']),'department_ids':list(record['department_ids'])}
        existing=known.get(record['filename'])
        if existing is not None:
            # 以前の失敗で原本が未完成なら、誤ってスキップしてはいけない。
            if existing.get('status') != 'PUBLISHED' or not existing.get('current_version_id') or existing.get('index_state') != 'READY':
                raise ImportErrorDetail(f'未完了の既登録文書を検出: {record["filename"]}。管理画面で原因と状態を確認してください。勝手に削除しません。')
            if not acl_matches(existing,desired):
                api(client,'PUT',f'/api/documents/{existing["doc_id"]}/acl',json=desired,headers=headers)
                repaired+=1
                print(f'[ACL修復] {record["corpus_id"]} {record["filename"]}',flush=True)
            else:
                skipped+=1
            receipts.append({'corpus_id':record['corpus_id'],'filename':record['filename'],'doc_id':existing['doc_id'],
                             'version_id':existing['current_version_id'],'action':'repaired' if not acl_matches(existing,desired) else 'skipped','status':'PUBLISHED'})
            write_receipts(receipts)
            continue
        if done_in_this_run>=limit:
            continue
        print(f'[登録開始] {record["corpus_id"]} {record["filename"]}', flush=True)
        # FastAPIが文書の抽出/Embedding/Chroma登録を完了してからHTTP201を返す。
        mime={'txt':'text/plain','docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
              'pdf':'application/pdf','xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}[record['format']]
        with path.open('rb') as f:
            result=api(client,'POST','/api/documents',expected=201,headers=headers,
                       files={'file':(path.name,f,mime)})
        # 公開先の更新を必ず実行。登録直後の状態では公開範囲を持たない。
        api(client,'PUT',f'/api/documents/{result["doc_id"]}/acl',json=desired,headers=headers)
        created+=1;done_in_this_run+=1
        known[record['filename']]={'doc_id':result['doc_id'],'current_version_id':result['version_id'],
                                   'status':'PUBLISHED','index_state':'READY',**desired}
        receipts.append({'corpus_id':record['corpus_id'],'filename':record['filename'],'doc_id':result['doc_id'],
                         'version_id':result['version_id'],'action':'created','status':'PUBLISHED'})
        write_receipts(receipts)
        print(f'[登録完了 {created}件目] {record["corpus_id"]} doc_id={result["doc_id"]} chunks={result["chunk_count"]}',flush=True)
        if pause>0: time.sleep(pause)
    print(f'完了：今回の新規登録={created}、既登録スキップ={skipped}、ACL修復={repaired}',flush=True)
    print('登録状況は管理画面またはGET /api/documentsで確認できます。',flush=True)
    return created,skipped


def main(argv=None) -> int:
    p=argparse.ArgumentParser(description='RAG学習用の架空文書をHTTP API経由で一括登録します。')
    p.add_argument('--url',default='http://127.0.0.1:8000',help='既定: http://127.0.0.1:8000')
    g=p.add_mutually_exclusive_group()
    g.add_argument('--limit',type=int,default=None,help='今回の新規登録件数（推奨：まず10）')
    g.add_argument('--all',action='store_true',help='未登録の全件を登録')
    p.add_argument('--dry-run',action='store_true',help='データ一覧だけ表示。RAGには接続しません')
    p.add_argument('--pause',type=float,default=0.25,help='文書間の小休止秒数')
    args=p.parse_args(argv)
    try:
        check_url(args.url)
        records=json.loads(MANIFEST.read_text(encoding='utf-8'))
        docs=records['documents']
        if len(docs)!=100 or len({d['filename'] for d in docs})!=len(docs):
            raise ImportErrorDetail('manifest.jsonの文書数またはファイル名が不正です')
        for d in docs:
            f=DOCUMENTS/d['filename']
            if not f.is_file():raise ImportErrorDetail(f'ファイル不足: {f.name}')
        print(f'対象：{len(docs)}件。部門：{len(records["departments"])}。文書ファイルの存在を確認しました。')
        if args.dry_run:
            from collections import Counter
            print('形式：',dict(Counter(d['format'] for d in docs)))
            for d in docs[:12]:print(d['corpus_id'],d['filename'],d['access_label'])
            print('※ dry-runではログインも文書登録も行いません。')
            return 0
        if args.limit is not None and args.limit<=0:raise ImportErrorDetail('--limitには1以上の整数を指定してください')
        if args.pause<0:raise ImportErrorDetail('--pauseは0以上の値を指定してください')
        limit=100 if args.all else (args.limit if args.limit is not None else 10)
        print(f'今回、新規登録を最大{limit}件行います。すでに登録されているものはスキップします。')
        login_id=input('システム管理者のログインID: ').strip()
        password=getpass.getpass('パスワード（画面に表示されません）: ')
        if not login_id or not password:raise ImportErrorDetail('ログインIDとパスワードを入力してください')
        with httpx.Client(base_url=check_url(args.url),timeout=httpx.Timeout(900.0,connect=10.0),trust_env=False) as client:
            api(client,'POST','/api/login',json={'login_id':login_id,'password':password})
            me=api(client,'GET','/api/me')
            if me.get('role')!='sys_admin':
                raise ImportErrorDetail('部門追加を行うためsys_admin権限のアカウントでログインしてください。')
            headers={'X-CSRF-Token':me['csrf_token']}
            ensure_departments(client,headers,records['departments'])
            import_docs(client,headers,docs,limit=limit,pause=args.pause)
            return 0
    except (ImportErrorDetail,OSError,ValueError,json.JSONDecodeError) as exc:
        print(f'エラー：{exc}',file=sys.stderr)
        print('途中停止後も再実行できます。すでに登録した文書は再作成しません。',file=sys.stderr)
        return 1

if __name__=='__main__':
    sys.exit(main())
