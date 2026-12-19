from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[4]

BREAK_CLASSES: tuple[str, ...] = (
    "SSI mismatch",
    "cutoff miss",
    "confirmation mismatch",
    "insufficient funds",
    "reference-data error",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Local Infra
    mssql_host: str = "localhost"
    mssql_port: int = 1433
    mssql_db: str = "rovo_fx_ops"
    mssql_user: str = "sa"
    mssql_sa_password: str = ""
    qdrant_url: str = "http://localhost:6333"
    gcs_emulator_host: str = "http://localhost:4443"
    gcs_raw_bucket: str = "rovo-raw-archive"
    redis_url: str = "redis://localhost:6379/0"
    duckdb_path: str = "./data-seed/rovo_analytics.duckdb"

    # Backend Switch
    vector_backend: Literal["qdrant", "vertex_ai"] = "qdrant"

    # LLM, Embeddings & Observability
    google_api_key: str = ""
    groq_api_key: str = ""
    openai_api_key: str = ""
    langsmith_api_key: str = ""
    langsmith_tracing: bool = True
    langsmith_project: str = "rovo-fx-stp"
    page_index_api_key: str = ""

    # Verified Model Defaults
    gemini_embed_model: str = "gemini-embedding-001"
    gemini_llm_model: str = "gemini-3.8-flash"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    groq_fast_model: str = "openai/gpt-oss-20b"

    @property
    def frozen_data_dir(self) -> Path:
        return REPO_ROOT / "data-seed" / "frozen"

    @property
    def runbooks_dir(self) -> Path:
        return REPO_ROOT / "data-seed" / "runbooks"

    @property
    def resolved_duckdb_path(self) -> Path:
        path = Path(self.duckdb_path)
        return path if path.is_absolute() else (REPO_ROOT / path).resolve()

    @property
    def mssql_conn_str(self) -> str:
        return (
            "DRIVER={ODBC Driver 18 for SQL Server};"
            f"SERVER={self.mssql_host},{self.mssql_port};"
            f"DATABASE={self.mssql_db};"
            f"UID={self.mssql_user};"
            f"PWD={self.mssql_sa_password};"
            "TrustServerCertificate=yes;"
        )


settings = Settings()