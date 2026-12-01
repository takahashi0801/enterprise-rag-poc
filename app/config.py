"""アプリケーション設定。ユーザーデータは data/ に隔離する。"""
from dataclasses import dataclass
from pathlib import Path
import os


def _env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "yes", "true", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.getenv("RAG_DATA_DIR", "./data")).resolve()
    ollama_url: str = os.getenv("RAG_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    llm_model: str = os.getenv("RAG_LLM_MODEL", "qwen3:1.7b")
    embed_model: str = os.getenv("RAG_EMBED_MODEL", "qwen3-embedding:0.6b")
    session_hours: int = int(os.getenv("RAG_SESSION_HOURS", "8"))
    chunk_size: int = int(os.getenv("RAG_CHUNK_SIZE", "700"))
    chunk_overlap: int = int(os.getenv("RAG_CHUNK_OVERLAP", "100"))
    top_k: int = int(os.getenv("RAG_TOP_K", "5"))
    max_cosine_distance: float = float(os.getenv("RAG_MAX_COSINE_DISTANCE", "0.8"))
    max_file_mb: int = int(os.getenv("RAG_MAX_FILE_MB", "10"))
    cookie_secure: bool = _env_bool("RAG_COOKIE_SECURE")

    @property
    def database(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"
