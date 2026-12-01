# 社内ナレッジ検索AI：サンプルユーザー15人と一括登録

既存の **FastAPI / SQLite / ACL** を変更せずに、ローカルWSL上で架空社員15人を一括登録する教材です。文書100件セット（`rag_bulk_dataset`）と同じ部門IDを使用します。

> デモ専用の架空ユーザーです。実在する社員情報や既存ユーザーのパスワードは変更しません。実運用サーバには使用しないでください。

## 1. 同梱ファイル

- `users.json`：15人のログインID、架空社員ID、ロール、部門、有効/無効の定義。**パスワードは含めません**。
- `create_users.py`：ログイン→既存ユーザー重複確認→ユーザー作成→無効化→登録確認を行う一括登録ツール。
- `show_credentials.py`：指定した**1人分**のログインID・パスワードを表示。
- `verify_acl.py`：文書100件セットの最初の10件から6文書を選び、15人とのACL組み合わせ90件をAPIで確認。
- `.gitignore`：ローカルに生成される認証情報をGit管理対象外にする。

## 2. ユーザー構成

| ログインID | 部門 | ロール | 状態 | 検証ポイント |
|---|---|---|---|---|
| tech01, tech02, tech03 | G001 技術部 | employee | 有効 | 技術文書のみ閲覧可能 |
| dev01, dev02 | G003 開発部 | employee | 有効 | 開発文書のみ閲覧可能 |
| sys01, sys02 | G004 情報システム部 | employee | 有効 | 情シス限定文書 |
| hr01, hr02 | G002 人事部 | employee | 有効 | 人事限定文書 |
| ga01, ga02 | G005 総務部 | employee | 有効 | 総務限定文書 |
| multi01 | G001 + G003 | employee | 有効 | 複数部門の権限 |
| guest01 | 所属なし | employee | 有効 | 全社員公開だけ閲覧可能 |
| disabled01 | G001 技術部 | employee | **無効** | ログイン拒否 |
| docadmin01 | G001 技術部 | doc_admin | 有効 | 文書管理権限が検索ACLをバイパスしないこと |

*既存の管理者はそのまま残します。サンプルの新規 `sys_admin` は作りません。*

## 3. 導入手順（WSL2）

このZIPは `rag_demo_users/` ディレクトリを展開します。既存のRAGプロジェクト内に置いてください。

```bash
cd ~/project/rag_knowledge_ai_v1
unzip /mnt/c/Users/<Windowsユーザー名>/Downloads/rag_demo_users_15_v1.zip -d .
source .venv/bin/activate

# 内容確認：ネットワークアクセスやパスワード生成はしません
python rag_demo_users/create_users.py --dry-run
```

別のターミナルでUvicornを起動しておいてください。

```bash
cd ~/project/rag_knowledge_ai_v1
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 最初の5人を登録

```bash
python rag_demo_users/create_users.py --limit 5
```

`sys_admin`のログインIDとパスワードを入力します。スクリプトがローカルAPI経由で登録します。管理者パスワードはファイルに保存しません。

最初の実行時に `rag_demo_users/credentials.local.json` が作られ、**15人分のランダムなパスワード**がパーミッション `600` で保存されます。このファイルはZIPには含まれず、Gitの管理対象から除外されます。

### 問題なければ15人全員を登録

```bash
python rag_demo_users/create_users.py --all
```

登録済みの5人はスキップして、未登録の10人を追加します。**ユーザーを上書きしたり、勝手に所属やロールを変更したりしません。**

もし途中で停止した場合は、原因を確認して同じコマンドを実行できます。既登録者はスキップし、`disabled01` の無効化だけ未完了なら安全に再実施します。登録済みの社員ID・ロール・部門が期待値と違う場合は処理を停止します。

### 登録状態のみを確認

```bash
python rag_demo_users/create_users.py --verify-only
```

### テストアカウントでログインする

```bash
python rag_demo_users/show_credentials.py tech01
python rag_demo_users/show_credentials.py guest01
```

表示されたパスワードでRAGのログイン画面にログインできます。`disabled01` は意図的にログイン不可です。

**注意**：`credentials.local.json` は削除しないでください。削除すると、既登録のアカウントの元のパスワードを復元できなくなります。スクリーンショットやGitHubにアップロードしないでください。ローカル用であっても管理者のパスワードと混同しないでください。

## 4. ACLの自動検証

文書100件セットのうち、最初の10件（`RAGT001`～`RAGT010`）を登録済みなら検証できます。**全100件を先に登録する必要はありません。**

```bash
python rag_demo_users/verify_acl.py
```

管理者でログイン後、以下6文書×15人＝90ケースを検証します。

| 文書 | 公開対象 | 主な期待結果 |
|---|---|---|
| RAGT001 Pod Pending | 全社員公開 | guest01も閲覧可、disabled01は不可 |
| RAGT006 CrashLoopBackOff | G001 | tech01・multi01・docadmin01は閲覧可、hr01は不可 |
| RAGT007 FastAPI入力検証 | G003 | dev01・multi01は閲覧可、tech01は不可 |
| RAGT008 入社アカウント発行 | G004 | sys01は閲覧可、tech01は不可 |
| RAGT009 遅刻早退 | G002 | hr01は閲覧可、tech01は不可 |
| RAGT010 貸与備品返却 | G005 | ga01は閲覧可、dev01は不可 |

検証APIは `/api/documents/{doc_id}/access-check?employee_id=...` を使用します。これは**ACLの判定結果**の試験であり、ChromaDBの検索結果やLLMの回答内容を直接検証するものではありません。検索自体については各ユーザーで実際にログインし、質問する追加検証が必要です。

## 5. 安全性と注意

- HTTP通信はローカルの `127.0.0.1` / `localhost` / `::1` のみ許可。**SQLiteやChromaDBには直接アクセスしません**。
- 新しい部門（G004/G005）がまだない場合は登録します。既存部門の名前が違う場合は変更せずに停止します。
- 既存アカウントとログインID/社員IDが衝突した場合は中断します。
- パスワードは**認証情報ファイルにのみ保存**し、APIログ・画面・登録結果には出力しません（個別表示コマンドを明示実行した場合を除く）。
- このファイルを失わないようにしてください。自分でバックアップする場合も秘密として保管してください。
- この学習用スクリプトは単独ローカル実行前提です。並行して複数の登録スクリプトを実行しないでください。
