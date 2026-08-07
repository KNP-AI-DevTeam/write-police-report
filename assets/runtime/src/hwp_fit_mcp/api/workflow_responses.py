"""Response mappers for workflow job API contracts."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.report_generation_baseline import report_generation_estimation_seconds
from hwp_fit_mcp.api.schemas import WorkflowJobCreateResponse, WorkflowJobResponse
from hwp_fit_mcp.api.workflow_jobs import (
    WorkflowJob,
    count_active_running_workflow_jobs,
    workflow_job_queue_position,
)

RETRYABLE_JOB_STATUSES = {"failed", "cancelled", "expired"}
REPORT_GENERATION_WORKERS_ENV = "HWP_PRETEXT_REPORT_GENERATION_WORKERS"
REPORT_GENERATION_AVG_SECONDS_ENV = "HWP_PRETEXT_REPORT_GENERATION_AVG_SECONDS"
REPORT_RESUME_BASE_URL_ENV = "HWP_PRETEXT_REPORT_RESUME_BASE_URL"
DEFAULT_REPORT_GENERATION_AVG_SECONDS = 120
DEFAULT_REPORT_RESUME_BASE_URL = "/report/"


def workflow_job_response(job: WorkflowJob, *, db_path: Path | None = None) -> WorkflowJobResponse:
    metadata = workflow_job_metadata(job, db_path=db_path)
    return WorkflowJobResponse(
        job_id=job.job_id,
        job_type=job.job_type,
        status=job.status,
        session_id=job.session_id,
        base_revision=job.base_revision,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        lease_expires_at=job.lease_expires_at,
        progress=job.progress or None,
        result=job.result or None,
        error=job.error or None,
        controls=workflow_job_controls(job),
        queue_position=metadata["queue_position"],
        estimated_wait_seconds=metadata["estimated_wait_seconds"],
        estimated_wait_label=metadata["estimated_wait_label"],
        resume_url=metadata["resume_url"],
        result_url=metadata["result_url"],
        display=metadata["display"],
        created_at=job.created_at,
        updated_at=job.updated_at,
        expires_at=job.expires_at,
    )


def workflow_job_create_response(
    job: WorkflowJob, *, db_path: Path | None = None
) -> WorkflowJobCreateResponse:
    controls = workflow_job_controls(job)
    metadata = workflow_job_metadata(job, db_path=db_path)
    return WorkflowJobCreateResponse(
        job_id=job.job_id,
        job_type=job.job_type,
        status=job.status,
        idempotency_key=job.idempotency_key,
        session_id=job.session_id,
        base_revision=job.base_revision,
        status_url=f"/api/jobs/{job.job_id}",
        progress_stream_url=str(controls["progress_stream_url"]),
        cancel_url=str(controls["cancel_url"]),
        resume_url=metadata["resume_url"],
        result_url=metadata["result_url"],
        queue_position=metadata["queue_position"],
        estimated_wait_seconds=metadata["estimated_wait_seconds"],
        estimated_wait_label=metadata["estimated_wait_label"],
        display=metadata["display"],
        controls=controls,
    )


def workflow_job_controls(job: WorkflowJob) -> dict[str, object]:
    retryable = job.status in RETRYABLE_JOB_STATUSES
    return {
        "status": True,
        "status_url": f"/api/jobs/{job.job_id}",
        "progress_stream": True,
        "progress_stream_url": f"/api/jobs/{job.job_id}/events",
        "cancel": job.status in {"queued", "running"},
        "cancel_url": f"/api/jobs/{job.job_id}/cancel",
        "retry": retryable,
        "retry_url": f"/api/jobs/{job.job_id}/retry" if retryable else None,
        "timeout": True,
        "idempotency_key": job.idempotency_key,
    }


def workflow_job_metadata(job: WorkflowJob, *, db_path: Path | None = None) -> dict[str, Any]:
    queue_position = workflow_job_queue_position(db_path, job) if db_path is not None else None
    running_count = _running_document_generation_count(job, db_path=db_path)
    estimated_wait_seconds = _estimated_wait_seconds(
        job,
        queue_position,
        running_count=running_count,
    )
    return {
        "queue_position": queue_position,
        "estimated_wait_seconds": estimated_wait_seconds,
        "estimated_wait_label": _estimated_wait_label(estimated_wait_seconds),
        "resume_url": _resume_url(job),
        "result_url": _result_url(job),
        "display": _job_display(job),
    }


def _estimated_wait_seconds(
    job: WorkflowJob,
    queue_position: int | None,
    *,
    running_count: int,
) -> int | None:
    if job.status != "queued" or queue_position is None:
        return None
    if job.job_type != "document_generation":
        return None
    workers = _positive_int_env(REPORT_GENERATION_WORKERS_ENV, 1)
    average_seconds = report_generation_estimation_seconds(
        _positive_int_env(
            REPORT_GENERATION_AVG_SECONDS_ENV,
            DEFAULT_REPORT_GENERATION_AVG_SECONDS,
        )
    )
    return estimate_report_generation_wait_seconds(
        queue_position=queue_position,
        active_workers=running_count,
        worker_cap=workers,
        average_seconds=average_seconds,
    )


def estimate_report_generation_wait_seconds(
    *,
    queue_position: int,
    active_workers: int,
    worker_cap: int,
    average_seconds: int,
) -> int:
    """Estimate time until a queued report job starts running."""

    normalized_position = max(1, int(queue_position))
    normalized_workers = max(1, int(worker_cap))
    normalized_average = max(1, int(average_seconds))
    occupied_position = max(0, int(active_workers)) + normalized_position
    full_batches_before_start = max(0, (occupied_position - 1) // normalized_workers)
    return int(full_batches_before_start * normalized_average)


def _running_document_generation_count(
    job: WorkflowJob,
    *,
    db_path: Path | None,
) -> int:
    if job.status != "queued" or job.job_type != "document_generation" or db_path is None:
        return 0
    return count_active_running_workflow_jobs(
        db_path,
        job_type="document_generation",
    )


def _estimated_wait_label(estimated_wait_seconds: int | None) -> str | None:
    if estimated_wait_seconds is None:
        return None
    if estimated_wait_seconds <= 60:
        return "1분 이내"
    minutes = max(1, int(math.ceil(estimated_wait_seconds / 60)))
    return f"약 {minutes}분"


def _result_url(job: WorkflowJob) -> str | None:
    session_id = _result_session_id(job)
    return f"/api/document/{session_id}" if session_id else None


def _resume_url(job: WorkflowJob) -> str:
    base_url = os.environ.get(REPORT_RESUME_BASE_URL_ENV, DEFAULT_REPORT_RESUME_BASE_URL).strip()
    if not base_url:
        base_url = DEFAULT_REPORT_RESUME_BASE_URL
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}job_id={job.job_id}"


def _result_session_id(job: WorkflowJob) -> str:
    result = job.result if isinstance(job.result, dict) else {}
    session_id = str(result.get("session_id") or job.session_id or "").strip()
    return session_id


def _job_display(job: WorkflowJob) -> dict[str, Any]:
    payload = job.payload if isinstance(job.payload, dict) else {}
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    snapshot = (
        payload.get("template_snapshot")
        if isinstance(payload.get("template_snapshot"), dict)
        else {}
    )
    template_id = str(request.get("template_id") or snapshot.get("template_id") or "").strip()
    template_name = str(
        snapshot.get("template_name")
        or snapshot.get("display_name")
        or snapshot.get("name")
        or template_id
    ).strip()
    source_title = str(request.get("source_title") or "").strip()
    title = source_title or template_name or _fallback_job_title(job)
    return {
        "title": title,
        "template_id": template_id,
        "template_name": template_name,
        "source_label": source_title,
    }


def _fallback_job_title(job: WorkflowJob) -> str:
    if job.job_type == "document_generation":
        return "문서 생성 작업"
    if job.job_type == "preview_refresh":
        return "미리보기 생성 작업"
    return "문서 작업"


def _positive_int_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return max(1, value)
