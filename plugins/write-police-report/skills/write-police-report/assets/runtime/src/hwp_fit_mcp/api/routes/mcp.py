"""MCP-style HTTP adapter for report, HWPX, and VLM capabilities."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from hwp_fit_mcp.api.attachments import (
    MAX_ATTACHMENT_COUNT,
    SUPPORTED_IMAGE_SUFFIXES,
    attachment_content,
    attachment_metadata,
    get_attachment,
    get_staged_attachment,
    promote_staged_attachments,
    update_attachment_metadata,
)
from hwp_fit_mcp.api.current_user import resolve_current_user
from hwp_fit_mcp.api.schemas import GenerateDocumentRequest
from hwp_fit_mcp.api.session_store import (
    DEFAULT_SESSION_ROOT,
    MAX_UPLOADED_HWPX_SIZE_BYTES,
    build_candidate_preview,
    create_session,
    create_uploaded_hwpx_session,
    load_session,
    promote_candidate_preview_artifact,
    read_manifest,
    read_payload,
    read_preview,
    session_revision,
    update_session_generation_metadata,
)
from hwp_fit_mcp.api.workflow_errors import workflow_error_payload
from hwp_fit_mcp.api.workflow_jobs import (
    WorkflowJob,
    WorkflowLeaseConflict,
    claim_workflow_job,
    create_workflow_job,
    finish_workflow_job,
    session_write_lock,
    validate_session_write_lock,
)
from hwp_fit_mcp.api.workflow_responses import workflow_job_controls
from hwp_fit_mcp.api.workflow_runner import start_workflow_job
from hwp_fit_mcp.generation.report_prompt_safety import (
    REPORT_PROMPT_SAFETY_BLOCKED_CODE,
    REPORT_PROMPT_SAFETY_USER_MESSAGE,
    ReportPromptSafetyError,
    validate_report_generation_input,
    validate_report_generation_output,
)
from hwp_fit_mcp.preview import get_value_by_json_path, set_value_by_json_path
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    UPLOADED_HWPX_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)


class McpToolRequest(BaseModel):
    trace_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    revision: int | None = None
    pending_patch_id: str | None = None
    report_attachment_id: str | None = None
    assistant_attachment_id: str | None = None
    report_type: str | None = None
    input_ref: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    user_context: dict[str, Any] = Field(default_factory=dict)


REPORT_TYPES = [
    {
        "report_type": "general_report",
        "title": "결과보고서",
        "capability_id": "report.generate_report_draft",
    },
    {
        "report_type": "press_release",
        "title": "보도자료",
        "capability_id": "report.validate_press_release",
    },
    {
        "report_type": "speech_material",
        "title": "말씀자료",
        "capability_id": "report.generate_report_draft",
    },
    {
        "report_type": "major_work",
        "title": "주요업무계획",
        "capability_id": "report.generate_report_draft",
    },
]


CAPABILITIES = [
    {
        "capability_id": "report.list_report_types",
        "name": "list_report_types",
        "workflow_type": "report",
        "implemented": True,
        "description": "List report/document types available to the report service.",
    },
    {
        "capability_id": "report.create_report_review",
        "name": "create_report_review",
        "workflow_type": "report",
        "implemented": True,
        "description": "Build an approval review envelope and return review/session thin refs.",
    },
    {
        "capability_id": "report.generate_report_draft",
        "name": "generate_report_draft",
        "workflow_type": "report",
        "implemented": False,
        "direct_payload_supported": True,
        "source_text_supported": True,
        "attachment_refs_supported": True,
        "async_job_supported": True,
        "description": "Create a report session from supplied payload, source text, or staged attachment refs; TODO: wire queued live generation worker.",
    },
    {
        "capability_id": "report.validate_report",
        "name": "validate_report",
        "workflow_type": "report_validation",
        "implemented": True,
        "description": "Run lightweight report completeness/grounding validation.",
    },
    {
        "capability_id": "report.validate_press_release",
        "name": "validate_press_release",
        "workflow_type": "report_validation",
        "implemented": True,
        "description": "Run lightweight press-release publication/grounding validation.",
    },
    {
        "capability_id": "hwpx.upload_hwpx",
        "name": "upload_hwpx",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "async_job_supported": True,
        "description": "Create an uploaded-HWPX editor session from a file or staged attachment ref.",
    },
    {
        "capability_id": "hwpx.parse_hwpx_to_payload",
        "name": "parse_hwpx_to_payload",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "async_job_supported": True,
        "description": "Parse an existing or newly uploaded HWPX session and return payload on demand.",
    },
    {
        "capability_id": "hwpx.get_editor_payload",
        "name": "get_editor_payload",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "description": "Return an editor payload on demand after session access checks.",
    },
    {
        "capability_id": "hwpx.create_xml_patch_preview",
        "name": "create_xml_patch_preview",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "description": "Create a safe replace patch preview and pending_patch_id.",
    },
    {
        "capability_id": "hwpx.validate_xml_patch",
        "name": "validate_xml_patch",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "description": "Validate a pending patch ref against the current session revision.",
    },
    {
        "capability_id": "hwpx.commit_xml_patch",
        "name": "commit_xml_patch",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "description": "Commit a pending patch with session write-lock and revision checks.",
    },
    {
        "capability_id": "hwpx.export_hwpx",
        "name": "export_hwpx",
        "workflow_type": "hwpx_editor",
        "implemented": True,
        "async_job_supported": True,
        "description": "Return a thin HWPX artifact/download reference for an existing session.",
    },
    {
        "capability_id": "vlm.analyze_image_evidence",
        "name": "analyze_image_evidence",
        "workflow_type": "vlm_evidence",
        "implemented": True,
        "async_job_supported": True,
        "description": "Return thin evidence refs and caption metadata for a staged image attachment.",
    },
    {
        "capability_id": "vlm.create_image_caption",
        "name": "create_image_caption",
        "workflow_type": "vlm_evidence",
        "implemented": True,
        "description": "Create or reuse an image caption while keeping only attachment/caption refs in state.",
    },
    {
        "capability_id": "vlm.attach_image_appendix",
        "name": "attach_image_appendix",
        "workflow_type": "vlm_evidence",
        "implemented": True,
        "description": "Create a pending report patch that attaches an image appendix by thin refs.",
    },
]

REPORT_MCP_WORKFLOW_VERSION = "report_mcp.v1"
REPORT_MCP_PROMPT_VERSION = "report_mcp_adapter.v1"
REPORT_MCP_OUTPUT_SCHEMA = "report_mcp_tool_response.v1"
REPORT_PROMPT_SAFETY_MESSAGE = REPORT_PROMPT_SAFETY_USER_MESSAGE
NON_THIN_INPUT_KEYS = {
    "answer",
    "body",
    "content",
    "document_payload",
    "draft",
    "html",
    "image_base64",
    "markdown",
    "payload",
    "prompt",
    "raw_html",
    "raw_xml",
    "report",
    "report_text",
    "source",
    "source_summary",
    "source_text",
    "text",
    "xml",
}


def _report_prompt_safety_http_error(error: ReportPromptSafetyError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "code": error.code,
            "message": REPORT_PROMPT_SAFETY_USER_MESSAGE,
        },
    )


def _validate_report_generation_input_or_http_error(source_text: str) -> None:
    try:
        validate_report_generation_input(source_text)
    except ReportPromptSafetyError as exc:
        raise _report_prompt_safety_http_error(exc) from exc


def _validate_report_generation_output_or_http_error(value: Any) -> None:
    try:
        validate_report_generation_output(value)
    except ReportPromptSafetyError as exc:
        raise _report_prompt_safety_http_error(exc) from exc


def _validate_report_draft_request_safety(body: McpToolRequest, user: Any) -> None:
    source_text = _source_text_from_body(body)
    user_prompt = _first_text(
        body.payload.get("user_prompt"),
        body.payload.get("prompt"),
        body.payload.get("instruction"),
    )
    _validate_report_generation_input_or_http_error(
        "\n\n".join(part for part in (source_text, user_prompt) if part)
    )

    document_payload = _explicit_document_payload_from_body(body)
    if document_payload is not None:
        _validate_report_generation_output_or_http_error(document_payload)

    attachment_ids = _attachment_ids_from_body(body)
    if not attachment_ids:
        return
    staging_root = _attachment_staging_root()
    _require_staged_attachment_refs(
        staging_root=staging_root,
        attachment_ids=attachment_ids,
        user=user,
    )
    from hwp_fit_mcp.api.app import _staged_attachment_text

    attachment_text = _staged_attachment_text(
        attachment_staging_root=staging_root,
        attachment_ids=attachment_ids,
    )
    _validate_report_generation_input_or_http_error(attachment_text)


def _report_draft_job_error_payload(error: Exception) -> dict[str, Any]:
    if isinstance(error, ReportPromptSafetyError):
        code = error.code
    elif (
        isinstance(error, HTTPException)
        and isinstance(error.detail, dict)
        and error.detail.get("code") == REPORT_PROMPT_SAFETY_BLOCKED_CODE
    ):
        code = REPORT_PROMPT_SAFETY_BLOCKED_CODE
    else:
        return workflow_error_payload(error)
    return {
        "code": code,
        "error_code": code,
        "message": REPORT_PROMPT_SAFETY_USER_MESSAGE,
        "user_message": REPORT_PROMPT_SAFETY_USER_MESSAGE,
        "diagnostics": {},
        "retryable": False,
    }

ALIASES = {
    capability["capability_id"]: capability["capability_id"]
    for capability in CAPABILITIES
}
ALIASES.update({
    capability["name"]: capability["capability_id"]
    for capability in CAPABILITIES
})
CAPABILITY_BY_ID = {
    capability["capability_id"]: capability
    for capability in CAPABILITIES
}


def create_mcp_router(*, db_path_provider: Callable[[], Path] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/mcp", tags=["mcp"])

    @router.get("/capabilities")
    async def list_capabilities() -> dict[str, Any]:
        return {
            "server": "report",
            "version": "0.1.0",
            "reference_policy": "thin_refs_only",
            "capabilities": CAPABILITIES,
        }

    @router.post("/tools/{capability_id}")
    async def call_tool(capability_id: str, body: McpToolRequest, request: Request) -> dict[str, Any]:
        user = resolve_current_user(request)
        canonical_id = ALIASES.get(capability_id)
        if canonical_id == "report.list_report_types":
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result={"report_types": REPORT_TYPES},
                implemented=True,
            )
        if canonical_id == "report.create_report_review":
            result, output_ref = _create_report_review(body)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
                extra_trace_events=[
                    {
                        "event": "agent.approval.requested",
                        "review_id": output_ref.get("review_id"),
                        "required_action": result.get("required_action"),
                    }
                ],
            )
        if canonical_id == "report.generate_report_draft":
            _validate_report_draft_request_safety(body, user)
            queued = _enqueue_report_draft_job_if_requested(
                body=body,
                user=user,
                db_path_provider=db_path_provider,
            )
            if queued is not None:
                return _tool_response(
                    body=body,
                    user_id=user.user_id,
                    capability_id=canonical_id,
                    result={
                        "status": queued["status"],
                        "mode": "async_job",
                        "job": queued,
                    },
                    implemented=True,
                    output_ref=queued["result_ref"],
                    job_update=queued,
                )
            generated = _generate_report_draft_from_payload(body, user)
            if generated is not None:
                result, output_ref = generated
                return _tool_response(
                    body=body,
                    user_id=user.user_id,
                    capability_id=canonical_id,
                    result=result,
                    implemented=True,
                    output_ref=output_ref,
                )
            generated = _generate_report_draft_from_source_context(body, user)
            if generated is not None:
                result, output_ref = generated
                return _tool_response(
                    body=body,
                    user_id=user.user_id,
                    capability_id=canonical_id,
                    result=result,
                    implemented=True,
                    output_ref=output_ref,
                )
        if canonical_id == "report.validate_report":
            result = _validate_report(body)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                extra_trace_events=_validation_trace_events(body, user.user_id, canonical_id, result),
            )
        if canonical_id == "report.validate_press_release":
            result = _validate_press_release(body)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                extra_trace_events=_validation_trace_events(body, user.user_id, canonical_id, result),
            )
        if canonical_id == "hwpx.upload_hwpx":
            result, output_ref = _upload_hwpx(body, user, include_payload=False)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "hwpx.parse_hwpx_to_payload":
            result, output_ref = _parse_hwpx_to_payload(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "hwpx.get_editor_payload":
            result, output_ref = _get_editor_payload(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "hwpx.create_xml_patch_preview":
            result, output_ref = _create_xml_patch_preview(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "hwpx.validate_xml_patch":
            result, output_ref = _validate_xml_patch(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
                extra_trace_events=_validation_trace_events(body, user.user_id, canonical_id, result),
            )
        if canonical_id == "hwpx.commit_xml_patch":
            result, output_ref = _commit_xml_patch(
                body=body,
                user=user,
                db_path_provider=db_path_provider,
            )
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
                extra_trace_events=[
                    {
                        "event": "agent.patch.committed",
                        "pending_patch_id": result.get("pending_patch_id"),
                        "revision": result.get("revision"),
                    }
                ],
            )
        if canonical_id == "hwpx.export_hwpx":
            result, output_ref = _export_hwpx(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "vlm.analyze_image_evidence":
            result, output_ref = _analyze_image_evidence(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
                extra_trace_events=[
                    {
                        "event": "agent.evidence.retrieved",
                        "source_ref_count": len(result.get("evidence_refs") or []),
                    }
                ],
            )
        if canonical_id == "vlm.create_image_caption":
            result, output_ref = _create_image_caption(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
            )
        if canonical_id == "vlm.attach_image_appendix":
            result, output_ref = _attach_image_appendix(body, user)
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=True,
                output_ref=output_ref,
                extra_trace_events=[
                    {
                        "event": "agent.approval.requested",
                        "pending_patch_id": output_ref.get("pending_patch_id"),
                    }
                ],
            )
        if canonical_id:
            capability = CAPABILITY_BY_ID[canonical_id]
            result = {
                "status": "stub",
                "todo": "Wire this MCP adapter to the existing report/HWPX/VLM API.",
            }
            job_update = None
            if capability.get("async_job_supported"):
                job_update = _job_update_for_async_capability(
                    body=body,
                    user_id=user.user_id,
                    tenant_id=user.tenant_id,
                    capability_id=canonical_id,
                    output_ref=_thin_output_ref(body),
                    error_code="not_implemented",
                    db_path_provider=db_path_provider,
                )
                result["job"] = job_update
            return _tool_response(
                body=body,
                user_id=user.user_id,
                capability_id=canonical_id,
                result=result,
                implemented=False,
                job_update=job_update,
            )
        return _tool_response(
            body=body,
            user_id=user.user_id,
            capability_id=capability_id,
            result={"error": "Unknown MCP capability"},
            implemented=False,
            error_code="unknown_capability",
        )

    return router


def _tool_response(
    *,
    body: McpToolRequest,
    user_id: str,
    capability_id: str,
    result: dict[str, Any],
    implemented: bool,
    error_code: str | None = None,
    job_update: dict[str, Any] | None = None,
    output_ref: dict[str, Any] | None = None,
    extra_trace_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    trace_id = body.trace_id or str(uuid.uuid4())
    resolved_output_ref = output_ref or _thin_output_ref(body)
    trace_metadata = _trace_version_metadata(capability_id)
    agent_trace = [
        {
            "event": "agent.tool.called",
            "user_id": user_id,
            "conversation_id": body.conversation_id,
            "trace_id": trace_id,
            "workflow_type": _workflow_type(capability_id),
            "capability_id": capability_id,
            "input_ref": _thin_input_ref(body),
            "output_ref": resolved_output_ref,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "error_code": error_code,
            **trace_metadata,
        }
    ]
    if job_update is not None:
        agent_trace.append({
            "event": "agent.job.updated",
            "user_id": user_id,
            "conversation_id": body.conversation_id,
            "trace_id": trace_id,
            "workflow_type": _workflow_type(capability_id),
            "capability_id": capability_id,
            "input_ref": _thin_input_ref(body),
            "output_ref": {"job_id": job_update["job_id"]},
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "error_code": job_update["error"]["code"] if job_update.get("error") else None,
            **trace_metadata,
        })
    for event in extra_trace_events or []:
        agent_trace.append(
            {
                "user_id": user_id,
                "conversation_id": body.conversation_id,
                "trace_id": trace_id,
                "workflow_type": _workflow_type(capability_id),
                "capability_id": capability_id,
                "input_ref": _thin_input_ref(body),
                "output_ref": resolved_output_ref,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error_code": error_code,
                **trace_metadata,
                **event,
            }
        )
    return {
        "capability_id": capability_id,
        "implemented": implemented,
        "result": result,
        "input_ref": _thin_input_ref(body),
        "output_ref": resolved_output_ref,
        "agent_trace": agent_trace,
    }


def _trace_version_metadata(capability_id: str) -> dict[str, Any]:
    return {
        "prompt_name": f"{capability_id}.adapter",
        "prompt_version": REPORT_MCP_PROMPT_VERSION,
        "workflow_version": REPORT_MCP_WORKFLOW_VERSION,
        "model": "adapter",
        "output_schema": REPORT_MCP_OUTPUT_SCHEMA,
    }


def _thin_input_ref(body: McpToolRequest) -> dict[str, Any]:
    return {
        "session_id": body.session_id,
        "revision": body.revision,
        "pending_patch_id": body.pending_patch_id,
        "report_attachment_id": body.report_attachment_id,
        "assistant_attachment_id": body.assistant_attachment_id,
        "report_type": body.report_type,
        **_thin_ref_mapping(body.input_ref),
    }


def _thin_output_ref(body: McpToolRequest) -> dict[str, Any]:
    return {
        "session_id": body.session_id,
        "revision": body.revision,
        "pending_patch_id": body.pending_patch_id,
    }


def _create_report_review(body: McpToolRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    review_id = str(body.payload.get("review_id") or f"review-{uuid.uuid4().hex[:12]}")
    output_ref = {
        "session_id": body.session_id,
        "revision": body.revision,
        "pending_patch_id": body.pending_patch_id,
        "review_id": review_id,
    }
    return (
        {
            "status": "pending_review",
            "review_id": review_id,
            "conversation_id": body.conversation_id,
            "title": str(body.payload.get("title") or "보고서 초안 검토"),
            "summary": str(body.payload.get("summary") or ""),
            "required_action": str(body.payload.get("required_action") or "approve_or_revise"),
            "input_ref": _thin_input_ref(body),
            "output_ref": output_ref,
            "approval": {
                "required": True,
                "actions": ["approve", "revise", "cancel"],
            },
        },
        output_ref,
    )


def _generate_report_draft_from_payload(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    document_payload = _explicit_document_payload_from_body(body)
    if document_payload is None:
        return None
    _validate_report_generation_output_or_http_error(document_payload)
    report_type = str(body.report_type or body.payload.get("report_type") or "").strip()
    template_id = _template_id_for_report_type(report_type or body.payload.get("template_id"))
    session, preview = create_session(
        template_id=template_id,
        payload=document_payload,
        current_user=user,
    )
    metadata = {
        "generation_mode": "mcp_direct_payload",
        "mcp_capability_id": "report.generate_report_draft",
        "source_summary": str(body.payload.get("source_summary") or ""),
    }
    update_session_generation_metadata(session, metadata)
    revision = session_revision(session)
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": None,
    }
    return (
        {
            "status": "ready",
            "mode": "direct_payload_session",
            "session_id": session.session_id,
            "template_id": session.template_id,
            "revision": revision,
            "preview": preview.model_dump(mode="json"),
            "warnings": list(getattr(preview, "warnings", []) or []),
            "generation_metadata": metadata,
        },
        output_ref,
    )


def _generate_report_draft_from_source_context(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    source_text = _source_text_from_body(body)
    attachment_ids = _attachment_ids_from_body(body)
    user_prompt = _first_text(
        body.payload.get("user_prompt"),
        body.payload.get("prompt"),
        body.payload.get("instruction"),
    )
    if not source_text and not attachment_ids and not user_prompt:
        return None

    _validate_report_generation_input_or_http_error(
        "\n\n".join(part for part in (source_text, user_prompt) if part)
    )

    if len(attachment_ids) > MAX_ATTACHMENT_COUNT:
        raise HTTPException(
            status_code=400,
            detail=f"첨부 파일은 한 번에 {MAX_ATTACHMENT_COUNT}개까지 추가할 수 있어요.",
        )
    staging_root = _attachment_staging_root()
    _require_staged_attachment_refs(
        staging_root=staging_root,
        attachment_ids=attachment_ids,
        user=user,
    )
    template_id = _template_id_for_report_type(
        body.report_type
        or body.payload.get("report_type")
        or body.payload.get("template_id")
    )
    request = GenerateDocumentRequest(
        template_id=template_id,
        source_title=_optional_text(
            body.payload.get("source_title") or body.payload.get("title")
        ),
        source_text=source_text or user_prompt,
        user_prompt=user_prompt,
        agency_name=_optional_text(body.payload.get("agency_name")),
        generation_mode=str(body.payload.get("generation_mode") or "dynamic"),
        reference_limit=_bounded_int(
            body.payload.get("reference_limit"),
            default=2,
            minimum=1,
            maximum=4,
        ),
        attachment_ids=attachment_ids,
        user_department=_optional_text(
            body.payload.get("user_department") or getattr(user, "department", "")
        ),
        written_date=_optional_text(body.payload.get("written_date")),
        filename_date=_optional_text(body.payload.get("filename_date")),
        reference_date=_optional_text(body.payload.get("reference_date")),
        live_llm=_truthy(body.payload.get("live_llm")),
        speech_material_context=(
            body.payload.get("speech_material_context")
            if isinstance(body.payload.get("speech_material_context"), dict)
            else None
        ),
        region_police_context_text=_optional_text(body.payload.get("region_police_context_text")),
    )
    from hwp_fit_mcp.api.app import (
        _begin_transient_attachment_temp_scope,
        _cleanup_transient_attachment_temp_scope,
    )

    temp_scope_token = _begin_transient_attachment_temp_scope()
    try:
        try:
            payload = _generation_payload_for_mcp_request(
                request,
                attachment_staging_root=staging_root,
                current_user=user,
            )
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ReportPromptSafetyError as exc:
            raise _report_prompt_safety_http_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        _validate_report_generation_output_or_http_error(payload)
        session, preview = create_session(
            template_id=request.template_id,
            payload=payload,
            current_user=user,
        )
    finally:
        _cleanup_transient_attachment_temp_scope(temp_scope_token)
    promoted_count = 0
    if attachment_ids:
        promoted_count = len(promote_staged_attachments(
            session,
            staging_root=staging_root,
            attachment_ids=attachment_ids,
            owner_user_id=getattr(user, "user_id", ""),
            tenant_id=getattr(user, "tenant_id", "local_tenant"),
        ))
    metadata = {
        "generation_mode": (
            "mcp_source_text_live_llm" if request.live_llm else "mcp_source_text"
        ),
        "mcp_capability_id": "report.generate_report_draft",
        "source_text_chars": len(source_text),
        "attachment_count": len(attachment_ids),
        "promoted_attachment_count": promoted_count,
        "report_type": body.report_type or body.payload.get("report_type") or "",
    }
    update_session_generation_metadata(session, metadata)
    revision = session_revision(session)
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": None,
    }
    return (
        {
            "status": "ready",
            "mode": "source_context_session",
            "session_id": session.session_id,
            "template_id": session.template_id,
            "revision": revision,
            "preview": preview.model_dump(mode="json"),
            "warnings": list(getattr(preview, "warnings", []) or []),
            "generation_metadata": {
                key: value
                for key, value in metadata.items()
                if key not in {"attachment_ids"}
            },
        },
        output_ref,
    )


def _enqueue_report_draft_job_if_requested(
    *,
    body: McpToolRequest,
    user: Any,
    db_path_provider: Callable[[], Path] | None,
) -> dict[str, Any] | None:
    if db_path_provider is None or not _async_job_requested(body):
        return None
    has_direct_payload = _explicit_document_payload_from_body(body) is not None
    has_source_context = bool(
        _source_text_from_body(body)
        or _attachment_ids_from_body(body)
        or _first_text(
            body.payload.get("user_prompt"),
            body.payload.get("prompt"),
            body.payload.get("instruction"),
        )
    )
    if not has_direct_payload and not has_source_context:
        return None

    output_ref = _thin_output_ref(body)
    idempotency_key = str(body.user_context.get("idempotency_key") or "").strip()
    db_path = db_path_provider()
    job = create_workflow_job(
        db_path,
        job_type="mcp:report.generate_report_draft",
        owner_user_id=user.user_id,
        tenant_id=user.tenant_id,
        session_id=body.session_id,
        base_revision=body.revision,
        idempotency_key=idempotency_key,
        payload={
            "capability_id": "report.generate_report_draft",
            "conversation_id": body.conversation_id,
            "input_ref": _thin_input_ref(body),
            "output_ref": output_ref,
            "adapter_status": "queued_worker",
            "worker": "mcp_report_draft",
            "input_shape": {
                "direct_payload": has_direct_payload,
                "source_context": has_source_context,
                "attachment_count": len(_attachment_ids_from_body(body)),
            },
        },
        max_attempts=1,
    )
    job_update = _job_update_from_workflow_job(
        job=job,
        body=body,
        user_id=user.user_id,
        capability_id="report.generate_report_draft",
        output_ref=output_ref,
        fallback_error_code="",
    )
    if job.status == "queued" and job.attempt_count == 0:
        _start_report_draft_job(
            db_path=db_path,
            job_id=job.job_id,
            body=body.model_copy(deep=True),
            user=user,
        )
    return job_update


def _start_report_draft_job(
    *,
    db_path: Path,
    job_id: str,
    body: McpToolRequest,
    user: Any,
) -> None:
    def task(context) -> None:
        context.heartbeat(
            progress={
                "stage": "preparing",
                "message": "보고서 초안 생성을 준비하고 있어요.",
                "percent": 5,
            }
        )
        generated = _generate_report_draft_from_payload(body, user)
        if generated is None:
            context.heartbeat(
                progress={
                    "stage": "generating",
                    "message": "자료를 바탕으로 보고서 초안을 만들고 있어요.",
                    "percent": 35,
                }
            )
            generated = _generate_report_draft_from_source_context(body, user)
        if generated is None:
            raise ValueError("보고서 초안 생성을 위한 입력을 찾지 못했어요.")
        result, output_ref = generated
        context.heartbeat(
            progress={
                "stage": "finalizing",
                "message": "생성된 초안 참조를 정리하고 있어요.",
                "percent": 90,
            }
        )
        finish_workflow_job(
            context.db_path,
            context.job.job_id,
            worker_id=context.worker_id,
            status="succeeded",
            result=_report_draft_job_result(result, output_ref),
        )

    start_workflow_job(
        db_path=db_path,
        job_id=job_id,
        task=task,
        heartbeat_interval_seconds=lambda: 5.0,
        worker_id_prefix="mcp-report-draft",
        thread_name_prefix="hwp-pretext-mcp-report-draft",
        error_payload=_report_draft_job_error_payload,
    )


def _report_draft_job_result(
    result: dict[str, Any],
    output_ref: dict[str, Any],
) -> dict[str, Any]:
    metadata = result.get("generation_metadata") if isinstance(result, dict) else {}
    if not isinstance(metadata, dict):
        metadata = {}
    return {
        "status": result.get("status") or "ready",
        "mode": result.get("mode") or "async_job",
        "session_id": output_ref.get("session_id"),
        "revision": output_ref.get("revision"),
        "template_id": result.get("template_id"),
        "result_ref": output_ref,
        "warnings": list(result.get("warnings") or [])[:10],
        "generation_metadata": {
            key: value
            for key, value in metadata.items()
            if key not in {"attachment_ids", "source_text", "document_payload", "payload"}
        },
    }


def _generation_payload_for_mcp_request(
    request: GenerateDocumentRequest,
    *,
    attachment_staging_root: Path,
    current_user: Any,
) -> dict[str, Any]:
    from hwp_fit_mcp.api.app import _generation_payload_for_request

    return _generation_payload_for_request(
        request,
        attachment_staging_root=attachment_staging_root,
        current_user=current_user,
    )


def _attachment_staging_root() -> Path:
    return DEFAULT_SESSION_ROOT.parent / "attachment_staging"


def _require_staged_attachment_refs(
    *,
    staging_root: Path,
    attachment_ids: list[str],
    user: Any,
) -> None:
    for attachment_id in attachment_ids:
        record = get_staged_attachment(
            staging_root=staging_root,
            attachment_id=attachment_id,
        )
        record_tenant_id = str(record.tenant_id or "local_tenant")
        if record_tenant_id != getattr(user, "tenant_id", "local_tenant"):
            raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
        owner_user_id = str(record.owner_user_id or "")
        if owner_user_id and owner_user_id != getattr(user, "user_id", ""):
            raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
        if record.extract_status == "queued":
            raise ValueError("첨부 파일 내용을 읽고 있어요. 완료된 뒤 문서를 만들어 주세요.")
        if record.extract_status == "failed":
            raise ValueError("첨부 파일 내용을 읽지 못했어요. 파일을 확인한 뒤 다시 올려 주세요.")


def _source_text_from_body(body: McpToolRequest) -> str:
    return _first_text(
        body.payload.get("source_text"),
        body.payload.get("source"),
        body.payload.get("instruction"),
        body.payload.get("prompt"),
        body.payload.get("source_summary"),
    )


def _attachment_ids_from_body(body: McpToolRequest) -> list[str]:
    values: list[Any] = [
        body.report_attachment_id,
        body.input_ref.get("report_attachment_id"),
        body.payload.get("report_attachment_id"),
        body.input_ref.get("attachment_id"),
        body.payload.get("attachment_id"),
    ]
    for key in ("attachment_ids", "report_attachment_ids"):
        if isinstance(body.input_ref.get(key), list):
            values.extend(body.input_ref.get(key) or [])
        if isinstance(body.payload.get(key), list):
            values.extend(body.payload.get(key) or [])
    seen: set[str] = set()
    attachment_ids: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        attachment_ids.append(normalized)
    return attachment_ids


def _optional_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _async_job_requested(body: McpToolRequest) -> bool:
    return any(
        _truthy(value)
        for value in (
            body.payload.get("async"),
            body.payload.get("async_job"),
            body.payload.get("queued"),
            body.user_context.get("async"),
            body.user_context.get("async_job"),
            body.user_context.get("queued"),
        )
    )


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return min(max(parsed, minimum), maximum)


def _validate_report(body: McpToolRequest) -> dict[str, Any]:
    report_type = body.report_type or str(body.payload.get("report_type") or "general_report")
    payload = _document_payload_from_body(body)
    text = _validation_text(body, payload)
    title = _first_text(
        body.payload.get("title"),
        body.payload.get("source_title"),
        payload.get("제목") if isinstance(payload, dict) else None,
        payload.get("title") if isinstance(payload, dict) else None,
    )
    issues: list[dict[str, Any]] = []
    if not title:
        issues.append(_validation_issue("missing_title", "제목 또는 문서명이 비어 있어요."))
    if len(text) < 80:
        issues.append(_validation_issue("insufficient_body", "본문 근거나 작성 내용이 너무 짧아요."))
    evidence_refs = _evidence_refs_from_body(body)
    if body.payload.get("requires_evidence") is True and not evidence_refs:
        issues.append(_validation_issue("missing_evidence_refs", "근거가 필요한 문서지만 evidence ref가 없어요."))
    return {
        "status": "failed" if issues else "passed",
        "report_type": report_type,
        "issue_count": len(issues),
        "issues": issues,
        "metrics": {
            "text_length": len(text),
            "evidence_ref_count": len(evidence_refs),
        },
        "input_ref": _thin_input_ref(body),
    }


def _validate_press_release(body: McpToolRequest) -> dict[str, Any]:
    payload = _document_payload_from_body(body)
    text = _validation_text(body, payload)
    title = _first_text(
        body.payload.get("title"),
        body.payload.get("headline"),
        payload.get("제목") if isinstance(payload, dict) else None,
        payload.get("title") if isinstance(payload, dict) else None,
    )
    issues: list[dict[str, Any]] = []
    if not title:
        issues.append(_validation_issue("missing_headline", "보도자료 제목이 비어 있어요."))
    if len(text) < 120:
        issues.append(_validation_issue("insufficient_release_body", "보도자료 본문이 너무 짧아요."))
    contact = _first_text(
        body.payload.get("contact"),
        body.payload.get("담당자"),
        payload.get("담당자") if isinstance(payload, dict) else None,
        payload.get("contact") if isinstance(payload, dict) else None,
    )
    if not contact:
        issues.append(_validation_issue("missing_contact", "담당 부서 또는 연락처가 비어 있어요."))
    if body.payload.get("requires_evidence") is True and not _evidence_refs_from_body(body):
        issues.append(_validation_issue("missing_evidence_refs", "공표 근거 확인용 evidence ref가 없어요."))
    return {
        "status": "failed" if issues else "passed",
        "report_type": "press_release",
        "issue_count": len(issues),
        "issues": issues,
        "metrics": {
            "text_length": len(text),
            "evidence_ref_count": len(_evidence_refs_from_body(body)),
        },
        "input_ref": _thin_input_ref(body),
    }


def _upload_hwpx(
    body: McpToolRequest,
    user: Any,
    *,
    include_payload: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    content, source_filename, input_ref = _read_hwpx_upload_content(body, user)
    session, preview, structure = create_uploaded_hwpx_session(
        content=content,
        source_filename=source_filename,
        session_root=DEFAULT_SESSION_ROOT,
        current_user=user,
    )
    metadata = {
        "generation_mode": "mcp_uploaded_hwpx",
        "source_filename": source_filename,
        "paragraph_count": int(structure.get("paragraph_count") or 0),
        "table_count": int(structure.get("table_count") or 0),
    }
    update_session_generation_metadata(session, metadata)
    revision = session_revision(session)
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": None,
    }
    result = {
        "status": "ready",
        "session_id": session.session_id,
        "template_id": session.template_id,
        "revision": revision,
        "structure": structure,
        "preview": preview.model_dump(mode="json"),
        "warnings": [*structure.get("warnings", []), *preview.warnings],
        "input_ref": input_ref,
    }
    if include_payload:
        result["payload"] = read_payload(session)
    return result, output_ref


def _parse_hwpx_to_payload(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if body.session_id:
        return _get_editor_payload(body, user)
    return _upload_hwpx(body, user, include_payload=True)


def _get_editor_payload(body: McpToolRequest, user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    session = _load_accessible_session(body.session_id, user, action="read")
    payload = read_payload(session)
    manifest = read_manifest(session)
    revision = session_revision(session)
    preview = read_preview(session)
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": body.pending_patch_id,
    }
    return (
        {
            "status": "ready",
            "session_id": session.session_id,
            "template_id": session.template_id,
            "revision": revision,
            "payload": payload,
            "preview": preview.model_dump(mode="json"),
            "manifest_ref": {
                "session_id": session.session_id,
                "revision": revision,
                "template_id": session.template_id,
                "updated_at": str(manifest.get("updated_at") or ""),
            },
        },
        output_ref,
    )


def _create_xml_patch_preview(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    session = _load_accessible_session(body.session_id, user, action="write")
    payload = read_payload(session)
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        str(body.payload.get("json_path") or body.input_ref.get("json_path") or ""),
    )
    if not json_path:
        raise HTTPException(status_code=400, detail="json_path is required.")
    before_value = get_value_by_json_path(payload, json_path)
    if not isinstance(before_value, str):
        raise HTTPException(status_code=400, detail=f"선택한 위치가 텍스트가 아니에요: {json_path}")
    replacement_text = str(
        body.payload.get("replacement_text")
        or body.payload.get("after_text")
        or body.payload.get("instruction")
        or ""
    ).strip()
    if not replacement_text:
        raise HTTPException(status_code=400, detail="replacement_text is required.")
    after_payload = set_value_by_json_path(payload, json_path, replacement_text)
    pending_patch_id = f"pending-{uuid.uuid4().hex[:12]}"
    candidate_preview = build_candidate_preview(
        session,
        payload=after_payload,
        candidate_artifact_id=pending_patch_id,
    )
    revision = session_revision(session)
    expires_at = _future_iso(minutes=60)
    is_uploaded_hwpx = _is_uploaded_hwpx_session_for_payload_policy(session)
    record = {
        "pending_patch_id": pending_patch_id,
        "kind": "mcp_xml_patch_preview",
        "base_revision": revision,
        "expires_at": expires_at,
        "before_text": None if is_uploaded_hwpx else before_value,
        "after_text": replacement_text,
        "before_payload": None if is_uploaded_hwpx else payload,
        "after_payload": None if is_uploaded_hwpx else after_payload,
        "changed_paths": [json_path],
        "warnings": ["MCP adapter에서 생성한 수정안입니다. 적용 전 검토가 필요합니다."],
        "candidate_artifact_id": pending_patch_id,
        "payload_policy": (
            "derived_from_candidate_hwpx"
            if is_uploaded_hwpx
            else "persisted_payload_snapshot"
        ),
    }
    if not is_uploaded_hwpx:
        record["candidate_preview"] = candidate_preview.model_dump(mode="json")
    patch_dir = _pending_patch_dir(session, pending_patch_id)
    patch_dir.mkdir(parents=True, exist_ok=True)
    (patch_dir / "pending_patch.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": pending_patch_id,
    }
    return (
        {
            "status": "preview_ready",
            "session_id": session.session_id,
            "revision": revision,
            "pending_patch_id": pending_patch_id,
            "changed_paths": [json_path],
            "patch_preview": {
                "before_text": before_value,
                "after_text": replacement_text,
                "changed_fields": [json_path],
            },
            "candidate_preview": candidate_preview.model_dump(mode="json"),
            "expires_at": expires_at,
        },
        output_ref,
    )


def _validate_xml_patch(body: McpToolRequest, user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    session = _load_accessible_session(body.session_id, user, action="read")
    pending_patch_id = _pending_patch_id(body)
    record = _read_pending_patch_record(session, pending_patch_id)
    current_revision = session_revision(session)
    base_revision = int(record.get("base_revision") or 0)
    issues: list[dict[str, Any]] = []
    if body.revision is not None and int(body.revision) != current_revision:
        issues.append(_validation_issue("revision_mismatch", "요청 revision이 현재 문서 revision과 달라요."))
    if base_revision != current_revision:
        issues.append(_validation_issue("base_revision_stale", "수정안 생성 이후 문서 revision이 바뀌었어요."))
    if (
        not _is_uploaded_hwpx_session_for_payload_policy(session)
        and (record.get("before_payload") is None or record.get("after_payload") is None)
    ):
        issues.append(_validation_issue("missing_patch_payload", "수정안 payload가 비어 있어요."))
    output_ref = {
        "session_id": session.session_id,
        "revision": current_revision,
        "pending_patch_id": pending_patch_id,
    }
    return (
        {
            "status": "failed" if issues else "passed",
            "pending_patch_id": pending_patch_id,
            "base_revision": base_revision,
            "current_revision": current_revision,
            "changed_paths": [str(item) for item in record.get("changed_paths") or []],
            "candidate_preview_available": bool(record.get("candidate_preview")),
            "warnings": [str(item) for item in record.get("warnings") or []],
            "issue_count": len(issues),
            "issues": issues,
        },
        output_ref,
    )


def _commit_xml_patch(
    *,
    body: McpToolRequest,
    user: Any,
    db_path_provider: Callable[[], Path] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if db_path_provider is None:
        raise HTTPException(status_code=503, detail="workflow DB is not configured for patch commit.")
    session = _load_accessible_session(body.session_id, user, action="write")
    pending_patch_id = _pending_patch_id(body)
    owner_job_id = str(body.user_context.get("job_id") or f"mcp-{uuid.uuid4().hex[:12]}")
    db_path = db_path_provider()
    try:
        with session_write_lock(
            db_path,
            session_id=session.session_id,
            owner_job_id=owner_job_id,
        ) as lease:
            record = _read_pending_patch_record(session, pending_patch_id)
            base_revision = int(record.get("base_revision") or 0)
            expected_revision = int(body.revision if body.revision is not None else base_revision)
            current_revision = session_revision(session)
            if expected_revision != current_revision:
                raise HTTPException(
                    status_code=409,
                    detail="문서가 다른 수정으로 바뀌었어요. 새 수정안을 만들어 주세요.",
                )
            before_payload = record.get("before_payload")
            after_payload = record.get("after_payload")
            is_uploaded_hwpx = _is_uploaded_hwpx_session_for_payload_policy(session)
            if not is_uploaded_hwpx and (before_payload is None or after_payload is None):
                raise HTTPException(status_code=400, detail="적용할 수정안 payload가 비어 있어요.")
            current_payload = read_payload(session)
            if before_payload is not None and current_payload != before_payload:
                raise HTTPException(
                    status_code=409,
                    detail="문서가 수정안 생성 이후 바뀌었어요. 새로 수정안을 만들어 주세요.",
                )
            candidate_artifact_id = str(record.get("candidate_artifact_id") or "")
            validate_session_write_lock(db_path, lease)
            payload_for_promotion = (
                current_payload
                if is_uploaded_hwpx and after_payload is None
                else after_payload
            )
            preview = (
                promote_candidate_preview_artifact(
                    session,
                    candidate_artifact_id=candidate_artifact_id,
                    after_payload=payload_for_promotion,
                    increment_revision=True,
                    publish_lease_token=lease.fencing_token,
                )
                if candidate_artifact_id
                else None
            )
            if preview is None:
                raise HTTPException(status_code=400, detail="수정안 후보 산출물을 확인하지 못했어요.")
            metadata_updates = record.get("metadata_updates") or {}
            if isinstance(metadata_updates, dict) and metadata_updates:
                update_session_generation_metadata(session, metadata_updates)
            revision = session_revision(session)
            changed_paths = [str(item) for item in record.get("changed_paths") or []]
            _mark_pending_patch_applied(
                session,
                pending_patch_id,
                revision=revision,
                changed_paths=changed_paths,
            )
            _discard_pending_patch(session, pending_patch_id)
    except WorkflowLeaseConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": pending_patch_id,
    }
    return (
        {
            "status": "committed",
            "session_id": session.session_id,
            "revision": revision,
            "pending_patch_id": pending_patch_id,
            "changed_paths": changed_paths,
            "preview_ref": {
                "session_id": session.session_id,
                "revision": revision,
            },
        },
        output_ref,
    )


def _export_hwpx(body: McpToolRequest, user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    session = _load_accessible_session(body.session_id, user, action="read")
    revision = session_revision(session)
    manifest = read_manifest(session)
    hwpx_path = Path(str(manifest.get("assembled_hwpx_path") or session.hwpx_path))
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": body.pending_patch_id,
    }
    return (
        {
            "status": "ready" if hwpx_path.exists() else "missing",
            "session_id": session.session_id,
            "revision": revision,
            "artifact_ref": {
                "session_id": session.session_id,
                "revision": revision,
                "download_url": f"/api/document/{session.session_id}/download",
                "filename": hwpx_path.name if hwpx_path.name else "document.hwpx",
            },
        },
        output_ref,
    )


def _analyze_image_evidence(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    image = _read_image_attachment_ref(body, user)
    caption = _image_caption_from_body_or_metadata(body, image["metadata"], image["filename"])
    _persist_image_caption(image, caption)
    media_ref = _image_media_ref(body, image, caption=caption)
    evidence_ref = {
        **media_ref,
        "evidence_id": f"image-evidence-{image['attachment_id']}",
        "source": "staged_attachment",
    }
    output_ref = {
        key: value
        for key, value in evidence_ref.items()
        if key
        in {
            "assistant_attachment_id",
            "report_attachment_id",
            "media_id",
            "caption_id",
            "evidence_id",
        }
    }
    return (
        {
            "status": "ready",
            "image": _public_image_metadata(image),
            "caption": caption,
            "media_ref": media_ref,
            "evidence_refs": [evidence_ref],
            "analysis_summary": caption,
            "warnings": [],
        },
        output_ref,
    )


def _create_image_caption(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    image = _read_image_attachment_ref(body, user)
    caption = _image_caption_from_body_or_metadata(body, image["metadata"], image["filename"])
    _persist_image_caption(image, caption)
    media_ref = _image_media_ref(body, image, caption=caption)
    output_ref = {
        key: value
        for key, value in media_ref.items()
        if key in {"assistant_attachment_id", "report_attachment_id", "media_id", "caption_id"}
    }
    return (
        {
            "status": "ready",
            "caption_id": media_ref["caption_id"],
            "caption": caption,
            "image": _public_image_metadata(image),
            "media_ref": media_ref,
        },
        output_ref,
    )


def _attach_image_appendix(
    body: McpToolRequest,
    user: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    session = _load_accessible_session(body.session_id, user, action="write")
    if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        raise HTTPException(status_code=400, detail="이미지 붙임은 일반보고 양식에서만 지원합니다.")
    image = _read_image_attachment_ref(body, user, session=session)
    caption = _image_caption_from_body_or_metadata(body, image["metadata"], image["filename"])
    _persist_image_caption(image, caption)
    media_ref = _image_media_ref(body, image, caption=caption)
    pending_patch_id = f"pending-{uuid.uuid4().hex[:12]}"
    patch_dir = _pending_patch_dir(session, pending_patch_id)
    image_asset_path = _persist_image_appendix_asset(patch_dir, image)
    asset = {
        "path": str(image_asset_path),
        "title": image["filename"],
        "caption": caption,
        "attachment_id": image["attachment_id"],
    }
    before_payload = read_payload(session)
    after_payload = _with_image_appendix_assets(before_payload, [asset])
    candidate_preview = build_candidate_preview(
        session,
        payload=after_payload,
        candidate_artifact_id=pending_patch_id,
    )
    revision = session_revision(session)
    expires_at = _future_iso(minutes=60)
    record = {
        "pending_patch_id": pending_patch_id,
        "kind": "mcp_vlm_image_appendix",
        "base_revision": revision,
        "expires_at": expires_at,
        "before_payload": before_payload,
        "after_payload": after_payload,
        "changed_paths": ["_image_appendix_assets"],
        "warnings": ["이미지 붙임 수정안을 준비했어요. 적용 전 검토가 필요합니다."],
        "candidate_artifact_id": pending_patch_id,
        "candidate_preview": candidate_preview.model_dump(mode="json"),
        "media_ref": media_ref,
    }
    patch_dir.mkdir(parents=True, exist_ok=True)
    (patch_dir / "pending_patch.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    output_ref = {
        "session_id": session.session_id,
        "revision": revision,
        "pending_patch_id": pending_patch_id,
    }
    return (
        {
            "status": "preview_ready",
            "session_id": session.session_id,
            "revision": revision,
            "pending_patch_id": pending_patch_id,
            "changed_paths": ["_image_appendix_assets"],
            "appendix_ref": media_ref,
            "candidate_preview": candidate_preview.model_dump(mode="json"),
            "expires_at": expires_at,
            "warnings": record["warnings"],
        },
        output_ref,
    )


def _read_image_attachment_ref(
    body: McpToolRequest,
    user: Any,
    *,
    session: Any | None = None,
) -> dict[str, Any]:
    attachment_id = _image_attachment_lookup_id(body)
    if not attachment_id:
        raise HTTPException(status_code=400, detail="image attachment id is required.")
    try:
        record = get_staged_attachment(
            staging_root=_attachment_staging_root(),
            attachment_id=attachment_id,
        )
        _require_staged_attachment_access(record, user)
        source = "staged_attachment"
    except FileNotFoundError:
        if session is None:
            raise HTTPException(status_code=404, detail=f"첨부 파일을 찾지 못했어요: {attachment_id}") from None
        try:
            record = get_attachment(session, attachment_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        source = "session_attachment"
    if Path(record.filename).suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
        raise HTTPException(status_code=400, detail="이미지 파일만 참고자료로 사용할 수 있어요.")
    metadata = attachment_metadata(record)
    return {
        "attachment_id": record.attachment_id,
        "filename": record.filename,
        "content_type": record.content_type or metadata.get("content_type") or "",
        "size_bytes": record.size_bytes,
        "content": attachment_content(record),
        "record": record,
        "metadata": metadata,
        "source": source,
    }


def _image_attachment_lookup_id(body: McpToolRequest) -> str:
    return _first_text(
        body.report_attachment_id,
        body.input_ref.get("report_attachment_id"),
        body.payload.get("report_attachment_id"),
        body.input_ref.get("attachment_id"),
        body.payload.get("attachment_id"),
        body.assistant_attachment_id,
        body.input_ref.get("assistant_attachment_id"),
        body.payload.get("assistant_attachment_id"),
    )


def _assistant_attachment_id_from_body(body: McpToolRequest) -> str:
    return _first_text(
        body.assistant_attachment_id,
        body.input_ref.get("assistant_attachment_id"),
        body.payload.get("assistant_attachment_id"),
    )


def _require_staged_attachment_access(record: Any, user: Any) -> None:
    record_tenant_id = str(getattr(record, "tenant_id", "") or "local_tenant")
    if record_tenant_id != getattr(user, "tenant_id", "local_tenant"):
        raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")
    owner_user_id = str(getattr(record, "owner_user_id", "") or "")
    if owner_user_id and owner_user_id != getattr(user, "user_id", ""):
        raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")


def _image_caption_from_body_or_metadata(
    body: McpToolRequest,
    metadata: dict[str, Any],
    filename: str,
) -> str:
    caption = _first_text(
        body.payload.get("caption"),
        body.payload.get("vlm_caption"),
        body.payload.get("description"),
        metadata.get("caption"),
        metadata.get("description"),
        metadata.get("image_caption"),
        metadata.get("vlm_caption"),
        metadata.get("one_line_summary"),
    )
    return caption or f"{filename} 이미지 자료"


def _persist_image_caption(image: dict[str, Any], caption: str) -> None:
    record = image.get("record")
    if record is None or not caption:
        return
    metadata = dict(image.get("metadata") or {})
    existing_caption = _first_text(
        metadata.get("caption"),
        metadata.get("description"),
        metadata.get("image_caption"),
        metadata.get("vlm_caption"),
        metadata.get("one_line_summary"),
    )
    if existing_caption == caption:
        return
    metadata["vlm_caption"] = caption
    update_attachment_metadata(record, {"vlm_caption": caption})
    image["metadata"] = metadata


def _image_media_ref(
    body: McpToolRequest,
    image: dict[str, Any],
    *,
    caption: str,
) -> dict[str, Any]:
    attachment_id = str(image["attachment_id"])
    ref = {
        "report_attachment_id": attachment_id,
        "media_id": f"media-{attachment_id}",
        "caption_id": f"caption-{attachment_id}",
    }
    assistant_attachment_id = _assistant_attachment_id_from_body(body)
    if assistant_attachment_id:
        ref["assistant_attachment_id"] = assistant_attachment_id
    if caption:
        ref["caption_status"] = "ready"
    return ref


def _public_image_metadata(image: dict[str, Any]) -> dict[str, Any]:
    return {
        "filename": image["filename"],
        "content_type": image["content_type"],
        "size_bytes": image["size_bytes"],
        "source": image["source"],
    }


def _persist_image_appendix_asset(patch_dir: Path, image: dict[str, Any]) -> Path:
    suffix = Path(str(image.get("filename") or "")).suffix.lower()
    if suffix not in SUPPORTED_IMAGE_SUFFIXES:
        suffix = ".png"
    asset_dir = patch_dir / "image_assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    asset_path = asset_dir / f"image-{image['attachment_id']}{suffix}"
    asset_path.write_bytes(bytes(image.get("content") or b""))
    return asset_path


def _with_image_appendix_assets(
    payload: dict[str, Any],
    assets: list[dict[str, str]],
) -> dict[str, Any]:
    updated = copy.deepcopy(payload)
    existing: list[dict[str, Any]] = []
    for key in ("_image_appendix_assets", "image_appendix_assets", "이미지붙임목록"):
        value = updated.get(key)
        if isinstance(value, list):
            existing = [item for item in value if isinstance(item, dict)]
            break
    updated["_image_appendix_assets"] = [*existing, *assets]
    return updated


def _load_accessible_session(session_id: str | None, user: Any, *, action: str) -> Any:
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required.")
    try:
        session = load_session(session_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _require_session_access(session, user, action=action)
    return session


def _require_session_access(session: Any, user: Any, *, action: str) -> None:
    manifest = read_manifest(session)
    owner_user_id = str(manifest.get("owner_user_id") or manifest.get("user_id") or "").strip()
    tenant_id = str(manifest.get("tenant_id") or "local_tenant").strip() or "local_tenant"
    if not owner_user_id:
        if _server_auth_required():
            raise HTTPException(status_code=403, detail="문서 소유자를 확인하지 못했어요.")
        return
    if tenant_id != getattr(user, "tenant_id", "local_tenant"):
        raise HTTPException(status_code=403, detail="이 문서에 접근할 수 없어요.")
    user_id = str(getattr(user, "user_id", "") or "")
    if owner_user_id == user_id:
        return
    acl = manifest.get("acl") if isinstance(manifest.get("acl"), dict) else {}
    read_user_ids = {str(item) for item in acl.get("read_user_ids") or []}
    write_user_ids = {str(item) for item in acl.get("write_user_ids") or []}
    if action == "read" and user_id in read_user_ids | write_user_ids:
        return
    if action == "write" and user_id in write_user_ids:
        return
    raise HTTPException(status_code=403, detail="이 문서에 접근할 수 없어요.")


def _read_hwpx_upload_content(
    body: McpToolRequest,
    user: Any,
) -> tuple[bytes, str, dict[str, Any]]:
    attachment_id = str(
        body.report_attachment_id
        or body.assistant_attachment_id
        or body.input_ref.get("report_attachment_id")
        or body.input_ref.get("assistant_attachment_id")
        or body.payload.get("report_attachment_id")
        or body.payload.get("assistant_attachment_id")
        or ""
    ).strip()
    if attachment_id:
        record = get_staged_attachment(
            staging_root=_attachment_staging_root(),
            attachment_id=attachment_id,
        )
        record_tenant_id = str(record.tenant_id or "local_tenant")
        if record_tenant_id != getattr(user, "tenant_id", "local_tenant"):
            raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")
        owner_user_id = str(record.owner_user_id or "")
        if owner_user_id and owner_user_id != getattr(user, "user_id", ""):
            raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")
        return (
            attachment_content(record),
            record.filename,
            {"attachment_id": attachment_id},
        )
    raw_path = str(body.input_ref.get("file_path") or body.payload.get("file_path") or "").strip()
    if not raw_path:
        raise HTTPException(
            status_code=400,
            detail="file_path or attachment id is required for HWPX upload.",
        )
    path = Path(raw_path).expanduser()
    if path.suffix.lower() != ".hwpx":
        raise HTTPException(status_code=400, detail="HWPX 파일만 열 수 있어요.")
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail=f"HWPX 파일을 찾지 못했어요: {path}")
    if path.stat().st_size > MAX_UPLOADED_HWPX_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"HWPX 파일은 {MAX_UPLOADED_HWPX_SIZE_BYTES // (1024 * 1024)}MB까지 열 수 있어요.",
        )
    return path.read_bytes(), str(body.payload.get("filename") or path.name), {"file_path": str(path)}


def _attachment_staging_root() -> Path:
    return DEFAULT_SESSION_ROOT.parent / "attachment_staging"


def _server_auth_required() -> bool:
    mode = (os.environ.get("HWP_PRETEXT_AUTH_MODE") or "").strip().lower()
    profile = (os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE") or "").strip().lower()
    return (
        mode in {"proxy", "sso", "production"}
        or profile == "internal-prod"
        or os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"
        or os.environ.get("HWP_PRETEXT_REQUIRE_JWT") == "1"
    )


def _pending_patch_id(body: McpToolRequest) -> str:
    pending_patch = body.payload.get("pending_patch")
    pending_patch_ref = pending_patch if isinstance(pending_patch, dict) else {}
    pending_patch_id = str(
        body.pending_patch_id
        or body.payload.get("pending_patch_id")
        or pending_patch_ref.get("pending_patch_id")
        or ""
    ).strip()
    if not pending_patch_id:
        raise HTTPException(status_code=400, detail="pending_patch_id is required.")
    return pending_patch_id


def _pending_patch_dir(session: Any, pending_patch_id: str) -> Path:
    safe_id = "".join(
        char for char in pending_patch_id if char.isalnum() or char in {"-", "_"}
    ).strip("-_")
    if not safe_id:
        raise HTTPException(status_code=400, detail="pending_patch_id is invalid.")
    return session.session_dir / "pending_patches" / safe_id


def _applied_patch_record_path(session: Any, pending_patch_id: str) -> Path:
    safe_id = "".join(
        char for char in pending_patch_id if char.isalnum() or char in {"-", "_"}
    ).strip("-_")
    if not safe_id:
        raise HTTPException(status_code=400, detail="pending_patch_id is invalid.")
    return session.session_dir / "applied_patches" / f"{safe_id}.json"


def _is_uploaded_hwpx_session_for_payload_policy(session: Any) -> bool:
    if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID):
        return True
    try:
        manifest = read_manifest(session)
    except (OSError, ValueError):
        return False
    return str(manifest.get("source_kind") or "") == "uploaded_hwpx"


def _read_pending_patch_record(session: Any, pending_patch_id: str) -> dict[str, Any]:
    path = _pending_patch_dir(session, pending_patch_id) / "pending_patch.json"
    if not path.exists():
        if _applied_patch_record_path(session, pending_patch_id).exists():
            raise HTTPException(status_code=409, detail="이미 적용된 수정안이에요.")
        raise HTTPException(status_code=404, detail="수정안을 찾지 못했어요.")
    record = json.loads(path.read_text(encoding="utf-8"))
    expires_at = str(record.get("expires_at") or "")
    if expires_at:
        try:
            if datetime.fromisoformat(expires_at) < datetime.now(tz=UTC):
                _discard_pending_patch(session, pending_patch_id)
                raise HTTPException(status_code=404, detail="수정안 유효 시간이 지났어요.")
        except HTTPException:
            raise
        except ValueError:
            pass
    candidate_artifact_id = str(record.get("candidate_artifact_id") or "")
    if candidate_artifact_id and "candidate_preview" not in record:
        preview_path = _pending_patch_dir(session, candidate_artifact_id) / "preview.json"
        if preview_path.exists():
            record["candidate_preview"] = json.loads(preview_path.read_text(encoding="utf-8"))
    return record


def _discard_pending_patch(session: Any, pending_patch_id: str) -> None:
    patch_dir = _pending_patch_dir(session, pending_patch_id)
    if patch_dir.exists():
        shutil.rmtree(patch_dir)


def _mark_pending_patch_applied(
    session: Any,
    pending_patch_id: str,
    *,
    revision: int,
    changed_paths: list[str],
) -> None:
    path = _applied_patch_record_path(session, pending_patch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pending_patch_id": pending_patch_id,
                "revision": revision,
                "changed_paths": changed_paths,
                "applied_at": datetime.now(tz=UTC).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _document_payload_from_body(body: McpToolRequest) -> dict[str, Any]:
    for key in ("document_payload", "payload", "draft", "report"):
        value = body.payload.get(key)
        if isinstance(value, dict):
            return value
    if any(key in body.payload for key in ("제목", "본문", "title", "body", "content")):
        return body.payload
    return {}


def _explicit_document_payload_from_body(body: McpToolRequest) -> dict[str, Any] | None:
    for key in ("document_payload", "payload", "draft", "report"):
        value = body.payload.get(key)
        if isinstance(value, dict):
            return value
    return None


def _template_id_for_report_type(report_type: Any) -> str:
    normalized = canonical_template_id(str(report_type or "").strip())
    mapping = {
        "general_report": GENERAL_REPORT_TEMPLATE_ID,
        "general-report": GENERAL_REPORT_TEMPLATE_ID,
        "press_release": PRESS_RELEASE_TEMPLATE_ID,
        "press-release": PRESS_RELEASE_TEMPLATE_ID,
        "speech_material": SPEECH_MATERIAL_TEMPLATE_ID,
        "speech-material": SPEECH_MATERIAL_TEMPLATE_ID,
        "major_work": MAJOR_WORK_TEMPLATE_ID,
        "major-work": MAJOR_WORK_TEMPLATE_ID,
    }
    return mapping.get(normalized, normalized or GENERAL_REPORT_TEMPLATE_ID)


def _resolve_payload_json_path(template_id: str, payload: dict[str, Any], json_path: str) -> str:
    path = str(json_path or "").strip()
    if not path:
        return ""
    try:
        get_value_by_json_path(payload, path)
        return path
    except Exception:
        pass
    if is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID) and path.startswith("헤드라인목록["):
        candidate = f"본문[0].{path}"
        get_value_by_json_path(payload, candidate)
        return candidate
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        match = re.fullmatch(r"_press_release_body_sections\[(\d+)\]\.text", path)
        if match is not None:
            candidate = f"문단목록[{match.group(1)}].내용"
            get_value_by_json_path(payload, candidate)
            return candidate
    get_value_by_json_path(payload, path)
    return path


def _future_iso(*, minutes: int) -> str:
    return (datetime.now(tz=UTC) + timedelta(minutes=minutes)).isoformat()


def _validation_text(body: McpToolRequest, payload: dict[str, Any]) -> str:
    candidates = [
        body.payload.get("source_text"),
        body.payload.get("content"),
        body.payload.get("markdown"),
        body.payload.get("report_text"),
        payload.get("본문") if isinstance(payload, dict) else None,
        payload.get("body") if isinstance(payload, dict) else None,
        payload.get("content") if isinstance(payload, dict) else None,
    ]
    text_parts = [str(item).strip() for item in candidates if str(item or "").strip()]
    if text_parts:
        return "\n".join(text_parts)
    return json.dumps(payload, ensure_ascii=False) if payload else ""


def _first_text(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _thin_ref_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    thin: dict[str, Any] = {}
    for key, item in value.items():
        key_text = str(key)
        if _is_non_thin_key(key_text):
            continue
        thin[key_text] = _thin_ref_value(item)
    return thin


def _thin_ref_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _thin_ref_mapping(value)
    if isinstance(value, list):
        return [_thin_ref_value(item) for item in value[:50]]
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 512:
            return f"{text[:512].rstrip()} ... [truncated {len(text) - 512} chars]"
        return text
    return value


def _is_non_thin_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return normalized in NON_THIN_INPUT_KEYS or any(
        marker in normalized
        for marker in ("base64", "binary", "bytes", "data_uri", "raw_html", "raw_xml")
    )


def _evidence_refs_from_body(body: McpToolRequest) -> list[dict[str, Any]]:
    refs = body.payload.get("evidence_refs") or body.input_ref.get("evidence_refs") or []
    if not isinstance(refs, list):
        return []
    return [item for item in refs if isinstance(item, dict)]


def _validation_issue(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message, "severity": "warning"}


def _validation_trace_events(
    body: McpToolRequest,
    user_id: str,
    capability_id: str,
    result: dict[str, Any],
) -> list[dict[str, Any]]:
    if result.get("status") != "failed":
        return []
    return [
        {
            "event": "agent.validation.failed",
            "user_id": user_id,
            "conversation_id": body.conversation_id,
            "capability_id": capability_id,
            "error_code": "validation_failed",
            "issue_count": result.get("issue_count"),
        }
    ]


def _job_skeleton(
    *,
    body: McpToolRequest,
    user_id: str,
    capability_id: str,
    output_ref: dict[str, Any],
    error_code: str,
) -> dict[str, Any]:
    return {
        "job_id": None,
        "status": "not_queued",
        "progress": 0.0,
        "result_ref": output_ref,
        "error": {
            "code": error_code,
            "message": "Async job adapter is declared but not wired yet.",
        },
        "user_id": user_id,
        "conversation_id": body.conversation_id,
        "capability_id": capability_id,
        "controls": {
            "status": True,
            "progress_stream": True,
            "cancel": True,
            "retry": True,
            "timeout": True,
            "idempotency_key": body.user_context.get("idempotency_key"),
        },
    }


def _job_update_for_async_capability(
    *,
    body: McpToolRequest,
    user_id: str,
    tenant_id: str,
    capability_id: str,
    output_ref: dict[str, Any],
    error_code: str,
    db_path_provider: Callable[[], Path] | None,
) -> dict[str, Any]:
    if db_path_provider is None:
        return _job_skeleton(
            body=body,
            user_id=user_id,
            capability_id=capability_id,
            output_ref=output_ref,
            error_code=error_code,
        )

    idempotency_key = str(body.user_context.get("idempotency_key") or "").strip()
    db_path = db_path_provider()
    job = create_workflow_job(
        db_path,
        job_type=f"mcp:{capability_id}",
        owner_user_id=user_id,
        tenant_id=tenant_id,
        session_id=body.session_id,
        base_revision=body.revision,
        idempotency_key=idempotency_key,
        payload={
            "capability_id": capability_id,
            "conversation_id": body.conversation_id,
            "input_ref": _thin_input_ref(body),
            "output_ref": output_ref,
            "adapter_status": "stub_not_implemented",
        },
        max_attempts=1,
    )
    if job.status == "queued":
        worker_id = "mcp-adapter-stub"
        claimed = claim_workflow_job(db_path, job.job_id, worker_id=worker_id, lease_seconds=5)
        if claimed is not None:
            job = finish_workflow_job(
                db_path,
                claimed.job_id,
                worker_id=worker_id,
                status="failed",
                result={"result_ref": output_ref, "status": "stub"},
                error={
                    "code": error_code,
                    "message": "Async job adapter is declared but not wired to a worker yet.",
                    "retryable": True,
                },
            ) or claimed
    return _job_update_from_workflow_job(
        job=job,
        body=body,
        user_id=user_id,
        capability_id=capability_id,
        output_ref=output_ref,
        fallback_error_code=error_code,
    )


def _job_update_from_workflow_job(
    *,
    job: WorkflowJob,
    body: McpToolRequest,
    user_id: str,
    capability_id: str,
    output_ref: dict[str, Any],
    fallback_error_code: str,
) -> dict[str, Any]:
    if job.error:
        error = job.error
    elif job.status in {"failed", "cancelled", "expired"}:
        error = {
            "code": fallback_error_code,
            "message": "Async job adapter is declared but not wired yet.",
            "retryable": True,
        }
    else:
        error = None
    progress = job.progress or {}
    numeric_progress = progress.get("percent") if isinstance(progress, dict) else None
    controls = workflow_job_controls(job)
    if not controls.get("idempotency_key"):
        controls["idempotency_key"] = body.user_context.get("idempotency_key")
    return {
        "job_id": job.job_id,
        "status": job.status,
        "progress": float(numeric_progress) / 100.0 if isinstance(numeric_progress, (int, float)) else 0.0,
        "progress_detail": progress,
        "result_ref": (job.result or {}).get("result_ref") or output_ref,
        "error": error,
        "user_id": user_id,
        "conversation_id": body.conversation_id,
        "capability_id": capability_id,
        "attempt_count": job.attempt_count,
        "max_attempts": job.max_attempts,
        "controls": controls,
    }


def _workflow_type(capability_id: str) -> str:
    if capability_id.startswith("hwpx."):
        return "hwpx_editor"
    if capability_id.startswith("vlm."):
        return "vlm_evidence"
    return "report"
