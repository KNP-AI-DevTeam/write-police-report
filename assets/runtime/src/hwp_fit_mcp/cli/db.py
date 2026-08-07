"""Database migration CLI for the integrated Postgres deployment path."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from hwp_fit_mcp.api.postgres import (
    _load_psycopg,
    _split_sql_script,
    migration_paths,
    quote_identifier,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hwp-pretext-db")
    subparsers = parser.add_subparsers(dest="command", required=True)
    migrate_parser = subparsers.add_parser("migrate", help="Apply Postgres report migrations.")
    migrate_parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    migrate_parser.add_argument("--schema", default=os.environ.get("HWP_PRETEXT_DB_SCHEMA", "report"))
    args = parser.parse_args(argv)
    if args.command == "migrate":
        _migrate(database_url=args.database_url, schema=args.schema)
        return 0
    parser.error(f"unknown command: {args.command}")
    return 2


def _migrate(*, database_url: str, schema: str) -> None:
    database_url = str(database_url or "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL 또는 --database-url을 설정해 주세요.")
    psycopg, dict_row, _jsonb = _load_psycopg()
    schema_name = str(schema or "report").strip() or "report"
    paths = migration_paths()
    if not paths:
        raise SystemExit("적용할 report DB migration 파일을 찾지 못했어요.")
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        quoted_schema = quote_identifier(schema_name)
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {quoted_schema}")
        conn.execute(f"SET search_path TO {quoted_schema}, public")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version TEXT PRIMARY KEY,
              applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        applied = {
            str(row["version"])
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        for path in paths:
            version = _migration_version(path)
            if version in applied:
                continue
            sql = path.read_text(encoding="utf-8")
            for statement in _split_sql_script(sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (version,),
            )
            print(f"applied {version}")


def _migration_version(path: Path) -> str:
    return path.stem


if __name__ == "__main__":
    raise SystemExit(main())
