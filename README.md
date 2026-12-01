# 社内ナレッジ検索AI（RAG） v1.0 — WSL2用ローカルPoC

> **基になった設計:** 「RAG_社内ナレッジ検索AI_開発設計書 v3.0」
>
> 実際に動く学習・ポートフォリオ用の初期実装です。**1,500人の本番環境にそのまま導入することを意図していません。**
>
> データはWindows/WSL2ローカルに保持し、外部の生成AI APIは使いません。

## 1. 何ができるか

- ログインID・パスワード（Argon2id）、Cookieセッション、CSRF、ロール制御
- 社員の部門所属に基づく、全社員公開・部門公開・非公開の文書ACL
- PDF（テキスト層）、Word .docx、Excel .xlsx、UTF-8テキストの登録・更新・抽出
- ChromaDBへの文書チャンク登録・類似検索、OllamaでのEmbedding/日本語回答生成
- 文書ID・版ID・チャンクID・出典IDの対応管理、出典表示・元ファイルの閲覧
- 文書停止・削除、公開範囲設定、権限の事前テスト、ユーザー/部門管理
- SQLiteへの監査ログ保存、根拠不足時の回答抑止、検索前後のACL再チェック
- ブラウザUI（UI-01〜UI-07）＋FastAPIのAPIドキュメント

## 2. 構成と「テーブル参照」と「DB検索」の違い

```text
Windowsのブラウザ http://127.0.0.1:8000
       │ 同一オリジン（Cookie + X-CSRF-Token）
       ▼
WSL2 / FastAPI (Python)
       ├─ SQLite: users, sessions, memberships, departments
       │          documents, document_acl, document_versions,
       │          source_refs, audit_events
       ├─ data/documents/: PDF/Word/Excel/TXT原本
       ├─ ChromaDB: チャンク本文とEmbedding、doc_id/version_id
       └─ Ollama: qwen3:1.7b（回答）+ qwen3-embedding:0.6b（検索用）
```

**ER図での参照（外部キーFK→主キーPK）**

- `memberships.user_id → users.user_id`
- `memberships.department_id → departments.department_id`
- `document_acl.doc_id → documents.doc_id`
- `document_acl.department_id → departments.department_id`
- `document_versions.doc_id → documents.doc_id`
- `source_refs.version_id → document_versions.version_id`

**F-03での検索処理（実際にDBを照合する順序）**

```text
① Cookie → sessions.session_hash を照合 → user_id=17 を取得
② memberships を user_id=17 で検索 → department_id=G001 を取得
③ documents と document_acl を照合 → D001, D002 の文書IDと現行版ID
④ ChromaDBを「許可doc_id・現行version_id」に限定して類似検索
⑤ 検索結果のsource_id/chunk_id/version_idをSQLiteで再確認 → LLMへ渡す
⑥ 回答に添える出典はSQLiteで照合済みのsource_idだけ
```

**文書の版更新:** `documents.doc_id` は変えず、`document_versions.version_id` を追加します。Embeddingが完成したら `documents.current_version_id` を切り替え、旧版の出典は閲覧不可になります。

## 3. WSL2での環境構築（最初の1回）

Ubuntuのターミナルで実行してください。PowerShellではありません。

### 3-1. Python環境を用意

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip unzip curl
python3 --version
```

Python **3.11 または 3.12** を推奨します。WSL2のホームディレクトリ（例 `~/projects`）へこのプロジェクトのZIPを展開してください。`/mnt/c` 上ではなくLinux側のホームに置くと、DBやPython仮想環境が安定しやすくなります。

```bash
mkdir -p ~/projects
cd ~/projects
# このZIPをWindowsのダウンロードフォルダから移動するなどして配置する
unzip rag_knowledge_ai_v1.zip
cd rag_knowledge_ai_v1
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

依存ライブラリをインストールする最初の1回はネット接続が必要です。以後はローカル処理です。

### 3-2. Ollamaを用意

既にWSL2上でOllamaを動かしているなら、そのまま利用できます。別ターミナルで `ollama serve` が起動済みなら重複して起動しないでください。

```bash
ollama --version
ollama list
curl http://127.0.0.1:11434/api/tags
```

必要なモデルは2つです。既存の `qwen3:1.7b` があれば再ダウンロード不要です。

```bash
ollama pull qwen3:1.7b
ollama pull qwen3-embedding:0.6b
```

**LLMモデル** は質問に文章で答える役目、**Embeddingモデル** は文章を数値ベクトルに変換する役目です。Qwen3 Embedding 0.6Bは約639MBのモデルです（ダウンロードには別途容量が必要）。

Ollamaをまだ起動していないときは、別ターミナルで次を実行します。

```bash
ollama serve
```

### 3-3. 起動前チェック

```bash
cd ~/projects/rag_knowledge_ai_v1
source .venv/bin/activate
python -m app.doctor
```

パッケージとモデルが揃っているかを表示します。

## 4. 初期管理者の作成と起動

初回のみ:

```bash
python -m app.cli init
```

指示に従ってログインID・社員ID・12文字以上のパスワードを設定します。**ソースコードにデフォルト管理者パスワードはありません。**

動作検証用の架空社員を登録したい場合のみ:

```bash
python -m app.cli seed-demo
```

3名の架空社員が追加されます。`user001` は技術部G001、`user002` は人事部G002、`user003` は開発部G003です。生成した初期パスワードはターミナルに表示されるので保管してください。

アプリを起動:

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Windowsのブラウザで **http://127.0.0.1:8000** にアクセスします。WSL2では通常Windows側のlocalhostへ転送されます。ログイン画面が表示されたら初期管理者でログインしてください。

## 5. 最初の動作確認（15分程度の手順例、時間は環境に依存）

1. 管理者でログインし「文書管理」から `sample_data/01_全社_勤怠マニュアル.txt` を登録。
2. 「公開範囲の設定」でその文書に**全社員公開**を設定。
3. `sample_data/02_技術部_Pod障害対応.txt` を登録。公開先を **G001（技術部）だけ**に設定。
4. `sample_data/03_人事部_評価マニュアル.txt` を登録。公開先を **G002（人事部）だけ**に設定。
5. 「権限テスト」で、Pod資料と社員ID1001が閲覧可能、社員ID1002が閲覧不可なのを確認。
6. ログアウトして `user001` で入り「Podが起動しないときの確認コマンドは？」と質問。Pod資料の出典を開けることを確認。
7. `user002` で入り、技術部のPod資料やその出典が見えないことを確認。
8. 管理者でPod資料の公開先を変更し、検索・出典の許可がすぐに切り替わることを確認。

文書登録時にEmbedding計算が必要です。**初回はCPU負荷が高く、応答に時間がかかる**場合があります。

## 6. 設計書の機能との対応

| 機能 | 実装 | 主な処理・画面 |
|---|---|---|
| F-01 | 実装 | ログイン、GET `/api/me`、SQLite users/sessions |
| F-02 | 実装 | 質問受付・入力検証・本人特定 |
| F-03 | 実装 | SQLで所属・ACL・公開版を検索→Chromaにフィルタ |
| F-04 | 実装 | ローカルOllamaで回答生成 |
| F-05 | 実装 | 出典/原本取得時にACL再確認 |
| F-06 | 基本実装 | 候補なし・暫定距離しきい値で回答を抑制 |
| F-07 | 実装 | 形式別抽出、版保存、Embedding、索引切替 |
| F-08 | 基本実装 | 公開停止・論理削除後の原本/ベクトル清掃 |
| F-09 | 基本実装 | 主要操作のSQLite監査（完全な集中ログではない） |
| F-10 | 基本実装 | プロンプト内の指示/資料の分離、LLMに外部ツールなし、入力上限。攻撃の完全検知は未実装 |
| F-11 | 実装 | 文書ACL変更 |
| F-12 | 実装 | 文書一覧/現在の版/索引状態 |
| F-13 | 実装 | 社員ID指定による事前権限テスト（管理者のみ） |
| F-14 | 実装 | ログアウト・セッション無効化/期限 |
| F-15 | 基本実装 | ユーザー登録、ロール・所属・有効状態変更、部門追加。部門無効化UIは未実装 |

**v3.0 API一覧との差分:** 便利機能として `POST /api/documents/{id}/publish`（停止文書の再公開）を追加しています。既存の公開停止を版更新が勝手に解除しないようにしています。

## 7. ファイルの構成

```text
rag_knowledge_ai_v1/
├── app/
│   ├── main.py        # FastAPI: F-01〜F-15のAPI、権限判定とDB更新
│   ├── db.py          # SQLiteテーブル定義、監査記録
│   ├── security.py    # Argon2id、セッション、CSRF、ロールとACL
│   ├── extract.py     # PDF/docx/xlsx/txtの抽出とチャンク分割
│   ├── engine.py      # OllamaのHTTP API、ChromaDB
│   ├── schemas.py     # Pydantic入力チェック
│   ├── config.py      # 設定（環境変数）
│   ├── cli.py         # 初期管理者・サンプル社員登録
│   ├── doctor.py      # 環境診断
│   └── static/        # HTML/CSS/JavaScriptブラウザ画面
├── sample_data/       # 架空の確認用データ
├── tests/             # pytestテスト。Ollama/Chromaのスタブで実行
├── requirements.txt
├── .env.example
└── .gitignore
```

## 8. 設定の変更

デフォルト設定は `app/config.py` です。環境変数で変更できます。

| 環境変数 | 初期値 | 意味 |
|---|---|---|
| `RAG_LLM_MODEL` | `qwen3:1.7b` | 回答生成モデル |
| `RAG_EMBED_MODEL` | `qwen3-embedding:0.6b` | ベクトル化モデル |
| `RAG_TOP_K` | `5` | 検索候補数 |
| `RAG_MAX_COSINE_DISTANCE` | `0.6` | 小さいほど厳しい、根拠不足判定の暫定しきい値 |
| `RAG_CHUNK_SIZE` | `700` | チャンク文字数 |
| `RAG_CHUNK_OVERLAP` | `100` | チャンクの重複文字数 |
| `RAG_DATA_DIR` | `./data` | SQLite/ベクトルDB/原本の置き場 |

変更例:

```bash
export RAG_MAX_COSINE_DISTANCE=0.75
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**注意:** Embeddingモデルを変更するとベクトル次元・値が変わるため、登録済み文書の再Embeddingが必要です。本実装では不一致をHTTP 409で拒否します。`data/` ディレクトリを手作業で部分的に編集しないでください。

## 9. テスト

```bash
python -m pytest -q
```

OllamaとChromaDBの代わりにテスト用のFake実装を使い、APIの認証・CSRF・ACL・版更新・公開停止・出典拒否・社員無効化等を確認します。**単体テストの合格だけで、WSL2上のOllama/ChromaDB連携を完全に検証したことにはなりません。** 検証手順5の実機テストも実施してください。

### APIを直接確認したいとき

- 起動したブラウザの `http://127.0.0.1:8000/api/docs` でSwagger UIを確認できます。
- CSRF付きPOST/PUT/PATCH/DELETEは、ログイン後に `GET /api/me` で得られる `csrf_token` を `X-CSRF-Token` ヘッダへ付けます。
- CurlからもCookie jarを使ってログインできますが、初回はブラウザ画面が簡単です。

## 10. 重要な制限と今後の課題

- **本番運用には未対応:** 同時アクセスの負荷評価、監視、バックアップ、DB移行、障害復旧、HTTPのHTTPS化、詳細な監査・サイバー攻撃対策は未完成です。
- **ローカルアクセス限定:** `127.0.0.1` で起動。社内ネットワーク全体へ公開したり、インターネットへポート開放したりしないでください。
- **認証/攻撃対策:** ログイン試行制限は1プロセス内の簡易実装。CSRF・CSP・XSS対策は基本実装ですが、専門的なペネトレーションテストは未実施です。
- **プロンプトインジェクション:** 参照資料を命令と区別する指示とツール実行禁止を実装していますが、文章中の攻撃や出力の安全性を完全に判定する機能はありません。
- **根拠の評価:** cosine距離しきい値は暫定で、モデルとデータに合わせて評価が必要です。出典リストは「検索で採用した根拠候補」であり、生成した文章の各記述を自動で論理証明するものではありません。
- **ファイル形式:** 画像のみPDFはOCR非対応。Wordのヘッダー/脚注やExcelの図・マクロ等の抽出は保証しません。
- **アップロード中の障害:** SQLiteとChromaDBは分散トランザクションを持たないため、途中クラッシュ時にPENDING/FAILEDの不整合が残ることがあります。本番向けには再試行・整合性回復ジョブを追加してください。
- **削除:** `DELETED`としてアクセスを即時遮断し、ベクトル・原本をベストエフォートで削除します。完全消去保証やバックアップからの削除は未実装です。
- **認証基盤:** AD/SSOは使わないローカル認証です。1,500人の社員アカウント管理には別途本番設計が必要です。
- **データ:** `data/` には文書原本や認証情報が入ります。GitHubへ公開しないでください（`.gitignore`で除外）。

## 11. 開発学習の進め方

コードを読むときは、次の順番がおすすめです。

1. `db.py` でPK・FK・テーブルの違いを確認する。
2. `security.py` で「Cookie→sessions→users→memberships」を追う。
3. `main.py` の `question()` で「SQLの権限判定→Chroma検索→LLM」の3段階を追う。
4. `extract.py` と `_index_file()` で「原本→チャンク→Embedding→版切替」を追う。
5. テスト `tests/test_api.py` を実行し、実際のSQL照合とレスポンスを確認する。
