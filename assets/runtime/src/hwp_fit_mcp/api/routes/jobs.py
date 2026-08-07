"""Workflow job status routes."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from hwp_fit_mcp.api.current_user import resolve_current_user
from hwp_fit_mcp.api.job_event_broker import JobEvent, job_event_broker
from hwp_fit_mcp.api.schemas import WorkflowJobResponse
from hwp_fit_mcp.api.workflow_jobs import (
    cancel_workflow_job,
    create_workflow_job,
    get_workflow_job,
    list_workflow_jobs,
    release_edit_proposal,
    WorkflowJob,
)
from hwp_fit_mcp.api.workflow_responses import workflow_job_response

JOB_EVENT_STREAM_MAX_SECONDS = 600.0
JOB_EVENT_STREAM_QUEUED_POLL_SECONDS = 2.0
JOB_EVENT_STREAM_RUNNING_DB_REFRESH_SECONDS = 10.0
JOB_EVENT_STREAM_KEEPALIVE_SECONDS = 15.0
JOB_EVENT_STREAM_IDLE_WAIT_SECONDS = 0.5


def create_jobs_router(*, db_path_provider: Callable[[], Path]) -> APIRouter:
    router = APIRouter()

    def load_accessible_workflow_job(job_id: str, request: Request):
        job = get_workflow_job(db_path_provider(), job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="작업을 찾지 못했어요.")
        current_user = resolve_current_user(request)
        if job.owner_user_id != current_user.user_id or job.tenant_id != current_user.tenant_id:
            raise HTTPException(status_code=403, detail="이 작업에 접근할 수 없어요.")
        return job

    @router.get("/api/jobs/{job_id}", response_model=WorkflowJobResponse)
    def get_job_status(job_id: str, http_request: Request) -> WorkflowJobResponse:
        return workflow_job_response(
            load_accessible_workflow_job(job_id, http_request),
            db_path=db_path_provider(),
        )

    @router.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str, http_request: Request) -> StreamingResponse:
        """Stream owner-scoped job status plus transient active progress events."""
        current_user = resolve_current_user(http_request)
        load_accessible_workflow_job(job_id, http_request)

        async def event_stream():
            last_payload_json = ""
            terminal_statuses = {"succeeded", "failed", "cancelled", "expired"}
            deadline = time.monotonic() + JOB_EVENT_STREAM_MAX_SECONDS
            next_db_refresh_at = 0.0
            next_keepalive_at = time.monotonic() + JOB_EVENT_STREAM_KEEPALIVE_SECONDS
            subscription = job_event_broker.subscribe(job_id)
            try:
                while time.monotonic() < deadline:
                    if await http_request.is_disconnected():
                        return
                    now = time.monotonic()
                    if now >= next_db_refresh_at:
                        job = get_workflow_job(db_path_provider(), job_id)
                        if job is None:
                            yield _sse_event("error", {"job_id": job_id, "error": "job_not_found"})
                            return
                        if (
                            job.owner_user_id != current_user.user_id
                            or job.tenant_id != current_user.tenant_id
                        ):
                            yield _sse_event("error", {"job_id": job_id, "error": "job_not_found"})
                            return
                        payload = workflow_job_response(job, db_path=db_path_provider()).model_dump(
                            mode="json"
                        )
                        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                        if payload_json != last_payload_json:
                            yield _sse_event("progress", payload)
                            last_payload_json = payload_json
                        if job.status in terminal_statuses:
                            yield _sse_event(job.status, payload)
                            return
                        next_db_refresh_at = now + (
                            JOB_EVENT_STREAM_QUEUED_POLL_SECONDS
                            if job.status == "queued"
                            else JOB_EVENT_STREAM_RUNNING_DB_REFRESH_SECONDS
                        )
                    wait_seconds = min(
                        JOB_EVENT_STREAM_IDLE_WAIT_SECONDS,
                        max(0.0, next_db_refresh_at - time.monotonic()),
                        max(0.0, next_keepalive_at - time.monotonic()),
                        max(0.0, deadline - time.monotonic()),
                    )
                    broker_event = await asyncio.to_thread(
                        subscription.get,
                        timeout=wait_seconds,
                    )
                    if broker_event is not None:
                        if broker_event.event in {"ready", "succeeded", "failed", "cancelled", "expired"}:
                            terminal_job = get_workflow_job(db_path_provider(), job_id)
                            if terminal_job is None:
                                yield _sse_event(
                                    "error",
                                    {"job_id": job_id, "error": "job_not_found"},
                                )
                                return
                            if (
                                terminal_job.owner_user_id != current_user.user_id
                                or terminal_job.tenant_id != current_user.tenant_id
                            ):
                                yield _sse_event(
                                    "error",
                                    {"job_id": job_id, "error": "job_not_found"},
                                )
                                return
                            yield _sse_broker_event(broker_event)
                            return
                        yield _sse_broker_event(broker_event)
                        continue
                    if time.monotonic() >= next_keepalive_at:
                        yield _sse_comment("keepalive")
                        next_keepalive_at = time.monotonic() + JOB_EVENT_STREAM_KEEPALIVE_SECONDS
                yield _sse_event("timeout", {"job_id": job_id, "error": "event_stream_timeout"})
            finally:
                subscription.close()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/api/jobs", response_model=list[WorkflowJobResponse])
    def list_jobs(
        http_request: Request,
        status: Annotated[list[str] | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[WorkflowJobResponse]:
        current_user = resolve_current_user(http_request)
        return [
            workflow_job_response(job, db_path=db_path_provider())
            for job in list_workflow_jobs(
                db_path_provider(),
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                statuses=status,
                limit=limit,
            )
        ]

    @router.post("/api/jobs/{job_id}/cancel", response_model=WorkflowJobResponse)
    def cancel_job(job_id: str, http_request: Request) -> WorkflowJobResponse:
        db_path = db_path_provider()
        accessible_job = load_accessible_workflow_job(job_id, http_request)
        job = cancel_workflow_job(db_path, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="작업을 찾지 못했어요.")
        if accessible_job.session_id:
            release_edit_proposal(
                db_path,
                session_id=accessible_job.session_id,
                owner_job_id=accessible_job.job_id,
            )
        return workflow_job_response(job, db_path=db_path)

    @router.post("/api/jobs/{job_id}/retry", status_code=201)
    def retry_job(job_id: str, http_request: Request) -> dict[str, Any]:
        db_path = db_path_provider()
        source = load_accessible_workflow_job(job_id, http_request)
        current_user = resolve_current_user(http_request)
        if source.status not in {"failed", "cancelled", "expired"}:
            raise HTTPException(
                status_code=409,
                detail="실패, 취소, 만료된 MCP 작업만 다시 시도할 수 있어요.",
            )
        if not source.job_type.startswith("mcp:"):
            raise HTTPException(
                status_code=409,
                detail="MCP 작업만 이 retry endpoint에서 다시 시도할 수 있어요.",
            )
        retry = _create_retry_workflow_job(
            db_path, source, current_user.user_id, current_user.tenant_id
        )
        payload = workflow_job_response(retry, db_path=db_path).model_dump(mode="json")
        payload["retry_of"] = source.job_id
        return payload

    return router


def _create_retry_workflow_job(
    db_path: Path,
    source: WorkflowJob,
    owner_user_id: str,
    tenant_id: str,
) -> WorkflowJob:
    source_payload = source.payload if isinstance(source.payload, dict) else {}
    source_result = source.result if isinstance(source.result, dict) else {}
    source_error = source.error if isinstance(source.error, dict) else {}
    input_ref = (
        source_payload.get("input_ref") if isinstance(source_payload.get("input_ref"), dict) else {}
    )
    output_ref = source_payload.get("output_ref")
    if not isinstance(output_ref, dict):
        output_ref = (
            source_result.get("result_ref")
            if isinstance(source_result.get("result_ref"), dict)
            else {}
        )
    capability_id = str(source_payload.get("capability_id") or source.job_type.removeprefix("mcp:"))
    retry_payload = {
        "capability_id": capability_id,
        "conversation_id": str(source_payload.get("conversation_id") or ""),
        "input_ref": input_ref,
        "output_ref": output_ref,
        "adapter_status": "retry_queued",
        "retry_of": source.job_id,
        "source_error": {
            key: source_error[key]
            for key in ("code", "error_code", "message")
            if key in source_error
        },
    }
    return create_workflow_job(
        db_path,
        job_type=source.job_type,
        owner_user_id=owner_user_id,
        tenant_id=tenant_id,
        session_id=source.session_id,
        base_revision=source.base_revision,
        idempotency_key=f"retry:{source.job_id}:{uuid.uuid4().hex[:8]}",
        payload=retry_payload,
        max_attempts=source.max_attempts or 1,
    )


def _sse_broker_event(event: JobEvent) -> str:
    return _sse_event(event.event, event.payload, event_id=event.event_id)


def _sse_comment(comment: str) -> str:
    return f": {comment}\n\n"


def _sse_event(event: str, payload: dict[str, Any], *, event_id: int | None = None) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    return f"{id_line}event: {event}\ndata: {data}\n\n"
