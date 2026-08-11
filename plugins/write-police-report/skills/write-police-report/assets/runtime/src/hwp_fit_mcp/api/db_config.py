"""Database backend selection for API persistence.

SQLite remains the default for local development and pytest. Postgres is used
only when explicitly selected for the integrated deployment path.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

DatabaseBackend = Literal["sqlite", "postgres"]


@dataclass(frozen=True)
class DatabaseSettings:
    backend: DatabaseBackend
    database_url: str = ""
    schema: str = "report"


def resolve_database_settings() -> DatabaseSettings:
    raw_backend = (os.environ.get("HWP_PRETEXT_DB_BACKEND") or "sqlite").strip().lower()
    if raw_backend in {"", "sqlite"}:
        return DatabaseSettings(backend="sqlite")
    if raw_backend != "postgres":
        raise RuntimeError(
            "HWP_PRETEXT_DB_BACKEND는 'sqlite' 또는 'postgres'만 사용할 수 있어요."
        )
    database_url = (os.environ.get("DATABASE_URL") or "").strip()
    if not database_url:
        raise RuntimeError(
            "Postgres DB backend를 사용하려면 DATABASE_URL을 설정해 주세요."
        )
    if not (
        database_url.startswith("postgresql://")
        or database_url.startswith("postgres://")
    ):
        raise RuntimeError("DATABASE_URL은 postgresql:// 또는 postgres:// 형식이어야 해요.")
    schema = (os.environ.get("HWP_PRETEXT_DB_SCHEMA") or "report").strip() or "report"
    return DatabaseSettings(backend="postgres", database_url=database_url, schema=schema)


def resolve_database_backend() -> DatabaseBackend:
    return resolve_database_settings().backend


def using_postgres() -> bool:
    return resolve_database_backend() == "postgres"
