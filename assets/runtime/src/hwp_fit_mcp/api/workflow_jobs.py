"""Durable workflow job, lock, and proposal coordination primitives."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.postgres import jsonb_param, postgres_connect

JOB_STATUSES = {"queued", "running", "succeeded", "failed", "cancelled", "expired"}
DEFAULT_JOB_MAX_ATTEMPTS = 1
DEFAULT_JOB_LEASE_SECONDS = 120
DEFAULT_LOCK_LEASE_SECONDS = 30
DEFAULT_PROPOSAL_LEASE_SECONDS = 600


class WorkflowCoordinationError(RuntimeError):
    """Base class for workflow coordination failures."""


class WorkflowLeaseConflict(WorkflowCoordinationError):
    """Raised when a durable lock or reservation is already held."""

    def __init__(self, message: str, *, event_id: str = "") -> None:
        super().__init__(message)
        self.event_id = event_id


@dataclass(frozen=True)
class WorkflowJob:
    job_id: str
    job_type: str
    status: str
    owner_user_id: str
    tenant_id: str
    queue_sequence: int = 0
    session_id: str | None = None
    base_revision: int | None = None
    idempotency_key: str = ""
    attempt_count: int = 0
    max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS
    locked_by: str = ""
    lease_expires_at: str = ""
    payload: dict[str, Any] | None = None
    progress: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    created_at: str = ""
    updated_at: str = ""
    expires_at: str = ""

    def model_dump(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "status": self.status,
            "queue_sequence": self.queue_sequence,
            "owner_user_id": self.owner_user_id,
            "tenant_id": self.tenant_id,
            "session_id": self.session_id,
            "base_revision": self.base_revision,
            "idempotency_key": self.idempotency_key,
            "attempt_count": self.attempt_count,
            "max_attempts": self.max_attempts,
            "locked_by": self.locked_by,
            "lease_expires_at": self.lease_expires_at,
            "payload": self.payload or {},
            "progress": self.progress or {},
            "result": self.result or {},
            "error": self.error or {},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class SessionWriteLease:
    session_id: str
    owner_job_id: str
    fencing_token: str
    lease_expires_at: str


@dataclass(frozen=True)
class EditProposalReservation:
    reservation_id: str
    session_id: str
    owner_job_id: str
    base_revision: int
    target_paths: list[str]
    lease_expires_at: str


@dataclass(frozen=True)
class WorkflowDiagnosticEvent:
    event_id: str
    event_type: str
    session_id: str
    owner_job_id: str
    diagnostics: dict[str, Any]
    created_at: str


def init_workflow_tables(db_path: Path) -> None:
    if using_postgres():
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workflow_jobs (
              job_id TEXT PRIMARY KEY,
              job_type TEXT NOT NULL,
              status TEXT NOT NULL CHECK(
                status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'expired')
              ),
              queue_sequence INTEGER NOT NULL DEFAULT 0,
              owner_user_id TEXT NOT NULL,
              tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
              session_id TEXT,
              base_revision INTEGER,
              idempotency_key TEXT NOT NULL DEFAULT '',
              attempt_count INTEGER NOT NULL DEFAULT 0,
              max_attempts INTEGER NOT NULL DEFAULT 1,
              locked_by TEXT NOT NULL DEFAULT '',
              lease_expires_at TEXT NOT NULL DEFAULT '',
              payload_json TEXT NOT NULL DEFAULT '{}',
              progress_json TEXT NOT NULL DEFAULT '{}',
              result_json TEXT NOT NULL DEFAULT '{}',
              error_json TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              expires_at TEXT NOT NULL DEFAULT ''
            );

            CREATE UNIQUE INDEX IF NOT EXISTS workflow_jobs_idempotency_idx
            ON workflow_jobs (tenant_id, owner_user_id, job_type, idempotency_key)
            WHERE idempotency_key != '';

            CREATE TABLE IF NOT EXISTS session_write_locks (
              session_id TEXT PRIMARY KEY,
              owner_job_id TEXT NOT NULL,
              fencing_token TEXT NOT NULL,
              lease_expires_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_edit_proposals (
              session_id TEXT PRIMARY KEY,
              reservation_id TEXT NOT NULL,
              owner_job_id TEXT NOT NULL,
              base_revision INTEGER NOT NULL DEFAULT 0,
              target_paths_json TEXT NOT NULL DEFAULT '[]',
              lease_expires_at TEXT NOT NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflow_diagnostics (
              event_id TEXT PRIMARY KEY,
              event_type TEXT NOT NULL,
              session_id TEXT NOT NULL DEFAULT '',
              owner_job_id TEXT NOT NULL DEFAULT '',
              diagnostics_json TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL
            );
            """
        )
        _ensure_workflow_job_schema(conn)
        _scrub_persisted_workflow_payloads(conn)


def create_workflow_job(
    db_path: Path,
    *,
    job_type: str,
    owner_user_id: str,
    tenant_id: str,
    session_id: str | None = None,
    base_revision: int | None = None,
    idempotency_key: str = "",
    payload: dict[str, Any] | None = None,
    max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    expires_at: str | None = None,
) -> WorkflowJob:
    init_workflow_tables(db_path)
    if idempotency_key:
        existing = _find_idempotent_job(
            db_path,
            job_type=job_type,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return existing
    now = _utc_now()
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    try:
        with _connect(db_path) as conn:
            if not using_postgres():
                conn.execute("BEGIN IMMEDIATE")
            queue_sequence = _next_queue_sequence(conn)
            conn.execute(
                """
                INSERT INTO workflow_jobs (
                  job_id, job_type, status, queue_sequence, owner_user_id, tenant_id, session_id,
                  base_revision, idempotency_key, attempt_count, max_attempts,
                  payload_json, created_at, updated_at, expires_at
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    job_type,
                    queue_sequence,
                    owner_user_id,
                    tenant_id or "local_tenant",
                    session_id,
                    base_revision,
                    idempotency_key,
                    max(1, int(max_attempts)),
                    _json(payload or {}),
                    now,
                    now,
                    expires_at or "",
                ),
            )
    except Exception as exc:
        if not (isinstance(exc, sqlite3.IntegrityError) or _is_postgres_unique_violation(exc)):
            raise
        existing = _find_idempotent_job(
            db_path,
            job_type=job_type,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return existing
        raise
    job = get_workflow_job(db_path, job_id)
    if job is None:
        raise RuntimeError(f"workflow job was not created: {job_id}")
    return job


def create_workflow_job_with_admission(
    db_path: Path,
    *,
    job_type: str,
    owner_user_id: str,
    tenant_id: str,
    admission_check: Callable[[Any], None],
    session_id: str | None = None,
    base_revision: int | None = None,
    idempotency_key: str = "",
    payload: dict[str, Any] | None = None,
    max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    expires_at: str | None = None,
) -> WorkflowJob:
    """Create a job after running admission in the same locked DB transaction."""

    init_workflow_tables(db_path)
    now = _utc_now()
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    try:
        with _connect(db_path) as conn:
            if using_postgres():
                conn.execute("LOCK TABLE workflow_jobs IN SHARE ROW EXCLUSIVE MODE")
            else:
                conn.execute("BEGIN IMMEDIATE")
            existing = _find_idempotent_job_in_conn(
                conn,
                job_type=job_type,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return existing
            admission_check(conn)
            queue_sequence = _next_queue_sequence(conn)
            conn.execute(
                """
                INSERT INTO workflow_jobs (
                  job_id, job_type, status, queue_sequence, owner_user_id, tenant_id, session_id,
                  base_revision, idempotency_key, attempt_count, max_attempts,
                  payload_json, created_at, updated_at, expires_at
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    job_type,
                    queue_sequence,
                    owner_user_id,
                    tenant_id or "local_tenant",
                    session_id,
                    base_revision,
                    idempotency_key,
                    max(1, int(max_attempts)),
                    _json(payload or {}),
                    now,
                    now,
                    expires_at or "",
                ),
            )
    except Exception as exc:
        if not (isinstance(exc, sqlite3.IntegrityError) or _is_postgres_unique_violation(exc)):
            raise
        existing = _find_idempotent_job(
            db_path,
            job_type=job_type,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return existing
        raise
    job = get_workflow_job(db_path, job_id)
    if job is None:
        raise RuntimeError(f"workflow job was not created: {job_id}")
    return job


def get_workflow_job(db_path: Path, job_id: str) -> WorkflowJob | None:
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM workflow_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    return _job_from_row(row) if row is not None else None


def list_workflow_jobs(
    db_path: Path,
    *,
    owner_user_id: str,
    tenant_id: str,
    statuses: list[str] | None = None,
    limit: int = 50,
) -> list[WorkflowJob]:
    init_workflow_tables(db_path)
    filters = ["owner_user_id = ?", "tenant_id = ?"]
    params: list[Any] = [owner_user_id, tenant_id or "local_tenant"]
    if statuses:
        normalized_statuses = [_status(status) for status in statuses]
        placeholders = ",".join("?" for _status_value in normalized_statuses)
        filters.append(f"status IN ({placeholders})")
        params.extend(normalized_statuses)
    params.append(max(1, min(200, int(limit))))
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT *
            FROM workflow_jobs
            WHERE {" AND ".join(filters)}
            ORDER BY created_at DESC, queue_sequence DESC, job_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_job_from_row(row) for row in rows]


def get_idempotent_workflow_job(
    db_path: Path,
    *,
    job_type: str,
    owner_user_id: str,
    tenant_id: str,
    idempotency_key: str,
) -> WorkflowJob | None:
    """Return an existing idempotent job without creating a new queue entry."""

    return _find_idempotent_job(
        db_path,
        job_type=job_type,
        owner_user_id=owner_user_id,
        tenant_id=tenant_id,
        idempotency_key=idempotency_key,
    )


def count_workflow_jobs(
    db_path: Path,
    *,
    job_type: str = "",
    statuses: list[str] | None = None,
    conn: Any | None = None,
) -> int:
    filters: list[str] = []
    params: list[Any] = []
    if job_type:
        filters.append("job_type = ?")
        params.append(job_type)
    if statuses:
        normalized_statuses = [_status(status) for status in statuses]
        placeholders = ",".join("?" for _status_value in normalized_statuses)
        filters.append(f"status IN ({placeholders})")
        params.extend(normalized_statuses)
    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
    if conn is None:
        init_workflow_tables(db_path)
        with _connect(db_path) as owned_conn:
            row = owned_conn.execute(
                f"""
                SELECT COUNT(*) AS job_count
                FROM workflow_jobs
                {where_clause}
                """,
                params,
            ).fetchone()
    else:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS job_count
            FROM workflow_jobs
            {where_clause}
            """,
            params,
        ).fetchone()
    return int(row["job_count"] if row is not None else 0)


def count_claimable_queued_workflow_jobs(
    db_path: Path,
    *,
    job_type: str = "",
    conn: Any | None = None,
) -> int:
    filters = ["status = 'queued'", "attempt_count < max_attempts"]
    params: list[Any] = []
    if job_type:
        filters.append("job_type = ?")
        params.append(job_type)
    where_clause = f"WHERE {' AND '.join(filters)}"
    if conn is None:
        init_workflow_tables(db_path)
        with _connect(db_path) as owned_conn:
            row = owned_conn.execute(
                f"""
                SELECT COUNT(*) AS job_count
                FROM workflow_jobs
                {where_clause}
                """,
                params,
            ).fetchone()
    else:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS job_count
            FROM workflow_jobs
            {where_clause}
            """,
            params,
        ).fetchone()
    return int(row["job_count"] if row is not None else 0)


def count_active_running_workflow_jobs(
    db_path: Path,
    *,
    job_type: str = "",
    conn: Any | None = None,
    now: str | None = None,
) -> int:
    filters = ["status = 'running'", "lease_expires_at != ''", "lease_expires_at > ?"]
    params: list[Any] = [now or _utc_now()]
    if job_type:
        filters.append("job_type = ?")
        params.append(job_type)
    where_clause = f"WHERE {' AND '.join(filters)}"
    if conn is None:
        init_workflow_tables(db_path)
        with _connect(db_path) as owned_conn:
            row = owned_conn.execute(
                f"""
                SELECT COUNT(*) AS job_count
                FROM workflow_jobs
                {where_clause}
                """,
                params,
            ).fetchone()
    else:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS job_count
            FROM workflow_jobs
            {where_clause}
            """,
            params,
        ).fetchone()
    return int(row["job_count"] if row is not None else 0)


def workflow_job_queue_position(db_path: Path, job: WorkflowJob) -> int | None:
    """Return a 1-based workload queue position for a queued job."""

    if job.status != "queued" or job.attempt_count >= job.max_attempts:
        return None
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS position
            FROM workflow_jobs
            WHERE status = 'queued'
              AND attempt_count < max_attempts
              AND job_type = ?
              AND (
                queue_sequence < ?
                OR (queue_sequence = ? AND job_id <= ?)
              )
            """,
            (
                job.job_type,
                job.queue_sequence,
                job.queue_sequence,
                job.job_id,
            ),
        ).fetchone()
    if row is None:
        return None
    return max(1, int(row["position"] or 0))


def list_all_workflow_jobs(
    db_path: Path,
    *,
    statuses: list[str] | None = None,
    limit: int = 50,
) -> list[WorkflowJob]:
    init_workflow_tables(db_path)
    filters: list[str] = []
    params: list[Any] = []
    if statuses:
        normalized_statuses = [_status(status) for status in statuses]
        placeholders = ",".join("?" for _status_value in normalized_statuses)
        filters.append(f"status IN ({placeholders})")
        params.extend(normalized_statuses)
    params.append(max(1, min(500, int(limit))))
    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT *
            FROM workflow_jobs
            {where_clause}
            ORDER BY created_at DESC, queue_sequence DESC, job_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_job_from_row(row) for row in rows]


def list_queued_workflow_jobs_fifo(
    db_path: Path,
    *,
    job_types: list[str] | None = None,
    limit: int = 100,
) -> list[WorkflowJob]:
    init_workflow_tables(db_path)
    filters = ["status = 'queued'", "attempt_count < max_attempts"]
    params: list[Any] = []
    if job_types:
        placeholders = ",".join("?" for _item in job_types)
        filters.append(f"job_type IN ({placeholders})")
        params.extend(job_types)
    params.append(max(1, min(500, int(limit))))
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT *
            FROM workflow_jobs
            WHERE {" AND ".join(filters)}
            ORDER BY queue_sequence, job_id
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_job_from_row(row) for row in rows]


def list_workflow_diagnostics(
    db_path: Path,
    *,
    session_id: str = "",
    event_types: list[str] | None = None,
    limit: int = 50,
) -> list[WorkflowDiagnosticEvent]:
    init_workflow_tables(db_path)
    filters: list[str] = []
    params: list[Any] = []
    if session_id:
        filters.append("session_id = ?")
        params.append(session_id)
    if event_types:
        placeholders = ",".join("?" for _item in event_types)
        filters.append(f"event_type IN ({placeholders})")
        params.extend(event_types)
    params.append(max(1, min(500, int(limit))))
    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT *
            FROM workflow_diagnostics
            {where_clause}
            ORDER BY created_at DESC, event_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_diagnostic_from_row(row) for row in rows]


def cancel_workflow_job(
    db_path: Path,
    job_id: str,
    *,
    message: str = "작업을 취소했어요.",
) -> WorkflowJob | None:
    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = 'cancelled',
                locked_by = '',
                lease_expires_at = '',
                error_json = ?,
                updated_at = ?
            WHERE job_id = ? AND status IN ('queued', 'running')
            """,
            (
                _json(
                    {
                        "code": "cancelled",
                        "error_code": "cancelled",
                        "message": message,
                        "user_message": message,
                        "retryable": False,
                    }
                ),
                now,
                job_id,
            ),
        )
    return get_workflow_job(db_path, job_id)


def claim_next_workflow_job(
    db_path: Path,
    *,
    worker_id: str,
    job_types: list[str] | None = None,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
) -> WorkflowJob | None:
    init_workflow_tables(db_path)
    now = _utc_now()
    lease_expires_at = _future_iso(lease_seconds)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_stale_running_jobs(conn, now=now)
        filters = ["status = 'queued'", "attempt_count < max_attempts"]
        params: list[Any] = []
        if job_types:
            placeholders = ",".join("?" for _item in job_types)
            filters.append(f"job_type IN ({placeholders})")
            params.extend(job_types)
        row = conn.execute(
            f"""
            SELECT *
            FROM workflow_jobs
            WHERE {" AND ".join(filters)}
            ORDER BY queue_sequence, job_id
            LIMIT 1
            {"FOR UPDATE SKIP LOCKED" if using_postgres() else ""}
            """,
            params,
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = 'running',
                locked_by = ?,
                lease_expires_at = ?,
                attempt_count = attempt_count + 1,
                updated_at = ?
            WHERE job_id = ?
            """,
            (worker_id, lease_expires_at, now, row["job_id"]),
        )
        conn.commit()
    return get_workflow_job(db_path, str(row["job_id"]))


def claim_workflow_job(
    db_path: Path,
    job_id: str,
    *,
    worker_id: str,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
) -> WorkflowJob | None:
    init_workflow_tables(db_path)
    now = _utc_now()
    lease_expires_at = _future_iso(lease_seconds)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_stale_running_jobs(conn, now=now)
        row = conn.execute(
            f"""
            SELECT *
            FROM workflow_jobs
            WHERE job_id = ?
              AND status = 'queued'
              AND attempt_count < max_attempts
            LIMIT 1
            {"FOR UPDATE" if using_postgres() else ""}
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = 'running',
                locked_by = ?,
                lease_expires_at = ?,
                attempt_count = attempt_count + 1,
                updated_at = ?
            WHERE job_id = ?
            """,
            (worker_id, lease_expires_at, now, job_id),
        )
        conn.commit()
    return get_workflow_job(db_path, job_id)


def heartbeat_workflow_job(
    db_path: Path,
    job_id: str,
    *,
    worker_id: str,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
    progress: dict[str, Any] | None = None,
) -> WorkflowJob | None:
    init_workflow_tables(db_path)
    now = _utc_now()
    lease_expires_at = _future_iso(lease_seconds)
    progress_json = _json(progress or {})
    with _connect(db_path) as conn:
        if progress is None:
            conn.execute(
                """
                UPDATE workflow_jobs
                SET lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND locked_by = ?
                """,
                (lease_expires_at, now, job_id, worker_id),
            )
        else:
            conn.execute(
                """
                UPDATE workflow_jobs
                SET lease_expires_at = ?, progress_json = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND locked_by = ?
                """,
                (lease_expires_at, progress_json, now, job_id, worker_id),
            )
    return get_workflow_job(db_path, job_id)


def finish_workflow_job(
    db_path: Path,
    job_id: str,
    *,
    worker_id: str,
    status: str,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> WorkflowJob | None:
    if status not in {"succeeded", "failed"}:
        raise ValueError("finish status must be succeeded or failed.")
    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = ?,
                locked_by = '',
                lease_expires_at = '',
                result_json = ?,
                error_json = ?,
                updated_at = ?
            WHERE job_id = ? AND status = 'running' AND locked_by = ?
            """,
            (_status(status), _json(result or {}), _json(error or {}), now, job_id, worker_id),
        )
    return get_workflow_job(db_path, job_id)


def recover_expired_workflow_jobs(db_path: Path) -> int:
    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        count = _expire_stale_running_jobs(conn, now=now)
        conn.commit()
    if count:
        _record_workflow_diagnostic(
            db_path,
            event_type="expired_job_recovery",
            diagnostics={"recovered_count": count},
        )
    return count


def acquire_session_write_lock(
    db_path: Path,
    *,
    session_id: str,
    owner_job_id: str,
    lease_seconds: int = DEFAULT_LOCK_LEASE_SECONDS,
) -> SessionWriteLease:
    init_workflow_tables(db_path)
    now = _utc_now()
    started = time.monotonic()
    lease_expires_at = _future_iso(lease_seconds)
    fencing_token = uuid.uuid4().hex
    expired_previous_owner = ""
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""
            SELECT * FROM session_write_locks
            WHERE session_id = ?
            {"FOR UPDATE" if using_postgres() else ""}
            """,
            (session_id,),
        ).fetchone()
        if row is not None and str(row["lease_expires_at"] or "") > now:
            if str(row["owner_job_id"] or "") != owner_job_id:
                conn.rollback()
                event_id = _record_workflow_diagnostic(
                    db_path,
                    event_type="lock_conflict",
                    session_id=session_id,
                    owner_job_id=owner_job_id,
                    diagnostics={
                        "current_owner_job_id": str(row["owner_job_id"] or ""),
                        "lease_expires_at": str(row["lease_expires_at"] or ""),
                        "wait_ms": _elapsed_ms(started),
                        "reason": "active_lock_held",
                    },
                )
                raise WorkflowLeaseConflict(
                    "이 문서는 다른 작업이 반영 중이에요.", event_id=event_id
                )
        elif row is not None and str(row["lease_expires_at"] or "") <= now:
            expired_previous_owner = str(row["owner_job_id"] or "")
        conn.execute(
            """
            INSERT INTO session_write_locks (
              session_id, owner_job_id, fencing_token, lease_expires_at, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
              owner_job_id=excluded.owner_job_id,
              fencing_token=excluded.fencing_token,
              lease_expires_at=excluded.lease_expires_at,
              updated_at=excluded.updated_at
            """,
            (session_id, owner_job_id, fencing_token, lease_expires_at, now),
        )
        conn.commit()
    _record_workflow_diagnostic(
        db_path,
        event_type="lock_acquire",
        session_id=session_id,
        owner_job_id=owner_job_id,
        diagnostics={
            "lease_expires_at": lease_expires_at,
            "wait_ms": _elapsed_ms(started),
            "fencing_token": fencing_token,
        },
    )
    if expired_previous_owner:
        _record_workflow_diagnostic(
            db_path,
            event_type="lock_expired_takeover",
            session_id=session_id,
            owner_job_id=owner_job_id,
            diagnostics={
                "previous_owner_job_id": expired_previous_owner,
                "lease_expires_at": lease_expires_at,
            },
        )
    return SessionWriteLease(
        session_id=session_id,
        owner_job_id=owner_job_id,
        fencing_token=fencing_token,
        lease_expires_at=lease_expires_at,
    )


def release_session_write_lock(
    db_path: Path,
    lease: SessionWriteLease,
) -> None:
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            DELETE FROM session_write_locks
            WHERE session_id = ? AND owner_job_id = ? AND fencing_token = ?
            """,
            (lease.session_id, lease.owner_job_id, lease.fencing_token),
        )
    _record_workflow_diagnostic(
        db_path,
        event_type="lock_release",
        session_id=lease.session_id,
        owner_job_id=lease.owner_job_id,
        diagnostics={
            "released": cursor.rowcount > 0,
            "lease_expires_at": lease.lease_expires_at,
        },
    )


def validate_session_write_lock(
    db_path: Path,
    lease: SessionWriteLease,
) -> None:
    """Raise if a session write lease is no longer the active fencing token."""

    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT *
            FROM session_write_locks
            WHERE session_id = ?
            """,
            (lease.session_id,),
        ).fetchone()
    if row is None:
        event_id = _record_workflow_diagnostic(
            db_path,
            event_type="lock_validate_failed",
            session_id=lease.session_id,
            owner_job_id=lease.owner_job_id,
            diagnostics={"reason": "missing_lock"},
        )
        raise WorkflowLeaseConflict(
            "문서 반영 잠금이 만료됐어요. 다시 시도해 주세요.",
            event_id=event_id,
        )
    if (
        str(row["owner_job_id"] or "") != lease.owner_job_id
        or str(row["fencing_token"] or "") != lease.fencing_token
        or str(row["lease_expires_at"] or "") <= now
    ):
        event_id = _record_workflow_diagnostic(
            db_path,
            event_type="lock_validate_failed",
            session_id=lease.session_id,
            owner_job_id=lease.owner_job_id,
            diagnostics={
                "reason": "stale_or_replaced",
                "current_owner_job_id": str(row["owner_job_id"] or ""),
                "current_lease_expires_at": str(row["lease_expires_at"] or ""),
            },
        )
        raise WorkflowLeaseConflict(
            "문서 반영 잠금이 다른 작업으로 넘어갔어요. 다시 시도해 주세요.",
            event_id=event_id,
        )


@contextmanager
def session_write_lock(
    db_path: Path,
    *,
    session_id: str,
    owner_job_id: str,
    lease_seconds: int = DEFAULT_LOCK_LEASE_SECONDS,
) -> Iterator[SessionWriteLease]:
    lease = acquire_session_write_lock(
        db_path,
        session_id=session_id,
        owner_job_id=owner_job_id,
        lease_seconds=lease_seconds,
    )
    try:
        yield lease
    finally:
        release_session_write_lock(db_path, lease)


def reserve_edit_proposal(
    db_path: Path,
    *,
    session_id: str,
    owner_job_id: str,
    base_revision: int,
    target_paths: list[str],
    lease_seconds: int = DEFAULT_PROPOSAL_LEASE_SECONDS,
) -> EditProposalReservation:
    init_workflow_tables(db_path)
    now = _utc_now()
    reservation_id = f"proposal-{uuid.uuid4().hex[:12]}"
    lease_expires_at = _future_iso(lease_seconds)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""
            SELECT * FROM session_edit_proposals
            WHERE session_id = ?
            {"FOR UPDATE" if using_postgres() else ""}
            """,
            (session_id,),
        ).fetchone()
        if row is not None and str(row["lease_expires_at"] or "") > now:
            if str(row["owner_job_id"] or "") != owner_job_id:
                conn.rollback()
                event_id = _record_workflow_diagnostic(
                    db_path,
                    event_type="proposal_conflict",
                    session_id=session_id,
                    owner_job_id=owner_job_id,
                    diagnostics={
                        "current_owner_job_id": str(row["owner_job_id"] or ""),
                        "base_revision": int(row["base_revision"] or 0),
                        "target_paths": _loads_json_array(row["target_paths_json"]),
                    },
                )
                raise WorkflowLeaseConflict("이미 준비 중인 수정안이 있어요.", event_id=event_id)
        conn.execute(
            """
            INSERT INTO session_edit_proposals (
              session_id, reservation_id, owner_job_id, base_revision,
              target_paths_json, lease_expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
              reservation_id=excluded.reservation_id,
              owner_job_id=excluded.owner_job_id,
              base_revision=excluded.base_revision,
              target_paths_json=excluded.target_paths_json,
              lease_expires_at=excluded.lease_expires_at,
              updated_at=excluded.updated_at
            """,
            (
                session_id,
                reservation_id,
                owner_job_id,
                int(base_revision),
                _json(target_paths),
                lease_expires_at,
                now,
                now,
            ),
        )
        conn.commit()
    return EditProposalReservation(
        reservation_id=reservation_id,
        session_id=session_id,
        owner_job_id=owner_job_id,
        base_revision=base_revision,
        target_paths=list(target_paths),
        lease_expires_at=lease_expires_at,
    )


def release_edit_proposal(
    db_path: Path,
    *,
    session_id: str,
    owner_job_id: str,
) -> None:
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            DELETE FROM session_edit_proposals
            WHERE session_id = ? AND owner_job_id = ?
            """,
            (session_id, owner_job_id),
        )


def expire_edit_proposals(db_path: Path) -> int:
    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM session_edit_proposals WHERE lease_expires_at <= ?",
            (now,),
        )
    return int(cursor.rowcount or 0)


def cleanup_expired_terminal_workflow_jobs(db_path: Path) -> int:
    init_workflow_tables(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            DELETE FROM workflow_jobs
            WHERE status IN ('succeeded', 'failed', 'cancelled', 'expired')
              AND expires_at != ''
              AND expires_at <= ?
            """,
            (now,),
        )
    return int(cursor.rowcount or 0)


def _find_idempotent_job(
    db_path: Path,
    *,
    job_type: str,
    owner_user_id: str,
    tenant_id: str,
    idempotency_key: str,
) -> WorkflowJob | None:
    if not idempotency_key:
        return None
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        return _find_idempotent_job_in_conn(
            conn,
            job_type=job_type,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )


def _find_idempotent_job_in_conn(
    conn: Any,
    *,
    job_type: str,
    owner_user_id: str,
    tenant_id: str,
    idempotency_key: str,
) -> WorkflowJob | None:
    if not idempotency_key:
        return None
    row = conn.execute(
        """
        SELECT *
        FROM workflow_jobs
        WHERE job_type = ?
          AND owner_user_id = ?
          AND tenant_id = ?
          AND idempotency_key = ?
        ORDER BY created_at DESC, queue_sequence DESC
        LIMIT 1
        """,
        (job_type, owner_user_id, tenant_id or "local_tenant", idempotency_key),
    ).fetchone()
    return _job_from_row(row) if row is not None else None


def _expire_stale_running_jobs(conn: sqlite3.Connection, *, now: str) -> int:
    cursor = conn.execute(
        """
        UPDATE workflow_jobs
        SET status = CASE
              WHEN attempt_count < max_attempts THEN 'queued'
              ELSE 'expired'
            END,
            locked_by = '',
            lease_expires_at = '',
            error_json = CASE
              WHEN attempt_count < max_attempts THEN '{}'
              ELSE ?
            END,
            updated_at = ?
        WHERE status = 'running'
          AND lease_expires_at != ''
          AND lease_expires_at <= ?
        """,
        (
            _json(
                {
                    "code": "lease_expired",
                    "error_code": "lease_expired",
                    "message": "작업 응답 시간이 지나 중단됐어요. 다시 시도해 주세요.",
                    "user_message": "작업 응답 시간이 지나 중단됐어요. 다시 시도해 주세요.",
                    "diagnostics": {},
                    "retryable": True,
                }
            ),
            now,
            now,
        ),
    )
    return int(cursor.rowcount or 0)


def _job_from_row(row: sqlite3.Row) -> WorkflowJob:
    return WorkflowJob(
        job_id=str(row["job_id"]),
        job_type=str(row["job_type"]),
        status=str(row["status"]),
        owner_user_id=str(row["owner_user_id"]),
        tenant_id=str(row["tenant_id"] or "local_tenant"),
        queue_sequence=int(_row_value(row, "queue_sequence", 0) or 0),
        session_id=str(row["session_id"]) if row["session_id"] is not None else None,
        base_revision=(int(row["base_revision"]) if row["base_revision"] is not None else None),
        idempotency_key=str(row["idempotency_key"] or ""),
        attempt_count=int(row["attempt_count"] or 0),
        max_attempts=int(row["max_attempts"] or DEFAULT_JOB_MAX_ATTEMPTS),
        locked_by=str(row["locked_by"] or ""),
        lease_expires_at=str(row["lease_expires_at"] or ""),
        payload=_loads_json(row["payload_json"]),
        progress=_loads_json(row["progress_json"]),
        result=_loads_json(row["result_json"]),
        error=_loads_json(row["error_json"]),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        expires_at=str(row["expires_at"] or ""),
    )


def _ensure_workflow_job_schema(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(workflow_jobs)").fetchall()}
    if "queue_sequence" not in columns:
        conn.execute(
            "ALTER TABLE workflow_jobs ADD COLUMN queue_sequence INTEGER NOT NULL DEFAULT 0"
        )
    needs_sequence_backfill = conn.execute(
        "SELECT 1 FROM workflow_jobs WHERE queue_sequence <= 0 LIMIT 1"
    ).fetchone()
    if needs_sequence_backfill is not None:
        row = conn.execute(
            """
            SELECT COALESCE(MAX(queue_sequence), 0) AS start_sequence
            FROM workflow_jobs
            WHERE queue_sequence > 0
            """
        ).fetchone()
        start_sequence = int(row["start_sequence"] if row is not None else 0)
        rows = conn.execute(
            """
            SELECT job_id
            FROM workflow_jobs
            WHERE queue_sequence <= 0
            ORDER BY created_at, job_id
            """
        ).fetchall()
        conn.executemany(
            """
            UPDATE workflow_jobs
            SET queue_sequence = ?
            WHERE job_id = ?
            """,
            [
                (start_sequence + index, str(row["job_id"]))
                for index, row in enumerate(rows, start=1)
            ],
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_jobs_queue_fifo_idx
        ON workflow_jobs (status, job_type, queue_sequence, job_id)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_jobs_owner_tenant_status_updated_idx
        ON workflow_jobs (tenant_id, owner_user_id, status, created_at DESC, queue_sequence DESC, job_id DESC)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_jobs_claimable_fifo_idx
        ON workflow_jobs (job_type, queue_sequence, job_id)
        WHERE status = 'queued' AND attempt_count < max_attempts
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_jobs_running_lease_idx
        ON workflow_jobs (job_type, lease_expires_at)
        WHERE status = 'running' AND lease_expires_at != ''
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_jobs_terminal_expires_idx
        ON workflow_jobs (expires_at)
        WHERE status IN ('succeeded', 'failed', 'cancelled', 'expired') AND expires_at != ''
        """
    )


def _scrub_persisted_workflow_payloads(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT job_id, job_type, payload_json
        FROM workflow_jobs
        WHERE lower(payload_json) LIKE '%authorization%'
           OR (
             job_type = 'document_generation'
             AND (
               payload_json LIKE '%source_title%'
               OR payload_json LIKE '%source_text%'
               OR payload_json LIKE '%region_police_context_text%'
               OR payload_json LIKE '%speech_material_context%'
               OR payload_json LIKE '%user_prompt%'
             )
           )
        """
    ).fetchall()
    updates: list[tuple[str, str]] = []
    for row in rows:
        payload = _loads_json(row["payload_json"])
        if not isinstance(payload, dict):
            continue
        sanitized_payload = dict(payload)
        changed = False
        headers = sanitized_payload.get("headers")
        if isinstance(headers, dict):
            sanitized_headers = {
                key: value for key, value in headers.items() if str(key).lower() != "authorization"
            }
            if len(sanitized_headers) != len(headers):
                sanitized_payload["headers"] = sanitized_headers
                changed = True
        if str(row["job_type"] or "") == "document_generation":
            request = sanitized_payload.get("request")
            if isinstance(request, dict):
                sanitized_request = dict(request)
                for key in (
                    "source_title",
                    "source_text",
                    "region_police_context_text",
                    "speech_material_context",
                    "user_prompt",
                ):
                    value = sanitized_request.get(key)
                    if (
                        key in sanitized_request
                        and value is not None
                        and value != ""
                        and value != {}
                    ):
                        sanitized_request[key] = None
                        changed = True
                sanitized_payload["request"] = sanitized_request
        if changed:
            updates.append((_json(sanitized_payload), str(row["job_id"])))
    if updates:
        conn.executemany(
            """
            UPDATE workflow_jobs
            SET payload_json = ?
            WHERE job_id = ?
            """,
            updates,
        )


def _next_queue_sequence(conn: sqlite3.Connection) -> int:
    if using_postgres():
        row = conn.execute(
            "SELECT nextval('workflow_jobs_queue_sequence_seq') AS queue_sequence"
        ).fetchone()
        return int(row["queue_sequence"] if row is not None else 0)
    row = conn.execute(
        "SELECT COALESCE(MAX(queue_sequence), 0) + 1 AS queue_sequence FROM workflow_jobs"
    ).fetchone()
    return int(row["queue_sequence"] if row is not None else 1)


def _row_value(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        if key in row.keys():
            return row[key]
    except (AttributeError, KeyError):
        return default
    return default


def _diagnostic_from_row(row: sqlite3.Row) -> WorkflowDiagnosticEvent:
    return WorkflowDiagnosticEvent(
        event_id=str(row["event_id"] or ""),
        event_type=str(row["event_type"] or ""),
        session_id=str(row["session_id"] or ""),
        owner_job_id=str(row["owner_job_id"] or ""),
        diagnostics=_loads_json(row["diagnostics_json"]),
        created_at=str(row["created_at"] or ""),
    )


def _record_workflow_diagnostic(
    db_path: Path,
    *,
    event_type: str,
    session_id: str = "",
    owner_job_id: str = "",
    diagnostics: dict[str, Any] | None = None,
) -> str:
    init_workflow_tables(db_path)
    with _connect(db_path) as conn:
        return _insert_workflow_diagnostic(
            conn,
            event_type=event_type,
            session_id=session_id,
            owner_job_id=owner_job_id,
            diagnostics=diagnostics or {},
        )


def _insert_workflow_diagnostic(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    session_id: str,
    owner_job_id: str,
    diagnostics: dict[str, Any],
) -> str:
    event_id = f"diag-{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO workflow_diagnostics (
          event_id, event_type, session_id, owner_job_id, diagnostics_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            event_type,
            session_id,
            owner_job_id,
            _json(diagnostics),
            _utc_now(),
        ),
    )
    return event_id


def _connect(db_path: Path) -> sqlite3.Connection:
    if using_postgres():
        return postgres_connect()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _status(status: str) -> str:
    if status not in JOB_STATUSES:
        raise ValueError(f"Invalid workflow job status: {status}")
    return status


def _loads_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        payload = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _loads_json_array(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        payload = json.loads(value or "[]")
    except json.JSONDecodeError:
        return []
    return payload if isinstance(payload, list) else []


def _is_postgres_unique_violation(exc: Exception) -> bool:
    return using_postgres() and getattr(exc, "sqlstate", "") == "23505"


def _json(value: Any) -> str:
    if using_postgres():
        return jsonb_param(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


def _future_iso(seconds: int) -> str:
    return (datetime.now(tz=UTC) + timedelta(seconds=max(1, int(seconds)))).isoformat()


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
