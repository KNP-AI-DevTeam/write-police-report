"""Operational workflow job inspection CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.workflow_jobs import get_workflow_job, list_all_workflow_jobs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect workflow job status and diagnostics."
    )
    parser.add_argument("--db", required=True, help="Path to workflow/document SQLite DB.")
    parser.add_argument("--job-id", default="", help="Show one job by id.")
    parser.add_argument("--status", action="append", default=None, help="Filter by status.")
    parser.add_argument("--limit", type=int, default=50, help="Maximum jobs to print.")
    parser.add_argument("--json", action="store_true", help="Print full JSON records.")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if args.job_id:
        job = get_workflow_job(db_path, args.job_id)
        rows = [job.model_dump()] if job is not None else []
    else:
        rows = [
            job.model_dump()
            for job in list_all_workflow_jobs(
                db_path,
                statuses=args.status,
                limit=args.limit,
            )
        ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        print(_summary_line(row))
    return 0


def _summary_line(row: dict[str, Any]) -> str:
    progress = row.get("progress") or {}
    error = row.get("error") or {}
    message = (
        error.get("user_message")
        or error.get("message")
        or progress.get("message")
        or ""
    )
    return " | ".join(
        [
            str(row.get("job_id") or ""),
            str(row.get("job_type") or ""),
            str(row.get("status") or ""),
            str(row.get("owner_user_id") or ""),
            str(row.get("tenant_id") or ""),
            str(message),
        ]
    )


if __name__ == "__main__":
    raise SystemExit(main())
