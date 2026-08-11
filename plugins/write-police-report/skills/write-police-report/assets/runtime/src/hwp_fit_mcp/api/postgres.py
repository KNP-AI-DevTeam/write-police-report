"""Small psycopg compatibility layer for the existing SQLite-shaped stores."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from hwp_fit_mcp.api.db_config import resolve_database_settings
from hwp_fit_mcp.runtime_paths import project_root

_PARAM_RE = re.compile(r"\?")
_INSERT_OR_IGNORE_RE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+", re.IGNORECASE)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _load_psycopg():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on optional extra.
        raise RuntimeError(
            "Postgres backend requires psycopg. Install the API extra with psycopg included."
        ) from exc
    return psycopg, dict_row, Jsonb


def postgres_connect() -> "PostgresConnection":
    settings = resolve_database_settings()
    if settings.backend != "postgres":
        raise RuntimeError("Postgres connection requested while DB backend is not postgres.")
    psycopg, dict_row, _jsonb = _load_psycopg()
    conn = psycopg.connect(settings.database_url, row_factory=dict_row)
    conn.execute(f"SET search_path TO {_quote_identifier(settings.schema)}, public")
    conn.commit()
    return PostgresConnection(conn)


class PostgresConnection:
    def __init__(self, conn: Any):
        self._conn = conn

    def __enter__(self) -> "PostgresConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()

    def execute(self, sql: str, params: Iterable[Any] | None = None):
        normalized = _normalize_sql(sql)
        if not normalized or _is_pragma(normalized):
            return _EmptyCursor()
        return self._conn.execute(normalized, _normalize_params(params or ()))

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]):
        normalized = _normalize_sql(sql)
        with self._conn.cursor() as cursor:
            cursor.executemany(normalized, [_normalize_params(params) for params in seq_of_params])
            return cursor

    def executescript(self, sql_script: str) -> None:
        for statement in _split_sql_script(sql_script):
            normalized = _normalize_sql(statement)
            if not normalized or _is_pragma(normalized):
                continue
            self._conn.execute(normalized)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


class _EmptyCursor:
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self) -> list[Any]:
        return []


def _is_pragma(sql: str) -> bool:
    return sql.lstrip().upper().startswith("PRAGMA ")


def _normalize_sql(sql: str) -> str:
    normalized = sql.strip()
    if not normalized:
        return normalized
    upper = normalized.upper()
    if upper in {"BEGIN", "BEGIN IMMEDIATE"} or upper.startswith("BEGIN IMMEDIATE"):
        return ""
    insert_or_ignore = bool(_INSERT_OR_IGNORE_RE.match(normalized))
    if insert_or_ignore:
        normalized = _INSERT_OR_IGNORE_RE.sub("INSERT INTO ", normalized, count=1)
    normalized = normalized.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    if insert_or_ignore and " ON CONFLICT" not in normalized.upper():
        normalized = normalized.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return _PARAM_RE.sub("%s", normalized)


def _split_sql_script(sql_script: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    previous = ""
    for char in sql_script:
        if char == "'" and not in_double and previous != "\\":
            in_single = not in_single
        elif char == '"' and not in_single and previous != "\\":
            in_double = not in_double
        if char == ";" and not in_single and not in_double:
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
        else:
            current.append(char)
        previous = char
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def migration_paths() -> list[Path]:
    repo_paths = sorted((project_root() / "db" / "migrations" / "report").glob("*.sql"))
    if repo_paths:
        return repo_paths
    package_root = Path(__file__).resolve().parents[1]
    return sorted((package_root / "db" / "migrations" / "report").glob("*.sql"))


def jsonb_param(value: Any) -> Any:
    _psycopg, _dict_row, Jsonb = _load_psycopg()
    return Jsonb(value)


def quote_identifier(identifier: str) -> str:
    return _quote_identifier(identifier)


def _quote_identifier(identifier: str) -> str:
    value = str(identifier or "").strip()
    if not _IDENTIFIER_RE.fullmatch(value):
        raise RuntimeError(f"Invalid Postgres identifier: {identifier!r}")
    return f'"{value}"'


def _normalize_params(params: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(jsonb_param(value) if isinstance(value, (dict, list)) else value for value in params)
