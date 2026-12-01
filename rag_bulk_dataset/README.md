# 社内RAG学習用・架空社内文書100件＋一括登録ツール

**目的**：既存のWSL2 / FastAPI / SQLite / ChromaDB / Ollama製「社内ナレッジ検索AI」（v1.0.1〜v1.0.5で学習・改善中）に、テストデータを安全に追加し、検索精度・ACL・回答品質・性能を検証する。

## データの概要

- 全部で **100文書**（`.txt` 45、`.docx` 30、`.pdf` 15、`.xlsx` 10）。実ファイルは `documents/` に格納。
- **すべて架空のIT企業の架空ルール**です。実際の会社の規程、法令、監査基準を表すものではありません。
- 5部門：G001技術部30件、G003開発部20件、G004情報システム部20件、G002人事部15件、G005総務部15件。
- 全社員向け文書10件、残りは部門制限（うち2件は技術部・開発部で共用）。
- 登録順の最初の10件には、**5部門と4ファイル形式すべて**を含めています。
- **評価用の質問115件**を `evaluation_questions.csv` に用意（文書ごとの質問100、部門ACL比較10、根拠不足5）。
- `manifest.json` は各文書に設定する公開範囲を保持します。
- `document_index.csv` は文書一覧です。

## WSL2での使い方

**前提**：既存のRAGが `http://127.0.0.1:8000` で起動し、`app/main.py` でログインできること。管理者権限が `sys_admin` のログインID・パスワードが必要です。

### 0. 配置する

このZIPには `rag_bulk_dataset/` というフォルダーが入っています。Windowsのダウンロードフォルダーから、WSLの既存プロジェクト内へ展開してください。

```bash
# WSLのターミナル。実際のユーザー名やZIP名に合わせてください。
cd ~/project/rag_knowledge_ai_v1
unzip /mnt/c/Users/<Windowsユーザー名>/Downloads/rag_bulk_100docs_v1.zip -d .
```

WSLのLinux側にZIPを直接コピーしても構いません。展開後に `rag_bulk_dataset/manifest.json` が存在すれば配置完了です。

### 1. 一括登録の前にバックアップ（推奨）

**APIサーバを停止した状態**で、既存プロジェクトの `data/` をバックアップしてください。SQLiteとChromaDBを同じ時点で複製するため、書き込み中にコピーしないこと。

```bash
cd ~/project/rag_knowledge_ai_v1
cp -a data "data_backup_before_bulk_$(date +%Y%m%d_%H%M%S)"
```

バックアップ後、別ターミナルでRAGサーバを再起動します。

```bash
cd ~/project/rag_knowledge_ai_v1
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 2. dry-runで内容を確認する（DBへの変更なし）

```bash
# RAGサーバとは別のWSLターミナルで実行
cd ~/project/rag_knowledge_ai_v1
source .venv/bin/activate
python rag_bulk_dataset/bulk_import.py --dry-run
```

### 3. 最初は10件だけ登録する

```bash
python rag_bulk_dataset/bulk_import.py --limit 10
```

`sys_admin` のログインIDとパスワードを入力します。パスワードは画面にもファイルにも保存しません。

スクリプトが既存の **API** を呼び、次の順序で処理します：

1. ログイン・CSRFトークン取得。部門G004・G005がなければ作成。
2. `/api/documents` に原本をアップロードし、文字抽出・Embedding・ChromaDB登録を行う。
3. `/api/documents/{doc_id}/acl` で `manifest.json` の全社公開/部門公開を設定する。
4. 成功を画面に表示し、対応した実doc_id・version_idを `import_results.csv` に保存する。

**SQLite・ChromaDBの内部ファイルを直接書き換えません。** 既存の3件の文書も上書きしません。

### 4. 問題なければ残りを一括登録する

```bash
# 残りの全件を登録。既登録の文書はスキップ
python rag_bulk_dataset/bulk_import.py --all
```

あるいは、CPU負荷を見ながら毎回10件ずつ進める場合：

```bash
python rag_bulk_dataset/bulk_import.py --limit 10
```

再実行時にサーバ上の同名文書を照合し、**登録済みを重複作成しません。** もしACL設定のみ未完了ならACLだけ修復します。

> **運用上の注意**：ローカルのCPUでEmbeddingモデルを動かすため、100件の登録は高負荷になる可能性があります。アプリが停止した場合は原因を確認してください。途中の文書が未完成状態ならスクリプトは安全のため停止します。未完成文書を自動削除することはありません。
>
> 既存ユーザーG001・G002・G003はそのままです。G004・G005でACL試験するには、管理画面からそれぞれの部門に所属する架空社員を別途作成してください。管理者ロールには文書閲覧の特権はありません。

## 最初の検証例

| ログインした部門 | 質問例 | 期待する文書・動作 |
|---|---|---|
| 任意の部門 | PodがPendingのとき最初に何を確認する？ | RAGT001（全社公開）の資料が検索可能 |
| G001 技術部 | CrashLoopBackOffで前回のログをどう採取する？ | RAGT006（技術部限定）の資料が検索可能 |
| G002 人事部 | CrashLoopBackOffで前回のログをどう採取する？ | RAGT006は検索・出典の対象外 |
| 任意の部門 | MFA端末を紛失した社員にはどう対応する？ | RAGT003（全社公開）の資料が検索可能 |
| G005 総務部 | 退職時に貸与備品を返却する手順は？ | RAGT010（総務部限定）の資料が検索可能 |
| G001 技術部 | 来年度の社内食堂のメニューは何ですか？ | 根拠不足と応答すること |

## 評価データの見方

`evaluation_questions.csv` は以下の列を持ちます。

- `test_id`：テストケースID
- `corpus_id`：**データセット用の固定ID（RAGT001など）**。SQLiteの `doc_id` とは異なります。
- `filename` / `expected_document`：期待する実ファイル名
- `department_id`：そのテストを実行するユーザーの所属部門
- `question`：投げる質問
- `expected_keyword`：回答・出典の確認に使う語句（完全一致だけで採点しない）
- `expected_access`：アクセスの想定
- `scenario`：positive / acl / negative

`import_results.csv` が作られたら、そこで `corpus_id` と実際の `doc_id` を照合できます。

**注意**：評価質問の意味が近い文書が複数あるため、期待文書だけがヒットするとは限りません。`Recall@K`、回答の根拠、ACL漏れなどを分けて検証してください。また、未公開文書を検索候補に含めないことは必須です。

## 安全上の制約

- 外部サービスに学習文書を送信しない構成です。接続URLは `127.0.0.1` / `localhost` のみに制限しています。
- 社内実データ・個人情報・実パスワードは含めていません。
- 既存システムのRAGモデル・プロンプト・検索距離の設定は変更しません。
- このバッチは `app/main.py` に新しいAPIを追加しません。`httpx` は既存プロジェクトの依存ライブラリです。
- リクエストごとに大量のEmbeddingが発生するため、登録中はPCの負荷・メモリ・ディスク容量を確認してください。
