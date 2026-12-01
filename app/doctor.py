"""WSL2での起動前チェック。実行: python -m app.doctor"""
import importlib.util
import sys
from pathlib import Path
import httpx
from .config import Settings


def main():
    cfg = Settings()
    print("=== 社内ナレッジ検索AI / 環境チェック ===")
    print(f"Python: {sys.version.split()[0]}")
    if sys.version_info < (3, 11) or sys.version_info >= (3, 13):
        print("[注意] Python 3.11 または 3.12 を推奨します")
    ok = True
    for module in ("fastapi", "uvicorn", "chromadb", "argon2", "pypdf", "docx", "openpyxl"):
        found = importlib.util.find_spec(module) is not None
        print(f"{'[OK]' if found else '[不足]'} Pythonパッケージ: {module}")
        ok = ok and found
    print(f"DB保存先: {cfg.data_dir}")
    print(f"Ollama接続先: {cfg.ollama_url}")
    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            response = client.get(cfg.ollama_url + "/api/tags")
            response.raise_for_status()
            names = [model.get("name", "") for model in response.json().get("models", [])]
        print("[OK] Ollama接続")
        for m in (cfg.llm_model, cfg.embed_model):
            base = m.split(":")[0]
            present = m in names or (m.endswith(":latest") and base in names)
            print(f"{'[OK]' if present else '[不足]'} Ollamaモデル: {m}")
            ok = ok and present
    except (httpx.HTTPError, ValueError) as exc:
        print("[不足] Ollamaに接続できません。ollama serve を確認してください")
        ok = False
    print("\n" + ("起動準備が整っています。" if ok else "上記の不足項目を確認してください。"))
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
