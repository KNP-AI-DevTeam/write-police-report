"""Shared runner for durable workflow jobs."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import Any

from hwp_fit_mcp.api.workflow_errors import workflow_error_payload
from hwp_fit_mcp.api.workflow_jobs import (
    WorkflowJob,
    claim_workflow_job,
    finish_workflow_job,
    get_workflow_job,
    heartbeat_workflow_job,
)


@dataclass(frozen=True)
class WorkflowJobRunContext:
    db_path: Path
    job: WorkflowJob
    worker_id: str

    @property
    def job_id(self) -> str:
        return self.job.job_id

    def heartbeat(self, progress: dict[str, Any] | None = None) -> None:
        heartbeat_workflow_job(
            self.db_path,
            self.job.job_id,
            worker_id=self.worker_id,
            progress=progress,
        )

    def latest(self) -> WorkflowJob | None:
        return get_workflow_job(self.db_path, self.job.job_id)

    def finish_failed(self, error: dict[str, Any]) -> None:
        finish_workflow_job(
            self.db_path,
            self.job.job_id,
            worker_id=self.worker_id,
            status="failed",
            error=error,
        )


WorkflowJobTask = Callable[[WorkflowJobRunContext], None]
WorkflowErrorPayloadBuilder = Callable[[Exception], dict[str, Any]]
WorkflowRevisionLoader = Callable[[str], int]


def base_revision_changed_error_payload(
    *,
    expected_revision: int,
    current_revision: int,
    session_id: str,
) -> dict[str, Any]:
    return {
        "code": "base_revision_changed",
        "error_code": "base_revision_changed",
        "message": "작업 기준 문서 버전이 바뀌어 결과를 반영하지 않았어요.",
        "user_message": (
            "문서가 바뀌어 작업 결과를 반영하지 않았어요. 현재 문서를 기준으로 다시 시도해 주세요."
        ),
        "diagnostics": {
            "expected_revision": expected_revision,
            "current_revision": current_revision,
            "session_id": session_id,
        },
        "retryable": False,
    }


def start_workflow_job(
    *,
    db_path: Path,
    job_id: str,
    task: WorkflowJobTask,
    heartbeat_interval_seconds: Callable[[], float],
    worker_id_prefix: str = "api",
    thread_name_prefix: str = "hwp-pretext-workflow-job",
    error_payload: WorkflowErrorPayloadBuilder = workflow_error_payload,
) -> None:
    """Claim a queued workflow job and run its task in a daemon thread."""

    def worker() -> None:
        worker_id = f"{worker_id_prefix}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        job = claim_workflow_job(db_path, job_id, worker_id=worker_id)
        if job is None:
            return
        context = WorkflowJobRunContext(db_path=db_path, job=job, worker_id=worker_id)
        heartbeat_stop = _start_workflow_job_heartbeat_loop(
            context=context,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
        )
        try:
            task(context)
        except Exception as exc:
            context.finish_failed(error_payload(exc))
        finally:
            heartbeat_stop.set()

    Thread(
        target=worker,
        daemon=True,
        name=f"{thread_name_prefix}-{job_id}",
    ).start()


def start_claimed_workflow_job(
    *,
    db_path: Path,
    job: WorkflowJob,
    worker_id: str,
    task: WorkflowJobTask,
    heartbeat_interval_seconds: Callable[[], float],
    thread_name_prefix: str = "hwp-pretext-workflow-job",
    error_payload: WorkflowErrorPayloadBuilder = workflow_error_payload,
    on_finish: Callable[[], None] | None = None,
) -> None:
    """Run an already claimed workflow job in a daemon thread."""

    def worker() -> None:
        context = WorkflowJobRunContext(db_path=db_path, job=job, worker_id=worker_id)
        heartbeat_stop = _start_workflow_job_heartbeat_loop(
            context=context,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
        )
        try:
            task(context)
        except Exception as exc:
            context.finish_failed(error_payload(exc))
        finally:
            heartbeat_stop.set()
            if on_finish is not None:
                on_finish()

    Thread(
        target=worker,
        daemon=True,
        name=f"{thread_name_prefix}-{job.job_id}",
    ).start()


def finish_workflow_job_succeeded_if_current(
    *,
    context: WorkflowJobRunContext,
    result: dict[str, Any],
    session_id: str = "",
    expected_revision: int | None = None,
    current_revision_loader: WorkflowRevisionLoader | None = None,
    discard_result: Callable[[], None] | None = None,
    error_payload: WorkflowErrorPayloadBuilder = workflow_error_payload,
) -> bool:
    latest = context.latest()
    if latest is None or latest.status == "cancelled":
        if discard_result is not None:
            discard_result()
        return False
    if session_id and expected_revision is not None:
        if current_revision_loader is None:
            raise ValueError("current_revision_loader is required when expected_revision is set.")
        try:
            current_revision = current_revision_loader(session_id)
        except Exception as exc:
            if discard_result is not None:
                discard_result()
            context.finish_failed(error_payload(exc))
            return False
        if current_revision != expected_revision:
            if discard_result is not None:
                discard_result()
            context.finish_failed(
                base_revision_changed_error_payload(
                    expected_revision=expected_revision,
                    current_revision=current_revision,
                    session_id=session_id,
                )
            )
            return False
    finish_workflow_job(
        context.db_path,
        context.job.job_id,
        worker_id=context.worker_id,
        status="succeeded",
        result=result,
    )
    return True


def _start_workflow_job_heartbeat_loop(
    *,
    context: WorkflowJobRunContext,
    heartbeat_interval_seconds: Callable[[], float],
) -> Event:
    stop_event = Event()

    def loop() -> None:
        while not stop_event.wait(heartbeat_interval_seconds()):
            context.heartbeat()

    Thread(
        target=loop,
        daemon=True,
        name=f"hwp-pretext-job-heartbeat-{context.job.job_id}",
    ).start()
    return stop_event
