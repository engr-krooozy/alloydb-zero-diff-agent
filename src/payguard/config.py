from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

EMBEDDING_DIM = 64


def normalize_database_url(raw_url: str) -> str:
    """Ensure SQLAlchemy uses standard open-source psycopg v3 driver."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str
    gemini_api_key: str | None
    gemini_model: str
    connect_retries: int
    connect_backoff_seconds: float

    @classmethod
    def from_env(cls, override_db_url: str | None = None) -> "Settings":
        raw_url = override_db_url or os.getenv(
            "DATABASE_URL",
            "postgresql+psycopg://postgres:postgres@localhost:5432/payguard",
        )
        api_key = os.getenv("GEMINI_API_KEY", "").strip() or None
        return cls(
            database_url=normalize_database_url(raw_url),
            gemini_api_key=api_key,
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            connect_retries=int(os.getenv("DB_CONNECT_RETRIES", "8")),
            connect_backoff_seconds=float(os.getenv("DB_CONNECT_BACKOFF_SECONDS", "1.5")),
        )
