"""FastAPI app for local interactive HWPX editing."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any, Literal
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.api.attachments import (
    MAX_ATTACHMENT_COUNT,
    MAX_ATTACHMENT_SIZE_BYTES,
    AttachmentRecord,
    attachment_content,
    attachment_metadata,
    attachment_text,
    bounded_attachment_text,
    cleanup_stale_staged_attachments,
    extract_attachment_from_root,
    get_staged_attachment,
    list_attachments,
    promote_staged_attachments,
    save_attachment,
    search_attachment_snippets,
    stage_attachment,
    update_attachment_metadata,
)
from hwp_fit_mcp.api.attachments import (
    delete_attachment as delete_session_attachment,
)
from hwp_fit_mcp.api.attachments import (
    get_attachment as get_session_attachment,
)
from hwp_fit_mcp.api.capabilities import (
    EDITOR_RUNTIME_LEGACY_PREVIEW,
    EDITOR_RUNTIME_RHWP_STUDIO,
    blocked_template_message,
    load_editor_runtime,
    load_product_capabilities,
)
from hwp_fit_mcp.api.current_user import CurrentUser, resolve_current_user
from hwp_fit_mcp.api.db_config import resolve_database_settings
from hwp_fit_mcp.api.document_index import (
    DEFAULT_GENERAL_REPORT_TARGET_PAGE_COUNT,
    ModelProfile,
    create_generation_run,
    document_index_path,
    finish_generation_run,
    get_general_report_default_target_page_count,
    get_main_chat_tools_enabled,
    get_model_settings,
    record_document_audit_event,
    resolve_model_profile,
    resolve_role_model_profile,
    save_model_settings,
)
from hwp_fit_mcp.api.document_index import (
    delete_document_session as delete_document_session_record,
)
from hwp_fit_mcp.api.document_titles import document_title_from_payload_manifest
from hwp_fit_mcp.api.editor_runtime_policy import template_assembly_mode_for_editor_runtime
from hwp_fit_mcp.api.job_event_broker import job_event_broker
from hwp_fit_mcp.api.local_env import load_local_env
from hwp_fit_mcp.api.major_work import (
    build_major_work_context,
    build_major_work_draft,
    collect_major_work_blocks,
)
from hwp_fit_mcp.api.major_work_rag import ensure_major_work_rag_index, ready_major_work_rag_index
from hwp_fit_mcp.api.ops_logging import (
    ops_log_started_at,
    schedule_document_generation_ops_log,
)
from hwp_fit_mcp.api.payload_defaults import apply_user_metadata_defaults
from hwp_fit_mcp.api.postgres import postgres_connect
from hwp_fit_mcp.api.press_release_index import (
    ensure_press_release_reference_embedding_index,
    press_release_reference_index_status,
)
from hwp_fit_mcp.api.press_release_user_metadata import apply_press_release_user_metadata
from hwp_fit_mcp.api.render_settings import (
    load_render_settings,
    render_options_from_settings,
    save_render_settings,
)
from hwp_fit_mcp.api.report_generation_baseline import report_generation_estimation_seconds
from hwp_fit_mcp.api.routes.jobs import create_jobs_router
from hwp_fit_mcp.api.routes.llmops_prompt_experiments import (
    create_llmops_prompt_experiments_router,
)
from hwp_fit_mcp.api.routes.mcp import create_mcp_router
from hwp_fit_mcp.api.schemas import (
    AttachmentExtractedTextResponse,
    AttachmentResponse,
    ChatRequest,
    ChatResponse,
    ChatTargetAttachment,
    CurrentUserResponse,
    DirectPatchApplyRequest,
    DocumentHistoryItem,
    DocumentMarkdownView,
    DocumentSessionDetail,
    DocumentSharingRequest,
    DocumentSharingResponse,
    DocumentTitleCandidateRequest,
    DocumentTitleCandidateResponse,
    EditorHwpxSaveResponse,
    EmbeddingSettingsResponse,
    ExplanationAnnotationRequest,
    ExplanationAnnotationResponse,
    GenerateDocumentRequest,
    GenerateDocumentResponse,
    MajorWorkContextResponse,
    MajorWorkDraftRequest,
    MajorWorkDraftResponse,
    ModelConnectionCheckRequest,
    ModelConnectionCheckResponse,
    ModelSettingsRequest,
    ModelSettingsResponse,
    ParagraphDeletePreviewRequest,
    PatchDocumentRequest,
    PatchDocumentResponse,
    PayloadProjectionInfo,
    PendingPatch,
    PendingPatchApplyRequest,
    PendingPatchApplyResponse,
    PressReleaseEvidenceSupplementPreviewRequest,
    PressReleaseEvidenceSupplementPreviewResponse,
    PressReleasePublicationAuditRequest,
    PressReleasePublicationAuditResponse,
    PressReleaseReferenceDetailResponse,
    RenderSettingsRequest,
    RenderSettingsResponse,
    RestorePayloadRequest,
    RestorePayloadResponse,
    RewriteProviderInfo,
    RhwpSelectionRewriteRequest,
    RhwpSelectionRewriteResponse,
    RhwpTitleRewriteRequest,
    RhwpTitleRewriteResponse,
    SaveDocumentResponse,
    SelectedParagraphStyleTransformPreviewRequest,
    SpeechMaterialEventBriefExtractRequest,
    SpeechMaterialEventBriefExtractResponse,
    TableDeletePreviewRequest,
    TableTransposePreviewRequest,
    TemplateApplyRequest,
    TemplateApplyResponse,
    TemplateDetail,
    TemplateEditorStyle,
    TemplateEditorStylePrefixRule,
    TemplateExamplePreviewRequest,
    TemplateFieldSummary,
    TemplateRepeatBlockSummary,
    TemplateSamplePayloadRequest,
    TemplateSchemaDraftField,
    TemplateSchemaDraftRepeatBlock,
    TemplateSchemaDraftRequest,
    TemplateSchemaDraftResponse,
    TemplateSchemaOverrideRequest,
    TemplateStageResponse,
    TemplateSummary,
    TutorialDocumentSessionRequest,
    UploadedHwpxParagraphInsertPreviewRequest,
    UploadedHwpxSessionResponse,
    UploadedHwpxStructureResponse,
    UserDocumentSettingsRequest,
    UserDocumentSettingsResponse,
    UserTemplatePromptSettingsRequest,
    UserTemplatePromptSettingsResponse,
    WorkflowJobCreateResponse,
)
from hwp_fit_mcp.api.session_store import (
    DEFAULT_SESSION_ROOT,
    DEFAULT_TEMPLATE_ROOT,
    MAX_UPLOADED_HWPX_SIZE_BYTES,
    TutorialBundleError,
    build_candidate_preview,
    create_session,
    create_uploaded_hwpx_session,
    default_payload_for_template,
    delete_session,
    list_sessions,
    load_session,
    materialize_tutorial_session,
    payload_projection_info_from_manifest,
    promote_candidate_preview_artifact,
    promote_editor_exported_hwpx,
    prune_expired_generation_runs,
    prune_expired_history_sessions,
    prune_superseded_hwpx_artifacts,
    read_active_hwpx_path,
    read_manifest,
    read_payload,
    read_preview,
    runtime_build_diagnostic_from_manifest,
    save_session,
    session_revision,
    source_of_truth_from_manifest,
    template_snapshot_for_template,
    update_session_acl,
    update_session_generation_metadata,
)
from hwp_fit_mcp.api.speech_material_index import (
    ensure_speech_material_reference_embedding_index,
    speech_material_reference_index_status,
)
from hwp_fit_mcp.api.template_repository import (
    MAX_TEMPLATE_UPLOAD_SIZE_BYTES,
    FileTemplateRepository,
    TemplateApplyResult,
    TemplatePackageDetail,
    TemplatePackageSummary,
    TemplateRepository,
    TemplateStage,
)
from hwp_fit_mcp.api.transient_attachments import (
    clear_user_transient_attachments,
    transient_attachment_usage_bytes,
)
from hwp_fit_mcp.api.user_document_settings import (
    department_name_from_user_info,
    effective_department_name,
    load_user_document_settings,
    press_release_evidence_audit_during_generation,
    save_user_document_settings,
)
from hwp_fit_mcp.api.user_prompt_settings import (
    effective_user_template_prompt,
    save_user_template_prompt_overrides,
    template_prompt_settings_items,
)
from hwp_fit_mcp.api.workflow_errors import (
    WorkflowPayloadValidationError,
    generation_failure_message,
)
from hwp_fit_mcp.api.workflow_jobs import (
    WorkflowLeaseConflict,
    cancel_workflow_job,
    claim_workflow_job,
    cleanup_expired_terminal_workflow_jobs,
    count_active_running_workflow_jobs,
    count_claimable_queued_workflow_jobs,
    create_workflow_job,
    create_workflow_job_with_admission,
    expire_edit_proposals,
    finish_workflow_job,
    get_idempotent_workflow_job,
    get_workflow_job,
    list_all_workflow_jobs,
    list_queued_workflow_jobs_fifo,
    list_workflow_jobs,
    recover_expired_workflow_jobs,
    release_edit_proposal,
    reserve_edit_proposal,
    session_write_lock,
    validate_session_write_lock,
)
from hwp_fit_mcp.api.workflow_responses import (
    estimate_report_generation_wait_seconds,
    workflow_job_create_response,
    workflow_job_response,
)
from hwp_fit_mcp.api.workflow_runner import (
    base_revision_changed_error_payload,
    start_claimed_workflow_job,
    start_workflow_job,
)
from hwp_fit_mcp.api.workflow_runner import (
    finish_workflow_job_succeeded_if_current as runner_finish_workflow_job_succeeded_if_current,
)
from hwp_fit_mcp.domain import DocumentPatch, PatchOperation, PatchPreview, PatchTarget
from hwp_fit_mcp.editor import TableSpec
from hwp_fit_mcp.editor.uploaded_hwpx_editor import inserted_paragraph_payload_entry
from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.chat_tool_selection import (
    ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
    ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
    ADJUST_SELECTED_TEXT_SPACING_TOOL,
    APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
    CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
    DELETE_SELECTED_PARAGRAPH_TOOL,
    DELETE_SELECTED_TABLE_TOOL,
    EDIT_TABLE_PAYLOAD_TOOL,
    FIT_DOCUMENT_TO_PAGE_TOOL,
    INSPECT_DOCUMENT_CONTEXT_TOOL,
    MEASURE_RENDERED_HWPX_TOOL,
    PREVIEW_PAYLOAD_PATCH_TOOL,
    REDUCE_SELECTED_TEXT_ONE_LINE_TOOL,
    REWRITE_DOCUMENT_PAYLOAD_TOOL,
    REWRITE_SELECTED_TEXT_TOOL,
    TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
    TRANSPOSE_SELECTED_TABLE_TOOL,
    UNSUPPORTED_CHAT_REQUEST_TOOL,
    ChatIntentRequest,
    ChatIntentRouter,
    ChatIntentSelection,
    ChatToolSelection,
    ChatToolSelectionRequest,
    ChatToolSelector,
    candidate_chat_intent_tools,
    get_chat_intent_router,
    get_chat_tool_selector,
    validate_chat_intent_selection,
)
from hwp_fit_mcp.generation.custom_template_draft import (
    generate_custom_template_payload_draft,
)
from hwp_fit_mcp.generation.document_rewrite import (
    ADD_GENERAL_REPORT_APPENDIX_TOOL,
    MARKDOWN_PROJECTION_VERSION,
    UPSERT_GENERAL_REPORT_BODY_TOOL,
    DocumentRewriteError,
    DocumentRewriteProvider,
    DocumentRewriteRequest,
    DocumentToolCall,
    get_document_rewrite_provider,
    payload_to_markdown,
)
from hwp_fit_mcp.generation.edit_rewrite import (
    EditRewriteError,
    EditRewriteProvider,
    EditRewriteRequest,
    get_edit_rewrite_provider,
)
from hwp_fit_mcp.generation.explanation_annotation import (
    ExplanationAnnotationError,
    ExplanationAnnotationProvider,
    get_explanation_annotation_provider,
)
from hwp_fit_mcp.generation.explanation_annotation import (
    ExplanationAnnotationRequest as ExplanationAnnotationProviderRequest,
)
from hwp_fit_mcp.generation.general_report_title import recommend_general_report_titles
from hwp_fit_mcp.generation.llm_provider import (
    DEFAULT_EMBEDDING_MODEL,
    GenerationCancelledError,
    LLMProvider,
    StructuredOutputLengthError,
)
from hwp_fit_mcp.generation.openai_report_draft import (
    GENERAL_REPORT_EMBEDDING_API_KEY_ENV_ENV,
    GENERAL_REPORT_EMBEDDING_BASE_URL_ENV,
    GENERAL_REPORT_EMBEDDING_MODEL_ENV,
    GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV,
    GENERAL_REPORT_RERANK_API_KEY_ENV_ENV,
    GENERAL_REPORT_RERANK_BASE_URL_ENV,
    GENERAL_REPORT_RERANK_MODEL_ENV,
    GENERAL_REPORT_RERANK_TIMEOUT_SECONDS_ENV,
    general_report_content_budget_for_target_pages,
    generate_general_report_draft,
)
from hwp_fit_mcp.generation.press_release import (
    _press_release_embedding_model,
    _press_release_embedding_provider,
    evaluate_press_release_publication_rules,
    evaluate_press_release_section_evidence,
    generate_press_release_payload,
    load_press_release_reference_detail,
    load_press_release_structure_requirements,
    normalize_press_release_publication_audit,
    recommend_press_release_titles,
)
from hwp_fit_mcp.generation.press_release_append import (
    PressReleaseParagraphAppendError,
    PressReleaseParagraphAppendRequest,
    generate_press_release_append_paragraph,
)
from hwp_fit_mcp.generation.press_release_models import PressReleasePublicationAudit
from hwp_fit_mcp.generation.preview_patch import build_patch, preview_for_patch, preview_patch
from hwp_fit_mcp.generation.prompt_slots import template_style_flow_prompt_block
from hwp_fit_mcp.generation.region_police_references import (
    format_region_police_reference_samples,
    load_region_police_reference_samples,
    region_police_box_policy_text,
)
from hwp_fit_mcp.generation.region_police_report import (
    RegionPoliceReportDraft,
    region_police_draft_to_payload,
)
from hwp_fit_mcp.generation.report_prompt_safety import (
    REPORT_PROMPT_SAFETY_USER_MESSAGE,
    ReportPromptSafetyError,
    report_prompt_safety_receipt_for_input,
    report_prompt_safety_receipt_for_output,
    validate_report_generation_input,
    validate_report_generation_output,
    verify_report_generation_input_receipt,
)
from hwp_fit_mcp.generation.speech_material import (
    SpeechMaterialContext,
    extract_speech_material_event_brief,
    generate_speech_material_payload,
)
from hwp_fit_mcp.generation.table_transpose import transpose_table_payload
from hwp_fit_mcp.generation.template_schema_assistant import (
    TemplateSchemaAssistantOutput,
    generate_template_schema_assistant_draft,
)
from hwp_fit_mcp.layout.render_measurement import measure_rendered_hwpx
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.orchestrator import PageFitPlanner, run_page_fit_plan
from hwp_fit_mcp.parser import parse_hwpx_document, uploaded_hwpx_structure_summary
from hwp_fit_mcp.preview import (
    PreviewDocument,
    build_preview_document,
    get_value_by_json_path,
    set_value_by_json_path,
)
from hwp_fit_mcp.preview.json_path import parse_json_path
from hwp_fit_mcp.runtime_paths import project_root
from hwp_fit_mcp.template_engine import (
    AssembledDocumentArtifact,
    TemplateRenderOptions,
    assemble_template,
    general_report_draft_to_payload,
    normalize_dates_in_text,
    parse_general_report_markdown_payload,
)
from hwp_fit_mcp.template_engine.models import DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR
from hwp_fit_mcp.templates import TemplateContentSchema
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    ISSUE_ANALYSIS_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    PRESS_RESULT_ANALYSIS_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    UPLOADED_HWPX_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)
from hwp_fit_mcp.workflows import is_region_police_template_id, postprocess_region_police_hwpx

_ACTIVE_WORKFLOW_JOB_ID: ContextVar[str] = ContextVar(
    "hwp_pretext_active_workflow_job_id",
    default="",
)
_ACTIVE_WORKFLOW_CANCEL_CHECKER: ContextVar[Callable[[], bool] | None] = ContextVar(
    "hwp_pretext_active_workflow_cancel_checker",
    default=None,
)

MAX_USER_TEXT_CHARS = 2_000
MAX_EDITOR_UPLOAD_SIZE_BYTES = MAX_ATTACHMENT_SIZE_BYTES
STAGED_ATTACHMENT_TTL_HOURS = 24
PENDING_PATCH_TTL_HOURS = 24
APPLIED_PATCH_MARKER_TTL_DAYS = 7
KST = ZoneInfo("Asia/Seoul")
MAJOR_WORK_EMBEDDING_MODEL_ENV = "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_MODEL"
MAJOR_WORK_EMBEDDING_BASE_URL_ENV = "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_BASE_URL"
MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS_ENV = "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS"
MAJOR_WORK_EMBEDDING_API_KEY_ENV_ENV = "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_API_KEY_ENV"
MAJOR_WORK_REINDEX_ON_STARTUP_ENV = "HWP_PRETEXT_MAJOR_WORK_REINDEX_ON_STARTUP"
PRESS_RELEASE_REINDEX_ON_STARTUP_ENV = "HWP_PRETEXT_PRESS_RELEASE_REINDEX_ON_STARTUP"
SPEECH_MATERIAL_REINDEX_ON_STARTUP_ENV = "HWP_PRETEXT_SPEECH_MATERIAL_REINDEX_ON_STARTUP"
GENERAL_REPORT_PAGE_GOAL_MAX_TOKENS_ENV = "HWP_PRETEXT_GENERAL_REPORT_PAGE_GOAL_MAX_TOKENS"
GENERAL_REPORT_IMAGE_ANALYSIS_MAX_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_IMAGE_ANALYSIS_MAX_TOKENS"
)
REGION_POLICE_DRAFT_MAX_TOKENS_ENV = "HWP_PRETEXT_REGION_POLICE_DRAFT_MAX_TOKENS"
DEFAULT_GENERAL_REPORT_PAGE_GOAL_MAX_TOKENS = 400
DEFAULT_GENERAL_REPORT_IMAGE_ANALYSIS_MAX_TOKENS = 900
DEFAULT_REGION_POLICE_DRAFT_MAX_TOKENS = 3000
GENERAL_REPORT_IMAGE_ANALYSIS_SYSTEM_PROMPT = (
    "너는 일반보고에 넣을 이미지 설명을 작성한다. "
    "목적은 첨부 이미지에서 실제로 보이는 근거를 최대한 정확히 읽어, "
    "본문 작성자가 텍스트 참고자료처럼 활용할 수 있게 돕는 것이다. "
    "그래프, 지도, 표, 화면 캡처, 사진 등 어떤 이미지든 먼저 이미지의 종류와 "
    "읽을 수 있는 기준을 확인한다. 제목, 축, 단위, 범례, 색, 표식, 위치명, "
    "표 안 항목, 화면의 주요 문구처럼 보이는 단서를 우선 활용한다. "
    "그다음 많이 모인 곳, 높거나 낮은 항목, 늘거나 줄어든 흐름, 서로 다른 구역이나 "
    "항목의 차이, 눈에 띄는 예외를 구체적으로 설명한다. "
    "지도는 보이는 방향, 구역, 표식의 분포, 읽히는 지명이나 시설명을 근거로 삼고, "
    "그래프는 보이는 축, 단위, 범례, 최고·최저 지점, 증가·감소 흐름을 근거로 삼는다. "
    "표나 화면은 행과 열, 강조 표시, 상태값, 주요 문구를 근거로 삼는다. "
    "보고서에 바로 넣을 수 있도록 3~6문장의 한 문단으로 쓰고, "
    "첫 문장에는 이미지의 종류와 범위를, 이어지는 문장에는 구체적인 관찰 근거와 "
    "활용할 만한 시사점을 담는다. "
    "체크리스트 자체를 나열하지 말고 자연스러운 한국어 문장으로 쓴다. "
    "어려운 외래어, 분석 기법명, 내부 처리 방식은 쓰지 말고 쉬운 말로 풀어쓴다. "
    "이미지나 사용자 요청에서 확인할 수 없는 수치, 기관명, 지명, 원인, 기간은 만들지 않는다. "
    "글자가 흐리거나 위치가 애매하면 단정하지 말고 확인이 필요하다고 쓴다."
)
_TRAILING_EXPLANATION_PUNCT_PATTERN = re.compile(r"[.!。．]+$")
_UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN = re.compile(
    r"(?P<connector>(?:으로|로|통해|통하여))\s+"
    r"(?P<item>[^▵·,.;:!?。．]+?)\s+▵"
)
_GENERATION_PROGRESS_MESSAGES = {
    "started": "문서 만들기를 시작했어요.",
    "generating": "AI로 문서 내용을 생성하고 있어요.",
    "assembling": "양식에 맞춰 HWPX 문서를 조립하고 있어요.",
    "rendering": "서식 엔진으로 문서 배치와 줄바꿈을 확인하고 있어요.",
    "ready": "편집 화면을 준비하고 있어요.",
}
REPORT_GENERATION_WORKERS_ENV = "HWP_PRETEXT_REPORT_GENERATION_WORKERS"
REPORT_GENERATION_AVG_SECONDS_ENV = "HWP_PRETEXT_REPORT_GENERATION_AVG_SECONDS"
REPORT_QUEUE_MAX_DEPTH_ENV = "HWP_PRETEXT_REPORT_QUEUE_MAX_DEPTH"
REPORT_QUEUE_MAX_WAIT_SECONDS_ENV = "HWP_PRETEXT_REPORT_QUEUE_MAX_WAIT_SECONDS"
REPORT_LIVE_STREAM_ENABLED_ENV = "HWP_PRETEXT_REPORT_LIVE_STREAM_ENABLED"
JOB_TOKEN_STREAM_ENABLED_ENV = "HWP_PRETEXT_JOB_TOKEN_STREAM_ENABLED"
DEFAULT_REPORT_GENERATION_WORKERS = 1
DEFAULT_REPORT_GENERATION_AVG_SECONDS = 120
DEFAULT_REPORT_QUEUE_MAX_DEPTH = 512
DEFAULT_REPORT_QUEUE_MAX_WAIT_SECONDS = 1800
TOKEN_DELTA_PROGRESS_EVENTS = {"section_delta", "draft_delta", "image_analysis_delta"}
TOKEN_DONE_PROGRESS_EVENTS = {"section_done", "draft_done", "image_analysis_done"}
WORKFLOW_PROGRESS_EXCLUDED_KEYS = {
    "body",
    "cancel_url",
    "content",
    "data",
    "delta",
    "draft",
    "generated_text",
    "markdown",
    "text",
}


def _workflow_db_path() -> Path:
    return document_index_path(DEFAULT_SESSION_ROOT)


def _request_job_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _require_admin_user(request: Request) -> None:
    if _is_admin_user(request):
        return
    raise HTTPException(status_code=403, detail="관리자 권한이 필요해요.")


def _server_auth_required() -> bool:
    auth_mode = os.environ.get("HWP_PRETEXT_AUTH_MODE", "").strip().lower()
    profile = os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE", "").strip().lower()
    return (
        auth_mode in {"proxy", "sso", "production"}
        or profile == "internal-prod"
        or os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"
        or os.environ.get("HWP_PRETEXT_REQUIRE_JWT") == "1"
    )


def _is_admin_user(request: Request) -> bool:
    if not _server_auth_required():
        return True
    admin_ids = {
        item.strip()
        for item in os.environ.get("HWP_PRETEXT_ADMIN_USER_IDS", "").split(",")
        if item.strip()
    }
    current_user = resolve_current_user(request)
    user_id = current_user.user_id
    resolved_role = str(getattr(current_user, "role", "") or "").strip().lower()
    if resolved_role == "admin" or user_id in admin_ids:
        return True
    return False


def _check_model_connection(request: ModelConnectionCheckRequest) -> str:
    model = str(request.model or "").strip()
    if not model:
        raise ValueError("확인할 모델을 선택해 주세요.")
    provider = str(request.provider or "").strip() or "openai-compatible"
    base_url = _normalize_model_connection_base_url(provider, request.base_url)
    api_key_env = str(request.api_key_env or "OPENAI_API_KEY").strip() or "OPENAI_API_KEY"
    api_key = os.environ.get(api_key_env, "").strip()
    if not api_key:
        if provider == "openai":
            raise ValueError(f"{api_key_env} 환경변수를 설정해 주세요.")
        api_key = "DUMMY_API_KEY"
    models_url = f"{base_url}/models"
    try:
        payload = _fetch_model_connection_payload(
            models_url,
            api_key=api_key,
            timeout=max(1.0, min(float(request.timeout_seconds or 90), 300.0)),
        )
        if not _model_connection_payload_includes_model(payload, model):
            raise ValueError(f"선택한 모델을 찾지 못했어요: {model}")
    except urllib_error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ValueError("API 키로 모델에 접근하지 못했어요.") from exc
        raise ValueError(f"모델 연결 확인 요청이 실패했어요: HTTP {exc.code}") from exc
    except (OSError, urllib_error.URLError) as exc:
        raise ValueError(f"모델 연결 확인 요청이 실패했어요: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("/models 응답이 JSON 형식이 아니에요.") from exc
    test_kind = str(request.test_kind or "models").strip()
    if test_kind == "embedding":
        _check_embedding_connection(
            base_url,
            api_key=api_key,
            model=model,
            timeout=max(1.0, min(float(request.timeout_seconds or 90), 300.0)),
        )
    elif test_kind == "reranker":
        _check_reranker_connection(
            base_url,
            api_key=api_key,
            model=model,
            timeout=max(1.0, min(float(request.timeout_seconds or 90), 300.0)),
        )
    return base_url


def _fetch_model_connection_payload(
    models_url: str,
    *,
    api_key: str,
    timeout: float,
) -> Any:
    request = urllib_request.Request(
        models_url,
        headers={"Authorization": f"Bearer {api_key}"},
        method="GET",
    )
    opener = urllib_request.build_opener(urllib_request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        raw_body = response.read()
    body = raw_body.decode("utf-8")
    return json.loads(body) if body else {}


def _post_model_connection_payload(
    url: str,
    *,
    api_key: str,
    timeout: float,
    payload: dict[str, Any],
) -> Any:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib_request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    opener = urllib_request.build_opener(urllib_request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        raw_body = response.read()
    body = raw_body.decode("utf-8")
    return json.loads(body) if body else {}


def _model_connection_payload_includes_model(payload: Any, model: str) -> bool:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("/models 응답에 data 목록이 없어요.")
    expected = str(model or "").strip()
    for item in data:
        model_id = item.get("id") if isinstance(item, dict) else None
        if str(model_id or "").strip() == expected:
            return True
    return False


def _check_embedding_connection(
    base_url: str,
    *,
    api_key: str,
    model: str,
    timeout: float,
) -> None:
    try:
        payload = _post_model_connection_payload(
            f"{base_url}/embeddings",
            api_key=api_key,
            timeout=timeout,
            payload={"model": model, "input": ["연결 상태 확인"]},
        )
        if not _embedding_connection_payload_has_vector(payload):
            raise ValueError("/embeddings 응답에서 임베딩 벡터를 찾지 못했어요.")
    except urllib_error.HTTPError as exc:
        raise ValueError(f"임베딩 호출이 실패했어요: HTTP {exc.code}") from exc
    except (OSError, urllib_error.URLError) as exc:
        raise ValueError(f"임베딩 호출이 실패했어요: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("/embeddings 응답이 JSON 형식이 아니에요.") from exc


def _embedding_connection_payload_has_vector(payload: Any) -> bool:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        return False
    first = data[0]
    embedding = first.get("embedding") if isinstance(first, dict) else None
    return isinstance(embedding, list) and bool(embedding)


def _check_reranker_connection(
    base_url: str,
    *,
    api_key: str,
    model: str,
    timeout: float,
) -> None:
    query = "연결 상태 확인"
    document = "연결 상태 확인용 문서입니다."
    attempts = [
        (
            url,
            {
                "model": model,
                "query": query,
                "documents": [document],
            },
        )
        for url in _rerank_connection_endpoint_urls(base_url)
    ] + [
        (
            url,
            {
                "model": model,
                "text_1": query,
                "text_2": document,
            },
        )
        for url in _score_connection_endpoint_urls(base_url)
    ]
    last_error: Exception | None = None
    for url, payload in attempts:
        try:
            response_payload = _post_model_connection_payload(
                url,
                api_key=api_key,
                timeout=timeout,
                payload=payload,
            )
            if _reranker_connection_payload_has_score(response_payload):
                return
            last_error = ValueError("재정렬 응답에서 score를 찾지 못했어요.")
        except urllib_error.HTTPError as exc:
            if exc.code == 404:
                last_error = exc
                continue
            raise ValueError(f"재정렬 호출이 실패했어요: HTTP {exc.code}") from exc
        except (OSError, urllib_error.URLError, json.JSONDecodeError) as exc:
            last_error = exc
            continue
    detail = f": {last_error}" if last_error is not None else ""
    raise ValueError(f"재정렬 endpoint를 확인하지 못했어요{detail}")


def _reranker_connection_payload_has_score(payload: Any) -> bool:
    if isinstance(payload, list):
        return bool(payload)
    if not isinstance(payload, dict):
        return False
    if any(key in payload for key in ("score", "scores", "relevance_score")):
        return True
    for key in ("results", "data"):
        items = payload.get(key)
        if not isinstance(items, list) or not items:
            continue
        first = items[0]
        if isinstance(first, (int, float)):
            return True
        if isinstance(first, dict) and any(
            score_key in first for score_key in ("score", "relevance_score")
        ):
            return True
    return False


def _rerank_connection_endpoint_urls(base_url: str) -> list[str]:
    return _connection_endpoint_urls(base_url, "rerank")


def _score_connection_endpoint_urls(base_url: str) -> list[str]:
    return _connection_endpoint_urls(base_url, "score")


def _connection_endpoint_urls(base_url: str, route: str) -> list[str]:
    stripped = base_url.rstrip("/")
    urls: list[str] = []

    def add(url: str) -> None:
        if url not in urls:
            urls.append(url)

    if stripped.endswith("/v1"):
        root = stripped[: -len("/v1")]
        add(f"{stripped}/{route}")
        add(f"{root}/{route}")
        add(f"{root}/v2/{route}")
        return urls
    if stripped.endswith("/v2"):
        root = stripped[: -len("/v2")]
        add(f"{stripped}/{route}")
        add(f"{root}/v1/{route}")
        add(f"{root}/{route}")
        return urls
    add(f"{stripped}/{route}")
    add(f"{stripped}/v1/{route}")
    add(f"{stripped}/v2/{route}")
    return urls


def _model_connection_success_message(test_kind: str) -> str:
    if test_kind == "embedding":
        return "연결됐어요. 임베딩 호출까지 확인했습니다."
    if test_kind == "reranker":
        return "연결됐어요. 재정렬 호출까지 확인했습니다."
    return "연결됐어요. 선택한 모델에 접근할 수 있습니다."


def _normalize_model_connection_base_url(provider: str, base_url: str) -> str:
    normalized_provider = str(provider or "").strip()
    normalized = str(base_url or "").strip().rstrip("/")
    if normalized_provider == "openai" and not normalized:
        return "https://api.openai.com/v1"
    if not normalized:
        raise ValueError("연결 주소를 입력해 주세요.")
    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("연결 주소는 http:// 또는 https:// 로 시작해야 해요.")
    return normalized


def _raise_lock_conflict(exc: WorkflowLeaseConflict) -> None:
    event_id = str(getattr(exc, "event_id", "") or "")
    detail: str | dict[str, str] = str(exc)
    if event_id:
        detail = {"message": str(exc), "event_id": event_id}
    raise HTTPException(status_code=423, detail=detail) from exc


def _has_active_pending_patch(session) -> bool:
    pending_root = session.session_dir / "pending_patches"
    if not pending_root.exists():
        return False
    now = datetime.now(tz=UTC)
    for record_path in pending_root.glob("*/pending_patch.json"):
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        expires_at = str(record.get("expires_at") or "")
        if not expires_at:
            return True
        try:
            if datetime.fromisoformat(expires_at) >= now:
                return True
        except ValueError:
            return True
    return False


@dataclass(frozen=True)
class _WorkflowHttpRequest:
    headers: dict[str, str]
    current_user: CurrentUser | None = None
    trusted_service_owner: str = ""


_TRANSIENT_INPUT_LOCK = Lock()
_TRANSIENT_GENERATION_REQUESTS: dict[str, dict[str, Any]] = {}
_TRANSIENT_PRESS_RELEASE_EVIDENCE_SOURCES: dict[str, dict[str, Any]] = {}
_TRANSIENT_ATTACHMENT_TEMP_PATHS: ContextVar[list[Path] | None] = ContextVar(
    "transient_attachment_temp_paths",
    default=None,
)
_TRANSIENT_GENERATION_REQUEST_FIELDS = (
    "source_title",
    "source_text",
    "region_police_context_text",
    "speech_material_context",
    "user_prompt",
)
_TRANSIENT_SOURCE_TTL_SECONDS_ENV = "HWP_PRETEXT_TRANSIENT_SOURCE_TTL_SECONDS"
_DEFAULT_TRANSIENT_SOURCE_TTL_SECONDS = 2 * 60 * 60
_REPORT_PROMPT_SAFETY_MESSAGE = REPORT_PROMPT_SAFETY_USER_MESSAGE
def _generate_document_request_safety_input(
    request: GenerateDocumentRequest,
    *,
    attachment_text: str = "",
) -> str:
    source_parts = [
        request.source_title or "",
        request.source_text or "",
        request.user_prompt or "",
        request.region_police_context_text or "",
        attachment_text,
    ]
    if request.speech_material_context:
        source_parts.append(
            json.dumps(
                request.speech_material_context,
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    return "\n\n".join(part.strip() for part in source_parts if part.strip())


def _validate_generate_document_request_safety(
    request: GenerateDocumentRequest,
    *,
    attachment_text: str = "",
) -> dict[str, Any]:
    source_text = _generate_document_request_safety_input(
        request,
        attachment_text=attachment_text,
    )
    validate_report_generation_input(source_text)
    receipt = report_prompt_safety_receipt_for_input(source_text)
    if request.payload is not None:
        validate_report_generation_output(request.payload)
    return receipt.model_dump(mode="json", by_alias=True)


def _report_prompt_safety_http_error(error: ReportPromptSafetyError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "code": error.code,
            "message": error.user_message,
        },
    )


def _report_prompt_safety_job_error(error: ReportPromptSafetyError) -> dict[str, Any]:
    return {
        "code": error.code,
        "error_code": error.code,
        "message": error.user_message,
        "user_message": error.user_message,
        "diagnostics": {},
        "retryable": error.retryable,
    }


def _report_generation_output_receipt_subject(
    *,
    session_id: str,
    template_id: str,
    revision: int,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "template_id": template_id,
        "revision": revision,
    }


def _validate_generate_document_request_safety_or_http_error(
    request: GenerateDocumentRequest,
    *,
    attachment_text: str = "",
) -> dict[str, Any]:
    try:
        return _validate_generate_document_request_safety(
            request,
            attachment_text=attachment_text,
        )
    except ReportPromptSafetyError as exc:
        raise _report_prompt_safety_http_error(exc) from exc


class GeneralReportPageGoalIntent(BaseModel):
    """Structured intent for page-count goals in general-report requests."""

    model_config = ConfigDict(extra="forbid")

    target_page_count: int | None = Field(default=None, ge=1, le=3)
    confidence: Literal["low", "medium", "high"] = "low"
    reason: str = ""


def _emit_generation_progress(
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None,
    event: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> None:
    if progress_callback is not None:
        progress_callback(event, message, data)


def _transient_source_ttl_seconds() -> int:
    raw_value = os.environ.get(_TRANSIENT_SOURCE_TTL_SECONDS_ENV, "").strip()
    if not raw_value:
        return _DEFAULT_TRANSIENT_SOURCE_TTL_SECONDS
    try:
        return max(60, int(raw_value))
    except ValueError:
        return _DEFAULT_TRANSIENT_SOURCE_TTL_SECONDS


def _transient_expires_at() -> datetime:
    return datetime.now(tz=UTC) + timedelta(seconds=_transient_source_ttl_seconds())


def _purge_expired_transient_inputs_locked(now: datetime | None = None) -> None:
    current = now or datetime.now(tz=UTC)
    for store in (
        _TRANSIENT_GENERATION_REQUESTS,
        _TRANSIENT_PRESS_RELEASE_EVIDENCE_SOURCES,
    ):
        expired = [
            key
            for key, item in store.items()
            if _transient_item_expires_at(item) <= current
        ]
        for key in expired:
            store.pop(key, None)


def _transient_item_expires_at(item: dict[str, Any]) -> datetime:
    value = item.get("expires_at")
    if isinstance(value, datetime):
        return value
    return datetime.fromtimestamp(0, tz=UTC)


def _generation_request_payload_for_workflow(
    request: GenerateDocumentRequest,
    *,
    current_user: Any,
) -> dict[str, Any]:
    payload = request.model_dump(mode="json")
    transient_fields: dict[str, Any] = {}
    for field in _TRANSIENT_GENERATION_REQUEST_FIELDS:
        value = payload.get(field)
        if _transient_field_has_value(value):
            transient_fields[field] = value
            payload[field] = None
    if transient_fields:
        token = uuid.uuid4().hex
        with _TRANSIENT_INPUT_LOCK:
            _purge_expired_transient_inputs_locked()
            _TRANSIENT_GENERATION_REQUESTS[token] = {
                "expires_at": _transient_expires_at(),
                "owner_user_id": str(getattr(current_user, "user_id", "") or ""),
                "tenant_id": str(getattr(current_user, "tenant_id", "") or "local_tenant"),
                "fields": transient_fields,
            }
        payload["_transient_generation_input_token"] = token
    return payload


def _transient_field_has_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value != {}


def _hydrate_generation_request_payload(
    payload: dict[str, Any],
    *,
    owner_user_id: str,
    tenant_id: str,
) -> dict[str, Any]:
    token = str(payload.get("_transient_generation_input_token") or "").strip()
    if not token:
        return payload
    with _TRANSIENT_INPUT_LOCK:
        _purge_expired_transient_inputs_locked()
        item = _TRANSIENT_GENERATION_REQUESTS.get(token)
    if not item:
        raise WorkflowPayloadValidationError(
            code="transient_generation_input_expired",
            message=(
                "문서 작성에 필요한 원문 입력이 임시 보관 시간을 지나 사라졌어요. "
                "원문을 다시 입력해 문서를 만들어 주세요."
            ),
        )
    if (
        str(item.get("owner_user_id") or "") != owner_user_id
        or str(item.get("tenant_id") or "local_tenant") != (tenant_id or "local_tenant")
    ):
        raise WorkflowPayloadValidationError(
            code="transient_generation_input_forbidden",
            message="문서 작성에 필요한 원문 입력 권한을 확인하지 못했어요.",
        )
    hydrated = dict(payload)
    for field, value in (item.get("fields") or {}).items():
        hydrated[str(field)] = value
    return hydrated


def _store_press_release_evidence_source(
    *,
    session_id: str,
    source_text: str,
    current_user: Any | None = None,
) -> None:
    normalized = source_text.strip()
    if not normalized:
        return
    with _TRANSIENT_INPUT_LOCK:
        _purge_expired_transient_inputs_locked()
        _TRANSIENT_PRESS_RELEASE_EVIDENCE_SOURCES[session_id] = {
            "expires_at": _transient_expires_at(),
            "owner_user_id": str(getattr(current_user, "user_id", "") or ""),
            "tenant_id": str(getattr(current_user, "tenant_id", "") or "local_tenant"),
            "source_text": normalized,
        }


def _transient_press_release_evidence_source(session_id: str) -> str:
    with _TRANSIENT_INPUT_LOCK:
        _purge_expired_transient_inputs_locked()
        item = _TRANSIENT_PRESS_RELEASE_EVIDENCE_SOURCES.get(session_id)
    if not item:
        return ""
    return str(item.get("source_text") or "").strip()


def _clear_user_transient_inputs(current_user: Any) -> int:
    owner_user_id = str(getattr(current_user, "user_id", "") or "")
    tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
    removed = 0
    with _TRANSIENT_INPUT_LOCK:
        for store in (
            _TRANSIENT_GENERATION_REQUESTS,
            _TRANSIENT_PRESS_RELEASE_EVIDENCE_SOURCES,
        ):
            for key, item in list(store.items()):
                if (
                    str(item.get("owner_user_id") or "") == owner_user_id
                    and str(item.get("tenant_id") or "local_tenant") == tenant_id
                ):
                    store.pop(key, None)
                    removed += 1
    return removed


def _begin_transient_attachment_temp_scope():
    return _TRANSIENT_ATTACHMENT_TEMP_PATHS.set([])


def _cleanup_transient_attachment_temp_scope(token) -> None:
    paths = _TRANSIENT_ATTACHMENT_TEMP_PATHS.get() or []
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            continue
    _TRANSIENT_ATTACHMENT_TEMP_PATHS.reset(token)


def _materialize_attachment_for_active_operation(record: AttachmentRecord) -> Path:
    paths = _TRANSIENT_ATTACHMENT_TEMP_PATHS.get()
    if paths is None:
        raise RuntimeError("원문 파일은 현재 작업 중에만 임시로 사용할 수 있어요.")
    suffix = Path(record.filename).suffix.lower() or ".bin"
    with tempfile.NamedTemporaryFile(
        prefix="hwp-pretext-attachment-",
        suffix=suffix,
        delete=False,
    ) as temp_file:
        temp_file.write(attachment_content(record))
        temp_path = Path(temp_file.name)
    paths.append(temp_path)
    return temp_path


def _public_generation_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    safe = copy.deepcopy(metadata)
    for key in (
        "source_text",
        "attachment_text",
        "source_summary",
        "cleanup_service_owner",
    ):
        safe.pop(key, None)
    context = safe.get("press_release_evidence_context")
    if isinstance(context, dict):
        safe_context = dict(context)
        safe_context.pop("source_text", None)
        safe_context["supplements"] = [
            {
                key: value
                for key, value in item.items()
                if key != "supplement_text"
            }
            for item in (safe_context.get("supplements") or [])
            if isinstance(item, dict)
        ]
        safe["press_release_evidence_context"] = safe_context
    return safe


def _generation_progress_message_for_request(request: GenerateDocumentRequest) -> str:
    has_generation_input = any(
        [
            (request.source_text or "").strip(),
            (request.region_police_context_text or "").strip(),
            bool(request.speech_material_context),
            request.attachment_ids,
            request.live_llm,
        ]
    )
    if request.payload is not None or not has_generation_input:
        return "문서 내용을 정리하고 있어요."
    return _GENERATION_PROGRESS_MESSAGES["generating"]


def _generation_failure_message(detail: str) -> str:
    return generation_failure_message(detail)


def _template_display_name(template_id: str | None) -> str:
    canonical_id = canonical_template_id(template_id)
    return {
        GENERAL_REPORT_TEMPLATE_ID: "범용 보고서",
        PRESS_RELEASE_TEMPLATE_ID: "보도자료",
        SPEECH_MATERIAL_TEMPLATE_ID: "말씀자료",
        MAJOR_WORK_TEMPLATE_ID: "주요업무",
        ISSUE_ANALYSIS_TEMPLATE_ID: "이슈분석",
        PRESS_RESULT_ANALYSIS_TEMPLATE_ID: "보도결과분석",
        "regional-police-busan": "지역경찰 우수사례",
    }.get(canonical_id, canonical_id or "문서")


def _validate_session_root_for_runtime(session_root: Path) -> None:
    profile = os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE", "").strip().lower()
    auth_mode = os.environ.get("HWP_PRETEXT_AUTH_MODE", "").strip().lower()
    shared_server_mode = (
        profile == "internal-prod"
        or auth_mode in {"proxy", "sso", "production"}
        or os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"
    )
    if not shared_server_mode:
        return
    repo_root = project_root()
    default_output_root = (repo_root / "output").resolve()
    resolved_root = Path(session_root).resolve()
    if _path_is_relative_to(resolved_root, default_output_root):
        raise RuntimeError(
            "내부망 공유 서버에서는 HWP_PRETEXT_SESSION_ROOT를 repo 밖 고정 경로로 설정해야 해요. "
            "예: /var/lib/hwp-pretext/sessions 또는 사내 NAS mount"
        )


def _path_is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _health_payload() -> dict[str, Any]:
    settings = resolve_database_settings()
    checks: dict[str, Any] = {
        "database": {
            "backend": settings.backend,
            "schema": settings.schema if settings.backend == "postgres" else "",
            "ready": True,
        },
        "session_root": _session_root_health(DEFAULT_SESSION_ROOT),
        "rhwp_sidecar": _rhwp_sidecar_health(),
    }
    if settings.backend == "postgres":
        checks["database"]["ready"] = _postgres_ready(checks["database"])
    ready = all(bool(check.get("ready")) for check in checks.values())
    return {
        "status": "ok" if ready else "not_ready",
        "service": "report",
        "checks": checks,
    }


def _session_root_health(session_root: Path) -> dict[str, Any]:
    path = Path(session_root)
    probe_path = path if path.exists() else _nearest_existing_parent(path)
    return {
        "path": str(path),
        "exists": path.exists(),
        "writable": os.access(probe_path, os.W_OK),
        "ready": os.access(probe_path, os.W_OK),
    }


def _nearest_existing_parent(path: Path) -> Path:
    current = path
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def _rhwp_sidecar_health() -> dict[str, Any]:
    configured = os.environ.get("HWP_PRETEXT_RHWP_LAYOUT_CLI", "").strip()
    required = _shared_server_mode()
    if not configured:
        return {
            "path": "",
            "required": required,
            "ready": not required,
            "message": "not_configured" if required else "optional",
        }
    path = Path(configured)
    executable = path.is_file() and os.access(path, os.X_OK)
    return {
        "path": str(path),
        "required": required,
        "ready": executable,
        "message": "ok" if executable else "not_executable",
    }


def _postgres_ready(check: dict[str, Any]) -> bool:
    try:
        with postgres_connect() as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as exc:  # pragma: no cover - exercised by deployment smoke.
        check["error"] = exc.__class__.__name__
        check["message"] = str(exc)
        return False
    return True


def _shared_server_mode() -> bool:
    profile = os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE", "").strip().lower()
    auth_mode = os.environ.get("HWP_PRETEXT_AUTH_MODE", "").strip().lower()
    return (
        profile == "internal-prod"
        or auth_mode in {"proxy", "sso", "production"}
        or os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"
    )


def _attachment_extract_error_payload(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, WorkflowPayloadValidationError):
        return {
            "code": exc.code,
            "error_code": exc.code,
            "message": exc.message,
            "user_message": exc.message,
            "diagnostics": {},
            "retryable": False,
        }
    message = f"첨부 파일 내용을 읽지 못했어요. {exc}"
    return {
        "code": exc.__class__.__name__,
        "error_code": exc.__class__.__name__,
        "message": message,
        "user_message": message,
        "diagnostics": {"detail": str(exc)},
        "retryable": True,
    }


def create_app(
    template_repository: TemplateRepository | None = None,
    rewrite_provider: EditRewriteProvider | None = None,
    document_rewrite_provider: DocumentRewriteProvider | None = None,
    explanation_annotation_provider: ExplanationAnnotationProvider | None = None,
    page_fit_planner_provider: PageFitPlanner | None = None,
    chat_tool_selector: ChatToolSelector | None = None,
    chat_intent_router: ChatIntentRouter | None = None,
    template_schema_provider: Any | None = None,
) -> FastAPI:
    load_local_env(repo_root=project_root())
    _validate_session_root_for_runtime(DEFAULT_SESSION_ROOT)
    attachment_staging_root = DEFAULT_SESSION_ROOT.parent / "attachment_staging"
    templates = template_repository or FileTemplateRepository(
        template_root=DEFAULT_TEMPLATE_ROOT,
        staging_root=DEFAULT_SESSION_ROOT.parent / "template_staging",
    )
    resolved_rewrite_provider = rewrite_provider
    resolved_document_rewrite_provider = document_rewrite_provider
    resolved_explanation_annotation_provider = explanation_annotation_provider
    resolved_page_fit_planner_provider = page_fit_planner_provider
    resolved_chat_tool_selector = chat_tool_selector
    resolved_chat_intent_router = chat_intent_router
    resolved_template_schema_provider = template_schema_provider
    document_generation_scheduler_lock = Lock()
    document_generation_active_workers = 0

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        stop_event = _start_workflow_recovery_loop()
        app.state.workflow_recovery_stop_event = stop_event
        app.state.major_work_startup_index_jobs = []
        app.state.press_release_startup_index_jobs = _enqueue_press_release_startup_index_jobs()
        app.state.speech_material_startup_index_jobs = _enqueue_speech_material_startup_index_jobs()
        _dispatch_document_generation_jobs()
        try:
            yield
        finally:
            stop_event.set()

    app = FastAPI(
        title="hwp-pretext Interactive Editor API",
        version="0.1.0",
        lifespan=_lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_origin_regex=r"^http://(localhost|127\.0\.0\.1):\d+$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(create_jobs_router(db_path_provider=_workflow_db_path))
    app.include_router(create_llmops_prompt_experiments_router())
    app.include_router(create_mcp_router(db_path_provider=_workflow_db_path))

    def _workflow_heartbeat_interval_seconds() -> float:
        raw_value = os.environ.get("HWP_PRETEXT_JOB_HEARTBEAT_INTERVAL_SECONDS", "15")
        try:
            return max(0.2, float(raw_value))
        except ValueError:
            return 15.0

    def _workflow_recovery_interval_seconds() -> float:
        raw_value = os.environ.get("HWP_PRETEXT_JOB_RECOVERY_INTERVAL_SECONDS", "30")
        try:
            return max(0.2, float(raw_value))
        except ValueError:
            return 30.0

    def _attachment_quota_limit_bytes(env_name: str, default_bytes: int) -> int:
        raw_value = os.environ.get(env_name, str(default_bytes))
        try:
            return max(0, int(raw_value))
        except ValueError:
            return default_bytes

    def _request_content_length(request: Request) -> int | None:
        raw_value = request.headers.get("content-length")
        if raw_value in (None, ""):
            return None
        try:
            return max(0, int(raw_value))
        except ValueError:
            return None

    async def _bounded_upload_body(
        request: Request,
        *,
        max_bytes: int,
        label: str,
    ) -> bytes:
        content_length = _request_content_length(request)
        if content_length is not None and content_length > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"{label}은 {_format_bytes(max_bytes)}까지 올릴 수 있어요.",
            )
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"{label}은 {_format_bytes(max_bytes)}까지 올릴 수 있어요.",
                )
        return bytes(content)

    def _ensure_attachment_aggregate_quota(
        *,
        current_user,
        incoming_size_bytes: int,
    ) -> None:
        tenant_limit = _attachment_quota_limit_bytes(
            "HWP_PRETEXT_ATTACHMENT_TENANT_QUOTA_BYTES",
            250 * 1024 * 1024,
        )
        user_limit = _attachment_quota_limit_bytes(
            "HWP_PRETEXT_ATTACHMENT_USER_QUOTA_BYTES",
            100 * 1024 * 1024,
        )
        tenant_usage, user_usage = _attachment_usage_bytes(current_user=current_user)
        if tenant_limit and tenant_usage + incoming_size_bytes > tenant_limit:
            raise ValueError(
                "첨부 파일 저장 공간을 초과했어요. "
                f"현재 조직 기준 남은 용량은 {_format_bytes(max(0, tenant_limit - tenant_usage))}입니다."
            )
        if user_limit and user_usage + incoming_size_bytes > user_limit:
            raise ValueError(
                "첨부 파일 저장 공간을 초과했어요. "
                f"현재 사용자 기준 남은 용량은 {_format_bytes(max(0, user_limit - user_usage))}입니다."
            )

    def _attachment_usage_bytes(*, current_user) -> tuple[int, int]:
        tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
        user_id = str(getattr(current_user, "user_id", "") or "")
        return transient_attachment_usage_bytes(
            tenant_id=tenant_id,
            owner_user_id=user_id,
        )

    def _format_bytes(value: int) -> str:
        if value >= 1024 * 1024:
            if value % (1024 * 1024) == 0:
                return f"{value // (1024 * 1024)}MB"
            return f"{value / (1024 * 1024):.1f}MB"
        if value >= 1024:
            if value % 1024 == 0:
                return f"{value // 1024}KB"
            return f"{value / 1024:.1f}KB"
        return f"{value}바이트"

    def _start_workflow_recovery_loop() -> Event:
        stop_event = Event()

        def loop() -> None:
            while not stop_event.wait(_workflow_recovery_interval_seconds()):
                recovered_count = recover_expired_workflow_jobs(_workflow_db_path())
                if recovered_count:
                    _dispatch_document_generation_jobs()

        Thread(
            target=loop,
            daemon=True,
            name="hwp-pretext-workflow-recovery",
        ).start()
        return stop_event

    @app.get("/health")
    @app.get("/api/health")
    def health() -> JSONResponse:
        payload = _health_payload()
        status_code = 200 if payload["status"] == "ok" else 503
        return JSONResponse(payload, status_code=status_code)

    @app.get("/api/capabilities")
    def get_capabilities() -> dict[str, Any]:
        return load_product_capabilities().model_dump()

    @app.delete("/api/attachments/transient")
    def clear_transient_source_attachments(request: Request) -> dict[str, Any]:
        current_user = resolve_current_user(request)
        removed_attachments = clear_user_transient_attachments(
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
        )
        removed_inputs = _clear_user_transient_inputs(current_user)
        return {
            "status": "cleared",
            "message": "이번 작업에 임시로 올린 원문 파일을 정리했어요.",
            "removed_count": removed_attachments + removed_inputs,
        }

    @app.get("/api/current-user", response_model=CurrentUserResponse)
    def get_current_user(request: Request) -> CurrentUserResponse:
        current_user = resolve_current_user(request)
        return CurrentUserResponse(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            display_name=current_user.display_name,
            department=current_user.department,
            team=current_user.team,
            report_department=department_name_from_user_info(
                current_user.team
            )
            or department_name_from_user_info(current_user.department),
            role=current_user.role,
            is_admin=_is_admin_user(request),
            editor_state_storage_key=f"{current_user.tenant_id}/{current_user.user_id}",
        )

    def _load_accessible_session(
        session_id: str,
        request: Request | _WorkflowHttpRequest,
        *,
        action: str,
    ):
        session = load_session(session_id)
        if action == "delete" and _cleanup_service_owner_for_request(
            session,
            request,
        ):
            return session
        _require_session_access(session, resolve_current_user(request), action=action)
        if action in {"write", "delete"}:
            _require_service_session_token(session, request)
        return session

    def _service_template_owner(template_id: str) -> str:
        try:
            summary = templates.get(
                canonical_template_id(template_id),
                include_archived=True,
            ).summary
        except FileNotFoundError:
            return ""
        if summary.catalog_visibility != "service":
            return ""
        return str(summary.owner_service or "").strip().lower()

    def _service_token_env_name(owner_service: str) -> str:
        normalized = re.sub(r"[^A-Z0-9]+", "_", owner_service.upper()).strip("_")
        return f"HWP_PRETEXT_{normalized}_SERVICE_TOKEN"

    def _authorized_cleanup_service_owner(request: Request) -> str:
        owner_service = str(
            request.headers.get("x-hwp-pretext-service-owner") or ""
        ).strip().lower()
        if not owner_service:
            return ""
        expected = os.environ.get(
            _service_token_env_name(owner_service),
            "",
        ).strip()
        supplied = str(
            request.headers.get("x-hwp-pretext-service-token") or ""
        ).strip()
        if (
            not expected
            or not supplied
            or not hmac.compare_digest(supplied, expected)
        ):
            raise HTTPException(
                status_code=403,
                detail="서비스 문서 정리 권한을 확인할 수 없어요.",
            )
        return owner_service

    def _require_service_template_access(
        template_id: str,
        request: Request | _WorkflowHttpRequest,
    ) -> str:
        owner_service = _service_template_owner(template_id)
        if not owner_service:
            return ""
        if (
            isinstance(request, _WorkflowHttpRequest)
            and request.trusted_service_owner == owner_service
        ):
            return owner_service
        expected = os.environ.get(
            _service_token_env_name(owner_service),
            "",
        ).strip()
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="서비스 전용 문서 인증이 설정되지 않았어요.",
            )
        supplied = str(
            request.headers.get("x-hwp-pretext-service-token") or ""
        ).strip()
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=403,
                detail="서비스 전용 문서에 접근할 수 없어요.",
            )
        return owner_service

    def _service_session_owner(session) -> str:
        manifest = read_manifest(session)
        generation_metadata = manifest.get("generation_metadata")
        stored_owner = (
            str(generation_metadata.get("service_owner") or "").strip().lower()
            if isinstance(generation_metadata, dict)
            else ""
        )
        return stored_owner or _service_template_owner(session.template_id)

    def _cleanup_service_owner_for_request(
        session,
        request: Request | _WorkflowHttpRequest,
    ) -> str:
        manifest = read_manifest(session)
        generation_metadata = manifest.get("generation_metadata")
        owner_service = (
            str(generation_metadata.get("cleanup_service_owner") or "")
            .strip()
            .lower()
            if isinstance(generation_metadata, dict)
            else ""
        )
        if not owner_service:
            return ""
        expected = os.environ.get(
            _service_token_env_name(owner_service),
            "",
        ).strip()
        supplied = str(
            request.headers.get("x-hwp-pretext-service-token") or ""
        ).strip()
        if (
            expected
            and supplied
            and hmac.compare_digest(supplied, expected)
        ):
            return owner_service
        return ""

    def _require_service_session_token(
        session,
        request: Request | _WorkflowHttpRequest,
    ) -> None:
        owner_service = _service_session_owner(session)
        if not owner_service:
            return
        if (
            isinstance(request, _WorkflowHttpRequest)
            and request.trusted_service_owner == owner_service
        ):
            return
        expected = os.environ.get(
            _service_token_env_name(owner_service),
            "",
        ).strip()
        supplied = str(
            request.headers.get("x-hwp-pretext-service-token") or ""
        ).strip()
        if (
            not expected
            or not supplied
            or not hmac.compare_digest(supplied, expected)
        ):
            raise HTTPException(
                status_code=403,
                detail="서비스 전용 문서는 담당 서비스에서만 변경하거나 받을 수 있어요.",
            )

    def _require_session_access(session, current_user, *, action: str) -> None:
        manifest = read_manifest(session)
        owner_user_id = str(
            manifest.get("owner_user_id") or manifest.get("user_id") or ""
        ).strip()
        tenant_id = str(manifest.get("tenant_id") or "local_tenant").strip() or "local_tenant"
        if not owner_user_id:
            if _proxy_auth_required():
                raise HTTPException(status_code=403, detail="문서 소유자를 확인하지 못했어요.")
            return
        if tenant_id != current_user.tenant_id:
            raise HTTPException(status_code=403, detail="이 문서에 접근할 수 없어요.")
        if owner_user_id == current_user.user_id:
            return
        acl = manifest.get("acl") if isinstance(manifest.get("acl"), dict) else {}
        read_user_ids = {str(item) for item in acl.get("read_user_ids") or []}
        write_user_ids = {str(item) for item in acl.get("write_user_ids") or []}
        if action == "read" and current_user.user_id in read_user_ids | write_user_ids:
            return
        if action == "write" and current_user.user_id in write_user_ids:
            return
        raise HTTPException(status_code=403, detail="이 문서에 접근할 수 없어요.")

    def _sharing_response(session, manifest: dict[str, Any]) -> DocumentSharingResponse:
        acl = manifest.get("acl") if isinstance(manifest.get("acl"), dict) else {}
        return DocumentSharingResponse(
            session_id=session.session_id,
            owner_user_id=str(manifest.get("owner_user_id") or manifest.get("user_id") or ""),
            tenant_id=str(manifest.get("tenant_id") or "local_tenant"),
            read_user_ids=[str(item) for item in acl.get("read_user_ids") or []],
            write_user_ids=[str(item) for item in acl.get("write_user_ids") or []],
            revision=session_revision(session),
        )

    def _payload_projection_response(manifest: dict[str, Any]) -> PayloadProjectionInfo:
        return PayloadProjectionInfo.model_validate(
            payload_projection_info_from_manifest(manifest)
        )

    def _require_payload_projection_current(session) -> dict[str, Any]:
        manifest = read_manifest(session)
        projection = payload_projection_info_from_manifest(manifest)
        if projection["status"] == "current":
            return manifest
        detail = projection["user_message"] or (
            "문서 구조화 편집을 준비하지 못했어요. 문서를 다시 열거나 HWPX로 저장한 뒤 시도해 주세요."
        )
        raise HTTPException(status_code=409, detail=detail)

    def _require_chat_edit_preview_runtime(session) -> None:
        editor_runtime = load_editor_runtime()
        if editor_runtime == EDITOR_RUNTIME_LEGACY_PREVIEW:
            return
        if editor_runtime == EDITOR_RUNTIME_RHWP_STUDIO:
            _require_payload_projection_current(session)
            return
        raise HTTPException(
            status_code=409,
            detail="현재 편집기에서는 문서 수정안을 준비할 수 없어요.",
        )

    def _template_status_for_session(session, manifest: dict[str, Any]) -> dict[str, Any]:
        if (
            is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID)
            or str(manifest.get("source_kind") or "") in {"uploaded_hwpx", "editor_exported_hwpx"}
        ):
            return {
                "session_template_version": "",
                "session_template_digest": "",
                "active_template_version": "",
                "active_template_changed": False,
                "preview_refresh_recommended": False,
                "preview_refresh_reasons": [],
            }
        session_digest = str(manifest.get("template_digest") or "")
        resolved_template_path = str(manifest.get("resolved_template_path") or "")
        preview_path = Path(str(manifest.get("preview_path") or session.preview_path))
        preview_refresh_reasons: list[str] = []
        if not session_digest:
            preview_refresh_reasons.append("missing_session_template_digest")
        if resolved_template_path and not Path(resolved_template_path).exists():
            preview_refresh_reasons.append("missing_session_template_package")
        if not preview_path.exists():
            preview_refresh_reasons.append("missing_preview_artifact")
        active_template_changed = False
        active_version = ""
        try:
            active_detail = templates.get(session.template_id)
            active_version = str(active_detail.manifest.schema_version or "")
            active_template_changed = bool(
                manifest.get("template_version")
                and active_version
                and str(manifest.get("template_version") or "") != active_version
            )
        except Exception:
            active_template_changed = False
        return {
            "session_template_version": str(manifest.get("template_version") or ""),
            "session_template_digest": session_digest,
            "active_template_version": active_version,
            "active_template_changed": active_template_changed,
            "preview_refresh_recommended": bool(preview_refresh_reasons),
            "preview_refresh_reasons": preview_refresh_reasons,
        }

    def _proxy_auth_required() -> bool:
        return _server_auth_required()

    def _require_staged_attachment_access(record: AttachmentRecord, current_user) -> None:
        record_tenant_id = str(record.tenant_id or "local_tenant")
        record_owner_user_id = str(record.owner_user_id or "")
        if record_tenant_id != current_user.tenant_id:
            raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")
        if record_owner_user_id and record_owner_user_id != current_user.user_id:
            raise HTTPException(status_code=403, detail="이 첨부 파일에 접근할 수 없어요.")
        if not record_owner_user_id and _proxy_auth_required():
            raise HTTPException(status_code=403, detail="첨부 파일 소유자를 확인하지 못했어요.")

    def _check_expected_revision(session, expected_revision: int | None) -> None:
        if expected_revision is None:
            return
        current_revision = session_revision(session)
        if int(expected_revision) != current_revision:
            raise HTTPException(
                status_code=409,
                detail=(
                    "문서가 다른 수정으로 바뀌었어요. "
                    f"현재 버전 {current_revision}을 기준으로 새로 수정안을 만들어 주세요."
                ),
            )

    def _check_expected_text(current_value: str, expected_before_text: str | None) -> None:
        if expected_before_text is None:
            return
        if current_value != expected_before_text:
            raise HTTPException(
                status_code=409,
                detail="문서가 바뀌었어요. 새 수정안을 만들어 주세요.",
            )

    def _record_audit_event(
        request: Request | _WorkflowHttpRequest,
        *,
        event_type: str,
        session_id: str = "",
        revision: int | None = None,
        job_id: str = "",
        changed_paths: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        current_user = resolve_current_user(request)
        resolved_job_id = job_id or _ACTIVE_WORKFLOW_JOB_ID.get()
        return record_document_audit_event(
            document_index_path(DEFAULT_SESSION_ROOT),
            event_type=event_type,
            actor_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            session_revision=revision,
            job_id=resolved_job_id,
            changed_paths=changed_paths or [],
            metadata=metadata or {},
        )

    def _pending_patch_dir(session, pending_patch_id: str) -> Path:
        safe_id = "".join(char for char in pending_patch_id if char.isalnum() or char in {"-", "_"}).strip("-_")
        if not safe_id:
            raise ValueError("수정안 식별자가 비어 있어요.")
        return session.session_dir / "pending_patches" / safe_id

    def _pending_patch_record_path(session, pending_patch_id: str) -> Path:
        return _pending_patch_dir(session, pending_patch_id) / "pending_patch.json"

    def _applied_patch_record_path(session, pending_patch_id: str) -> Path:
        safe_id = "".join(char for char in pending_patch_id if char.isalnum() or char in {"-", "_"}).strip("-_")
        if not safe_id:
            raise ValueError("수정안 식별자가 비어 있어요.")
        return session.session_dir / "applied_patches" / f"{safe_id}.json"

    def _write_pending_patch_record(session, pending_patch: PendingPatch, record: dict[str, Any]) -> None:
        path = _pending_patch_record_path(session, pending_patch.pending_patch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _read_pending_patch_record(session, pending_patch_id: str) -> dict[str, Any]:
        path = _pending_patch_record_path(session, pending_patch_id)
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

    def _read_active_pending_patch(session) -> PendingPatch | None:
        pending_root = session.session_dir / "pending_patches"
        if not pending_root.exists():
            return None
        record_paths = sorted(
            pending_root.glob("*/pending_patch.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for record_path in record_paths:
            pending_patch_id = record_path.parent.name
            try:
                record = _read_pending_patch_record(session, pending_patch_id)
                return PendingPatch.model_validate(record)
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                raise
            except Exception:
                continue

    def _document_markdown_view(
        session,
        *,
        payload: dict[str, Any] | None = None,
    ) -> DocumentMarkdownView | None:
        try:
            current_payload = payload if payload is not None else read_payload(session)
            return DocumentMarkdownView(
                content=payload_to_markdown(current_payload, session.template_id),
                payload_revision=session_revision(session),
                projection_version=MARKDOWN_PROJECTION_VERSION,
                template_id=session.template_id,
            )
        except Exception:
            return None

    def _discard_pending_patch(session, pending_patch_id: str) -> None:
        patch_dir = _pending_patch_dir(session, pending_patch_id)
        if patch_dir.exists():
            shutil.rmtree(patch_dir)

    def _mark_pending_patch_applied(
        session,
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

    def _pending_patch_id_from_request(request: PendingPatchApplyRequest) -> str:
        pending_patch_id = request.pending_patch_id or (
            request.pending_patch.pending_patch_id if request.pending_patch else ""
        )
        if not pending_patch_id:
            raise ValueError("적용할 수정안 식별자가 비어 있어요.")
        return pending_patch_id

    def _pending_patch_conflict_message(*, changed_paths: list[str]) -> str:
        if changed_paths:
            targets = ", ".join(changed_paths[:3])
            suffix = " 등" if len(changed_paths) > 3 else ""
            return (
                "문서가 수정안 생성 이후 바뀌었어요. "
                f"겹칠 수 있는 위치: {targets}{suffix}. 새로 수정안을 만들어 주세요."
            )
        return "문서가 수정안 생성 이후 바뀌었어요. 새로 수정안을 만들어 주세요."

    def _require_uploaded_hwpx_session(session) -> None:
        manifest = read_manifest(session)
        if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID):
            return
        if str(manifest.get("source_kind") or "") == "uploaded_hwpx":
            return
        raise HTTPException(
            status_code=400,
            detail="업로드 HWPX 문서 세션에서만 사용할 수 있는 기능이에요.",
        )

    def _uploaded_hwpx_anchor_entry(
        payload: dict[str, Any],
        *,
        anchor_json_path: str | None,
        anchor_paragraph_id: str | None,
    ) -> tuple[int, dict[str, Any], str]:
        paragraphs = payload.get("paragraphs")
        if not isinstance(paragraphs, list):
            raise ValueError("업로드 문서 문단 목록을 확인하지 못했어요.")
        normalized_path = str(anchor_json_path or "").strip()
        if normalized_path:
            tokens = parse_json_path(normalized_path)
            if (
                len(tokens) == 3
                and tokens[0] == "paragraphs"
                and isinstance(tokens[1], int)
                and tokens[2] == "text"
            ):
                index = tokens[1]
                if 0 <= index < len(paragraphs) and isinstance(paragraphs[index], dict):
                    return index, paragraphs[index], f"paragraphs[{index}].text"
            raise ValueError("문단 anchor 경로를 확인하지 못했어요.")
        normalized_paragraph_id = str(anchor_paragraph_id or "").strip()
        if normalized_paragraph_id:
            for index, entry in enumerate(paragraphs):
                if not isinstance(entry, dict):
                    continue
                anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
                if str(anchor.get("paragraph_id") or "") == normalized_paragraph_id:
                    return index, entry, f"paragraphs[{index}].text"
        raise ValueError("수정할 문단 anchor를 지정해 주세요.")

    def _uploaded_hwpx_style_source_paragraph_id(
        payload: dict[str, Any],
        *,
        anchor_index: int,
        position: str,
        explicit_json_path: str | None,
        explicit_paragraph_id: str | None,
    ) -> str:
        if explicit_json_path or explicit_paragraph_id:
            _index, entry, _path = _uploaded_hwpx_anchor_entry(
                payload,
                anchor_json_path=explicit_json_path,
                anchor_paragraph_id=explicit_paragraph_id,
            )
            paragraph_id = _uploaded_hwpx_entry_paragraph_id(entry)
            if paragraph_id:
                return paragraph_id
        paragraphs = payload.get("paragraphs")
        if not isinstance(paragraphs, list):
            return ""
        anchor_entry = paragraphs[anchor_index] if 0 <= anchor_index < len(paragraphs) else {}
        anchor_role = _uploaded_hwpx_entry_role(anchor_entry)
        search_range = (
            range(anchor_index + 1, len(paragraphs))
            if position == "after"
            else range(anchor_index - 1, -1, -1)
        )
        if anchor_role == "heading":
            for candidate_index in search_range:
                candidate = paragraphs[candidate_index]
                if not isinstance(candidate, dict):
                    continue
                if _uploaded_hwpx_entry_container(candidate) != "body":
                    continue
                if _uploaded_hwpx_entry_role(candidate) in {"body", "list"}:
                    paragraph_id = _uploaded_hwpx_entry_paragraph_id(candidate)
                    if paragraph_id:
                        return paragraph_id
        return _uploaded_hwpx_entry_paragraph_id(anchor_entry)

    def _uploaded_hwpx_entry_paragraph_id(entry: Any) -> str:
        if not isinstance(entry, dict):
            return ""
        anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
        return str(anchor.get("paragraph_id") or "").strip()

    def _uploaded_hwpx_entry_role(entry: Any) -> str:
        if not isinstance(entry, dict):
            return ""
        anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
        return str(anchor.get("role") or "").strip()

    def _uploaded_hwpx_entry_container(entry: Any) -> str:
        if not isinstance(entry, dict):
            return ""
        anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
        return str(anchor.get("container") or "").strip()

    @app.get(
        "/api/press-release/references/{sample_id}",
        response_model=PressReleaseReferenceDetailResponse,
    )
    def get_press_release_reference_detail(
        sample_id: str,
    ) -> PressReleaseReferenceDetailResponse:
        try:
            return PressReleaseReferenceDetailResponse.model_validate(
                load_press_release_reference_detail(sample_id)
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/settings/embeddings", response_model=EmbeddingSettingsResponse)
    def get_embedding_settings(http_request: Request) -> EmbeddingSettingsResponse:
        _require_admin_user(http_request)
        current_user = resolve_current_user(http_request)
        return EmbeddingSettingsResponse.model_validate(
            _embedding_settings_payload(current_user=current_user)
        )

    @app.post(
        "/api/settings/embeddings/{dataset}/rebuild",
        response_model=WorkflowJobCreateResponse,
    )
    def rebuild_embedding_dataset(
        dataset: str,
        http_request: Request,
    ) -> WorkflowJobCreateResponse:
        _require_admin_user(http_request)
        current_user = resolve_current_user(http_request)
        normalized_dataset = _embedding_dataset_key(dataset)
        if normalized_dataset == "press-release":
            job = _enqueue_press_release_index_job(
                reason="admin_manual",
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
        elif normalized_dataset == "speech-material":
            job = _enqueue_speech_material_index_job(
                reason="admin_manual",
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
        elif normalized_dataset == "major-work":
            job = _enqueue_major_work_index_job(
                current_user=current_user,
                reason="admin_manual",
            )
        else:
            raise HTTPException(status_code=404, detail="관리할 임베딩 자료를 찾지 못했어요.")
        return workflow_job_create_response(job, db_path=_workflow_db_path())

    @app.get("/api/settings/render", response_model=RenderSettingsResponse)
    def get_render_settings(request: Request) -> RenderSettingsResponse:
        current_user = resolve_current_user(request)
        return RenderSettingsResponse(settings=load_render_settings(user_id=current_user.user_id))

    @app.put("/api/settings/render", response_model=RenderSettingsResponse)
    def put_render_settings(
        request: RenderSettingsRequest,
        http_request: Request,
    ) -> RenderSettingsResponse:
        current_user = resolve_current_user(http_request)
        try:
            settings = save_render_settings(request.settings, user_id=current_user.user_id)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_audit_event(http_request, event_type="settings_update", metadata={"scope": "render"})
        return RenderSettingsResponse(settings=settings)

    @app.get("/api/settings/document", response_model=UserDocumentSettingsResponse)
    def get_user_document_settings(request: Request) -> UserDocumentSettingsResponse:
        current_user = resolve_current_user(request)
        settings = load_user_document_settings(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
        )
        detected_department_name = effective_department_name(
            {},
            current_user=current_user,
        )
        return UserDocumentSettingsResponse(
            settings=settings,
            detected_department_name=detected_department_name,
            effective_department_name=effective_department_name(
                settings,
                current_user=current_user,
            ),
        )

    @app.put("/api/settings/document", response_model=UserDocumentSettingsResponse)
    def put_user_document_settings(
        request: UserDocumentSettingsRequest,
        http_request: Request,
    ) -> UserDocumentSettingsResponse:
        current_user = resolve_current_user(http_request)
        try:
            settings = save_user_document_settings(
                request.settings,
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_audit_event(
            http_request,
            event_type="settings_update",
            metadata={"scope": "document"},
        )
        detected_department_name = effective_department_name(
            {},
            current_user=current_user,
        )
        return UserDocumentSettingsResponse(
            settings=settings,
            detected_department_name=detected_department_name,
            effective_department_name=effective_department_name(
                settings,
                current_user=current_user,
            ),
        )

    @app.get("/api/settings/prompts", response_model=UserTemplatePromptSettingsResponse)
    def get_user_template_prompt_settings(
        http_request: Request,
    ) -> UserTemplatePromptSettingsResponse:
        current_user = resolve_current_user(http_request)
        try:
            active_templates = templates.list(include_archived=False)
            return UserTemplatePromptSettingsResponse(
                prompts=template_prompt_settings_items(
                    active_templates,
                    user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                )
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/settings/prompts", response_model=UserTemplatePromptSettingsResponse)
    def put_user_template_prompt_settings(
        request: UserTemplatePromptSettingsRequest,
        http_request: Request,
    ) -> UserTemplatePromptSettingsResponse:
        current_user = resolve_current_user(http_request)
        try:
            active_templates = templates.list(include_archived=False)
            active_template_ids = {
                canonical_template_id(summary.template_id)
                for summary in active_templates
            }
            prompt_payload = {
                template_id: prompt
                for template_id, prompt in request.prompts.items()
                if canonical_template_id(template_id) in active_template_ids
            }
            save_user_template_prompt_overrides(
                prompt_payload,
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
            _record_audit_event(
                http_request,
                event_type="settings_update",
                metadata={"scope": "template_prompts"},
            )
            return UserTemplatePromptSettingsResponse(
                prompts=template_prompt_settings_items(
                    active_templates,
                    user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                )
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/settings/models", response_model=ModelSettingsResponse)
    def get_models_settings(http_request: Request) -> ModelSettingsResponse:
        current_user = resolve_current_user(http_request)
        return ModelSettingsResponse.model_validate(
            get_model_settings(
                document_index_path(DEFAULT_SESSION_ROOT),
                owner_user_id=current_user.user_id if _proxy_auth_required() else "",
                tenant_id=current_user.tenant_id,
            )
        )

    @app.put("/api/settings/models", response_model=ModelSettingsResponse)
    def put_model_settings(
        request: ModelSettingsRequest,
        http_request: Request,
    ) -> ModelSettingsResponse:
        current_user = resolve_current_user(http_request)
        is_admin = _is_admin_user(http_request)
        try:
            settings = save_model_settings(
                document_index_path(DEFAULT_SESSION_ROOT),
                request.model_dump(mode="json"),
                owner_user_id="" if is_admin else current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_audit_event(
            http_request,
            event_type="settings_update",
            metadata={"scope": "models", "is_global": is_admin},
        )
        return ModelSettingsResponse.model_validate(settings)

    @app.post(
        "/api/settings/models/connection/check",
        response_model=ModelConnectionCheckResponse,
    )
    def check_model_connection(
        request: ModelConnectionCheckRequest,
        http_request: Request,
    ) -> ModelConnectionCheckResponse:
        _require_admin_user(http_request)
        try:
            resolved_base_url = _check_model_connection(request)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    "모델 연결을 확인하지 못했어요. "
                    "연결 주소, 모델 이름, API 키 환경변수를 확인해 주세요. "
                    f"({exc})"
                ),
            ) from exc
        return ModelConnectionCheckResponse(
            ok=True,
            provider=request.provider,
            model=request.model,
            base_url=resolved_base_url,
            message=_model_connection_success_message(request.test_kind),
        )

    @app.get("/api/templates", response_model=list[TemplateSummary])
    def list_templates(
        request: Request,
        include_archived: bool = True,
        include_service: bool = False,
    ) -> list[TemplateSummary]:
        if include_service:
            _require_admin_user(request)
        try:
            return [
                _template_summary(summary)
                for summary in templates.list(
                    include_archived=include_archived,
                    include_service=include_service,
                )
            ]
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/templates/{template_id}", response_model=TemplateDetail)
    def get_template(template_id: str) -> TemplateDetail:
        try:
            return _template_detail(templates.get(canonical_template_id(template_id)))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/templates/{template_id}/example-preview",
        response_model=PreviewDocument,
    )
    def preview_registered_template_example(
        template_id: str,
        request: TemplateExamplePreviewRequest,
        http_request: Request,
    ) -> PreviewDocument:
        try:
            detail = templates.get(canonical_template_id(template_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            payload = _template_example_preview_payload(detail, request.payload)
            return _build_template_example_preview(
                detail=detail,
                payload=payload,
                render_options=_render_options_for_request(http_request),
                temp_prefix=f"hwp-pretext-template-example-{detail.summary.template_id}-",
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/templates/{template_id}/example-hwpx")
    def get_registered_template_example_hwpx(
        template_id: str,
        http_request: Request,
    ) -> Response:
        try:
            detail = templates.get(canonical_template_id(template_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            payload = _template_example_preview_payload(detail, None)
            content = _build_template_example_hwpx(
                detail=detail,
                payload=payload,
                render_options=_render_options_for_request(http_request),
                temp_prefix=f"hwp-pretext-template-example-hwpx-{detail.summary.template_id}-",
            )
            return Response(
                content=content,
                media_type="application/vnd.hancom.hwpx",
                headers={"Cache-Control": "no-store"},
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/templates/stage", response_model=TemplateStageResponse)
    async def stage_template(
        request: Request,
        filename: str | None = Query(default=None),
    ) -> TemplateStageResponse:
        _require_admin_user(request)
        source_filename = (
            filename or request.headers.get("x-template-filename") or "template_raw.hwpx"
        )
        try:
            content = await _bounded_upload_body(
                request,
                max_bytes=MAX_TEMPLATE_UPLOAD_SIZE_BYTES,
                label="HWPX 양식 파일",
            )
            stage = templates.stage(source_filename=source_filename, content=content)
            return _template_stage(stage)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/templates/stage/{stage_id}/extract", response_model=TemplateStageResponse)
    def extract_template(
        stage_id: str,
        request: Request,
        template_id: str | None = Query(default=None),
        template_name: str | None = Query(default=None),
    ) -> TemplateStageResponse:
        _require_admin_user(request)
        try:
            stage = templates.extract(
                stage_id=stage_id,
                template_id=canonical_template_id(template_id) if template_id else None,
                template_name=template_name,
            )
            detail = templates.get_staged_detail(stage_id=stage.stage_id)
        except FileNotFoundError:
            detail = None
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _template_stage(stage, detail=detail)

    @app.post(
        "/api/templates/stage/{stage_id}/schema-draft",
        response_model=TemplateSchemaDraftResponse,
    )
    def generate_template_schema_draft(
        stage_id: str,
        request: TemplateSchemaDraftRequest,
        http_request: Request,
    ) -> TemplateSchemaDraftResponse:
        _require_admin_user(http_request)
        try:
            detail = templates.get_staged_detail(stage_id=stage_id)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=409,
                detail="먼저 스키마 로드를 완료해 주세요.",
            ) from exc
        try:
            current_user = resolve_current_user(http_request)
            provider = resolved_template_schema_provider or LLMProvider(
                resolve_model_profile(
                    document_index_path(DEFAULT_SESSION_ROOT),
                    detail.summary.template_id,
                    owner_user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                )
            )
            draft = generate_template_schema_assistant_draft(
                provider,
                detail,
                style_prompt=request.style_prompt,
            )
            return _template_schema_draft(detail, draft, provider=provider)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/templates/stage/{stage_id}/example-preview",
        response_model=PreviewDocument,
    )
    def preview_template_example(
        stage_id: str,
        request: TemplateExamplePreviewRequest,
        http_request: Request,
    ) -> PreviewDocument:
        _require_admin_user(http_request)
        try:
            detail = templates.get_staged_detail(stage_id=stage_id)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=409,
                detail="먼저 스키마 로드를 완료해 주세요.",
            ) from exc
        try:
            return _build_template_example_preview(
                detail=detail,
                payload=request.payload,
                render_options=_render_options_for_request(http_request),
                temp_prefix=f"hwp-pretext-template-example-{stage_id}-",
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _start_template_publish_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            stage_id = str(payload.get("stage_id") or "")
            template_id = canonical_template_id(str(payload.get("template_id") or "")) or None
            template_name = str(payload.get("template_name") or "")
            owner_user_id = str(payload.get("owner_user_id") or "")
            tenant_id = str(payload.get("tenant_id") or "")
            sample_payload = payload.get("sample_payload")
            style_prompt = str(payload.get("style_prompt") or "")
            schema_draft_payload = payload.get("schema_draft")
            schema_draft = (
                TemplateSchemaOverrideRequest.model_validate(schema_draft_payload)
                if isinstance(schema_draft_payload, dict)
                else None
            )
            context.heartbeat(
                progress={
                    "stage": "publishing",
                    "message": "템플릿을 발행하고 있어요.",
                }
            )
            result = templates.apply(
                stage_id=stage_id,
                template_id=template_id,
                template_name=template_name,
            )
            resolved_template_id = result.template_id
            if schema_draft is not None:
                detail = templates.update_content_schema(
                    template_id=resolved_template_id,
                    content_schema=_merge_template_schema_overrides(result.detail.content_schema, schema_draft),
                )
                result = replace(result, detail=detail)
            if isinstance(sample_payload, dict):
                detail = templates.update_sample(template_id=resolved_template_id, payload=sample_payload)
                result = replace(result, detail=detail)
            if style_prompt.strip():
                save_user_template_prompt_overrides(
                    {resolved_template_id: style_prompt},
                    user_id=owner_user_id,
                    tenant_id=tenant_id,
                )
            response = _template_apply_result(result).model_dump(mode="json")
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result=response,
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    @app.post(
        "/api/templates/stage/{stage_id}/apply/job",
        response_model=WorkflowJobCreateResponse,
    )
    def enqueue_template_publish_job(
        stage_id: str,
        request: TemplateApplyRequest,
        http_request: Request,
    ) -> WorkflowJobCreateResponse:
        _require_admin_user(http_request)
        current_user = resolve_current_user(http_request)
        template_id = canonical_template_id(request.template_id) if request.template_id else None
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="template_publish",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            idempotency_key=_workflow_idempotency_key(request, http_request),
            payload={
                "stage_id": stage_id,
                "template_id": template_id,
                "template_name": request.template_name,
                "sample_payload": request.sample_payload,
                "style_prompt": request.style_prompt,
                "schema_draft": request.schema_draft.model_dump(mode="json") if request.schema_draft else None,
                "owner_user_id": current_user.user_id,
                "tenant_id": current_user.tenant_id,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_template_publish_job(job.job_id)
        return workflow_job_create_response(job, db_path=_workflow_db_path())

    @app.post("/api/templates/stage/{stage_id}/apply", response_model=TemplateApplyResponse)
    def apply_template(
        stage_id: str,
        request: TemplateApplyRequest,
        http_request: Request,
    ) -> TemplateApplyResponse:
        if _proxy_auth_required():
            raise HTTPException(
                status_code=409,
                detail="템플릿 발행은 관리자 작업으로 실행해 주세요.",
            )
        try:
            _require_admin_user(http_request)
            current_user = resolve_current_user(http_request)
            template_id = canonical_template_id(request.template_id) if request.template_id else None
            result = templates.apply(
                stage_id=stage_id,
                template_id=template_id,
                template_name=request.template_name,
            )
            resolved_template_id = result.template_id
            if request.schema_draft is not None:
                detail = templates.update_content_schema(
                    template_id=resolved_template_id,
                    content_schema=_merge_template_schema_overrides(result.detail.content_schema, request.schema_draft),
                )
                result = replace(result, detail=detail)
            if isinstance(request.sample_payload, dict):
                detail = templates.update_sample(template_id=resolved_template_id, payload=request.sample_payload)
                result = replace(result, detail=detail)
            if request.style_prompt.strip():
                save_user_template_prompt_overrides(
                    {resolved_template_id: request.style_prompt},
                    user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                )
            return _template_apply_result(result)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/templates/{template_id}/sample-payload", response_model=TemplateDetail)
    def update_template_sample(
        template_id: str,
        request: TemplateSamplePayloadRequest,
        http_request: Request,
    ) -> TemplateDetail:
        _require_admin_user(http_request)
        try:
            return _template_detail(
                templates.update_sample(
                    template_id=canonical_template_id(template_id),
                    payload=request.payload,
                )
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/templates/{template_id}", response_model=dict[str, Any])
    def delete_template(template_id: str, request: Request) -> dict[str, Any]:
        _require_admin_user(request)
        canonical_id = canonical_template_id(template_id)
        try:
            archived_path = templates.soft_delete(template_id=canonical_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "template_id": canonical_id,
            "status": "archived",
            "archived_path": str(archived_path),
            "warnings": [f"템플릿을 보관했어요: {archived_path}"],
        }

    @app.post("/api/attachments/stage", response_model=AttachmentResponse)
    async def stage_source_attachment(
        request: Request,
        filename: str | None = Query(default=None),
    ) -> AttachmentResponse:
        source_filename = filename or request.headers.get("x-attachment-filename") or "attachment"
        try:
            current_user = resolve_current_user(request)
            content = await _bounded_upload_body(
                request,
                max_bytes=MAX_EDITOR_UPLOAD_SIZE_BYTES,
                label="첨부 파일",
            )
            _ensure_attachment_aggregate_quota(
                current_user=current_user,
                incoming_size_bytes=len(content),
            )
            record = stage_attachment(
                staging_root=attachment_staging_root,
                filename=source_filename,
                content=content,
                content_type=request.headers.get("content-type"),
                extract_immediately=False,
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
            job = _enqueue_attachment_extract_job(
                current_user=current_user,
                attachment_root=attachment_staging_root,
                attachment_id=record.attachment_id,
            )
            return _attachment_response(
                record,
                job_id=job.job_id,
                status_url=f"/api/attachments/stage/{record.attachment_id}",
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/attachments/stage/{attachment_id}", response_model=AttachmentResponse)
    def get_staged_source_attachment(
        attachment_id: str,
        request: Request,
    ) -> AttachmentResponse:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
            _require_staged_attachment_access(record, resolve_current_user(request))
            return _attachment_response(record)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/attachments/stage/{attachment_id}/content")
    def get_staged_source_attachment_content(
        attachment_id: str,
        request: Request,
    ) -> Response:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
            _require_staged_attachment_access(record, resolve_current_user(request))
            return _image_attachment_content_response(record)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/attachments/stage/{attachment_id}/extracted-text",
        response_model=AttachmentExtractedTextResponse,
    )
    def get_staged_source_attachment_extracted_text(
        attachment_id: str,
        request: Request,
    ) -> AttachmentExtractedTextResponse:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
            _require_staged_attachment_access(record, resolve_current_user(request))
            if record.extract_status != "ready":
                return AttachmentExtractedTextResponse(
                    attachment_id=record.attachment_id,
                    status=record.extract_status,
                )
            text, original_char_count, is_truncated = bounded_attachment_text(record)
            return AttachmentExtractedTextResponse(
                attachment_id=record.attachment_id,
                status=record.extract_status,
                text=text,
                original_char_count=original_char_count,
                is_truncated=is_truncated,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/api/assistant/uploaded-hwpx/session",
        response_model=UploadedHwpxSessionResponse,
    )
    async def create_assistant_uploaded_hwpx_session(
        request: Request,
        filename: str | None = Query(default=None),
    ) -> UploadedHwpxSessionResponse:
        import_job = None
        import_worker_id = ""
        source_filename = (
            filename
            or request.headers.get("x-hwpx-filename")
            or request.headers.get("x-attachment-filename")
            or "uploaded.hwpx"
        )
        if not source_filename.lower().endswith(".hwpx"):
            raise HTTPException(
                status_code=400,
                detail="HWPX 파일만 문서 세션으로 열 수 있어요.",
            )
        try:
            current_user = resolve_current_user(request)
            cleanup_service_owner = _authorized_cleanup_service_owner(request)
            content = await _bounded_upload_body(
                request,
                max_bytes=MAX_UPLOADED_HWPX_SIZE_BYTES,
                label="HWPX 파일",
            )
            idempotency_key = str(
                request.headers.get("x-idempotency-key")
                or request.headers.get("idempotency-key")
                or ""
            ).strip()
            request_sha256 = hashlib.sha256(
                source_filename.encode("utf-8") + b"\0" + content
            ).hexdigest()
            if idempotency_key:
                import_job = create_workflow_job(
                    _workflow_db_path(),
                    job_type="assistant_uploaded_hwpx_import",
                    owner_user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                    idempotency_key=idempotency_key[:160],
                    payload={
                        "request_sha256": request_sha256,
                        "source_filename": source_filename,
                    },
                    max_attempts=3,
                    expires_at=(datetime.now(UTC) + timedelta(hours=24)).isoformat(),
                )
                stored_sha256 = str((import_job.payload or {}).get("request_sha256") or "")
                if stored_sha256 != request_sha256:
                    raise HTTPException(
                        status_code=409,
                        detail="같은 작업 식별자로 다른 HWPX 파일을 열 수 없어요.",
                    )
                if import_job.status == "succeeded":
                    return _uploaded_hwpx_import_response(
                        request,
                        str((import_job.result or {}).get("session_id") or ""),
                    )
                if import_job.status in {"failed", "cancelled", "expired"}:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "이 HWPX 열기 작업은 완료되지 않았어요. "
                            "새 작업 식별자로 다시 시도해 주세요."
                        ),
                    )
                import_worker_id = f"uploaded-import-{uuid.uuid4().hex[:12]}"
                claimed = claim_workflow_job(
                    _workflow_db_path(),
                    import_job.job_id,
                    worker_id=import_worker_id,
                )
                if claimed is None:
                    current_job = get_workflow_job(_workflow_db_path(), import_job.job_id)
                    if current_job is not None and current_job.status == "succeeded":
                        return _uploaded_hwpx_import_response(
                            request,
                            str((current_job.result or {}).get("session_id") or ""),
                        )
                    raise HTTPException(
                        status_code=409,
                        detail="같은 HWPX 파일을 여는 중이에요. 잠시 후 다시 시도해 주세요.",
                    )
            _ensure_attachment_aggregate_quota(
                current_user=current_user,
                incoming_size_bytes=len(content),
            )
            session, preview, structure = create_uploaded_hwpx_session(
                content=content,
                source_filename=source_filename,
                session_root=DEFAULT_SESSION_ROOT,
                current_user=current_user,
            )
            metadata = {
                "generation_mode": "uploaded_hwpx",
                "source_filename": source_filename,
                "paragraph_count": int(structure.get("paragraph_count") or 0),
                "table_count": int(structure.get("table_count") or 0),
            }
            if cleanup_service_owner:
                metadata["cleanup_service_owner"] = cleanup_service_owner
            update_session_generation_metadata(session, metadata)
            _record_audit_event(
                request,
                event_type="import",
                session_id=session.session_id,
                revision=session_revision(session),
                metadata={
                    "source_kind": "uploaded_hwpx",
                    "source_filename": source_filename,
                },
            )
            response = UploadedHwpxSessionResponse(
                session_id=session.session_id,
                template_id=session.template_id,
                preview=preview,
                revision=session_revision(session),
                structure=structure,
                warnings=[*structure.get("warnings", []), *preview.warnings],
                generation_metadata=_public_generation_metadata(metadata),
            )
            if import_job is not None:
                finished = finish_workflow_job(
                    _workflow_db_path(),
                    import_job.job_id,
                    worker_id=import_worker_id,
                    status="succeeded",
                    result={"session_id": session.session_id},
                )
                if finished is None or finished.status != "succeeded":
                    raise RuntimeError("HWPX 열기 작업 결과를 저장하지 못했어요.")
            return response
        except HTTPException:
            raise
        except Exception as exc:
            if import_job is not None and import_worker_id:
                finish_workflow_job(
                    _workflow_db_path(),
                    import_job.job_id,
                    worker_id=import_worker_id,
                    status="failed",
                    error={
                        "code": exc.__class__.__name__,
                        "message": "HWPX 파일을 열지 못했어요.",
                    },
                )
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _uploaded_hwpx_import_response(
        request: Request,
        session_id: str,
    ) -> UploadedHwpxSessionResponse:
        if not session_id:
            raise HTTPException(status_code=409, detail="HWPX 문서 세션을 확인하지 못했어요.")
        try:
            session = load_session(session_id, session_root=DEFAULT_SESSION_ROOT)
            _require_session_access(session, resolve_current_user(request), action="read")
            _require_uploaded_hwpx_session(session)
            manifest = read_manifest(session)
            preview = read_preview(session)
            structure = uploaded_hwpx_structure_summary(
                read_payload(session),
                warnings=[str(item) for item in manifest.get("warnings") or []],
            )
            metadata = dict(manifest.get("generation_metadata") or {})
            return UploadedHwpxSessionResponse(
                session_id=session.session_id,
                template_id=session.template_id,
                preview=preview,
                revision=session_revision(session),
                structure=structure,
                warnings=[*structure.get("warnings", []), *preview.warnings],
                generation_metadata=_public_generation_metadata(metadata),
            )
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=409,
                detail="이전에 연 HWPX 문서를 찾지 못했어요. 새 작업 식별자로 다시 시도해 주세요.",
            ) from exc

    @app.post(
        "/api/speech-material/event-brief/extract",
        response_model=SpeechMaterialEventBriefExtractResponse,
    )
    def extract_speech_material_event_brief_endpoint(
        request: SpeechMaterialEventBriefExtractRequest,
        http_request: Request,
    ) -> SpeechMaterialEventBriefExtractResponse:
        _raise_if_template_blocked(SPEECH_MATERIAL_TEMPLATE_ID)
        try:
            if len(request.attachment_ids) > MAX_ATTACHMENT_COUNT:
                raise ValueError(f"첨부 파일은 한 번에 {MAX_ATTACHMENT_COUNT}개까지 추가할 수 있어요.")
            _ensure_staged_attachments_ready(
                attachment_staging_root=attachment_staging_root,
                attachment_ids=request.attachment_ids,
                current_user=resolve_current_user(http_request),
            )
            source_text = "\n\n".join(
                part
                for part in [
                    request.source_text or "",
                    _staged_attachment_text(
                        attachment_staging_root=attachment_staging_root,
                        attachment_ids=request.attachment_ids,
                    ),
                ]
                if part.strip()
            )
            if not source_text.strip():
                raise ValueError("참고자료에서 읽을 수 있는 텍스트를 찾지 못했어요.")
            brief = extract_speech_material_event_brief(
                provider=_speech_material_event_brief_provider(),
                source_text=source_text,
                current_context=request.current_context,
            )
            status = "needs_review" if brief.missing_fields or brief.warnings else "completed"
            return SpeechMaterialEventBriefExtractResponse(
                status=status,
                brief=brief.model_dump(mode="json"),
                warnings=list(brief.warnings),
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/major-work/context", response_model=MajorWorkContextResponse)
    def get_major_work_context(request: Request) -> MajorWorkContextResponse:
        _raise_if_template_blocked(MAJOR_WORK_TEMPLATE_ID)
        current_user = resolve_current_user(request)
        try:
            context = build_major_work_context(
                session_root=DEFAULT_SESSION_ROOT,
                embedding_provider=None,
                embedding_model=_major_work_embedding_model(),
                db_path=document_index_path(DEFAULT_SESSION_ROOT),
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                department=current_user.department,
                team=current_user.team,
                allow_inline_index=False,
            )
            if context.get("rag_status") in {"missing", "stale"}:
                _enqueue_major_work_index_job(
                    current_user=current_user,
                    reason=f"context_{context.get('rag_status')}",
                )
            return MajorWorkContextResponse.model_validate(context)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/major-work/draft", response_model=MajorWorkDraftResponse)
    def post_major_work_draft(request: MajorWorkDraftRequest, http_request: Request) -> MajorWorkDraftResponse:
        _raise_if_template_blocked(MAJOR_WORK_TEMPLATE_ID)
        current_user = resolve_current_user(http_request)
        provider = None
        try:
            _validate_user_text_length("업무 메모", request.memo)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        payload = request.model_dump(mode="json")
        if not payload.get("department"):
            payload["department"] = current_user.department
        if not payload.get("team"):
            payload["team"] = current_user.team
        if request.live_llm:
            try:
                provider = LLMProvider(
                    resolve_model_profile(
                        document_index_path(DEFAULT_SESSION_ROOT),
                        MAJOR_WORK_TEMPLATE_ID,
                        owner_user_id=current_user.user_id if _proxy_auth_required() else "",
                        tenant_id=current_user.tenant_id,
                    )
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                detail=(
                    "AI 양식 맞춤을 연결하지 못했어요. "
                    "모델 설정을 확인한 뒤 다시 시도해 주세요."
                ),
                ) from exc
        try:
            return MajorWorkDraftResponse.model_validate(
                build_major_work_draft(
                    payload,
                    session_root=DEFAULT_SESSION_ROOT,
                    llm_provider=provider,
                    template_style_flow_prompt=effective_user_template_prompt(
                        MAJOR_WORK_TEMPLATE_ID,
                        user_id=current_user.user_id,
                        tenant_id=current_user.tenant_id,
                    ),
                    embedding_provider=_major_work_embedding_provider(),
                    embedding_model=_major_work_embedding_model(),
                    db_path=document_index_path(DEFAULT_SESSION_ROOT),
                    user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                    department=current_user.department,
                    team=current_user.team,
                    allow_inline_index=False,
                )
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _generate_document_response(
        request: GenerateDocumentRequest,
        http_request: Request,
        *,
        progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
        model_profile_snapshot: ModelProfile | None = None,
        template_snapshot: dict[str, str] | None = None,
        input_safety_receipt: dict[str, Any] | None = None,
        require_input_safety_receipt: bool = False,
        stream_markdown: bool = False,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> GenerateDocumentResponse:
        ops_started_at = ops_log_started_at()
        ops_current_user = None
        ops_model = ""
        ops_endpoint_kind = "document_generate_live_stream" if stream_markdown else "document_generate"
        request = request.model_copy(
            update={"template_id": canonical_template_id(request.template_id)}
        )
        _raise_if_template_blocked(request.template_id)
        service_owner = _require_service_template_access(
            request.template_id,
            http_request,
        )
        warnings: list[str] = []
        run_id: int | None = None
        current_user = resolve_current_user(http_request)
        ops_current_user = current_user
        model_profile = model_profile_snapshot or resolve_model_profile(
            document_index_path(DEFAULT_SESSION_ROOT),
            request.template_id,
            owner_user_id=current_user.user_id if _proxy_auth_required() else "",
            tenant_id=current_user.tenant_id,
        )
        ops_model = model_profile.model
        template_style_flow_prompt = effective_user_template_prompt(
            request.template_id,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
        )
        template_snapshot = template_snapshot or template_snapshot_for_template(request.template_id)
        temp_scope_token = _begin_transient_attachment_temp_scope()
        temp_scope_released = False
        try:
            _emit_generation_progress(
                progress_callback,
                "started",
                "문서 만들기를 시작했어요.",
            )
            _validate_generate_request_limits(request)
            _ensure_staged_attachments_ready(
                attachment_staging_root=attachment_staging_root,
                attachment_ids=request.attachment_ids,
                current_user=current_user,
            )
            attachment_text = _staged_attachment_text(
                attachment_staging_root=attachment_staging_root,
                attachment_ids=request.attachment_ids,
            )
            canonical_safety_input = _generate_document_request_safety_input(
                request,
                attachment_text=attachment_text,
            )
            if input_safety_receipt is not None or require_input_safety_receipt:
                verify_report_generation_input_receipt(
                    canonical_safety_input,
                    input_safety_receipt,
                )
                if request.payload is not None:
                    validate_report_generation_output(request.payload)
            else:
                _validate_generate_document_request_safety(
                    request,
                    attachment_text=attachment_text,
                )
            run_id = create_generation_run(
                document_index_path(DEFAULT_SESSION_ROOT),
                template_id=request.template_id,
                source_text="",
                attachment_ids=list(request.attachment_ids),
                model_profile=model_profile,
                generation_mode=(
                    request.generation_mode
                    if is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID)
                    else "speech-material"
                    if is_template_id(request.template_id, SPEECH_MATERIAL_TEMPLATE_ID)
                    else "general-report-ai"
                    if (
                        request.live_llm
                        and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
                    )
                    else "template"
                ),
            )
            image_analysis_started = _analyze_general_report_images_for_request(
                request,
                attachment_staging_root=attachment_staging_root,
                progress_callback=progress_callback,
                cancel_checker=cancel_checker,
            )
            _emit_general_report_image_analysis_progress(
                generation_request=request,
                attachment_staging_root=attachment_staging_root,
                queue_event=progress_callback,
                emit_started=not image_analysis_started,
            )
            _emit_generation_progress(
                progress_callback,
                "generating",
                _generation_progress_message_for_request(request),
            )
            document_settings = load_user_document_settings(
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
            payload = _generation_payload_for_request(
                request,
                attachment_staging_root=attachment_staging_root,
                model_profile=model_profile,
                template_style_flow_prompt=template_style_flow_prompt,
                document_settings=document_settings,
                template_repository=templates,
                current_user=current_user,
                progress_callback=progress_callback,
                stream_markdown=stream_markdown,
                cancel_checker=cancel_checker,
            )
            if cancel_checker is not None and cancel_checker():
                raise GenerationCancelledError("문서 작성을 중단했어요.")
            payload = apply_user_metadata_defaults(
                payload,
                user_department=effective_department_name(
                    document_settings,
                    request_department=request.user_department,
                    current_user=current_user,
                ),
                written_date=request.written_date,
                force_written_date=is_template_id(
                    request.template_id,
                    GENERAL_REPORT_TEMPLATE_ID,
                )
                or is_template_id(
                    request.template_id,
                    SPEECH_MATERIAL_TEMPLATE_ID,
                ),
            )
            if (
                request.source_text
                and request.payload is None
                and not is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID)
            ):
                if is_region_police_template_id(request.template_id):
                    warnings.append("112 종결내용을 원페이지 초안에 반영했어요.")
                elif request.live_llm and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID):
                    warnings.append("작성 지시사항과 참고 자료를 일반보고 초안에 반영했어요.")
                else:
                    warnings.append("작성 지시사항을 문서 본문으로 반영했어요.")
            if (
                request.region_police_context_text
                and request.payload is None
                and is_region_police_template_id(request.template_id)
            ):
                warnings.append("상황 설명 메모를 시간 흐름에 맞춰 정리했어요.")
            if request.live_llm and is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID):
                press_release_metadata = payload.get("_press_release_generation", {})
                generation_mode = str(
                    press_release_metadata.get("generation_mode") or request.generation_mode
                )
                warnings.append(
                    f"{model_profile.label}({model_profile.model})로 "
                    f"보도자료 초안을 생성했어요. 생성 방식: {generation_mode}"
                )
                warnings.extend(str(item) for item in press_release_metadata.get("warnings", []))
                date_normalization = press_release_metadata.get("date_normalization")
                if isinstance(date_normalization, dict):
                    warnings.extend(
                        str(item)
                        for item in date_normalization.get("warnings", [])
                        if str(item).strip()
                    )
            elif is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID):
                press_release_metadata = payload.get("_press_release_generation", {})
                warnings.extend(str(item) for item in press_release_metadata.get("warnings", []))
                date_normalization = press_release_metadata.get("date_normalization")
                if isinstance(date_normalization, dict):
                    warnings.extend(
                        str(item)
                        for item in date_normalization.get("warnings", [])
                        if str(item).strip()
                    )
            elif is_template_id(request.template_id, SPEECH_MATERIAL_TEMPLATE_ID):
                speech_generation = payload.get("_speech_material_generation", {})
                if request.live_llm:
                    warnings.append(
                        f"{model_profile.label}({model_profile.model})로 말씀자료 초안을 생성했어요."
                    )
                warnings.extend(str(item) for item in speech_generation.get("warnings", []))
            elif request.live_llm and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID):
                warnings.append(
                    f"{model_profile.label}({model_profile.model})로 일반보고 초안을 생성했어요."
                )
            elif request.live_llm:
                custom_generation = payload.get("_custom_template_generation", {})
                if custom_generation:
                    warnings.append(
                        f"{model_profile.label}({model_profile.model})로 선택한 양식에 맞춰 초안을 생성했어요."
                    )
                    warnings.extend(str(item) for item in custom_generation.get("warnings", []))
            validate_report_generation_output(payload)
            session, preview = create_session(
                template_id=request.template_id,
                payload=payload,
                render_options=_render_options_for_request(http_request),
                template_dir=_template_dir_from_snapshot(template_snapshot),
                template_snapshot=template_snapshot,
                current_user=current_user,
                progress_callback=lambda event: _emit_generation_progress(
                    progress_callback,
                    event,
                    _GENERATION_PROGRESS_MESSAGES[event],
                ),
            )
            metadata = {
                "generation_run_id": run_id,
                "model_profile_id": model_profile.profile_id,
                "model_provider": model_profile.provider,
                "model_name": model_profile.model,
                "generation_mode": (
                    str(
                        payload.get("_press_release_generation", {}).get("generation_mode")
                        or "dynamic"
                    )
                    if is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID)
                    else "speech-material"
                    if is_template_id(request.template_id, SPEECH_MATERIAL_TEMPLATE_ID)
                    else "general-report-ai"
                    if (
                        request.live_llm
                        and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
                    )
                    else "template"
                ),
                "source_summary": "",
            }
            if service_owner:
                metadata["service_owner"] = service_owner
            if is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID):
                press_release_generation = payload.get("_press_release_generation", {})
                press_release_source_text = _press_release_source_text_for_request(
                    request,
                    attachment_staging_root=attachment_staging_root,
                )
                _store_press_release_evidence_source(
                    session_id=session.session_id,
                    source_text=press_release_source_text,
                    current_user=current_user,
                )
                metadata["reference_date"] = (
                    str(press_release_generation.get("reference_date") or "")
                    or _reference_date_for_request(request).isoformat()
                )
                date_normalization = press_release_generation.get("date_normalization")
                if isinstance(date_normalization, dict):
                    metadata["date_normalization"] = date_normalization
                metadata["reference_items"] = [
                    item
                    for item in (
                        press_release_generation.get("reference_items") or []
                    )
                    if isinstance(item, dict)
                ]
                evidence_audit = press_release_generation.get("evidence_audit")
                if isinstance(evidence_audit, dict):
                    metadata["evidence_audit"] = evidence_audit
                classification = press_release_generation.get("classification") or {}
                category_major = (
                    classification.get("category_major")
                    if isinstance(classification, dict)
                    else None
                )
                metadata["press_release_evidence_context"] = {
                    "source_title": request.source_title or "",
                    "category_major": category_major or "",
                    "supplements": [],
                }
            if is_template_id(request.template_id, SPEECH_MATERIAL_TEMPLATE_ID):
                speech_generation = payload.get("_speech_material_generation", {})
                if isinstance(speech_generation, dict) and speech_generation:
                    metadata["reference_items"] = [
                        item
                        for item in (
                            speech_generation.get("reference_items") or []
                        )
                        if isinstance(item, dict)
                    ]
                    metadata["speech_material"] = {
                        "duration_minutes": speech_generation.get("duration_minutes"),
                        "target_char_count": speech_generation.get("target_char_count"),
                        "actual_char_count": speech_generation.get("actual_char_count"),
                        "fit_status": speech_generation.get("fit_status"),
                        "evidence_notes": speech_generation.get("evidence_notes") or [],
                        "date_roles": speech_generation.get("date_roles") or {},
                    }
            if request.live_llm and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID):
                general_report_generation = payload.get("_general_report_generation", {})
                if isinstance(general_report_generation, dict):
                    metadata["reference_date"] = str(
                        general_report_generation.get("reference_date") or ""
                    )
                    page_goal = general_report_generation.get("page_goal")
                    if isinstance(page_goal, dict):
                        metadata["page_goal_source"] = str(page_goal.get("source") or "none")
                        target_page_count = page_goal.get("target_page_count")
                        if isinstance(target_page_count, int):
                            metadata["target_page_count"] = target_page_count
            update_session_generation_metadata(session, metadata)
            if request.attachment_ids:
                promoted = promote_staged_attachments(
                    session,
                    staging_root=attachment_staging_root,
                    attachment_ids=request.attachment_ids,
                    owner_user_id=current_user.user_id,
                    tenant_id=current_user.tenant_id,
                )
                warnings.append(
                    "첨부한 원문은 이번 초안 작성에만 참고했어요. "
                    "나중에 원문 근거를 다시 확인하려면 파일을 다시 첨부해 주세요."
                )
                for record in promoted:
                    for warning in record.warnings:
                        if warning not in warnings:
                            warnings.append(warning)
            finish_generation_run(
                document_index_path(DEFAULT_SESSION_ROOT),
                run_id,
                session_id=session.session_id,
                status="completed",
                artifact_path=str(
                    read_manifest(session).get("assembled_hwpx_path") or session.hwpx_path
                ),
            )
            _record_audit_event(
                http_request,
                event_type="generate",
                session_id=session.session_id,
                revision=session_revision(session),
                metadata={
                    "template_id": session.template_id,
                    "generation_mode": request.generation_mode,
                    "model_profile_id": model_profile.profile_id,
                },
            )
        except Exception as exc:
            if run_id is not None:
                finish_generation_run(
                    document_index_path(DEFAULT_SESSION_ROOT),
                    run_id,
                    session_id=None,
                    status="failed",
                    error=str(exc),
                )
            _cleanup_transient_attachment_temp_scope(temp_scope_token)
            temp_scope_released = True
            job_id = _ACTIVE_WORKFLOW_JOB_ID.get()
            schedule_document_generation_ops_log(
                event_seed=job_id or f"direct-failed:{uuid.uuid4()}",
                template_id=request.template_id,
                current_user=ops_current_user,
                started_at=ops_started_at,
                status="failed",
                event_kind="job_completed" if job_id else "response_completed",
                endpoint_kind=ops_endpoint_kind,
                model=ops_model,
                prompt_text="\n".join(
                    str(value or "")
                    for value in (
                        request.source_title,
                        request.source_text,
                        request.user_prompt,
                        request.region_police_context_text,
                    )
                ),
                error_code=exc.__class__.__name__,
                metadata={
                    "job_id": job_id,
                    "attachment_count": len(request.attachment_ids or []),
                    "live_llm": bool(request.live_llm),
                },
            )
            raise
        try:
            response = GenerateDocumentResponse(
                session_id=session.session_id,
                template_id=session.template_id,
                preview=preview,
                revision=session_revision(session),
                warnings=[*warnings, *preview.warnings],
                generation_metadata=_public_generation_metadata(metadata),
                markdown_view=_document_markdown_view(session, payload=payload),
                output_safety_receipt=report_prompt_safety_receipt_for_output(
                    _report_generation_output_receipt_subject(
                        session_id=session.session_id,
                        template_id=session.template_id,
                        revision=session_revision(session),
                    )
                ).model_dump(mode="json", by_alias=True),
            )
        finally:
            if not temp_scope_released:
                _cleanup_transient_attachment_temp_scope(temp_scope_token)
                temp_scope_released = True
        job_id = _ACTIVE_WORKFLOW_JOB_ID.get()
        schedule_document_generation_ops_log(
            event_seed=job_id or response.session_id,
            template_id=response.template_id,
            current_user=ops_current_user,
            started_at=ops_started_at,
            status="success",
            event_kind="job_completed" if job_id else "response_completed",
            endpoint_kind=ops_endpoint_kind,
            model=ops_model,
            prompt_text="\n".join(
                str(value or "")
                for value in (
                    request.source_title,
                    request.source_text,
                    request.user_prompt,
                    request.region_police_context_text,
                )
            ),
            completion_text=response.markdown_view.content if response.markdown_view else "",
            warning_count=len(response.warnings or []),
            metadata={
                "job_id": job_id,
                "session_id": response.session_id,
                "attachment_count": len(request.attachment_ids or []),
                "live_llm": bool(request.live_llm),
            },
        )
        return response

    def _document_generate_async_mode_enabled() -> bool:
        return os.environ.get("HWP_PRETEXT_DOCUMENT_GENERATE_ASYNC", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    def _chat_edit_async_only_mode_enabled() -> bool:
        return os.environ.get("HWP_PRETEXT_CHAT_EDIT_ASYNC_ONLY", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    def _validate_generation_request_before_persistence(
        request: GenerateDocumentRequest,
        http_request: Request,
    ) -> dict[str, Any]:
        current_user = resolve_current_user(http_request)
        _ensure_staged_attachments_ready(
            attachment_staging_root=attachment_staging_root,
            attachment_ids=request.attachment_ids,
            current_user=current_user,
        )
        attachment_text = _staged_attachment_text(
            attachment_staging_root=attachment_staging_root,
            attachment_ids=request.attachment_ids,
        )
        return _validate_generate_document_request_safety_or_http_error(
            request,
            attachment_text=attachment_text,
        )

    @app.post(
        "/api/document/generate",
        response_model=GenerateDocumentResponse | WorkflowJobCreateResponse,
    )
    def generate_document(
        request: GenerateDocumentRequest,
        http_request: Request,
    ) -> GenerateDocumentResponse | WorkflowJobCreateResponse:
        try:
            if _document_generate_async_mode_enabled():
                return enqueue_document_generation_job(request, http_request)
            return _generate_document_response(request, http_request)
        except ReportPromptSafetyError as exc:
            raise _report_prompt_safety_http_error(exc) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _start_attachment_extract_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            root = str(payload.get("attachment_root") or "")
            attachment_id = str(payload.get("attachment_id") or "")
            if not root or not attachment_id:
                raise WorkflowPayloadValidationError(
                    code="invalid_attachment_job_payload",
                    message="첨부 파일 작업 입력을 확인하지 못했어요.",
                )
            record = extract_attachment_from_root(Path(root), attachment_id)
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result={
                    "attachment_id": record.attachment_id,
                    "extract_status": record.extract_status,
                    "warnings": record.warnings,
                },
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
            error_payload=_attachment_extract_error_payload,
        )

    def _enqueue_attachment_extract_job(
        *,
        current_user,
        attachment_root: Path,
        attachment_id: str,
        session_id: str | None = None,
    ):
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="attachment_extract",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            idempotency_key=f"attachment_extract:{attachment_id}",
            payload={
                "attachment_root": str(attachment_root),
                "attachment_id": attachment_id,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_attachment_extract_job(job.job_id)
        return job

    def _start_press_release_index_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            embedding_model = str(payload.get("embedding_model") or _press_release_reference_embedding_model())
            context.heartbeat(
                progress={
                    "stage": "indexing",
                    "message": "보도자료 참고자료 추천 색인을 갱신하고 있어요.",
                    "embedding_model": embedding_model,
                    "source_count": 0,
                    "target_count": 0,
                    "completed_count": 0,
                    "removed_count": 0,
                    "percent": 0,
                }
            )
            result = ensure_press_release_reference_embedding_index(
                db_path=document_index_path(DEFAULT_SESSION_ROOT),
                embedding_provider=_press_release_reference_embedding_provider(),
                embedding_model=embedding_model,
                progress_callback=context.heartbeat,
            )
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result=result,
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    def _enqueue_press_release_index_job(
        *,
        reason: str = "",
        owner_user_id: str = "system",
        tenant_id: str = "local_tenant",
    ):
        embedding_model = _press_release_reference_embedding_model()
        running = _running_press_release_index_job(embedding_model=embedding_model)
        if running is not None:
            return running
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="press_release_reference_index",
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=f"press_release_reference_index:{embedding_model}:{reason}:{uuid.uuid4().hex[:12]}",
            payload={
                "reason": reason,
                "embedding_model": embedding_model,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_press_release_index_job(job.job_id)
        return job

    def _enqueue_press_release_startup_index_jobs() -> list[dict[str, Any]]:
        if not _env_flag(PRESS_RELEASE_REINDEX_ON_STARTUP_ENV, default=True):
            return []
        status = _press_release_index_status_payload(include_jobs=False)
        if status["status"] not in {"missing", "stale", "failed"}:
            return []
        job = _enqueue_press_release_index_job(reason="startup")
        return [job.model_dump()]

    def _running_press_release_index_job(*, embedding_model: str):
        for job in list_all_workflow_jobs(
            _workflow_db_path(),
            statuses=["queued", "running"],
            limit=50,
        ):
            if job.job_type != "press_release_reference_index":
                continue
            if str((job.payload or {}).get("embedding_model") or "") == embedding_model:
                return job
        return None

    def _latest_press_release_index_job(*, embedding_model: str):
        for job in list_all_workflow_jobs(_workflow_db_path(), limit=100):
            if job.job_type != "press_release_reference_index":
                continue
            if str((job.payload or {}).get("embedding_model") or "") == embedding_model:
                return job
        return None

    def _start_speech_material_index_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            embedding_model = str(
                payload.get("embedding_model") or _speech_material_reference_embedding_model()
            )
            context.heartbeat(
                progress={
                    "stage": "indexing",
                    "message": "말씀자료 참고자료 추천 색인을 갱신하고 있어요.",
                    "embedding_model": embedding_model,
                    "source_count": 0,
                    "target_count": 0,
                    "completed_count": 0,
                    "removed_count": 0,
                    "percent": 0,
                }
            )
            result = ensure_speech_material_reference_embedding_index(
                db_path=document_index_path(DEFAULT_SESSION_ROOT),
                embedding_provider=_speech_material_reference_embedding_provider(),
                embedding_model=embedding_model,
                progress_callback=context.heartbeat,
            )
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result=result,
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    def _enqueue_speech_material_index_job(
        *,
        reason: str = "",
        owner_user_id: str = "system",
        tenant_id: str = "local_tenant",
    ):
        embedding_model = _speech_material_reference_embedding_model()
        running = _running_speech_material_index_job(embedding_model=embedding_model)
        if running is not None:
            return running
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="speech_material_reference_index",
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            idempotency_key=(
                f"speech_material_reference_index:{embedding_model}:"
                f"{reason}:{uuid.uuid4().hex[:12]}"
            ),
            payload={
                "reason": reason,
                "embedding_model": embedding_model,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_speech_material_index_job(job.job_id)
        return job

    def _enqueue_speech_material_startup_index_jobs() -> list[dict[str, Any]]:
        if not _env_flag(
            SPEECH_MATERIAL_REINDEX_ON_STARTUP_ENV,
            default=_speech_material_reindex_on_startup_default(),
        ):
            return []
        status = _speech_material_index_status_payload(include_jobs=False)
        if status["status"] not in {"missing", "stale", "failed"}:
            return []
        job = _enqueue_speech_material_index_job(reason="startup")
        return [job.model_dump()]

    def _running_speech_material_index_job(*, embedding_model: str):
        for job in list_all_workflow_jobs(
            _workflow_db_path(),
            statuses=["queued", "running"],
            limit=50,
        ):
            if job.job_type != "speech_material_reference_index":
                continue
            if str((job.payload or {}).get("embedding_model") or "") == embedding_model:
                return job
        return None

    def _latest_speech_material_index_job(*, embedding_model: str):
        for job in list_all_workflow_jobs(_workflow_db_path(), limit=100):
            if job.job_type != "speech_material_reference_index":
                continue
            if str((job.payload or {}).get("embedding_model") or "") == embedding_model:
                return job
        return None

    def _running_major_work_index_job(*, embedding_model: str, user_id: str, tenant_id: str):
        for job in list_all_workflow_jobs(
            _workflow_db_path(),
            statuses=["queued", "running"],
            limit=50,
        ):
            if job.job_type != "major_work_index":
                continue
            payload = job.payload or {}
            if str(payload.get("embedding_model") or "") != embedding_model:
                continue
            if str(payload.get("user_id") or job.owner_user_id) != user_id:
                continue
            if str(payload.get("tenant_id") or job.tenant_id or "local_tenant") != tenant_id:
                continue
            return job
        return None

    def _latest_major_work_index_job(*, embedding_model: str, user_id: str, tenant_id: str):
        for job in list_all_workflow_jobs(_workflow_db_path(), limit=100):
            if job.job_type != "major_work_index":
                continue
            payload = job.payload or {}
            if str(payload.get("embedding_model") or "") != embedding_model:
                continue
            if str(payload.get("user_id") or job.owner_user_id) != user_id:
                continue
            if str(payload.get("tenant_id") or job.tenant_id or "local_tenant") != tenant_id:
                continue
            return job
        return None

    def _press_release_index_status_payload(*, include_jobs: bool = True) -> dict[str, Any]:
        embedding_model = _press_release_reference_embedding_model()
        payload = press_release_reference_index_status(
            db_path=document_index_path(DEFAULT_SESSION_ROOT),
            embedding_model=embedding_model,
        )
        if not include_jobs:
            return {**payload, "last_job_id": "", "last_error": {}}
        running = _running_press_release_index_job(embedding_model=embedding_model)
        latest = running or _latest_press_release_index_job(embedding_model=embedding_model)
        if running is not None:
            payload["status"] = "indexing"
        elif latest is not None and latest.status == "failed" and payload["status"] != "ready":
            payload["status"] = "failed"
        payload["last_job_id"] = latest.job_id if latest is not None else ""
        payload["last_error"] = latest.error if latest is not None and latest.error else {}
        payload["progress"] = latest.progress if latest is not None and latest.progress else {}
        return payload

    def _speech_material_index_status_payload(*, include_jobs: bool = True) -> dict[str, Any]:
        embedding_model = _speech_material_reference_embedding_model()
        payload = speech_material_reference_index_status(
            db_path=document_index_path(DEFAULT_SESSION_ROOT),
            embedding_model=embedding_model,
        )
        if not include_jobs:
            return {**payload, "last_job_id": "", "last_error": {}, "progress": {}}
        running = _running_speech_material_index_job(embedding_model=embedding_model)
        latest = running or _latest_speech_material_index_job(embedding_model=embedding_model)
        if running is not None:
            payload["status"] = "indexing"
        elif latest is not None and latest.status == "failed" and payload["status"] != "ready":
            payload["status"] = "failed"
        payload["last_job_id"] = latest.job_id if latest is not None else ""
        payload["last_error"] = latest.error if latest is not None and latest.error else {}
        payload["progress"] = latest.progress if latest is not None and latest.progress else {}
        return payload

    def _speech_material_reindex_on_startup_default() -> bool:
        return resolve_database_settings().backend == "postgres"

    def _embedding_settings_payload(*, current_user) -> dict[str, Any]:
        return {
            "datasets": [
                _embedding_dataset_status_payload(
                    dataset="press-release",
                    current_user=current_user,
                ),
                _embedding_dataset_status_payload(
                    dataset="speech-material",
                    current_user=current_user,
                ),
                _embedding_dataset_status_payload(
                    dataset="major-work",
                    current_user=current_user,
                ),
            ]
        }

    def _embedding_dataset_status_payload(*, dataset: str, current_user) -> dict[str, Any]:
        settings = get_model_settings(document_index_path(DEFAULT_SESSION_ROOT))
        role_profiles = settings.get("role_profiles") or {}
        profiles = {
            str(profile.get("profile_id") or ""): profile
            for profile in (settings.get("profiles") or [])
        }
        if dataset == "press-release":
            role_id = "retrieval_embedding"
            legacy_role_ids = ("press_release_embedding",)
            label = "보도자료"
            status_payload = _press_release_index_status_payload()
        elif dataset == "speech-material":
            role_id = "retrieval_embedding"
            legacy_role_ids = ("speech_material_embedding", "press_release_embedding")
            label = "말씀자료"
            status_payload = _speech_material_index_status_payload()
        elif dataset == "major-work":
            role_id = "retrieval_embedding"
            legacy_role_ids = ("major_work_embedding", "press_release_embedding")
            label = "주요업무"
            status_payload = _major_work_index_status_payload(current_user=current_user)
        else:
            raise ValueError(f"Unsupported embedding dataset: {dataset}")
        profile_id = str(
            role_profiles.get(role_id)
            or next(
                (
                    role_profiles.get(legacy_role_id)
                    for legacy_role_id in legacy_role_ids
                    if role_profiles.get(legacy_role_id)
                ),
                "",
            )
            or ""
        )
        profile_payload = profiles.get(profile_id)
        return {
            "dataset": dataset,
            "label": label,
            "role_id": role_id,
            "profile_id": profile_id,
            "profile": profile_payload,
            **status_payload,
        }

    def _embedding_dataset_key(dataset: str) -> str:
        normalized = re.sub(r"[_\s]+", "-", str(dataset or "").strip().lower())
        if normalized in {"press-release", "press-releases"}:
            return "press-release"
        if normalized in {"speech-material", "speech-materials", "speech"}:
            return "speech-material"
        if normalized in {"major-work", "major-works"}:
            return "major-work"
        return normalized

    def _major_work_index_status_payload(*, current_user, include_jobs: bool = True) -> dict[str, Any]:
        embedding_model = _major_work_embedding_model()
        blocks = collect_major_work_blocks(
            session_root=DEFAULT_SESSION_ROOT,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            include_reference=False,
        )
        ready = ready_major_work_rag_index(
            db_path=document_index_path(DEFAULT_SESSION_ROOT),
            blocks=blocks,
            embedding_model=embedding_model,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            include_shared=True,
        )
        indexed_rows = ready.get("indexed_rows") or []
        dims = [
            len(row.get("embedding") or [])
            for row in indexed_rows
            if row.get("embedding")
        ]
        payload = {
            "status": ready.get("status") or "missing",
            "embedding_model": embedding_model,
            "embedding_dim": dims[0] if dims else 0,
            "indexed_count": len(indexed_rows),
            "source_count": int(ready.get("candidate_count") or len(blocks)),
            "stale_count": len(ready.get("stale_block_ids") or []),
            "last_indexed_at": max(
                [str(row.get("indexed_at") or "") for row in indexed_rows],
                default="",
            ),
            "last_job_id": "",
            "last_error": {},
            "progress": {},
        }
        if not include_jobs:
            return payload
        running = _running_major_work_index_job(
            embedding_model=embedding_model,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
        )
        latest = running or _latest_major_work_index_job(
            embedding_model=embedding_model,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
        )
        if running is not None:
            payload["status"] = "indexing"
        elif latest is not None and latest.status == "failed" and payload["status"] != "ready":
            payload["status"] = "failed"
        payload["last_job_id"] = latest.job_id if latest is not None else ""
        payload["last_error"] = latest.error if latest is not None and latest.error else {}
        payload["progress"] = latest.progress if latest is not None and latest.progress else {}
        return payload

    def _start_major_work_index_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            user_id = str(payload.get("user_id") or context.job.owner_user_id)
            tenant_id = str(
                payload.get("tenant_id") or context.job.tenant_id or "local_tenant"
            )
            embedding_model = str(payload.get("embedding_model") or _major_work_embedding_model())
            context.heartbeat(
                progress={
                    "stage": "indexing",
                    "message": "주요업무 추천 색인을 갱신하고 있어요.",
                    "embedding_model": embedding_model,
                    "source_count": 0,
                    "target_count": 0,
                    "completed_count": 0,
                    "removed_count": 0,
                    "percent": 0,
                }
            )
            blocks = collect_major_work_blocks(
                session_root=DEFAULT_SESSION_ROOT,
                user_id=user_id,
                tenant_id=tenant_id,
                include_reference=False,
            )
            indexed = []
            if blocks:
                indexed = ensure_major_work_rag_index(
                    db_path=document_index_path(DEFAULT_SESSION_ROOT),
                    blocks=blocks,
                    embedding_provider=_major_work_embedding_provider(),
                    embedding_model=embedding_model,
                    user_id=user_id,
                    tenant_id=tenant_id,
                    include_shared=True,
                    progress_callback=context.heartbeat,
                )
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result={
                    "indexed_block_count": len(indexed),
                    "source_block_count": len(blocks),
                    "embedding_model": embedding_model,
                },
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    def _enqueue_major_work_index_job(*, current_user, reason: str = ""):
        return _enqueue_major_work_index_job_for_target(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            reason=reason,
        )

    def _enqueue_major_work_index_job_for_target(
        *,
        user_id: str,
        tenant_id: str,
        reason: str = "",
        embedding_model: str | None = None,
    ):
        resolved_embedding_model = embedding_model or _major_work_embedding_model()
        normalized_reason = _major_work_index_reason_key(reason)
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="major_work_index",
            owner_user_id=user_id,
            tenant_id=tenant_id,
            idempotency_key=(
                f"major_work_index:{tenant_id}:{user_id}:"
                f"{_major_work_index_reason_key(resolved_embedding_model)}:{normalized_reason}"
            ),
            payload={
                "user_id": user_id,
                "tenant_id": tenant_id,
                "reason": reason,
                "embedding_model": resolved_embedding_model,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_major_work_index_job(job.job_id)
        return job

    def _enqueue_major_work_startup_index_jobs() -> list[dict[str, Any]]:
        if not _env_flag(MAJOR_WORK_REINDEX_ON_STARTUP_ENV, default=False):
            return []
        embedding_model = _major_work_embedding_model()
        jobs = []
        for target in _major_work_index_targets_from_saved_sessions():
            job = _enqueue_major_work_index_job_for_target(
                user_id=target["user_id"],
                tenant_id=target["tenant_id"],
                reason="startup",
                embedding_model=embedding_model,
            )
            jobs.append(job.model_dump())
        return jobs

    def _major_work_index_targets_from_saved_sessions() -> list[dict[str, str]]:
        targets: dict[tuple[str, str], dict[str, str]] = {}
        default_tenant_id = os.environ.get("HWP_PRETEXT_TENANT_ID", "local_tenant").strip() or "local_tenant"
        targets[("local_user", default_tenant_id)] = {
            "user_id": "local_user",
            "tenant_id": default_tenant_id,
        }
        if DEFAULT_SESSION_ROOT.exists():
            for manifest_path in sorted(DEFAULT_SESSION_ROOT.glob("*/manifest.json")):
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not is_template_id(str(manifest.get("template_id") or ""), MAJOR_WORK_TEMPLATE_ID):
                    continue
                if not str(manifest.get("saved_at") or "").strip():
                    continue
                user_id = str(manifest.get("owner_user_id") or manifest.get("user_id") or "local_user").strip()
                tenant_id = str(manifest.get("tenant_id") or "local_tenant").strip() or "local_tenant"
                if not user_id:
                    continue
                targets[(user_id, tenant_id)] = {"user_id": user_id, "tenant_id": tenant_id}
        return [targets[key] for key in sorted(targets)]

    def _major_work_index_reason_key(value: str) -> str:
        normalized = re.sub(r"[^0-9A-Za-z가-힣_.:-]+", "_", str(value or "").strip())
        return normalized.strip("._:-") or "manual"

    def _cleanup_expired_session_artifacts() -> dict[str, int]:
        now = datetime.now(tz=UTC)
        pending_cutoff = now - timedelta(hours=PENDING_PATCH_TTL_HOURS)
        applied_cutoff = now - timedelta(days=APPLIED_PATCH_MARKER_TTL_DAYS)
        unsaved_cutoff = now - timedelta(hours=_unsaved_session_ttl_hours())
        counts = {
            "staged_attachments": cleanup_stale_staged_attachments(
                staging_root=attachment_staging_root,
                older_than=now - timedelta(hours=STAGED_ATTACHMENT_TTL_HOURS),
            ),
            "history_sessions": prune_expired_history_sessions(
                session_root=DEFAULT_SESSION_ROOT,
                now=now,
            ),
            "generation_runs": prune_expired_generation_runs(
                session_root=DEFAULT_SESSION_ROOT,
                now=now,
            ),
            "pending_patches": 0,
            "applied_patch_markers": 0,
            "unsaved_sessions": 0,
            "superseded_hwpx": 0,
            "workflow_jobs": cleanup_expired_terminal_workflow_jobs(_workflow_db_path()),
        }
        if not DEFAULT_SESSION_ROOT.exists():
            return counts
        for manifest_path in _session_manifest_paths_for_cleanup():
            session_dir = manifest_path.parent
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not str(manifest.get("saved_at") or "").strip():
                updated_at = _manifest_datetime(
                    manifest.get("updated_at") or manifest.get("created_at")
                )
                if updated_at is not None and updated_at < unsaved_cutoff:
                    _remove_session_dir_for_cleanup(session_dir, manifest)
                    counts["unsaved_sessions"] += 1
                    continue
            try:
                cleanup_session = load_session(
                    str(manifest.get("session_id") or session_dir.name)
                )
            except FileNotFoundError:
                cleanup_session = None
            if cleanup_session is not None:
                counts["superseded_hwpx"] += prune_superseded_hwpx_artifacts(
                    cleanup_session
                )
            pending_root = session_dir / "pending_patches"
            if pending_root.exists():
                for record_path in sorted(pending_root.glob("*/pending_patch.json")):
                    try:
                        record = json.loads(record_path.read_text(encoding="utf-8"))
                        expires_at = datetime.fromisoformat(str(record.get("expires_at") or ""))
                    except Exception:
                        continue
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=UTC)
                    if expires_at < pending_cutoff or expires_at < now:
                        shutil.rmtree(record_path.parent, ignore_errors=True)
                        counts["pending_patches"] += 1
            applied_root = session_dir / "applied_patches"
            if applied_root.exists():
                for record_path in sorted(applied_root.glob("*.json")):
                    try:
                        record = json.loads(record_path.read_text(encoding="utf-8"))
                        applied_at = datetime.fromisoformat(str(record.get("applied_at") or ""))
                    except Exception:
                        continue
                    if applied_at.tzinfo is None:
                        applied_at = applied_at.replace(tzinfo=UTC)
                    if applied_at < applied_cutoff:
                        record_path.unlink(missing_ok=True)
                        counts["applied_patch_markers"] += 1
        return counts

    def _unsaved_session_ttl_hours() -> float:
        raw_value = os.environ.get("HWP_PRETEXT_UNSAVED_SESSION_TTL_HOURS", "24")
        try:
            return max(1.0, float(raw_value))
        except ValueError:
            return 24.0

    def _session_manifest_paths_for_cleanup() -> list[Path]:
        paths: dict[str, Path] = {}
        patterns = [
            "*/manifest.json",
            "tenants/*/users/*/sessions/*/manifest.json",
        ]
        for pattern in patterns:
            for path in DEFAULT_SESSION_ROOT.glob(pattern):
                try:
                    key = str(path.resolve())
                except OSError:
                    key = str(path)
                paths[key] = path
        return sorted(paths.values(), key=lambda item: item.as_posix())

    def _manifest_datetime(value: Any) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(str(value or ""))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    def _remove_session_dir_for_cleanup(
        session_dir: Path,
        manifest: dict[str, Any],
    ) -> None:
        session_id = str(manifest.get("session_id") or session_dir.name)
        legacy_dir = DEFAULT_SESSION_ROOT / session_id
        if legacy_dir.is_symlink():
            legacy_dir.unlink(missing_ok=True)
        if session_dir.is_symlink():
            session_dir.unlink(missing_ok=True)
            delete_document_session_record(
                document_index_path(DEFAULT_SESSION_ROOT),
                session_id,
            )
            return
        shutil.rmtree(session_dir, ignore_errors=True)
        delete_document_session_record(
            document_index_path(DEFAULT_SESSION_ROOT),
            session_id,
        )

    def _start_artifact_cleanup_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            context.heartbeat(
                progress={
                    "stage": "cleaning",
                    "message": "만료된 임시 산출물을 정리하고 있어요.",
                }
            )
            result = _cleanup_expired_session_artifacts()
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                result=result,
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    def _workflow_headers_from_request(request: Request) -> dict[str, str]:
        header_names = [
            "x-hwp-pretext-user-id",
            "x-hwp-pretext-tenant-id",
            "x-hwp-pretext-user-department",
            "x-hwp-pretext-user-department-path",
            "x-hwp-pretext-user-team",
            "x-hwp-pretext-user-role",
            "x-hwp-pretext-user-name",
        ]
        return {
            name: request.headers.get(name, "")
            for name in header_names
            if request.headers.get(name)
        }

    def _workflow_user_context_from_current_user(current_user: CurrentUser) -> dict[str, str]:
        context = {
            "user_id": current_user.user_id,
            "tenant_id": current_user.tenant_id,
            "role": current_user.role or "user",
        }
        for key in ("department", "department_path", "team", "display_name"):
            value = str(getattr(current_user, key) or "").strip()
            if value:
                context[key] = value
        return context

    def _workflow_current_user_from_payload(payload: dict[str, Any], job) -> CurrentUser:
        context = payload.get("current_user")
        if isinstance(context, dict):

            def text_value(name: str, default_value: str = "") -> str:
                value = str(context.get(name) or "").strip()
                return value or default_value

            return CurrentUser(
                user_id=text_value("user_id", str(job.owner_user_id or "workflow_user")),
                tenant_id=text_value("tenant_id", str(job.tenant_id or "local_tenant")),
                department=text_value("department"),
                department_path=text_value("department_path"),
                team=text_value("team"),
                role=text_value("role", "user"),
                display_name=text_value("display_name"),
            )
        return CurrentUser(
            user_id=str(job.owner_user_id or "workflow_user").strip() or "workflow_user",
            tenant_id=str(job.tenant_id or "local_tenant").strip() or "local_tenant",
        )

    def _workflow_headers_from_payload(payload: dict[str, Any]) -> dict[str, str]:
        headers = payload.get("headers")
        if not isinstance(headers, dict):
            return {}
        return {
            str(key).lower(): str(value)
            for key, value in headers.items()
            if str(value) and str(key).lower() != "authorization"
        }

    def _workflow_request_from_job_payload(payload: dict[str, Any], job) -> _WorkflowHttpRequest:
        return _WorkflowHttpRequest(
            headers=_workflow_headers_from_payload(payload),
            current_user=_workflow_current_user_from_payload(payload, job),
            trusted_service_owner=(
                str(payload.get("service_owner") or "").strip().lower()
            ),
        )

    def _workflow_idempotency_key(request: GenerateDocumentRequest, http_request: Request) -> str:
        header_key = (
            http_request.headers.get("x-idempotency-key")
            or http_request.headers.get("idempotency-key")
            or ""
        ).strip()
        if header_key:
            return header_key[:160]
        return ""

    def _template_dir_from_snapshot(template_snapshot: dict[str, str] | None) -> Path | None:
        if not template_snapshot:
            return None
        resolved_template_path = str(template_snapshot.get("resolved_template_path") or "").strip()
        if not resolved_template_path:
            return None
        template_dir = Path(resolved_template_path)
        if not template_dir.exists():
            raise FileNotFoundError(
                "작업 시작 시점의 템플릿 파일을 찾지 못했어요. 템플릿을 다시 선택해 주세요."
            )
        return template_dir

    def _template_snapshot_from_session_manifest(session) -> dict[str, str]:
        manifest = read_manifest(session)
        return {
            "template_version": str(manifest.get("template_version") or ""),
            "template_digest": str(manifest.get("template_digest") or ""),
            "resolved_template_path": str(
                manifest.get("resolved_template_path") or session.template_dir
            ),
        }

    def _document_generation_task():
        def task(context) -> None:
            token_stream_enabled = _job_token_stream_enabled()

            def cancel_checker() -> bool:
                latest = context.latest()
                return latest is None or latest.status == "cancelled"

            def update_progress(
                event: str,
                message: str,
                data: dict[str, Any] | None = None,
            ) -> None:
                if token_stream_enabled and event in TOKEN_DELTA_PROGRESS_EVENTS:
                    job_event_broker.publish(
                        context.job_id,
                        "token_delta",
                        _job_token_delta_payload(
                            job_id=context.job_id,
                            event=event,
                            message=message,
                            data=data,
                        ),
                    )
                    return
                progress = _workflow_progress_payload(event, message, data)
                context.heartbeat(progress=progress)
                job_event_broker.publish(context.job_id, "progress", progress)
                if token_stream_enabled and event in TOKEN_DONE_PROGRESS_EVENTS:
                    job_event_broker.publish(
                        context.job_id,
                        "token_done",
                        _job_token_done_payload(
                            job_id=context.job_id,
                            event=event,
                            message=message,
                            data=data,
                        ),
                    )

            generated_session_id = ""
            try:
                payload = context.job.payload or {}
                request_payload = payload.get("request")
                headers = payload.get("headers")
                model_profile_payload = payload.get("model_profile")
                template_snapshot_payload = payload.get("template_snapshot")
                input_safety_receipt = payload.get("input_safety_receipt")
                if not isinstance(request_payload, dict) or not isinstance(headers, dict):
                    raise WorkflowPayloadValidationError(
                        code="invalid_job_payload",
                        message="작업 입력을 확인하지 못했어요. 다시 시도해 주세요.",
                    )
                request_payload = _hydrate_generation_request_payload(
                    request_payload,
                    owner_user_id=context.job.owner_user_id,
                    tenant_id=context.job.tenant_id,
                )
                model_profile_snapshot = (
                    ModelProfile(**model_profile_payload)
                    if isinstance(model_profile_payload, dict)
                    else None
                )
                update_progress("started", "문서 만들기를 시작했어요.")
                token = _ACTIVE_WORKFLOW_JOB_ID.set(context.job_id)
                try:
                    response = _generate_document_response(
                        GenerateDocumentRequest.model_validate(request_payload),
                        _workflow_request_from_job_payload(payload, context.job),
                        progress_callback=update_progress,
                        model_profile_snapshot=model_profile_snapshot,
                        template_snapshot=(
                            {
                                str(key): str(value)
                                for key, value in template_snapshot_payload.items()
                            }
                            if isinstance(template_snapshot_payload, dict)
                            else None
                        ),
                        input_safety_receipt=(
                            input_safety_receipt
                            if isinstance(input_safety_receipt, dict)
                            else None
                        ),
                        require_input_safety_receipt=True,
                        stream_markdown=token_stream_enabled,
                        cancel_checker=cancel_checker,
                    )
                finally:
                    _ACTIVE_WORKFLOW_JOB_ID.reset(token)
                generated_session_id = response.session_id
                if cancel_checker():
                    delete_session(generated_session_id)
                    job_event_broker.publish(
                        context.job_id,
                        "cancelled",
                        {"job_id": context.job_id, "message": "문서 작성을 중단했어요."},
                    )
                    return
                succeeded = runner_finish_workflow_job_succeeded_if_current(
                    context=context,
                    discard_result=lambda: delete_session(generated_session_id),
                    result={
                        "session_id": response.session_id,
                        "revision": response.revision,
                        "template_id": response.template_id,
                        "warnings": response.warnings,
                        "output_safety_receipt": response.output_safety_receipt,
                    },
                )
                if succeeded:
                    job_event_broker.publish(
                        context.job_id,
                        "ready",
                        {
                            "job_id": context.job_id,
                            "message": "편집 화면을 준비하고 있어요.",
                            "data": {
                                "session_id": response.session_id,
                                "revision": response.revision,
                                "template_id": response.template_id,
                                "warnings": response.warnings,
                            },
                        },
                    )
                else:
                    latest = context.latest()
                    if latest is not None and latest.status == "cancelled":
                        job_event_broker.publish(
                            context.job_id,
                            "cancelled",
                            {"job_id": context.job_id, "message": "문서 작성을 중단했어요."},
                        )
            except GenerationCancelledError:
                if generated_session_id:
                    delete_session(generated_session_id)
                cancel_workflow_job(
                    context.db_path,
                    context.job_id,
                    message="문서 작성을 중단했어요.",
                )
                job_event_broker.publish(
                    context.job_id,
                    "cancelled",
                    {"job_id": context.job_id, "message": "문서 작성을 중단했어요."},
                )
            except ReportPromptSafetyError as exc:
                if generated_session_id:
                    delete_session(generated_session_id)
                context.finish_failed(_report_prompt_safety_job_error(exc))
                job_event_broker.publish(
                    context.job_id,
                    "failed",
                    {
                        "job_id": context.job_id,
                        "message": exc.user_message,
                    },
                )
            except Exception:
                if generated_session_id:
                    latest = context.latest()
                    if latest is not None and latest.status == "cancelled":
                        delete_session(generated_session_id)
                        return
                raise

        return task

    def _start_document_generation_job(job_id: str) -> None:
        db_path = _workflow_db_path()
        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=_document_generation_task(),
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    def _dispatch_document_generation_jobs() -> None:
        nonlocal document_generation_active_workers
        db_path = _workflow_db_path()
        while True:
            with document_generation_scheduler_lock:
                worker_cap = _report_generation_worker_count()
                active_workers = max(
                    document_generation_active_workers,
                    _running_document_generation_job_count(db_path),
                )
                if active_workers >= worker_cap:
                    return
                worker_id = f"report-generation-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                job = _claim_next_dispatchable_document_generation_job(db_path, worker_id)
                if job is None:
                    return
                document_generation_active_workers += 1
            try:
                start_claimed_workflow_job(
                    db_path=db_path,
                    job=job,
                    worker_id=worker_id,
                    task=_document_generation_task(),
                    heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
                    thread_name_prefix="hwp-pretext-report-generation",
                    on_finish=_finish_document_generation_worker_slot,
                )
            except Exception:
                with document_generation_scheduler_lock:
                    document_generation_active_workers = max(
                        0, document_generation_active_workers - 1
                    )
                raise

    def _claim_next_dispatchable_document_generation_job(
        db_path: Path,
        worker_id: str,
    ):
        for candidate in list_queued_workflow_jobs_fifo(
            db_path,
            job_types=["document_generation"],
            limit=500,
        ):
            if not _is_dispatchable_document_generation_job(candidate):
                continue
            claimed = claim_workflow_job(db_path, candidate.job_id, worker_id=worker_id)
            if claimed is not None:
                return claimed
        return None

    def _is_dispatchable_document_generation_job(job) -> bool:
        payload = job.payload if isinstance(job.payload, dict) else {}
        return isinstance(payload.get("request"), dict) and isinstance(
            payload.get("headers"), dict
        )

    def _finish_document_generation_worker_slot() -> None:
        nonlocal document_generation_active_workers
        with document_generation_scheduler_lock:
            document_generation_active_workers = max(0, document_generation_active_workers - 1)
        _dispatch_document_generation_jobs()

    def _ensure_document_generation_queue_admission(
        db_path: Path,
        *,
        conn: Any | None = None,
    ) -> None:
        queue_depth = count_claimable_queued_workflow_jobs(
            db_path,
            job_type="document_generation",
            conn=conn,
        )
        active_workers = _document_generation_active_worker_count(db_path, conn=conn)
        worker_cap = _report_generation_worker_count()
        max_queue_depth = _report_queue_max_depth()
        estimated_wait_seconds = _estimated_new_document_generation_wait_seconds(
            queue_depth=queue_depth,
            active_workers=active_workers,
            worker_cap=worker_cap,
        )
        queueing_required = active_workers >= worker_cap
        if queueing_required and queue_depth >= max_queue_depth:
            _raise_document_generation_queue_busy(
                queue_depth=queue_depth,
                active_workers=active_workers,
                worker_cap=worker_cap,
                estimated_wait_seconds=estimated_wait_seconds,
                max_queue_depth=max_queue_depth,
                max_wait_seconds=_report_queue_max_wait_seconds(),
            )
        max_wait_seconds = _report_queue_max_wait_seconds()
        if max_wait_seconds > 0 and estimated_wait_seconds > max_wait_seconds:
            _raise_document_generation_queue_busy(
                queue_depth=queue_depth,
                active_workers=active_workers,
                worker_cap=worker_cap,
                estimated_wait_seconds=estimated_wait_seconds,
                max_queue_depth=max_queue_depth,
                max_wait_seconds=max_wait_seconds,
            )

    def _document_generation_active_worker_count(
        db_path: Path,
        *,
        conn: Any | None = None,
    ) -> int:
        with document_generation_scheduler_lock:
            local_active_workers = document_generation_active_workers
        return max(
            local_active_workers,
            _running_document_generation_job_count(db_path, conn=conn),
        )

    def _running_document_generation_job_count(
        db_path: Path,
        *,
        conn: Any | None = None,
    ) -> int:
        return count_active_running_workflow_jobs(
            db_path,
            job_type="document_generation",
            conn=conn,
        )

    def _estimated_new_document_generation_wait_seconds(
        *,
        queue_depth: int,
        active_workers: int,
        worker_cap: int,
    ) -> int:
        average_seconds = report_generation_estimation_seconds(
            _positive_int_env(
                REPORT_GENERATION_AVG_SECONDS_ENV,
                DEFAULT_REPORT_GENERATION_AVG_SECONDS,
            )
        )
        return estimate_report_generation_wait_seconds(
            queue_position=queue_depth + 1,
            active_workers=active_workers,
            worker_cap=worker_cap,
            average_seconds=average_seconds,
        )

    def _raise_document_generation_queue_busy(
        *,
        queue_depth: int,
        active_workers: int,
        worker_cap: int,
        estimated_wait_seconds: int,
        max_queue_depth: int,
        max_wait_seconds: int,
    ) -> None:
        retry_after_seconds = max(
            5,
            min(
                300,
                estimated_wait_seconds
                or report_generation_estimation_seconds(
                    _positive_int_env(
                        REPORT_GENERATION_AVG_SECONDS_ENV,
                        DEFAULT_REPORT_GENERATION_AVG_SECONDS,
                    )
                ),
            ),
        )
        raise HTTPException(
            status_code=429,
            detail={
                "code": "report_generation_queue_full",
                "message": "보고서 생성 요청이 많아 잠시 뒤 다시 시도해 주세요.",
                "queue_depth": queue_depth,
                "active_workers": active_workers,
                "worker_cap": worker_cap,
                "estimated_wait_seconds": estimated_wait_seconds,
                "max_queue_depth": max_queue_depth,
                "max_wait_seconds": max_wait_seconds,
                "retry_after_seconds": retry_after_seconds,
            },
            headers={"Retry-After": str(retry_after_seconds)},
        )

    def _report_generation_worker_count() -> int:
        return _positive_int_env(
            REPORT_GENERATION_WORKERS_ENV,
            DEFAULT_REPORT_GENERATION_WORKERS,
        )

    def _report_queue_max_depth() -> int:
        return _nonnegative_int_env(REPORT_QUEUE_MAX_DEPTH_ENV, DEFAULT_REPORT_QUEUE_MAX_DEPTH)

    def _report_queue_max_wait_seconds() -> int:
        return _nonnegative_int_env(
            REPORT_QUEUE_MAX_WAIT_SECONDS_ENV,
            DEFAULT_REPORT_QUEUE_MAX_WAIT_SECONDS,
        )

    def _positive_int_env(name: str, default: int) -> int:
        raw_value = os.environ.get(name, str(default)).strip()
        try:
            parsed = int(raw_value)
        except ValueError:
            return max(1, default)
        return max(1, parsed)

    def _nonnegative_int_env(name: str, default: int) -> int:
        raw_value = os.environ.get(name, str(default)).strip()
        try:
            parsed = int(raw_value)
        except ValueError:
            return max(0, default)
        return max(0, parsed)

    def _report_live_stream_enabled() -> bool:
        raw_value = os.environ.get(REPORT_LIVE_STREAM_ENABLED_ENV, "1").strip().lower()
        if not raw_value:
            return True
        return raw_value in {"1", "true", "yes", "on"}

    def _job_token_stream_enabled() -> bool:
        raw_value = os.environ.get(JOB_TOKEN_STREAM_ENABLED_ENV)
        default_enabled = (
            os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE", "").strip().lower()
            != "internal-prod"
        )
        if raw_value is None:
            return default_enabled
        normalized = raw_value.strip().lower()
        if not normalized:
            return default_enabled
        return normalized in {"1", "true", "yes", "on"}

    def _workflow_progress_payload(
        event: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        progress: dict[str, Any] = {"stage": event, "message": message}
        if not data:
            return progress
        for key, value in data.items():
            key_text = str(key)
            if key_text in WORKFLOW_PROGRESS_EXCLUDED_KEYS:
                continue
            if key_text.endswith(("_text", "_markdown", "_body")):
                continue
            progress[key_text] = value
        return progress

    def _job_token_delta_payload(
        *,
        job_id: str,
        event: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = data or {}
        stream_kind = {
            "draft_delta": "draft",
            "image_analysis_delta": "image_analysis",
            "section_delta": "section",
        }.get(event, "body")
        payload: dict[str, Any] = {
            "job_id": job_id,
            "message": message,
            "source_event": event,
            "stream_kind": stream_kind,
            "delta": str(data.get("delta") or ""),
        }
        for key in ("section_index", "section_heading"):
            if key in data:
                payload[key] = data[key]
        return payload

    def _job_token_done_payload(
        *,
        job_id: str,
        event: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = data or {}
        stream_kind = {
            "draft_done": "draft",
            "image_analysis_done": "image_analysis",
            "section_done": "section",
        }.get(event, "body")
        payload: dict[str, Any] = {
            "job_id": job_id,
            "message": message,
            "source_event": event,
            "stream_kind": stream_kind,
        }
        for key in ("section_index", "section_heading"):
            if key in data:
                payload[key] = data[key]
        return payload

    def _start_live_document_generation_job(
        job_id: str,
        event_queue: Queue[dict[str, Any]],
    ) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            generated_session_id = ""

            def cancel_checker() -> bool:
                latest = context.latest()
                return latest is None or latest.status == "cancelled"

            def queue_event(
                event: str,
                message: str,
                data: dict[str, Any] | None = None,
            ) -> None:
                payload = {
                    "event": event,
                    "message": message,
                    "job_id": context.job_id,
                    "cancel_url": f"/api/jobs/{context.job_id}/cancel",
                }
                if data:
                    payload.update(data)
                event_queue.put(payload)
                if event in {"section_delta", "draft_delta"}:
                    return
                progress = {"stage": event, "message": message}
                if data:
                    progress.update(
                        {
                            key: value
                            for key, value in data.items()
                            if key not in {"data", "delta", "cancel_url"}
                        }
                    )
                context.heartbeat(progress=progress)

            try:
                payload = context.job.payload or {}
                request_payload = payload.get("request")
                headers = payload.get("headers")
                model_profile_payload = payload.get("model_profile")
                template_snapshot_payload = payload.get("template_snapshot")
                input_safety_receipt = payload.get("input_safety_receipt")
                if not isinstance(request_payload, dict) or not isinstance(headers, dict):
                    raise WorkflowPayloadValidationError(
                        code="invalid_job_payload",
                        message="작업 입력을 확인하지 못했어요. 다시 시도해 주세요.",
                    )
                request_payload = _hydrate_generation_request_payload(
                    request_payload,
                    owner_user_id=context.job.owner_user_id,
                    tenant_id=context.job.tenant_id,
                )
                model_profile_snapshot = (
                    ModelProfile(**model_profile_payload)
                    if isinstance(model_profile_payload, dict)
                    else None
                )
                generation_request = GenerateDocumentRequest.model_validate(request_payload)
                token = _ACTIVE_WORKFLOW_JOB_ID.set(context.job_id)
                try:
                    response = _generate_document_response(
                        generation_request,
                        _workflow_request_from_job_payload(payload, context.job),
                        progress_callback=queue_event,
                        model_profile_snapshot=model_profile_snapshot,
                        template_snapshot=(
                            {
                                str(key): str(value)
                                for key, value in template_snapshot_payload.items()
                            }
                            if isinstance(template_snapshot_payload, dict)
                            else None
                        ),
                        input_safety_receipt=(
                            input_safety_receipt
                            if isinstance(input_safety_receipt, dict)
                            else None
                        ),
                        require_input_safety_receipt=True,
                        stream_markdown=True,
                        cancel_checker=cancel_checker,
                    )
                finally:
                    _ACTIVE_WORKFLOW_JOB_ID.reset(token)
                generated_session_id = response.session_id
                if cancel_checker():
                    delete_session(generated_session_id)
                    queue_event("cancelled", "문서 작성을 중단했어요.")
                    return
                succeeded = runner_finish_workflow_job_succeeded_if_current(
                    context=context,
                    discard_result=lambda: delete_session(generated_session_id),
                    result={
                        "session_id": response.session_id,
                        "revision": response.revision,
                        "template_id": response.template_id,
                        "warnings": response.warnings,
                        "output_safety_receipt": response.output_safety_receipt,
                    },
                )
                if succeeded:
                    queue_event(
                        "ready",
                        "편집 화면을 준비하고 있어요.",
                        data={"data": response.model_dump(mode="json")},
                    )
                else:
                    queue_event("cancelled", "문서 작성을 중단했어요.")
            except GenerationCancelledError:
                if generated_session_id:
                    delete_session(generated_session_id)
                cancel_workflow_job(
                    db_path,
                    context.job_id,
                    message="문서 작성을 중단했어요.",
                )
                queue_event("cancelled", "문서 작성을 중단했어요.")
            except ReportPromptSafetyError as exc:
                if generated_session_id:
                    delete_session(generated_session_id)
                context.finish_failed(_report_prompt_safety_job_error(exc))
                queue_event("failed", exc.user_message)
            except Exception as exc:
                if generated_session_id:
                    delete_session(generated_session_id)
                detail = str(exc)
                context.finish_failed(
                    {
                        "code": "document_generation_live_stream_failed",
                        "error_code": "document_generation_live_stream_failed",
                        "message": detail,
                        "user_message": _generation_failure_message(detail),
                        "retryable": False,
                    }
                )
                queue_event(
                    "failed",
                    _generation_failure_message(detail),
                    data={"data": {"detail": detail}},
                )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
            thread_name_prefix="hwp-pretext-live-document-generation",
        )

    def _start_preview_refresh_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            payload = context.job.payload or {}
            session_id = str(payload.get("session_id") or "")
            headers = payload.get("headers")
            if not session_id or not isinstance(headers, dict):
                raise WorkflowPayloadValidationError(
                    code="invalid_preview_refresh_payload",
                    message="미리보기 갱신 작업 입력을 확인하지 못했어요.",
                )
            context.heartbeat(
                progress={
                    "stage": "rendering",
                    "message": "문서 미리보기를 다시 확인하고 있어요.",
                }
            )
            latest = context.latest()
            if latest is not None and latest.status == "cancelled":
                return
            session = load_session(session_id)
            template_snapshot_payload = payload.get("template_snapshot")
            template_dir = _template_dir_from_snapshot(
                {
                    str(key): str(value)
                    for key, value in template_snapshot_payload.items()
                }
                if isinstance(template_snapshot_payload, dict)
                else None
            )
            if template_dir is not None:
                session = replace(session, template_dir=template_dir)
            base_revision = context.job.base_revision
            candidate_payload = read_payload(session)
            workflow_request = _workflow_request_from_job_payload(payload, context.job)
            render_options = _render_options_for_request(
                workflow_request
            )
            candidate_artifact_id = f"preview-refresh-{context.job_id}"
            build_candidate_preview(
                session,
                payload=candidate_payload,
                render_options=render_options,
                candidate_artifact_id=candidate_artifact_id,
            )
            with session_write_lock(
                db_path,
                session_id=session.session_id,
                owner_job_id=context.job_id,
            ) as lease:
                latest = context.latest()
                if latest is not None and latest.status == "cancelled":
                    return
                if base_revision is not None and session_revision(session) != base_revision:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "문서가 바뀌어 미리보기를 다시 만들지 않았어요. "
                            "현재 문서를 기준으로 다시 시도해 주세요."
                        ),
                    )
                if read_payload(session) != candidate_payload:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "문서 내용이 바뀌어 미리보기를 다시 만들지 않았어요. "
                            "현재 문서를 기준으로 다시 시도해 주세요."
                        ),
                    )
                validate_session_write_lock(db_path, lease)
                preview = promote_candidate_preview_artifact(
                    session,
                    candidate_artifact_id=candidate_artifact_id,
                    after_payload=candidate_payload,
                    publish_lease_token=lease.fencing_token,
                )
                if preview is None:
                    raise RuntimeError("미리보기 후보 산출물을 확인하지 못했어요.")
            runner_finish_workflow_job_succeeded_if_current(
                context=context,
                session_id=session.session_id,
                expected_revision=base_revision,
                current_revision_loader=lambda current_session_id: session_revision(
                    load_session(current_session_id)
                ),
                result={
                    "session_id": session.session_id,
                    "revision": session_revision(session),
                    "preview_version": preview.preview_version,
                },
            )
            _record_audit_event(
                workflow_request,
                event_type="preview_job",
                session_id=session.session_id,
                revision=session_revision(session),
                job_id=context.job_id,
            )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    @app.post(
        "/api/document/generate/job",
        response_model=WorkflowJobCreateResponse,
    )
    def enqueue_document_generation_job(
        request: GenerateDocumentRequest,
        http_request: Request,
    ) -> WorkflowJobCreateResponse:
        request = request.model_copy(
            update={"template_id": canonical_template_id(request.template_id)}
        )
        _raise_if_template_blocked(request.template_id)
        service_owner = _require_service_template_access(
            request.template_id,
            http_request,
        )
        input_safety_receipt = _validate_generation_request_before_persistence(
            request,
            http_request,
        )
        current_user = resolve_current_user(http_request)
        model_profile = resolve_model_profile(
            document_index_path(DEFAULT_SESSION_ROOT),
            request.template_id,
            owner_user_id=current_user.user_id if _proxy_auth_required() else "",
            tenant_id=current_user.tenant_id,
        )
        db_path = _workflow_db_path()
        idempotency_key = _workflow_idempotency_key(request, http_request)
        existing_job = get_idempotent_workflow_job(
            db_path,
            job_type="document_generation",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            idempotency_key=idempotency_key,
        )
        if existing_job is not None:
            if existing_job.status == "queued":
                _dispatch_document_generation_jobs()
                existing_job = get_workflow_job(db_path, existing_job.job_id) or existing_job
            return workflow_job_create_response(existing_job, db_path=db_path)
        job = create_workflow_job_with_admission(
            db_path,
            job_type="document_generation",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            idempotency_key=idempotency_key,
            admission_check=lambda conn: _ensure_document_generation_queue_admission(
                db_path,
                conn=conn,
            ),
            payload={
                "request": _generation_request_payload_for_workflow(
                    request,
                    current_user=current_user,
                ),
                "headers": _workflow_headers_from_request(http_request),
                "current_user": _workflow_user_context_from_current_user(current_user),
                "model_profile": model_profile.model_dump(),
                "template_snapshot": template_snapshot_for_template(request.template_id),
                "input_safety_receipt": input_safety_receipt,
                "service_owner": service_owner,
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _dispatch_document_generation_jobs()
            job = get_workflow_job(db_path, job.job_id) or job
        return workflow_job_create_response(job, db_path=db_path)

    @app.post(
        "/api/document/{session_id}/preview-refresh/job",
        response_model=WorkflowJobCreateResponse,
    )
    def enqueue_preview_refresh_job(
        session_id: str,
        http_request: Request,
    ) -> WorkflowJobCreateResponse:
        session = _load_accessible_session(session_id, http_request, action="write")
        current_user = resolve_current_user(http_request)
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="preview_refresh",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            session_id=session.session_id,
            base_revision=session_revision(session),
            idempotency_key=_workflow_idempotency_key(
                GenerateDocumentRequest(template_id=session.template_id),
                http_request,
            ),
            payload={
                "session_id": session.session_id,
                "headers": _workflow_headers_from_request(http_request),
                "current_user": _workflow_user_context_from_current_user(current_user),
                "template_snapshot": _template_snapshot_from_session_manifest(session),
            },
            max_attempts=1,
        )
        if job.status == "queued":
            _start_preview_refresh_job(job.job_id)
        return workflow_job_create_response(job, db_path=_workflow_db_path())

    @app.post(
        "/api/maintenance/cleanup/job",
        response_model=WorkflowJobCreateResponse,
    )
    def enqueue_artifact_cleanup_job(http_request: Request) -> WorkflowJobCreateResponse:
        current_user = resolve_current_user(http_request)
        job = create_workflow_job(
            _workflow_db_path(),
            job_type="artifact_cleanup",
            owner_user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            idempotency_key=_chat_job_idempotency_key(http_request),
            payload={"scope": "expired_artifacts"},
            max_attempts=1,
        )
        if job.status == "queued":
            _start_artifact_cleanup_job(job.job_id)
        return workflow_job_create_response(job, db_path=_workflow_db_path())

    @app.post("/api/document/generate/live-stream")
    def generate_document_live_stream(
        request: GenerateDocumentRequest,
        http_request: Request,
    ) -> StreamingResponse:
        if not _report_live_stream_enabled():
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "report_generation_live_stream_disabled",
                    "message": "보고서 생성은 대기열 작업으로 요청해 주세요.",
                    "job_endpoint": "/api/document/generate/job",
                },
            )
        input_safety_receipt = _validate_generation_request_before_persistence(
            request,
            http_request,
        )
        return StreamingResponse(
            _generate_document_live_stream_events(
                request,
                http_request,
                input_safety_receipt=input_safety_receipt,
            ),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _generate_document_live_stream_events(
        request: GenerateDocumentRequest,
        http_request: Request,
        *,
        input_safety_receipt: dict[str, Any],
    ):
        event_queue: Queue[dict[str, Any]] = Queue()
        job = None
        terminal_sent = False
        try:
            request = request.model_copy(
                update={"template_id": canonical_template_id(request.template_id)}
            )
            _raise_if_template_blocked(request.template_id)
            service_owner = _require_service_template_access(
                request.template_id,
                http_request,
            )
            current_user = resolve_current_user(http_request)
            model_profile = resolve_model_profile(
                document_index_path(DEFAULT_SESSION_ROOT),
                request.template_id,
                owner_user_id=current_user.user_id if _proxy_auth_required() else "",
                tenant_id=current_user.tenant_id,
            )
            job = create_workflow_job(
                _workflow_db_path(),
                job_type="document_generation_live_stream",
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                payload={
                    "request": _generation_request_payload_for_workflow(
                        request,
                        current_user=current_user,
                    ),
                    "headers": _workflow_headers_from_request(http_request),
                    "current_user": _workflow_user_context_from_current_user(current_user),
                    "model_profile": model_profile.model_dump(),
                    "template_snapshot": template_snapshot_for_template(request.template_id),
                    "input_safety_receipt": input_safety_receipt,
                    "service_owner": service_owner,
                },
                max_attempts=1,
            )
            if job.status == "queued":
                _start_live_document_generation_job(job.job_id, event_queue)
            while True:
                try:
                    payload = event_queue.get(timeout=15)
                except Empty:
                    current = get_workflow_job(_workflow_db_path(), job.job_id)
                    if current is None:
                        payload = {
                            "event": "failed",
                            "message": "문서 작업을 찾지 못했어요. 다시 시도해 주세요.",
                            "job_id": job.job_id,
                            "cancel_url": f"/api/jobs/{job.job_id}/cancel",
                            "data": {"detail": "workflow job missing"},
                        }
                    elif current.status in {"failed", "cancelled", "expired"}:
                        detail = str(
                            (current.error or {}).get("user_message")
                            or (current.error or {}).get("message")
                            or ""
                        )
                        payload = {
                            "event": "cancelled"
                            if current.status == "cancelled"
                            else "failed",
                            "message": (
                                "문서 작성을 중단했어요."
                                if current.status == "cancelled"
                                else _generation_failure_message(detail)
                            ),
                            "job_id": job.job_id,
                            "cancel_url": f"/api/jobs/{job.job_id}/cancel",
                            "data": {"detail": detail},
                        }
                    else:
                        payload = {
                            "event": "heartbeat",
                            "message": "문서를 계속 작성하고 있어요.",
                            "job_id": job.job_id,
                            "cancel_url": f"/api/jobs/{job.job_id}/cancel",
                        }
                event = str(payload.get("event") or "")
                if event in {"ready", "failed", "cancelled"}:
                    terminal_sent = True
                yield json.dumps(payload, ensure_ascii=False) + "\n"
                if terminal_sent:
                    break
        except GeneratorExit:
            if job is not None and not terminal_sent:
                cancel_workflow_job(
                    _workflow_db_path(),
                    job.job_id,
                    message="문서 작성을 중단했어요.",
                )
            raise
        except Exception as exc:
            detail = str(exc)
            terminal_sent = True
            yield json.dumps(
                {
                    "event": "failed",
                    "message": _generation_failure_message(detail),
                    "data": {"detail": detail},
                },
                ensure_ascii=False,
            ) + "\n"
        finally:
            if not terminal_sent and job is not None:
                cancel_workflow_job(
                    _workflow_db_path(),
                    job.job_id,
                    message="문서 작성을 중단했어요.",
                )

    def _admin_press_release_example_metadata(session_id: str) -> dict[str, Any]:
        try:
            session = load_session(session_id)
            manifest = read_manifest(session)
        except (FileNotFoundError, ValueError, OSError):
            return {}
        metadata = manifest.get("generation_metadata")
        return dict(metadata) if isinstance(metadata, dict) else {}

    def _ensure_admin_press_release_example_history(
        request: Request,
        current_user: CurrentUser,
    ) -> None:
        if not _is_admin_user(request):
            return
        existing_items = list_sessions(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            limit=200,
        )
        try:
            session, _preview = materialize_tutorial_session(
                document_kind=PRESS_RELEASE_TEMPLATE_ID,
                current_user=current_user,
                purpose="admin_example",
            )
        except TutorialBundleError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "tutorial_bundle_unavailable",
                    "message": str(exc),
                },
            ) from exc
        manifest = read_manifest(session)
        if not str(manifest.get("saved_at") or "").strip():
            save_session(session, current_user=current_user)
        for item in existing_items:
            if item.session_id == session.session_id:
                continue
            metadata = _admin_press_release_example_metadata(item.session_id)
            if metadata.get("source_kind") != "admin_example":
                continue
            try:
                delete_session(item.session_id)
            except (FileNotFoundError, OSError):
                continue

    @app.get("/api/document/history", response_model=list[DocumentHistoryItem])
    def get_document_history(
        request: Request,
        limit: int = Query(default=100, ge=1, le=200),
    ) -> list[DocumentHistoryItem]:
        current_user = resolve_current_user(request)
        _ensure_admin_press_release_example_history(request, current_user)
        session_items = [
            DocumentHistoryItem(
                session_id=item.session_id,
                template_id=item.template_id,
                template_name=_template_name_for_history(item.template_id),
                title=item.title,
                updated_at=item.updated_at,
                saved_at=item.saved_at or None,
                preview_version=item.preview_version,
                warning_count=item.warning_count,
                attachment_count=item.attachment_count,
                model_name=item.model_name,
                model_provider=item.model_provider,
                generation_mode=item.generation_mode,
                status=(
                    item.status
                    if item.status in {"ready", "missing", "failed", "processing"}
                    else "ready"
                ),
            )
            for item in list_sessions(
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                limit=limit,
            )
        ]
        job_items = [
            _document_generation_job_history_item(job)
            for job in list_workflow_jobs(
                _workflow_db_path(),
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                statuses=["queued", "running"],
                limit=50,
            )
            if job.job_type == "document_generation"
        ]
        return sorted(
            [*job_items, *session_items],
            key=lambda item: item.updated_at or "",
            reverse=True,
        )[:limit]

    def _document_generation_job_history_item(job) -> DocumentHistoryItem:
        response = workflow_job_response(job, db_path=_workflow_db_path())
        display = response.display or {}
        result = response.result if isinstance(response.result, dict) else {}
        payload = job.payload if isinstance(job.payload, dict) else {}
        request_payload = payload.get("request") if isinstance(payload.get("request"), dict) else {}
        model_profile = payload.get("model_profile") if isinstance(payload.get("model_profile"), dict) else {}
        template_id = str(display.get("template_id") or "").strip() or GENERAL_REPORT_TEMPLATE_ID
        template_name = str(display.get("template_name") or "").strip() or _template_name_for_history(template_id)
        return DocumentHistoryItem(
            item_type="job",
            session_id=str(result.get("session_id") or ""),
            job_id=job.job_id,
            job_type=job.job_type,
            template_id=template_id,
            template_name=template_name,
            title=str(display.get("title") or template_name or "문서 생성 작업").strip(),
            updated_at=job.updated_at or job.created_at,
            saved_at=None,
            preview_version="",
            warning_count=0,
            attachment_count=0,
            model_name=str(model_profile.get("model") or ""),
            model_provider=str(model_profile.get("provider") or ""),
            generation_mode=str(request_payload.get("generation_mode") or ""),
            status=job.status if job.status in {"queued", "running"} else "processing",
            status_url=f"/api/jobs/{job.job_id}",
            cancel_url=f"/api/jobs/{job.job_id}/cancel",
            resume_url=response.resume_url,
            result_url=response.result_url,
            queue_position=response.queue_position,
            estimated_wait_seconds=response.estimated_wait_seconds,
            estimated_wait_label=response.estimated_wait_label,
            progress=response.progress,
        )

    def _template_name_for_history(template_id: str) -> str:
        try:
            return templates.get(canonical_template_id(template_id), include_archived=True).summary.template_name
        except FileNotFoundError:
            return ""

    def _document_title_for_session_detail(session, manifest: dict[str, Any]) -> str:
        try:
            payload = read_payload(session)
        except Exception:
            payload = {}
        return document_title_from_payload_manifest(
            payload if isinstance(payload, dict) else {},
            manifest,
            repository_template_name=_template_name_for_history(session.template_id),
        )

    def _document_session_detail(session) -> DocumentSessionDetail:
        manifest = read_manifest(session)
        preview = read_preview(session)
        document_title = _document_title_for_session_detail(session, manifest)
        preview_source = dict(preview.source or {})
        preview_source["document_title"] = document_title
        preview = preview.model_copy(update={"source": preview_source})
        return DocumentSessionDetail(
            session_id=session.session_id,
            template_id=session.template_id,
            title=document_title,
            preview=preview,
            revision=session_revision(session),
            source_of_truth=source_of_truth_from_manifest(manifest),
            payload_projection=_payload_projection_response(manifest),
            attachments=[_attachment_response(record) for record in list_attachments(session)],
            warnings=list(manifest.get("warnings") or []),
            generation_metadata=_public_generation_metadata(
                dict(manifest.get("generation_metadata") or {})
            ),
            runtime_provenance=dict(manifest.get("runtime_provenance") or {}),
            runtime_build_diagnostic=runtime_build_diagnostic_from_manifest(manifest),
            saved_at=manifest.get("saved_at"),
            template_status=_template_status_for_session(session, manifest),
            status=(
                str(manifest.get("status") or "ready")
                if str(manifest.get("status") or "ready")
                in {"ready", "missing", "failed", "processing"}
                else "ready"
            ),
            active_pending_patch=_read_active_pending_patch(session),
            markdown_view=_document_markdown_view(session),
        )

    @app.post(
        "/api/tutorial/report/session",
        response_model=DocumentSessionDetail,
    )
    def open_tutorial_document_session(
        body: TutorialDocumentSessionRequest,
        request: Request,
    ) -> DocumentSessionDetail:
        current_user = resolve_current_user(request)
        try:
            session, _preview = materialize_tutorial_session(
                document_kind=body.document_kind,
                current_user=current_user,
                reset=body.reset,
            )
            _require_session_access(session, current_user, action="write")
            return _document_session_detail(session)
        except TutorialBundleError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "tutorial_bundle_unavailable",
                    "message": str(exc),
                },
            ) from exc

    @app.get("/api/document/{session_id}", response_model=DocumentSessionDetail)
    def get_document_session(session_id: str, request: Request) -> DocumentSessionDetail:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return _document_session_detail(session)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/api/assistant/uploaded-hwpx/{session_id}/structure",
        response_model=UploadedHwpxStructureResponse,
    )
    def get_assistant_uploaded_hwpx_structure(
        session_id: str,
        request: Request,
        detail: Literal["summary", "full"] = Query(default="summary"),
    ) -> UploadedHwpxStructureResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            _require_uploaded_hwpx_session(session)
            manifest = read_manifest(session)
            payload = read_payload(session)
            structure = uploaded_hwpx_structure_summary(
                payload,
                warnings=[str(item) for item in manifest.get("warnings") or []],
                detail=detail,
            )
            return UploadedHwpxStructureResponse(
                session_id=session.session_id,
                revision=session_revision(session),
                structure=structure,
                warnings=list(structure.get("warnings") or []),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/assistant/uploaded-hwpx/{session_id}/paragraph/insert/preview",
        response_model=PatchDocumentResponse,
    )
    def preview_assistant_uploaded_hwpx_paragraph_insert(
        session_id: str,
        request: UploadedHwpxParagraphInsertPreviewRequest,
        http_request: Request,
    ) -> PatchDocumentResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_uploaded_hwpx_session(session)
            _require_payload_projection_current(session)
            _check_expected_revision(session, request.expected_revision)
            text = request.text.strip()
            if not text:
                raise ValueError("추가할 문단 내용을 입력해 주세요.")
            payload = read_payload(session)
            anchor_index, anchor_entry, anchor_path = _uploaded_hwpx_anchor_entry(
                payload,
                anchor_json_path=request.anchor_json_path,
                anchor_paragraph_id=request.anchor_paragraph_id,
            )
            anchor = anchor_entry.get("_anchor") if isinstance(anchor_entry.get("_anchor"), dict) else {}
            if not bool(anchor.get("editable", True)) or str(anchor.get("container") or "") in {"header", "footer"}:
                raise ValueError("머리말이나 꼬리말 영역에는 문단을 자동으로 추가하지 않아요.")
            anchor_paragraph_id = str(anchor.get("paragraph_id") or "").strip()
            if not anchor_paragraph_id:
                raise ValueError("문단 anchor를 확인하지 못했어요.")
            style_source_id = _uploaded_hwpx_style_source_paragraph_id(
                payload,
                anchor_index=anchor_index,
                position=request.position,
                explicit_json_path=request.style_source_json_path,
                explicit_paragraph_id=request.style_source_paragraph_id,
            )
            updated_payload = copy.deepcopy(payload)
            paragraphs = updated_payload.get("paragraphs")
            if not isinstance(paragraphs, list):
                raise ValueError("업로드 문서 문단 목록을 확인하지 못했어요.")
            insert_index = anchor_index if request.position == "before" else anchor_index + 1
            paragraphs.insert(
                insert_index,
                inserted_paragraph_payload_entry(
                    text=text,
                    anchor_paragraph_id=anchor_paragraph_id,
                    position=request.position,
                    style_source_paragraph_id=style_source_id,
                ),
            )
            changed_path = f"paragraphs[{insert_index}].text"
            warnings = [
                "문단 추가 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
                "선택한 위치 주변의 문단 양식을 기준으로 새 문단을 넣었어요.",
            ]
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="uploaded_hwpx_paragraph_insert",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[changed_path],
                before_text="",
                after_text=text,
                warnings=warnings,
                render_options=_render_options_for_request(http_request),
            )
            _record_audit_event(
                http_request,
                event_type="preview",
                session_id=session.session_id,
                revision=session_revision(session),
                changed_paths=[changed_path],
                metadata={
                    "source_kind": "uploaded_hwpx",
                    "operation": "insert_paragraph",
                    "anchor_path": anchor_path,
                },
            )
            return PatchDocumentResponse(
                session_id=session.session_id,
                preview=read_preview(session),
                pending_patch=pending_patch,
                warnings=warnings,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/sharing", response_model=DocumentSharingResponse)
    def get_document_sharing(session_id: str, request: Request) -> DocumentSharingResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return _sharing_response(session, read_manifest(session))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/document/{session_id}/sharing", response_model=DocumentSharingResponse)
    def put_document_sharing(
        session_id: str,
        request: DocumentSharingRequest,
        http_request: Request,
    ) -> DocumentSharingResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="delete")
            owner_job_id = _request_job_id("sharing-update")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ):
                    manifest = update_session_acl(
                        session,
                        read_user_ids=request.read_user_ids,
                        write_user_ids=request.write_user_ids,
                    )
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
            _record_audit_event(
                http_request,
                event_type="settings_update",
                session_id=session.session_id,
                revision=session_revision(session),
                changed_paths=["acl"],
                metadata={"scope": "sharing"},
            )
            return _sharing_response(session, manifest)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/document/{session_id}/save", response_model=SaveDocumentResponse)
    def save_document_session(session_id: str, request: Request) -> SaveDocumentResponse:
        try:
            current_user = resolve_current_user(request)
            session = _load_accessible_session(session_id, request, action="write")
            owner_job_id = _request_job_id("session-save")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ):
                    manifest = save_session(session, current_user=current_user)
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
            saved_at = str(manifest.get("saved_at") or "")
            if is_template_id(session.template_id, MAJOR_WORK_TEMPLATE_ID):
                _enqueue_major_work_index_job(
                    current_user=current_user,
                    reason=f"save:{session.session_id}:{session_revision(session)}",
                )
            _record_audit_event(
                request,
                event_type="save",
                session_id=session.session_id,
                revision=session_revision(session),
            )
            return SaveDocumentResponse(
                session_id=session.session_id,
                template_id=session.template_id,
                saved_at=saved_at,
                updated_at=str(manifest.get("updated_at") or saved_at),
                revision=session_revision(session),
                source_of_truth=source_of_truth_from_manifest(manifest),
                payload_projection=_payload_projection_response(manifest),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/hwpx")
    def get_document_hwpx(
        session_id: str,
        request: Request,
        filename: str | None = Query(default=None),
    ) -> FileResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        _require_service_session_token(session, request)
        hwpx_path = read_active_hwpx_path(session)
        if not hwpx_path.exists():
            raise HTTPException(
                status_code=404,
                detail=f"편집할 HWPX 문서를 찾지 못했어요: {session_id}",
            )
        _record_audit_event(
            request,
            event_type="editor_hwpx_read",
            session_id=session.session_id,
            revision=session_revision(session),
        )
        return FileResponse(
            path=hwpx_path,
            media_type="application/vnd.hancom.hwpx",
            filename=_download_filename(
                filename,
                fallback=f"{session.template_id}-{session.session_id}.hwpx",
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.put("/api/document/{session_id}/hwpx", response_model=EditorHwpxSaveResponse)
    async def put_document_hwpx(
        session_id: str,
        request: Request,
        expected_revision: int = Query(..., ge=0),
        filename: str | None = Query(default=None),
    ) -> EditorHwpxSaveResponse:
        try:
            current_user = resolve_current_user(request)
            session = _load_accessible_session(session_id, request, action="write")
            content = await _bounded_upload_body(
                request,
                max_bytes=MAX_UPLOADED_HWPX_SIZE_BYTES,
                label="HWPX 문서",
            )
            source_filename = _download_filename(
                filename or request.headers.get("x-document-filename"),
                fallback=f"{session.template_id}-{session.session_id}.hwpx",
            )
            owner_job_id = _request_job_id("editor-hwpx-save")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ) as lease:
                    _check_expected_revision(session, expected_revision)
                    validate_session_write_lock(_workflow_db_path(), lease)
                    preview, manifest, _structure = promote_editor_exported_hwpx(
                        session,
                        content=content,
                        source_filename=source_filename,
                        increment_revision=True,
                        publish_lease_token=lease.fencing_token,
                        client_verification_version=(
                            request.headers.get("x-rhwp-save-verification") or None
                        ),
                        client_runtime_provenance={
                            "rhwp_crate_version": request.headers.get(
                                "x-rhwp-crate-version", ""
                            ),
                            "rhwp_source_commit": request.headers.get(
                                "x-rhwp-source-commit", ""
                            ),
                            "wasm_sha256": request.headers.get("x-rhwp-wasm-sha256", ""),
                            "rhwp_studio_build_id": request.headers.get(
                                "x-rhwp-studio-build-id", ""
                            ),
                        },
                        save_current_user=current_user,
                    )
                    document_title = _document_title_for_session_detail(session, manifest)
                    preview_source = dict(preview.source or {})
                    preview_source["document_title"] = document_title
                    preview = preview.model_copy(update={"source": preview_source})
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
            saved_at = str(manifest.get("saved_at") or "")
            if is_template_id(session.template_id, MAJOR_WORK_TEMPLATE_ID):
                _enqueue_major_work_index_job(
                    current_user=current_user,
                    reason=f"editor-save:{session.session_id}:{session_revision(session)}",
                )
            _record_audit_event(
                request,
                event_type="save",
                session_id=session.session_id,
                revision=session_revision(session),
                metadata={"source": "rhwp_studio", "filename": source_filename},
            )
            return EditorHwpxSaveResponse(
                session_id=session.session_id,
                template_id=session.template_id,
                preview=preview,
                saved_at=saved_at,
                updated_at=str(manifest.get("updated_at") or saved_at),
                revision=session_revision(session),
                source_of_truth=source_of_truth_from_manifest(manifest),
                payload_projection=_payload_projection_response(manifest),
                download_url=f"/api/document/{session.session_id}/download",
                warnings=list(manifest.get("warnings") or []),
                runtime_provenance=dict(manifest.get("runtime_provenance") or {}),
                runtime_build_diagnostic=runtime_build_diagnostic_from_manifest(manifest),
                publication_cleanup=dict(manifest.get("publication_cleanup") or {}),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/document/{session_id}")
    def delete_document_session(session_id: str, request: Request) -> dict[str, str]:
        try:
            session = _load_accessible_session(session_id, request, action="delete")
            cleanup_service_owner = _cleanup_service_owner_for_request(
                session,
                request,
            )
            manifest = read_manifest(session)
            cleanup_tenant_id = str(
                manifest.get("tenant_id") or "local_tenant"
            )
            owner_job_id = _request_job_id("session-delete")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ):
                    revision = session_revision(session)
                    delete_session(session_id)
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
            if cleanup_service_owner:
                record_document_audit_event(
                    document_index_path(DEFAULT_SESSION_ROOT),
                    event_type="delete",
                    actor_user_id=f"service:{cleanup_service_owner}",
                    tenant_id=cleanup_tenant_id,
                    session_id=session_id,
                    session_revision=revision,
                )
            else:
                _record_audit_event(
                    request,
                    event_type="delete",
                    session_id=session_id,
                    revision=revision,
                )
            return {"session_id": session_id, "status": "deleted"}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/document/{session_id}/attachments", response_model=AttachmentResponse)
    async def upload_document_attachment(
        session_id: str,
        request: Request,
        filename: str | None = Query(default=None),
    ) -> AttachmentResponse:
        source_filename = filename or request.headers.get("x-attachment-filename") or "attachment"
        try:
            session = _load_accessible_session(session_id, request, action="write")
            current_user = resolve_current_user(request)
            content = await _bounded_upload_body(
                request,
                max_bytes=MAX_EDITOR_UPLOAD_SIZE_BYTES,
                label="첨부 파일",
            )
            _ensure_attachment_aggregate_quota(
                current_user=current_user,
                incoming_size_bytes=len(content),
            )
            if len(list_attachments(session)) >= MAX_ATTACHMENT_COUNT:
                raise ValueError(
                    f"첨부 파일은 한 문서에 {MAX_ATTACHMENT_COUNT}개까지 추가할 수 있어요."
                )
            record = save_attachment(
                session,
                filename=source_filename,
                content=content,
                content_type=request.headers.get("content-type"),
                extract_immediately=False,
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
            )
            job = _enqueue_attachment_extract_job(
                current_user=current_user,
                attachment_root=session.session_dir / "attachments",
                attachment_id=record.attachment_id,
                session_id=session.session_id,
            )
            return _attachment_response(
                record,
                job_id=job.job_id,
                status_url=f"/api/document/{session_id}/attachments/{record.attachment_id}",
            )
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/attachments/{attachment_id}", response_model=AttachmentResponse)
    def get_document_attachment(
        session_id: str,
        attachment_id: str,
        request: Request,
    ) -> AttachmentResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return _attachment_response(get_session_attachment(session, attachment_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/attachments/{attachment_id}/content")
    def get_document_attachment_content(
        session_id: str,
        attachment_id: str,
        request: Request,
    ) -> Response:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return _image_attachment_content_response(
                get_session_attachment(session, attachment_id)
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/attachments", response_model=list[AttachmentResponse])
    def get_document_attachments(session_id: str, request: Request) -> list[AttachmentResponse]:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return [_attachment_response(record) for record in list_attachments(session)]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/document/{session_id}/attachments/{attachment_id}")
    def delete_document_attachment(session_id: str, attachment_id: str, request: Request) -> dict[str, str]:
        try:
            session = _load_accessible_session(session_id, request, action="write")
            owner_job_id = _request_job_id("attachment-delete")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ):
                    delete_session_attachment(session, attachment_id)
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
            return {"attachment_id": attachment_id, "status": "deleted"}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/preview")
    def get_preview(session_id: str, request: Request) -> Any:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            return read_preview(session).model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/document/{session_id}/patch", response_model=PatchDocumentResponse)
    def patch_document(
        session_id: str,
        request: PatchDocumentRequest,
        http_request: Request,
    ) -> PatchDocumentResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            if not isinstance(current_value, str):
                raise ValueError(f"선택한 위치가 텍스트가 아니에요: {request.json_path}")
            if request.mode == "spacing":
                return _preview_spacing_patch(session_id=session_id, request=request)

            if request.mode == "replace":
                replacement_text = request.instruction.strip()
                if not replacement_text:
                    raise ValueError("적용할 수정 문구를 입력해 주세요.")
                patch, patch_preview = _build_text_patch_preview(
                    session=session,
                    json_path=json_path,
                    before_text=current_value,
                    after_text=replacement_text,
                )
                rewrite_warnings: list[str] = []
            else:
                render_options = _render_options_for_patch_request(request, http_request)
                rewrite = _build_rewrite_preview(
                    session=session,
                    json_path=json_path,
                    instruction=request.instruction,
                    selected_text=current_value,
                    reference_snippets=[],
                    rewrite_provider=resolved_rewrite_provider,
                    render_options=render_options,
                    stored_render_options=(
                        render_options.model_dump(mode="json")
                        if request.layout_intent == "one_line_reduction"
                        else None
                    ),
                )
                replacement_text = rewrite.after_text
                patch = rewrite.patch
                patch_preview = rewrite.patch_preview
                rewrite_warnings = list(rewrite.warnings)
                preview = rewrite.preview
                pending_patch = rewrite.pending_patch
                warnings = rewrite_warnings
                return PatchDocumentResponse(
                    session_id=session_id,
                    patch=patch,
                    patch_preview=patch_preview,
                    preview=preview,
                    pending_patch=pending_patch,
                    warnings=warnings,
                )
            updated_payload = set_value_by_json_path(
                payload,
                json_path,
                replacement_text,
            )
            updated_payload = _sync_press_release_body_payload(
                updated_payload,
                json_path,
            )
            warnings = [
                *rewrite_warnings,
                "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
            ]
            render_options = _render_options_for_patch_request(request, http_request)
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind=f"text_{request.mode}",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[json_path],
                before_text=current_value,
                after_text=replacement_text,
                patch=patch,
                patch_preview=patch_preview,
                provider=(rewrite.provider if request.mode == "rewrite" else None),
                warnings=warnings,
                render_options=render_options,
                stored_render_options=(
                    render_options.model_dump(mode="json")
                    if request.layout_intent == "one_line_reduction"
                    else None
                ),
            )
            preview = read_preview(session)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except EditRewriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return PatchDocumentResponse(
            session_id=session_id,
            patch=patch,
            patch_preview=patch_preview,
            preview=preview,
            pending_patch=pending_patch,
            warnings=warnings,
        )

    @app.post(
        "/api/document/{session_id}/rhwp/selection/rewrite",
        response_model=RhwpSelectionRewriteResponse,
    )
    def rewrite_rhwp_selection(
        session_id: str,
        request: RhwpSelectionRewriteRequest,
        http_request: Request,
    ) -> RhwpSelectionRewriteResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            selected_text = request.selected_text.strip()
            instruction = request.instruction.strip()
            if not selected_text:
                raise ValueError("수정할 문장을 먼저 선택해 주세요.")
            if not instruction:
                raise ValueError("선택한 문장을 어떻게 바꿀지 알려 주세요.")
            json_path = "rhwp_selection"
            reference_snippets: list[str] = []
            if request.action_kind == "press_release_direct_quote":
                if not is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                    raise ValueError("직접 인용 전환은 보도자료 문서에서만 사용할 수 있어요.")
                payload = read_payload(session)
                json_path, institutional_text = _validate_rhwp_direct_quote_selection_context(
                    payload=payload,
                    selected_text=selected_text,
                    selection_context=request.selection_context or {},
                )
                reference_snippets = [
                    "선택한 문단은 보도자료 기관 입장 문단으로 확인되었습니다.",
                    f"기관 입장 원문:\n{institutional_text}",
                ]

            provider = resolved_rewrite_provider or get_edit_rewrite_provider()
            result = provider.rewrite(
                EditRewriteRequest(
                    current_text=selected_text,
                    instruction=instruction,
                    json_path=json_path,
                    template_id=session.template_id,
                    selected_text=selected_text,
                    reference_snippets=reference_snippets,
                    cancel_checker=_active_workflow_cancel_checker(),
                )
            )
            replacement_text = result.replacement_text.strip()
            if _uses_public_document_rewrite_normalization(session.template_id):
                replacement_text = _normalize_unmarked_first_triangle_item(replacement_text)
            if not replacement_text:
                raise ValueError("AI가 바꿀 문장을 반환하지 않았어요. 선택 범위를 줄여 다시 시도해 주세요.")
            return RhwpSelectionRewriteResponse(
                session_id=session_id,
                replacement_text=replacement_text,
                provider=RewriteProviderInfo(
                    name=result.provider,
                    model=result.model,
                    reason=result.reason,
                ),
                warnings=list(result.warnings),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except EditRewriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/rhwp/title/rewrite",
        response_model=RhwpTitleRewriteResponse,
    )
    def rewrite_rhwp_title(
        session_id: str,
        request: RhwpTitleRewriteRequest,
        http_request: Request,
    ) -> RhwpTitleRewriteResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            if is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                document_type = "press_release"
                title_path = "제목"
            elif is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
                document_type = "general_report"
                title_path = "보고서_제목"
            else:
                raise ValueError("이 문서 양식에서는 제목 추천을 지원하지 않아요.")
            selected_text = request.selected_text.strip()
            instruction = request.instruction.strip()
            if not selected_text:
                raise ValueError("제목을 먼저 선택해 주세요.")
            if not instruction:
                raise ValueError("제목을 어떻게 바꿀지 알려 주세요.")
            _validate_rhwp_title_selection_context(
                selected_text=selected_text,
                selection_context=request.selection_context or {},
            )
            candidate_text = str(request.candidate_text or "").strip()
            if request.candidate_index is not None and candidate_text:
                return RhwpTitleRewriteResponse(
                    session_id=session_id,
                    messages=[
                        {
                            "role": "assistant",
                            "content": "선택한 제목 후보를 적용할 수 있어요.",
                        }
                    ],
                    replacement_text=candidate_text,
                    title_recommendations={},
                    warnings=[],
                )
            payload = read_payload(session)
            manifest = read_manifest(session)
            provider = _structured_generation_provider(
                session=session,
                preferred_provider=resolved_rewrite_provider,
            )
            if document_type == "press_release":
                context = _press_release_evidence_context(
                    session,
                    manifest,
                    require_source=False,
                )
                recommendations = recommend_press_release_titles(
                    provider=provider,
                    source_title=str(context.get("source_title") or ""),
                    source_text=str(context.get("source_text") or ""),
                    current_title=selected_text,
                    body_text="\n\n".join(_press_release_body_parts(payload)) or str(payload.get("본문") or ""),
                    instruction=instruction,
                ).model_dump(mode="json")
            else:
                recommendations = recommend_general_report_titles(
                    provider=provider,
                    current_title=selected_text,
                    body_text=_general_report_title_body_text(payload),
                    instruction=instruction,
                ).model_dump(mode="json")
            recommendations["document_type"] = document_type
            recommendations["instruction"] = instruction
            recommendations["title_path"] = title_path
            candidates = recommendations.get("candidates") or []
            if request.candidate_index is not None:
                index = int(request.candidate_index)
                if index < 0 or index >= len(candidates):
                    raise ValueError("선택한 제목 후보를 찾지 못했어요.")
                selected_title = str(candidates[index].get("title") or "").strip()
                if not selected_title:
                    raise ValueError("선택한 제목 후보가 비어 있어요.")
                return RhwpTitleRewriteResponse(
                    session_id=session_id,
                    messages=[
                        {
                            "role": "assistant",
                            "content": "선택한 제목 후보를 적용할 수 있어요.",
                        }
                    ],
                    replacement_text=selected_title,
                    title_recommendations={},
                    warnings=[],
                )
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": "제목 후보 3개를 제안합니다",
                "title_recommendations": recommendations,
            }
            return RhwpTitleRewriteResponse(
                session_id=session_id,
                messages=[assistant_message],
                replacement_text="",
                title_recommendations=recommendations,
                warnings=[],
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/patch/apply-direct",
        response_model=PendingPatchApplyResponse,
    )
    def apply_direct_patch(
        session_id: str,
        request: DirectPatchApplyRequest,
        http_request: Request,
    ) -> PendingPatchApplyResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            owner_job_id = _request_job_id("direct-apply")
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            if not isinstance(current_value, str):
                raise ValueError(f"선택한 위치가 텍스트가 아니에요: {request.json_path}")
            _check_expected_text(current_value, request.expected_before_text)
            replacement_text = request.replacement_text.strip()
            if not replacement_text:
                raise ValueError("적용할 수정 문구를 입력해 주세요.")
            if replacement_text == current_value.strip():
                raise ValueError("선택한 텍스트와 동일한 수정안은 적용할 수 없어요.")
            patch, patch_preview = _build_text_patch_preview(
                session=session,
                json_path=json_path,
                before_text=current_value,
                after_text=replacement_text,
            )
            updated_payload = set_value_by_json_path(payload, json_path, replacement_text)
            updated_payload = _sync_press_release_body_payload(updated_payload, json_path)
            render_options = _render_options_for_request(http_request)
            candidate_artifact_id = owner_job_id
            build_candidate_preview(
                session,
                payload=updated_payload,
                render_options=render_options,
                candidate_artifact_id=candidate_artifact_id,
            )
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ) as lease:
                    _check_expected_revision(session, request.expected_revision)
                    if read_payload(session) != payload:
                        raise HTTPException(
                            status_code=409,
                            detail="문서가 바뀌어 바로 반영하지 않았어요. 현재 문서를 기준으로 다시 시도해 주세요.",
                        )
                    validate_session_write_lock(_workflow_db_path(), lease)
                    preview = promote_candidate_preview_artifact(
                        session,
                        candidate_artifact_id=candidate_artifact_id,
                        after_payload=updated_payload,
                        increment_revision=True,
                        publish_lease_token=lease.fencing_token,
                    )
                    if preview is None:
                        raise RuntimeError("바로 반영할 후보 산출물을 확인하지 못했어요.")
                    return PendingPatchApplyResponse(
                        session_id=session_id,
                        preview=preview,
                        revision=session_revision(session),
                        patch=patch,
                        patch_preview=patch_preview,
                        warnings=["문서에 바로 반영했어요."],
                    )
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/paragraph/delete/preview",
        response_model=PatchDocumentResponse,
    )
    def preview_paragraph_delete(
        session_id: str,
        request: ParagraphDeletePreviewRequest,
        http_request: Request,
    ) -> PatchDocumentResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            before_text = _paragraph_delete_before_text(
                current_value,
                json_path=json_path,
                display_path=request.json_path,
            )
            updated_payload = _delete_payload_paragraph_at_json_path(payload, json_path)
            updated_payload = _sync_press_release_body_payload_after_delete(
                updated_payload,
                json_path,
            )
            warnings = [
                "문단 삭제 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
            ]
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="paragraph_delete",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[json_path],
                before_text=before_text,
                after_text="",
                warnings=warnings,
                render_options=_render_options_for_request(http_request),
            )
            preview = read_preview(session)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return PatchDocumentResponse(
            session_id=session_id,
            preview=preview,
            pending_patch=pending_patch,
            warnings=warnings,
        )

    @app.post(
        "/api/document/{session_id}/table/delete/preview",
        response_model=PatchDocumentResponse,
    )
    def preview_table_delete(
        session_id: str,
        request: TableDeletePreviewRequest,
        http_request: Request,
    ) -> PatchDocumentResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            before_text = _table_delete_before_text(current_value, display_path=request.json_path)
            updated_payload = _delete_payload_table_at_json_path(payload, json_path)
            warnings = [
                "표 삭제 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
            ]
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="table_delete",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[json_path],
                before_text=before_text,
                after_text="",
                warnings=warnings,
                render_options=_render_options_for_request(http_request),
            )
            preview = read_preview(session)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return PatchDocumentResponse(
            session_id=session_id,
            preview=preview,
            pending_patch=pending_patch,
            warnings=warnings,
        )

    @app.post(
        "/api/document/{session_id}/table/transpose/preview",
        response_model=PatchDocumentResponse,
    )
    def preview_table_transpose(
        session_id: str,
        request: TableTransposePreviewRequest,
        http_request: Request,
    ) -> PatchDocumentResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
                raise ValueError("표 회전은 일반보고 문서의 구조화된 표에서만 사용할 수 있어요.")
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            if not isinstance(current_value, dict):
                raise ValueError(f"선택한 위치가 표 데이터가 아니에요: {request.json_path}")
            replacement_table = transpose_table_payload(current_value)
            updated_payload = set_value_by_json_path(payload, json_path, replacement_table)
            warnings = [
                "표 방향을 바꾼 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
            ]
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="table_transpose",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[json_path],
                warnings=warnings,
                render_options=_render_options_for_request(http_request),
            )
            preview = read_preview(session)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return PatchDocumentResponse(
            session_id=session_id,
            preview=preview,
            pending_patch=pending_patch,
            warnings=warnings,
        )

    @app.post(
        "/api/document/{session_id}/pending-patch/apply",
        response_model=PendingPatchApplyResponse,
        response_model_exclude_none=True,
    )
    def apply_pending_patch(
        session_id: str,
        request: PendingPatchApplyRequest,
        http_request: Request,
    ) -> PendingPatchApplyResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            owner_job_id = _request_job_id("pending-apply")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ) as lease:
                    pending_patch_id = _pending_patch_id_from_request(request)
                    record = _read_pending_patch_record(session, pending_patch_id)
                    base_revision = int(record.get("base_revision") or 0)
                    expected_revision = (
                        request.expected_revision
                        if request.expected_revision is not None
                        else base_revision
                    )
                    _check_expected_revision(session, expected_revision)
                    before_payload = record.get("before_payload")
                    after_payload = record.get("after_payload")
                    is_uploaded_hwpx = _is_uploaded_hwpx_session_for_payload_policy(session)
                    if not is_uploaded_hwpx and (before_payload is None or after_payload is None):
                        raise ValueError("적용할 수정안 payload가 비어 있어요.")
                    current_payload = read_payload(session)
                    if before_payload is not None and current_payload != before_payload:
                        raise HTTPException(
                            status_code=409,
                            detail=_pending_patch_conflict_message(
                                changed_paths=[
                                    str(item) for item in record.get("changed_paths") or []
                                ],
                            ),
                        )
                    candidate_artifact_id = str(record.get("candidate_artifact_id") or "")
                    validate_session_write_lock(_workflow_db_path(), lease)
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
                        raise RuntimeError("수정안 후보 산출물을 확인하지 못했어요.")
                    metadata_updates = record.get("metadata_updates") or {}
                    if metadata_updates:
                        update_session_generation_metadata(session, metadata_updates)
                    revision = session_revision(session)
                    _mark_pending_patch_applied(
                        session,
                        pending_patch_id,
                        revision=revision,
                        changed_paths=[
                            str(item) for item in record.get("changed_paths") or []
                        ],
                    )
                    _discard_pending_patch(session, pending_patch_id)
                    changed_paths = [str(item) for item in record.get("changed_paths") or []]
                    _record_audit_event(
                        http_request,
                        event_type="apply",
                        session_id=session.session_id,
                        revision=revision,
                        changed_paths=changed_paths,
                        metadata={"pending_patch_id": pending_patch_id},
                    )
                    return PendingPatchApplyResponse(
                        session_id=session_id,
                        preview=preview,
                        revision=revision,
                        patch=DocumentPatch.model_validate(record["patch"]) if record.get("patch") else None,
                        patch_preview=PatchPreview.model_validate(record["patch_preview"]) if record.get("patch_preview") else None,
                        warnings=[str(item) for item in record.get("warnings") or []],
                        undo_payload=copy.deepcopy(before_payload)
                        if request.include_undo_payload
                        else None,
                    )
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/document/{session_id}/pending-patch/{pending_patch_id}",
        response_model=PendingPatch,
    )
    def get_pending_patch(
        session_id: str,
        pending_patch_id: str,
        request: Request,
    ) -> PendingPatch:
        try:
            session = _load_accessible_session(session_id, request, action="read")
            record = _read_pending_patch_record(session, pending_patch_id)
            return PendingPatch.model_validate(record)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/pending-patch/{pending_patch_id}/hwpx")
    def get_pending_patch_hwpx(
        session_id: str,
        pending_patch_id: str,
        request: Request,
    ) -> FileResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        _require_service_session_token(session, request)
        record = _read_pending_patch_record(session, pending_patch_id)
        candidate_artifact_id = str(record.get("candidate_artifact_id") or "")
        if not candidate_artifact_id:
            raise HTTPException(status_code=404, detail="수정안 HWPX 문서를 찾지 못했어요.")
        candidate_hwpx_path = _pending_patch_dir(
            session,
            candidate_artifact_id,
        ) / "assembled.hwpx"
        if not candidate_hwpx_path.exists():
            raise HTTPException(status_code=404, detail="수정안 HWPX 문서를 찾지 못했어요.")
        _record_audit_event(
            request,
            event_type="pending_patch_hwpx_read",
            session_id=session.session_id,
            revision=session_revision(session),
            changed_paths=[str(item) for item in record.get("changed_paths") or []],
            metadata={"pending_patch_id": pending_patch_id},
        )
        return FileResponse(
            path=candidate_hwpx_path,
            media_type="application/vnd.hancom.hwpx",
            filename=f"{session.template_id}-{session.session_id}-수정안.hwpx",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/document/{session_id}/pending-patch/{pending_patch_id}/cancel")
    def cancel_pending_patch(
        session_id: str,
        pending_patch_id: str,
        request: Request,
    ) -> dict[str, str]:
        try:
            session = _load_accessible_session(session_id, request, action="write")
            _discard_pending_patch(session, pending_patch_id)
            return {"pending_patch_id": pending_patch_id, "status": "cancelled"}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/annotations/explanation",
        response_model=ExplanationAnnotationResponse,
    )
    def add_explanation_annotation(
        session_id: str,
        request: ExplanationAnnotationRequest,
        http_request: Request,
    ) -> ExplanationAnnotationResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            payload = read_payload(session)
            json_path = _resolve_payload_json_path(session.template_id, payload, request.json_path)
            current_value = get_value_by_json_path(payload, json_path)
            if not isinstance(current_value, str):
                raise ValueError(f"선택한 위치가 텍스트가 아니에요: {request.json_path}")
            if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
                raise ValueError("설명 추가는 일반보고 문서에서만 사용할 수 있어요.")
            _general_report_explanation_target(json_path)
            provider = (
                resolved_explanation_annotation_provider
                or get_explanation_annotation_provider()
            )
            result = provider.generate_explanation(
                ExplanationAnnotationProviderRequest(
                    current_text=current_value,
                    instruction=request.instruction,
                    json_path=json_path,
                    template_id=session.template_id,
                )
            )
            explanation_text = _normalize_general_report_explanation_text(result.explanation_text)
            updated_payload = _append_general_report_explanation(
                payload,
                json_path,
                explanation_text,
            )
            provider_info = RewriteProviderInfo(
                name=result.provider,
                model=result.model,
                reason=result.reason,
            )
            warnings = [
                *list(result.warnings),
                "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
            ]
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="explanation_annotation",
                before_payload=payload,
                after_payload=updated_payload,
                changed_paths=[json_path],
                before_text=current_value,
                after_text=explanation_text,
                provider=provider_info,
                warnings=warnings,
                render_options=_render_options_for_request(http_request),
            )
            return ExplanationAnnotationResponse(
                session_id=session_id,
                json_path=json_path,
                explanation_text=explanation_text,
                preview=read_preview(session),
                pending_patch=pending_patch,
                warnings=warnings,
                provider=provider_info,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ExplanationAnnotationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/press-release/evidence/supplement/preview",
        response_model=PressReleaseEvidenceSupplementPreviewResponse,
    )
    def preview_press_release_evidence_supplement(
        session_id: str,
        request: PressReleaseEvidenceSupplementPreviewRequest,
        http_request: Request,
    ) -> PressReleaseEvidenceSupplementPreviewResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            if not is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                raise ValueError("보도자료 문서에서만 보완 재검증을 실행할 수 있어요.")
            payload = read_payload(session)
            manifest = read_manifest(session)
            context = _press_release_evidence_context(
                session,
                manifest,
                require_source=False,
            )
            attachment_text = _session_attachment_text(
                session,
                attachment_ids=request.attachment_ids,
            )
            supplement_text = "\n\n".join(
                part
                for part in [request.supplement_text.strip(), attachment_text]
                if part.strip()
            )
            if not supplement_text:
                raise ValueError("검증할 원문 내용을 입력하거나 원문 파일을 올려 주세요.")
            section_path, section_text = _press_release_section_text_by_label(
                payload,
                request.section_label,
            )
            source_text = _press_release_source_text_with_supplement(
                context,
                supplement_text,
            )
            category_major = _press_release_category_major(context)
            requirement_context = _press_release_evidence_requirement_context(
                category_major=category_major,
                section_label=request.section_label,
                requirement_id=request.requirement_id,
            )
            _store_press_release_evidence_source(
                session_id=session.session_id,
                source_text=source_text,
            )
            rewrite = _build_rewrite_preview(
                session=session,
                json_path=section_path,
                instruction=(
                    "아래 보완 원문에서 선택 문단의 보강 기준과 직접 관련되는 사실만 사용해 "
                    "선택 문단 전체를 보도자료 문체로 다시 작성해 주세요. "
                    "사용자의 요청문, '추가해 주세요', '보완:' 같은 지시 표현은 본문에 쓰지 마세요. "
                    "기존 문단의 핵심 의미는 유지하고, 보강 기준과 관련 없는 내용은 넣지 마세요. "
                    "새로운 사실, 수치, 기관명, 일정은 만들지 마세요. "
                    "보완 원문에 확인 가능한 사실이 충분하지 않으면 기존 문단을 과장하지 말고 "
                    "확인된 범위 안에서만 다듬어 주세요.\n\n"
                    f"{requirement_context}\n\n"
                    f"[보완 원문]\n{supplement_text}"
                ),
                selected_text=section_text,
                reference_snippets=[],
                rewrite_provider=resolved_rewrite_provider,
                create_pending_patch=False,
            )
            section_after_text = rewrite.after_text
            provider = _press_release_text_provider(
                session=session,
                preferred_provider=resolved_rewrite_provider,
            )
            section_audit = evaluate_press_release_section_evidence(
                provider=provider,
                source_title=str(context.get("source_title") or ""),
                source_text=source_text,
                category_major=category_major,
                section_label=request.section_label,
                section_text=section_after_text,
            )
            if section_audit.status != "completed":
                raise ValueError(
                    section_audit.error_message
                    or section_audit.summary
                    or "보완 원문 기준 재검증을 완료하지 못했어요."
                )
            before_payload = payload
            after_payload = set_value_by_json_path(before_payload, section_path, section_after_text)
            after_payload = _sync_press_release_body_payload(after_payload, section_path)
            merged_audit = _merge_press_release_section_audit(
                before_payload.get("_press_release_generation", {}).get("evidence_audit"),
                section_audit.model_dump(mode="json"),
                request.section_label,
            )
            after_payload = _set_press_release_payload_audit(after_payload, merged_audit)
            metadata_updates = {
                "evidence_audit": merged_audit,
                "press_release_evidence_context": _press_release_context_with_supplement(
                    context,
                    request=request,
                    supplement_text=supplement_text,
                ),
            }
            pending_patch = _build_pending_payload_patch(
                session=session,
                kind="press_release_evidence_supplement",
                before_payload=before_payload,
                after_payload=after_payload,
                changed_paths=[section_path],
                before_text=section_text,
                after_text=section_after_text,
                patch=rewrite.patch,
                patch_preview=rewrite.patch_preview,
                provider=rewrite.provider,
                warnings=[
                    "보완 원문을 반영한 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
                    "같은 문단의 구조 기준을 다시 검토했어요.",
                ],
                render_options=_render_options_for_request(http_request),
                metadata_updates=metadata_updates,
            )
            return PressReleaseEvidenceSupplementPreviewResponse(
                session_id=session_id,
                messages=[
                    {
                        "role": "user",
                        "content": request.supplement_text.strip()
                        or _press_release_attachment_supplement_message(request.attachment_ids),
                    },
                    {
                        "role": "assistant",
                        "content": "보완 원문을 반영한 수정안과 재검토 결과를 준비했어요.",
                        "evidence_audit": merged_audit,
                    },
                ],
                preview=read_preview(session),
                pending_patch=pending_patch,
                evidence_audit=merged_audit,
                warnings=pending_patch.warnings,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/press-release/publication-audit",
        response_model=PressReleasePublicationAuditResponse,
    )
    def run_press_release_publication_audit(
        session_id: str,
        request: PressReleasePublicationAuditRequest,
        http_request: Request,
    ) -> PressReleasePublicationAuditResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            if not is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                raise ValueError("공보 규칙 검증은 보도자료 문서에서만 실행할 수 있어요.")
            payload = read_payload(session)
            manifest = read_manifest(session)
            context = _press_release_evidence_context(session, manifest, require_source=False)
            generation_metadata = _public_generation_metadata(
                dict(manifest.get("generation_metadata") or {})
            )
            cached_audit = generation_metadata.get("publication_audit")
            if (
                not request.refresh
                and isinstance(cached_audit, dict)
                and str(cached_audit.get("status") or "") in {"completed", "failed", "skipped"}
            ):
                audit_payload = _normalized_press_release_publication_audit_payload(cached_audit)
                if audit_payload != cached_audit:
                    manifest = update_session_generation_metadata(
                        session,
                        {"publication_audit": audit_payload},
                    )
                    generation_metadata = _public_generation_metadata(
                        dict(manifest.get("generation_metadata") or {})
                    )
            else:
                provider = _press_release_structured_provider(
                    session=session,
                    preferred_provider=resolved_rewrite_provider,
                )
                audit = evaluate_press_release_publication_rules(
                    provider=provider,
                    category_major=_press_release_category_major_from_payload_context(
                        payload,
                        context,
                    ),
                    payload=payload,
                    source_title=str(context.get("source_title") or ""),
                    source_text=str(context.get("source_text") or ""),
                    reference_date=str(generation_metadata.get("reference_date") or ""),
                    date_normalization=(
                        generation_metadata.get("date_normalization")
                        if isinstance(generation_metadata.get("date_normalization"), dict)
                        else payload.get("_press_release_generation", {}).get("date_normalization")
                        if isinstance(payload.get("_press_release_generation"), dict)
                        else {}
                    ),
                )
                audit_payload = audit.model_dump(mode="json")
                manifest = update_session_generation_metadata(
                    session,
                    {"publication_audit": audit_payload},
                )
                generation_metadata = _public_generation_metadata(
                    dict(manifest.get("generation_metadata") or {})
                )
            message = _press_release_publication_audit_message(audit_payload)
            return PressReleasePublicationAuditResponse(
                session_id=session_id,
                messages=[message],
                publication_audit=audit_payload,
                generation_metadata=generation_metadata,
                warnings=[str(item) for item in [audit_payload.get("error_message")] if str(item or "").strip()],
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            audit_payload = {
                "status": "failed",
                "findings": [],
                "summary": "검증을 완료하지 못했어요.",
                "error_message": str(exc),
            }
            return PressReleasePublicationAuditResponse(
                session_id=session_id,
                messages=[_press_release_publication_audit_message(audit_payload)],
                publication_audit=audit_payload,
                generation_metadata={},
                warnings=[str(exc)],
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _preview_document_title_rewrite(
        session_id: str,
        request: DocumentTitleCandidateRequest,
        http_request: Request,
        *,
        allowed_template_id: str | None = None,
        unsupported_message: str = "이 문서 양식에서는 제목 추천을 지원하지 않아요.",
    ) -> DocumentTitleCandidateResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            if allowed_template_id and not is_template_id(
                session.template_id,
                allowed_template_id,
            ):
                raise ValueError(unsupported_message)
            payload = read_payload(session)
            title_path: str
            patch_kind: str
            before_title: str
            if is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                title_path = "제목"
                patch_kind = "press_release_title_rewrite"
                before_title = str(payload.get(title_path) or "")
            elif is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
                title_path = "보고서_제목"
                patch_kind = "general_report_title_rewrite"
                before_title = str(payload.get(title_path) or "")
            else:
                raise ValueError(unsupported_message)

            selected_title = str(request.candidate_text or "").strip()
            recommendations: dict[str, Any] = {}
            if request.candidate_index is None or not selected_title:
                manifest = read_manifest(session)
                provider = _structured_generation_provider(
                    session=session,
                    preferred_provider=resolved_rewrite_provider,
                )
                if is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
                    context = _press_release_evidence_context(
                        session,
                        manifest,
                        require_source=False,
                    )
                    recommendations = recommend_press_release_titles(
                        provider=provider,
                        source_title=str(context.get("source_title") or ""),
                        source_text=str(context.get("source_text") or ""),
                        current_title=before_title,
                        body_text=str(payload.get("본문") or ""),
                        instruction=request.instruction,
                    ).model_dump(mode="json")
                    recommendations["document_type"] = "press_release"
                elif is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
                    recommendations = recommend_general_report_titles(
                        provider=provider,
                        current_title=before_title,
                        body_text=_general_report_title_body_text(payload),
                        instruction=request.instruction,
                    ).model_dump(mode="json")
                    recommendations["document_type"] = "general_report"
                recommendations["instruction"] = request.instruction
                recommendations["title_path"] = title_path
            candidates = recommendations.get("candidates") or []
            pending_patch = None
            if request.candidate_index is not None:
                if not selected_title:
                    index = int(request.candidate_index)
                    if index < 0 or index >= len(candidates):
                        raise ValueError("선택한 제목 후보를 찾지 못했어요.")
                    selected_title = str(candidates[index].get("title") or "").strip()
                if not selected_title:
                    raise ValueError("선택한 제목 후보가 비어 있어요.")
                after_payload = set_value_by_json_path(payload, title_path, selected_title)
                patch, patch_preview = _build_text_patch_preview(
                    session=session,
                    json_path=title_path,
                    before_text=before_title,
                    after_text=selected_title,
                )
                pending_patch = _build_pending_payload_patch(
                    session=session,
                    kind=patch_kind,
                    before_payload=payload,
                    after_payload=after_payload,
                    changed_paths=[title_path],
                    before_text=before_title,
                    after_text=selected_title,
                    patch=patch,
                    patch_preview=patch_preview,
                    warnings=["제목 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."],
                    render_options=_render_options_for_request(http_request),
                )
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": (
                    "제목 후보 3개를 제안합니다"
                    if pending_patch is None
                    else "선택한 제목으로 수정안을 준비했어요."
                ),
            }
            if pending_patch is None:
                assistant_message["title_recommendations"] = recommendations
            return DocumentTitleCandidateResponse(
                session_id=session_id,
                messages=[assistant_message],
                preview=read_preview(session),
                pending_patch=pending_patch,
                title_recommendations=recommendations if pending_patch is None else {},
                warnings=pending_patch.warnings if pending_patch else [],
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/title/rewrite/preview",
        response_model=DocumentTitleCandidateResponse,
    )
    def preview_document_title_rewrite(
        session_id: str,
        request: DocumentTitleCandidateRequest,
        http_request: Request,
    ) -> DocumentTitleCandidateResponse:
        return _preview_document_title_rewrite(session_id, request, http_request)

    @app.post(
        "/api/document/{session_id}/restore-payload",
        response_model=RestorePayloadResponse,
    )
    def restore_document_payload(
        session_id: str,
        request: RestorePayloadRequest,
        http_request: Request,
    ) -> RestorePayloadResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            owner_job_id = _request_job_id("restore-payload")
            try:
                with session_write_lock(
                    _workflow_db_path(),
                    session_id=session.session_id,
                    owner_job_id=owner_job_id,
                ):
                    _check_expected_revision(session, request.expected_revision)
                    before_payload = read_payload(session)
                    pending_patch = _build_pending_payload_patch(
                        session,
                        kind="restore_payload",
                        before_payload=before_payload,
                        after_payload=request.payload,
                        warnings=["수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."],
                        render_options=_render_options_for_request(http_request),
                    )
                    return RestorePayloadResponse(
                        session_id=session_id,
                        preview=read_preview(session),
                        pending_patch=pending_patch,
                    )
            except WorkflowLeaseConflict as exc:
                _raise_lock_conflict(exc)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/chat", response_model=ChatResponse)
    def chat(request: ChatRequest, http_request: Request) -> ChatResponse:
        try:
            _validate_chat_request_limits(request)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if (
            _chat_edit_async_only_mode_enabled()
            and request.session_id
            and not _ACTIVE_WORKFLOW_JOB_ID.get()
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "문서 수정은 백그라운드 작업으로 준비해 주세요. "
                    "현재 문서를 기준으로 다시 요청하면 진행 상태를 이어서 확인할 수 있어요."
                ),
            )
        if request.attached_target is None:
            if request.session_id is None:
                return ChatResponse(
                    session_id=None,
                    messages=[
                        {"role": "user", "content": request.message},
                        {
                            "role": "assistant",
                            "content": (
                                "문서를 만든 뒤 전체 수정 요청을 보내면 바로 "
                                "미리보기에 반영할게요."
                            ),
                        },
                    ],
                )
            try:
                session = _load_accessible_session(request.session_id, http_request, action="write")
                _require_chat_edit_preview_runtime(session)
                payload = read_payload(session)
                inline_reference_request = _inline_reference_chat_request(
                    request=request,
                    template_id=session.template_id,
                    payload=payload,
                )
                effective_request = inline_reference_request or request
                return _chat_intent_response(
                    session=session,
                    request=effective_request,
                    http_request=http_request,
                    payload=payload,
                    snippets=[],
                    attached_target=effective_request.attached_target,
                    templates=templates,
                    rewrite_provider=resolved_rewrite_provider,
                    document_rewrite_provider=resolved_document_rewrite_provider,
                    explanation_annotation_provider=resolved_explanation_annotation_provider,
                    page_fit_planner_provider=resolved_page_fit_planner_provider,
                    chat_intent_router=resolved_chat_intent_router,
                    chat_tool_selector=resolved_chat_tool_selector,
                )
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except OptionalDependencyError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except PressReleaseParagraphAppendError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except DocumentRewriteError as exc:
                try:
                    session = _load_accessible_session(request.session_id, http_request, action="read")
                    payload = read_payload(session)
                    preview = read_preview(session)
                except FileNotFoundError as missing_exc:
                    raise HTTPException(status_code=404, detail=str(missing_exc)) from missing_exc
                document_edit = _failed_document_edit(
                    before_payload=payload,
                    message=str(exc),
                )
                return ChatResponse(
                    session_id=request.session_id,
                    messages=[
                        {"role": "user", "content": request.message},
                        {
                            "role": "assistant",
                            "content": (
                                "문서 전체 수정안을 만들지 못했어요. "
                                "원문은 그대로 두었습니다."
                            ),
                            "document_edit": document_edit,
                        },
                    ],
                    preview=preview,
                    warnings=document_edit["warnings"],
                    document_edit=document_edit,
                )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            session = _load_accessible_session(request.session_id, http_request, action="write")
            _require_chat_edit_preview_runtime(session)
            payload = read_payload(session)
            return _chat_intent_response(
                session=session,
                request=request,
                http_request=http_request,
                payload=payload,
                snippets=[],
                attached_target=request.attached_target,
                templates=templates,
                rewrite_provider=resolved_rewrite_provider,
                document_rewrite_provider=resolved_document_rewrite_provider,
                explanation_annotation_provider=resolved_explanation_annotation_provider,
                page_fit_planner_provider=resolved_page_fit_planner_provider,
                chat_intent_router=resolved_chat_intent_router,
                chat_tool_selector=resolved_chat_tool_selector,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OptionalDependencyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except EditRewriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/document/{session_id}/style-transform/preview",
        response_model=ChatResponse,
    )
    def preview_selected_paragraph_style_transform(
        session_id: str,
        request: SelectedParagraphStyleTransformPreviewRequest,
        http_request: Request,
    ) -> ChatResponse:
        try:
            session = _load_accessible_session(session_id, http_request, action="write")
            _require_payload_projection_current(session)
            payload = read_payload(session)
            instruction = request.instruction.strip() or (
                f"선택 문단을 {request.target_style_key} 양식으로 바꿔줘"
            )
            chat_request = ChatRequest(
                session_id=session_id,
                message=instruction,
                attached_target=request.attached_target,
            )
            return _selected_paragraph_style_transform_chat_response(
                session=session,
                request=chat_request,
                http_request=http_request,
                payload=payload,
                attached_target=request.attached_target,
                instruction=instruction,
                target_style_key=request.target_style_key,
                tool_name=TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _chat_job_idempotency_key(http_request: Request) -> str:
        return (
            http_request.headers.get("x-idempotency-key")
            or http_request.headers.get("idempotency-key")
            or ""
        ).strip()[:160]

    def _chat_job_target_snapshot(
        request: ChatRequest,
        session,
        payload: dict[str, Any],
    ) -> tuple[list[str], str]:
        if request.attached_target is None:
            return [], ""
        json_path = _resolve_payload_json_path(
            session.template_id,
            payload,
            request.attached_target.json_path,
        )
        current_value = get_value_by_json_path(payload, json_path)
        if isinstance(current_value, str):
            return [json_path], current_value
        return [json_path], json.dumps(current_value, ensure_ascii=False, sort_keys=True)

    def _chat_job_result(response: ChatResponse) -> dict[str, Any]:
        pending_patch = response.pending_patch
        assistant_messages = [
            {"role": item.get("role"), "content": item.get("content", "")}
            for item in response.messages
            if item.get("role") == "assistant"
        ]
        return {
            "session_id": response.session_id,
            "messages": assistant_messages,
            "pending_patch_id": pending_patch.pending_patch_id if pending_patch else "",
            "changed_paths": pending_patch.changed_paths if pending_patch else [],
            "candidate_preview_artifact_id": (
                pending_patch.pending_patch_id
                if pending_patch and pending_patch.candidate_preview
                else ""
            ),
            "candidate_preview_available": bool(
                pending_patch and pending_patch.candidate_preview
            ),
            "warnings": response.warnings,
        }

    def _start_chat_edit_preview_job(job_id: str) -> None:
        db_path = _workflow_db_path()

        def task(context) -> None:
            request: ChatRequest | None = None
            reserved = False
            token = None
            cancel_token = None

            def cancel_checker() -> bool:
                latest = context.latest()
                return latest is None or latest.status == "cancelled"

            def finish_base_revision_changed_if_needed() -> bool:
                if request is None or not request.session_id or context.job.base_revision is None:
                    return False
                latest = context.latest()
                if latest is None or latest.status != "running":
                    return False
                try:
                    current_revision = session_revision(load_session(request.session_id))
                except Exception:
                    return False
                if current_revision == context.job.base_revision:
                    return False
                context.finish_failed(
                    base_revision_changed_error_payload(
                        expected_revision=context.job.base_revision,
                        current_revision=current_revision,
                        session_id=request.session_id,
                    )
                )
                return True

            try:
                payload = context.job.payload or {}
                request_payload = payload.get("request")
                headers = payload.get("headers")
                target_paths = [
                    str(item)
                    for item in (payload.get("target_paths") or [])
                    if str(item).strip()
                ]
                if not isinstance(request_payload, dict) or not isinstance(headers, dict):
                    raise WorkflowPayloadValidationError(
                        code="invalid_chat_job_payload",
                        message="수정 작업 입력을 확인하지 못했어요.",
                    )
                request = ChatRequest.model_validate(request_payload)
                workflow_request = _workflow_request_from_job_payload(payload, context.job)
                if not request.session_id:
                    raise HTTPException(status_code=400, detail="문서를 만든 뒤 수정 작업을 요청해 주세요.")
                session = _load_accessible_session(request.session_id, workflow_request, action="write")
                if context.job.base_revision is not None and session_revision(session) != context.job.base_revision:
                    if finish_base_revision_changed_if_needed():
                        return
                    raise HTTPException(
                        status_code=409,
                        detail="문서가 바뀌어 수정 작업을 시작하지 않았어요. 현재 문서를 기준으로 다시 요청해 주세요.",
                    )
                expected_target_snapshot = str(payload.get("target_text_snapshot") or "")
                active_payload = read_payload(session)
                _active_target_paths, active_target_snapshot = _chat_job_target_snapshot(
                    request,
                    session,
                    active_payload,
                )
                if expected_target_snapshot and active_target_snapshot != expected_target_snapshot:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "선택한 내용이 바뀌어 수정 작업을 시작하지 않았어요. "
                            "현재 문서에서 다시 선택해 주세요."
                        ),
                    )
                if _has_active_pending_patch(session):
                    raise HTTPException(
                        status_code=409,
                        detail="이미 준비된 수정안이 있어요. 먼저 적용하거나 취소해 주세요.",
                    )
                reserve_edit_proposal(
                    db_path,
                    session_id=session.session_id,
                    owner_job_id=context.job_id,
                    base_revision=session_revision(session),
                    target_paths=target_paths,
                )
                reserved = True
                if cancel_checker():
                    return
                context.heartbeat(
                    progress={
                        "stage": "editing",
                        "message": "요청한 수정안을 준비하고 있어요.",
                    },
                )
                token = _ACTIVE_WORKFLOW_JOB_ID.set(context.job_id)
                cancel_token = _ACTIVE_WORKFLOW_CANCEL_CHECKER.set(cancel_checker)
                try:
                    response = chat(request, workflow_request)
                except HTTPException:
                    if finish_base_revision_changed_if_needed():
                        return
                    raise
                runner_finish_workflow_job_succeeded_if_current(
                    context=context,
                    session_id=session.session_id,
                    expected_revision=context.job.base_revision,
                    current_revision_loader=lambda current_session_id: session_revision(
                        load_session(current_session_id)
                    ),
                    discard_result=(
                        (
                            lambda: _discard_pending_patch(
                                session,
                                response.pending_patch.pending_patch_id,
                            )
                        )
                        if response.pending_patch is not None
                        else None
                    ),
                    result=_chat_job_result(response),
                )
            except GenerationCancelledError:
                cancel_workflow_job(
                    db_path,
                    context.job_id,
                    message="문서 수정을 중단했어요.",
                )
            finally:
                if cancel_token is not None:
                    _ACTIVE_WORKFLOW_CANCEL_CHECKER.reset(cancel_token)
                if token is not None:
                    _ACTIVE_WORKFLOW_JOB_ID.reset(token)
                if reserved and request is not None and request.session_id:
                    release_edit_proposal(
                        db_path,
                        session_id=request.session_id,
                        owner_job_id=context.job_id,
                    )

        start_workflow_job(
            db_path=db_path,
            job_id=job_id,
            task=task,
            heartbeat_interval_seconds=_workflow_heartbeat_interval_seconds,
        )

    @app.post("/api/chat/job", response_model=WorkflowJobCreateResponse)
    def enqueue_chat_edit_preview_job(
        request: ChatRequest,
        http_request: Request,
    ) -> WorkflowJobCreateResponse:
        try:
            _validate_chat_request_limits(request)
            if not request.session_id:
                raise ValueError("문서를 만든 뒤 수정 작업을 요청해 주세요.")
            session = _load_accessible_session(request.session_id, http_request, action="write")
            _require_chat_edit_preview_runtime(session)
            _require_payload_projection_current(session)
            if _has_active_pending_patch(session):
                raise HTTPException(
                    status_code=409,
                    detail="이미 준비된 수정안이 있어요. 먼저 적용하거나 취소해 주세요.",
                )
            payload = read_payload(session)
            target_paths, target_text_snapshot = _chat_job_target_snapshot(
                request,
                session,
                payload,
            )
            current_user = resolve_current_user(http_request)
            job = create_workflow_job(
                _workflow_db_path(),
                job_type="chat_edit_preview",
                owner_user_id=current_user.user_id,
                tenant_id=current_user.tenant_id,
                session_id=session.session_id,
                base_revision=session_revision(session),
                idempotency_key=_chat_job_idempotency_key(http_request),
                payload={
                    "request": request.model_dump(mode="json"),
                    "headers": _workflow_headers_from_request(http_request),
                    "current_user": _workflow_user_context_from_current_user(current_user),
                    "attached_target": (
                        request.attached_target.model_dump(mode="json")
                        if request.attached_target
                        else None
                    ),
                    "target_paths": target_paths,
                    "target_text_snapshot": target_text_snapshot,
                    "attachment_ids": [item.attachment_id for item in request.attached_files],
                },
                max_attempts=1,
            )
            if job.status == "queued":
                _start_chat_edit_preview_job(job.job_id)
            return workflow_job_create_response(job, db_path=_workflow_db_path())
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/document/{session_id}/download")
    def download_document(
        session_id: str,
        request: Request,
        filename: str | None = Query(default=None),
    ) -> FileResponse:
        try:
            session = _load_accessible_session(session_id, request, action="read")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        _require_service_session_token(session, request)
        hwpx_path = read_active_hwpx_path(session)
        if not hwpx_path.exists():
            raise HTTPException(
                status_code=404,
                detail=f"내보낼 HWPX 문서를 찾지 못했어요: {session_id}",
            )
        _record_audit_event(
            request,
            event_type="download",
            session_id=session.session_id,
            revision=session_revision(session),
        )
        return FileResponse(
            path=hwpx_path,
            media_type="application/vnd.hancom.hwpx",
            filename=_download_filename(
                filename,
                fallback=f"{session.template_id}-{session.session_id}.hwpx",
            ),
        )

    _mount_editor_static(app, repo_root=project_root())
    return app


def _raise_if_template_blocked(template_id: str | None) -> None:
    if load_product_capabilities().is_template_blocked(template_id):
        raise HTTPException(status_code=403, detail=blocked_template_message())


def _mount_editor_static(app: FastAPI, *, repo_root: Path) -> None:
    _register_editor_static_mime_types()
    for editor_dist in _editor_static_candidates(repo_root):
        if editor_dist.is_dir():
            app.mount("/", EditorStaticFiles(directory=editor_dist, html=True), name="editor")
            return


class EditorStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code >= 400:
            return response
        normalized_path = str(path or "").lstrip("/")
        cache_control = _editor_static_cache_control(normalized_path)
        response.headers["Cache-Control"] = cache_control
        if cache_control == _EDITOR_STATIC_REVALIDATE_CACHE:
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response


_EDITOR_STATIC_IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
_EDITOR_STATIC_FONT_CACHE = "public, max-age=2592000"
_EDITOR_STATIC_REVALIDATE_CACHE = "no-cache, must-revalidate"


def _editor_static_cache_control(normalized_path: str) -> str:
    if normalized_path.startswith(("assets/", "rhwp-studio/assets/")):
        return _EDITOR_STATIC_IMMUTABLE_CACHE
    if normalized_path.startswith("rhwp-studio/fonts/"):
        return _EDITOR_STATIC_FONT_CACHE
    return _EDITOR_STATIC_REVALIDATE_CACHE


def _register_editor_static_mime_types() -> None:
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("font/woff", ".woff")
    mimetypes.add_type("font/ttf", ".ttf")
    mimetypes.add_type("font/otf", ".otf")
    mimetypes.add_type("image/png", ".png")
    mimetypes.add_type("application/wasm", ".wasm")


def _editor_static_candidates(repo_root: Path) -> list[Path]:
    candidates: list[Path] = []
    configured = os.getenv("HWP_PRETEXT_EDITOR_DIST_DIR")
    if configured:
        candidates.append(Path(configured))
    candidates.extend(
        [
            repo_root / "apps" / "editor" / "dist",
            Path.cwd() / "apps" / "editor" / "dist",
        ]
    )
    return candidates


def _generation_payload_for_request(
    request: GenerateDocumentRequest,
    *,
    attachment_staging_root: Path,
    model_profile=None,
    template_style_flow_prompt: str = "",
    document_settings: dict[str, Any] | None = None,
    template_repository: TemplateRepository | None = None,
    current_user: Any | None = None,
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    request = request.model_copy(
        update={"template_id": canonical_template_id(request.template_id)}
    )
    _analyze_general_report_images_for_request(
        request,
        attachment_staging_root=attachment_staging_root,
        progress_callback=progress_callback,
        cancel_checker=cancel_checker,
    )
    attachment_text = _staged_attachment_text(
        attachment_staging_root=attachment_staging_root,
        attachment_ids=request.attachment_ids,
    )
    region_police_photo_payloads = (
        _region_police_photo_payloads_from_staged_attachments(
            attachment_staging_root=attachment_staging_root,
            attachment_ids=request.attachment_ids,
        )
        if is_region_police_template_id(request.template_id)
        else []
    )
    general_report_image_appendix_assets = (
        _general_report_image_appendix_assets_from_staged_attachments(
            attachment_staging_root=attachment_staging_root,
            attachment_ids=request.attachment_ids,
        )
        if is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
        else []
    )
    if general_report_image_appendix_assets:
        attachment_text = _with_general_report_image_evidence_text(
            attachment_text,
            general_report_image_appendix_assets,
        )
    source_text = "\n\n".join(
        part for part in [request.source_text or "", attachment_text] if part.strip()
    )
    if (
        request.attachment_ids
        and not attachment_text.strip()
        and not (request.source_text or "").strip()
        and not region_police_photo_payloads
        and request.payload is None
    ):
        raise ValueError(
            "올린 파일에서 문서 작성에 사용할 텍스트를 읽지 못했어요. "
            "PPTX, DOCX, XLSX, HWPX, PDF, TXT 파일인지 확인하거나 핵심 내용을 직접 입력해 주세요."
        )
    if request.payload is not None:
        payload = request.payload
    elif (
        is_region_police_template_id(request.template_id)
        and (request.region_police_context_text or "").strip()
    ):
        payload = region_police_draft_to_payload(
            _region_police_draft_from_closure_and_context(
                source_text=source_text,
                context_text=request.region_police_context_text or "",
                model_profile=model_profile,
                template_style_flow_prompt=template_style_flow_prompt,
            )
        )
    elif is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID) and (
        source_text.strip() or (request.user_prompt or "").strip() or request.attachment_ids
    ):
        payload = _press_release_payload_from_source_text(
            request,
            model_profile=model_profile,
            attachment_staging_root=attachment_staging_root,
            template_style_flow_prompt=template_style_flow_prompt,
            source_metadata=_staged_attachment_source_metadata(
                attachment_staging_root=attachment_staging_root,
                attachment_ids=request.attachment_ids,
            ),
            evidence_audit_during_generation=press_release_evidence_audit_during_generation(
                document_settings
            ),
            progress_callback=progress_callback,
            stream_markdown=stream_markdown,
            cancel_checker=cancel_checker,
        )
    elif is_template_id(request.template_id, SPEECH_MATERIAL_TEMPLATE_ID) and (
        source_text.strip()
        or request.user_prompt
        or request.speech_material_context
        or request.attachment_ids
    ):
        payload = _speech_material_payload_from_request(
            request,
            source_text=source_text,
            model_profile=model_profile,
            template_style_flow_prompt=template_style_flow_prompt,
            progress_callback=progress_callback,
        )
    elif (
        request.live_llm
        and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
        and source_text.strip()
    ):
        payload = _general_report_payload_from_ai_source_text(
            request,
            attachment_text=attachment_text,
            source_metadata=_staged_attachment_source_metadata(
                attachment_staging_root=attachment_staging_root,
                attachment_ids=request.attachment_ids,
            ),
            model_profile=model_profile,
            template_style_flow_prompt=template_style_flow_prompt,
            progress_callback=progress_callback,
            stream_markdown=stream_markdown,
            cancel_checker=cancel_checker,
        )
    elif (
        request.live_llm
        and source_text.strip()
        and template_repository is not None
        and not _is_builtin_ai_generation_template(request.template_id)
    ):
        payload = _custom_template_payload_from_ai_source_text(
            request,
            source_text=source_text,
            model_profile=model_profile,
            template_style_flow_prompt=template_style_flow_prompt,
            template_repository=template_repository,
        )
    elif source_text.strip():
        payload = _payload_from_source_text(request.template_id, source_text)
    else:
        payload = default_payload_for_template(request.template_id)
    if (
        is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
        and general_report_image_appendix_assets
    ):
        payload = _with_general_report_image_appendix_assets(
            payload,
            general_report_image_appendix_assets,
        )
    if request.payload is None and is_template_id(request.template_id, PRESS_RELEASE_TEMPLATE_ID):
        payload = apply_press_release_user_metadata(payload, current_user=current_user)
    if not is_region_police_template_id(request.template_id):
        return payload
    if _looks_like_region_police_assembly_payload(payload):
        payload = dict(payload)
        for index, photo in enumerate(region_police_photo_payloads[:2], start=1):
            payload.setdefault(f"현장사진_{index}", {"path": photo["path"]})
            payload.setdefault(f"현장사진_{index}_설명", photo["caption"])
        return payload
    if region_police_photo_payloads:
        payload = dict(payload)
        payload["현장사진"] = [*payload.get("현장사진", []), *region_police_photo_payloads][:2]
    return region_police_draft_to_payload(payload)


def _reference_date_for_request(request: GenerateDocumentRequest) -> date:
    raw_value = (request.reference_date or "").strip()
    if raw_value:
        try:
            return date.fromisoformat(raw_value)
        except ValueError as exc:
            raise ValueError("기준일자는 YYYY-MM-DD 형식으로 입력해 주세요.") from exc
    return datetime.now(KST).date()


def _is_builtin_ai_generation_template(template_id: str) -> bool:
    return (
        is_region_police_template_id(template_id)
        or is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID)
        or is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID)
        or is_template_id(template_id, SPEECH_MATERIAL_TEMPLATE_ID)
        or is_template_id(template_id, PRESS_RESULT_ANALYSIS_TEMPLATE_ID)
        or is_template_id(template_id, ISSUE_ANALYSIS_TEMPLATE_ID)
    )


def _custom_template_payload_from_ai_source_text(
    request: GenerateDocumentRequest,
    *,
    source_text: str,
    model_profile,
    template_style_flow_prompt: str,
    template_repository: TemplateRepository,
) -> dict[str, Any]:
    if model_profile is None:
        raise RuntimeError("선택한 양식의 AI 초안 생성 provider가 연결되지 않았어요.")
    detail = template_repository.get(request.template_id)
    provider = LLMProvider(model_profile)
    draft = generate_custom_template_payload_draft(
        provider,
        detail,
        source_text=source_text,
        user_prompt=request.user_prompt or "",
        style_prompt=template_style_flow_prompt,
    )
    generated_payload = _filter_template_sample_payload(
        detail,
        draft.payload,
    )
    try:
        payload = default_payload_for_template(request.template_id)
    except FileNotFoundError:
        payload = _empty_payload_for_template_detail(detail)
    payload.update(generated_payload)
    payload["_custom_template_generation"] = {
        "warnings": list(draft.warnings),
    }
    return payload


def _empty_payload_for_template_detail(detail: TemplatePackageDetail) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for field in detail.content_schema.fields:
        payload[field.key] = ""
    for block in detail.content_schema.repeat_blocks:
        payload[block.block_id] = []
    return payload


def _template_example_preview_payload(
    detail: TemplatePackageDetail,
    request_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    if request_payload:
        return dict(request_payload)
    if detail.sample_payload:
        return dict(detail.sample_payload)
    return _empty_payload_for_template_detail(detail)


def _build_template_example_preview(
    *,
    detail: TemplatePackageDetail,
    payload: dict[str, Any],
    render_options: TemplateRenderOptions,
    temp_prefix: str,
) -> PreviewDocument:
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as temp_dir:
        output_path = Path(temp_dir) / "example.hwpx"
        artifact = _assemble_template_example_artifact(
            detail=detail,
            payload=payload,
            hwpx_path=output_path,
            render_options=render_options,
        )
        return build_preview_document(
            template_id=detail.summary.template_id,
            payload=payload,
            artifact=artifact,
            template_dir=detail.package_dir,
            render_options=render_options,
        )


def _build_template_example_hwpx(
    *,
    detail: TemplatePackageDetail,
    payload: dict[str, Any],
    render_options: TemplateRenderOptions,
    temp_prefix: str,
) -> bytes:
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as temp_dir:
        output_path = Path(temp_dir) / "example.hwpx"
        _assemble_template_example_artifact(
            detail=detail,
            payload=payload,
            hwpx_path=output_path,
            render_options=render_options,
            assembly_mode="template_raw",
        )
        return output_path.read_bytes()


def _assemble_template_example_artifact(
    *,
    detail: TemplatePackageDetail,
    payload: dict[str, Any],
    hwpx_path: Path,
    render_options: TemplateRenderOptions,
    assembly_mode: Literal["legacy_profile", "template_raw"] | None = None,
) -> AssembledDocumentArtifact:
    artifact = assemble_template(
        detail.package_dir,
        payload,
        output_path=hwpx_path,
        render_options=render_options,
        assembly_mode=assembly_mode or template_assembly_mode_for_editor_runtime(),
    )
    return _postprocess_template_example_artifact(
        detail=detail,
        artifact=artifact,
        payload=payload,
        hwpx_path=hwpx_path,
    )


def _postprocess_template_example_artifact(
    *,
    detail: TemplatePackageDetail,
    artifact: AssembledDocumentArtifact,
    payload: dict[str, Any],
    hwpx_path: Path,
) -> AssembledDocumentArtifact:
    if not is_region_police_template_id(detail.summary.template_id):
        return artifact
    result = postprocess_region_police_hwpx(
        hwpx_path,
        payload=payload,
        template_dir=detail.package_dir,
    )
    return artifact.model_copy(
        update={
            "warnings": [*artifact.warnings, *result.warnings],
            "document_ir": parse_hwpx_document(hwpx_path),
        }
    )


def _major_work_embedding_provider() -> LLMProvider:
    return LLMProvider(_major_work_embedding_profile())


def _press_release_reference_embedding_provider() -> LLMProvider:
    role_profile = _configured_role_model_profile(
        "press_release_embedding",
        profile_id="press-release-reference-embedding",
        label="보도자료 참고자료 임베딩",
    )
    if role_profile is not None:
        return LLMProvider(role_profile)
    return _press_release_embedding_provider(_press_release_reference_base_provider())


def _press_release_reference_embedding_model() -> str:
    role_profile = _configured_role_model_profile(
        "press_release_embedding",
        profile_id="press-release-reference-embedding",
        label="보도자료 참고자료 임베딩",
    )
    if role_profile is not None:
        return role_profile.model
    profile = resolve_model_profile(
        document_index_path(DEFAULT_SESSION_ROOT),
        PRESS_RELEASE_TEMPLATE_ID,
    )
    return _press_release_embedding_model(SimpleNamespace(profile=profile))


def _speech_material_reference_embedding_provider() -> LLMProvider:
    role_profile = _configured_role_model_profile(
        "speech_material_embedding",
        profile_id="speech-material-reference-embedding",
        label="말씀자료 참고자료 임베딩",
    )
    if role_profile is not None:
        return LLMProvider(role_profile)
    return _press_release_reference_embedding_provider()


def _speech_material_reference_embedding_model() -> str:
    role_profile = _configured_role_model_profile(
        "speech_material_embedding",
        profile_id="speech-material-reference-embedding",
        label="말씀자료 참고자료 임베딩",
    )
    if role_profile is not None:
        return role_profile.model
    return _press_release_reference_embedding_model()


def _press_release_reference_base_provider() -> LLMProvider:
    return LLMProvider(
        resolve_model_profile(
            document_index_path(DEFAULT_SESSION_ROOT),
            PRESS_RELEASE_TEMPLATE_ID,
        )
    )


def _major_work_embedding_model() -> str:
    return _major_work_embedding_profile().model


def _major_work_embedding_profile() -> ModelProfile:
    if _has_major_work_embedding_env_override():
        return ModelProfile(
            profile_id="major-work-rag",
            label="주요업무 RAG 임베딩",
            provider="openai-compatible",
            model=_env_value(MAJOR_WORK_EMBEDDING_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL,
            base_url=_env_value(MAJOR_WORK_EMBEDDING_BASE_URL_ENV) or "http://127.0.0.1:1234/v1",
            timeout_seconds=_env_float(MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS_ENV, 90.0),
            api_key_env=_env_value(MAJOR_WORK_EMBEDDING_API_KEY_ENV_ENV) or "OPENAI_API_KEY",
        )
    configured_profile = _configured_role_model_profile(
        "major_work_embedding",
        profile_id="major-work-rag",
        label="주요업무 RAG 임베딩",
    )
    if configured_profile is not None:
        return configured_profile
    return ModelProfile(
        profile_id="major-work-rag",
        label="주요업무 RAG 임베딩",
        provider="openai-compatible",
        model=_env_value(MAJOR_WORK_EMBEDDING_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL,
        base_url=_env_value(MAJOR_WORK_EMBEDDING_BASE_URL_ENV) or "http://127.0.0.1:1234/v1",
        timeout_seconds=_env_float(MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS_ENV, 90.0),
        api_key_env=_env_value(MAJOR_WORK_EMBEDDING_API_KEY_ENV_ENV) or "OPENAI_API_KEY",
    )


def _has_major_work_embedding_env_override() -> bool:
    return any(
        _env_value(name)
        for name in (
            MAJOR_WORK_EMBEDDING_MODEL_ENV,
            MAJOR_WORK_EMBEDDING_BASE_URL_ENV,
            MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS_ENV,
            MAJOR_WORK_EMBEDDING_API_KEY_ENV_ENV,
        )
    )


def _speech_material_event_brief_provider() -> LLMProvider:
    configured_profile = _configured_role_model_profile(
        "speech_material_event_brief",
        profile_id="speech-material-event-brief",
        label="말씀자료 행사 정보 추출",
    )
    if configured_profile is None:
        raise RuntimeError(
            "말씀자료 행사 정보 추출 모델 설정이 필요해요. "
            "config/model_endpoints.toml의 [roles]에 speech_material_event_brief를 지정해 주세요."
        )
    return LLMProvider(configured_profile)


def _configured_role_model_profile(
    role: str,
    *,
    profile_id: str,
    label: str,
) -> ModelProfile | None:
    db_profile = resolve_role_model_profile(document_index_path(DEFAULT_SESSION_ROOT), role)
    if db_profile is not None:
        return ModelProfile(
            profile_id=profile_id,
            label=label,
            provider=db_profile.provider,
            model=db_profile.model,
            base_url=db_profile.base_url,
            timeout_seconds=db_profile.timeout_seconds,
            api_key_env=db_profile.api_key_env,
        )
    config = load_model_endpoint_config()
    configured = config.role_profile(role) if config is not None else None
    if configured is None:
        return None
    return ModelProfile(
        profile_id=profile_id,
        label=label,
        provider=configured.provider,
        model=configured.model,
        base_url=configured.base_url,
        timeout_seconds=configured.timeout_seconds,
        api_key_env=configured.api_key_env,
    )


def _env_value(name: str) -> str:
    return os.environ.get(name, "").strip()


def _env_float(name: str, default: float) -> float:
    value = _env_value(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int | None:
    value = _env_value(name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else None


def _env_flag(name: str, *, default: bool = False) -> bool:
    value = _env_value(name).lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _press_release_payload_from_source_text(
    request: GenerateDocumentRequest,
    *,
    model_profile=None,
    attachment_staging_root: Path | None = None,
    template_style_flow_prompt: str = "",
    source_metadata: dict[str, Any] | None = None,
    evidence_audit_during_generation: bool | None = None,
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    provider = None
    if request.live_llm and model_profile is not None:
        provider = LLMProvider(_press_release_generation_profile_with_embedding(model_profile))
    base_payload = default_payload_for_template(request.template_id)
    reference_date = _reference_date_for_request(request)
    source_text = _press_release_source_text_for_request(
        request,
        attachment_staging_root=attachment_staging_root,
    )
    try:
        result = generate_press_release_payload(
            source_text=source_text,
            source_title=request.source_title or "",
            user_prompt=request.user_prompt or "",
            agency_name=request.agency_name or request.user_department or "경찰청",
            live_llm=request.live_llm,
            provider=provider,
            generation_mode=request.generation_mode,
            generation_backend=_generation_backend_from_admin_setting(),
            reference_limit=request.reference_limit,
            base_payload=base_payload,
            reference_index_db_path=document_index_path(DEFAULT_SESSION_ROOT) if request.live_llm else None,
            style_flow_prompt=template_style_flow_prompt,
            source_metadata=source_metadata,
            evidence_audit_during_generation=evidence_audit_during_generation,
            reference_date=reference_date,
            progress_callback=progress_callback,
            stream_markdown=stream_markdown,
            cancel_checker=cancel_checker,
        )
    except StructuredOutputLengthError as exc:
        raise RuntimeError(
            "보도자료 초안이 길이 제한으로 중단됐어요. "
            "입력 자료를 줄이거나 핵심 항목만 남겨 다시 시도해 주세요."
        ) from exc
    except GenerationCancelledError:
        raise
    except Exception as exc:
        if _is_llm_timeout_error(exc):
            raise RuntimeError(
                "보도자료 초안 생성 시간이 초과됐어요. "
                "입력 자료를 줄이거나 잠시 후 다시 시도해 주세요."
            ) from exc
        raise
    return result.payload


def _press_release_generation_profile_with_embedding(model_profile) -> Any:
    embedding_profile = _configured_role_model_profile(
        "press_release_embedding",
        profile_id="press-release-reference-embedding",
        label="보도자료 참고자료 임베딩",
    )
    reranker_profile = _configured_role_model_profile(
        "press_release_reranker",
        profile_id="press-release-source-reranker",
        label="보도자료 원문 근거 재정렬",
    )
    if embedding_profile is None and reranker_profile is None:
        return model_profile
    profile_payload = {
        "profile_id": getattr(model_profile, "profile_id", ""),
        "label": getattr(model_profile, "label", ""),
        "provider": getattr(model_profile, "provider", "openai-compatible"),
        "model": getattr(model_profile, "model", ""),
        "base_url": getattr(model_profile, "base_url", ""),
        "timeout_seconds": getattr(model_profile, "timeout_seconds", 90.0),
        "api_key_env": getattr(model_profile, "api_key_env", "OPENAI_API_KEY"),
    }
    if embedding_profile is not None:
        profile_payload.update(
            embedding_model=embedding_profile.model,
            embedding_base_url=embedding_profile.base_url,
            embedding_api_key_env=embedding_profile.api_key_env,
        )
    if reranker_profile is not None:
        profile_payload.update(
            rerank_model=reranker_profile.model,
            rerank_base_url=reranker_profile.base_url,
            rerank_api_key_env=reranker_profile.api_key_env,
            rerank_timeout_seconds=reranker_profile.timeout_seconds,
        )
    return SimpleNamespace(**profile_payload)


def _general_report_generation_embedding_profile() -> ModelProfile | None:
    if _has_any_env_value(
        GENERAL_REPORT_EMBEDDING_MODEL_ENV,
        GENERAL_REPORT_EMBEDDING_BASE_URL_ENV,
        GENERAL_REPORT_EMBEDDING_API_KEY_ENV_ENV,
        GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV,
    ):
        return None
    return _configured_role_model_profile(
        "general_report_embedding",
        profile_id="general-report-evidence-embedding",
        label="일반보고 근거 임베딩",
    )


def _general_report_generation_reranker_profile() -> ModelProfile | None:
    if _has_any_env_value(
        GENERAL_REPORT_RERANK_MODEL_ENV,
        GENERAL_REPORT_RERANK_BASE_URL_ENV,
        GENERAL_REPORT_RERANK_API_KEY_ENV_ENV,
        GENERAL_REPORT_RERANK_TIMEOUT_SECONDS_ENV,
    ):
        return None
    return _configured_role_model_profile(
        "general_report_reranker",
        profile_id="general-report-evidence-reranker",
        label="일반보고 근거 재정렬",
    )


def _has_any_env_value(*names: str) -> bool:
    return any(_env_value(name) for name in names)


def _speech_material_payload_from_request(
    request: GenerateDocumentRequest,
    *,
    source_text: str,
    model_profile=None,
    template_style_flow_prompt: str = "",
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    provider = None
    if request.live_llm and model_profile is not None:
        provider = LLMProvider(model_profile)
    context_payload = dict(request.speech_material_context or {})
    if request.agency_name and not context_payload.get("agency_name"):
        context_payload["agency_name"] = request.agency_name
    context = SpeechMaterialContext.model_validate(context_payload)
    base_payload = default_payload_for_template(request.template_id)
    result = generate_speech_material_payload(
        context=context,
        source_text=source_text,
        user_prompt=request.user_prompt or "",
        live_llm=request.live_llm,
        provider=provider,
        reference_limit=min(5, max(1, request.reference_limit)),
        base_payload=base_payload,
        style_flow_prompt=template_style_flow_prompt,
        reference_index_db_path=document_index_path(DEFAULT_SESSION_ROOT) if request.live_llm else None,
        reference_embedding_provider=(
            _speech_material_reference_embedding_provider() if request.live_llm else None
        ),
        reference_embedding_model=(
            _speech_material_reference_embedding_model() if request.live_llm else ""
        ),
        document_written_date=request.written_date,
        filename_date=request.filename_date,
        progress_callback=progress_callback,
    )
    return result.payload


def _press_release_source_text_for_request(
    request: GenerateDocumentRequest,
    *,
    attachment_staging_root: Path | None,
) -> str:
    attachment_text = _staged_attachment_text(
        attachment_staging_root=attachment_staging_root,
        attachment_ids=request.attachment_ids,
    )
    return "\n\n".join(
        part for part in [request.source_text or "", attachment_text] if part.strip()
    )


def _session_attachment_text(
    session,
    *,
    attachment_ids: list[str],
) -> str:
    parts: list[str] = []
    unreadable: list[str] = []
    for attachment_id in attachment_ids:
        record = get_session_attachment(session, attachment_id)
        text = attachment_text(record).strip()
        if text:
            parts.append(text)
        else:
            unreadable.append(record.filename)
    if unreadable:
        raise ValueError(
            "올린 원문에서 검증에 사용할 텍스트를 읽지 못했어요. "
            "텍스트를 직접 입력하거나 TXT, HWPX, HWP, PDF, DOCX 파일로 다시 올려 주세요: "
            + ", ".join(unreadable[:3])
        )
    return "\n\n".join(parts)


def _press_release_attachment_supplement_message(attachment_ids: list[str]) -> str:
    count = len([item for item in attachment_ids if str(item or "").strip()])
    if count:
        return f"원문 파일 {count}개를 올렸습니다."
    return ""


def _staged_attachment_text(
    *,
    attachment_staging_root: Path | None,
    attachment_ids: list[str],
) -> str:
    if attachment_staging_root is None or not attachment_ids:
        return ""
    parts: list[str] = []
    for attachment_id in attachment_ids:
        record = get_staged_attachment(
            staging_root=attachment_staging_root,
            attachment_id=attachment_id,
        )
        text = attachment_text(record).strip()
        if text:
            parts.append(f"[참고파일: {record.filename}]\n{text}")
    return "\n\n".join(parts)


def _staged_attachment_source_metadata(
    *,
    attachment_staging_root: Path | None,
    attachment_ids: list[str],
) -> dict[str, Any]:
    if attachment_staging_root is None or not attachment_ids:
        return {}
    documents: list[dict[str, Any]] = []
    for attachment_id in attachment_ids:
        record = get_staged_attachment(
            staging_root=attachment_staging_root,
            attachment_id=attachment_id,
        )
        documents.append(
            {
                "source_id": attachment_id,
                "attachment_id": attachment_id,
                "filename": record.filename,
                "content_type": record.content_type,
                "size_bytes": record.size_bytes,
                "extract_status": record.extract_status,
                "is_truncated": bool(record.is_truncated),
                "original_text_chars": int(record.original_text_chars or 0),
                "used_text_chars": int(record.used_text_chars or 0),
            }
        )
    if not documents:
        return {}
    return {"documents": documents}


def _ensure_staged_attachments_ready(
    *,
    attachment_staging_root: Path | None,
    attachment_ids: list[str],
    current_user: Any | None = None,
) -> None:
    if attachment_staging_root is None or not attachment_ids:
        return
    pending: list[str] = []
    failed: list[str] = []
    for attachment_id in attachment_ids:
        record = get_staged_attachment(
            staging_root=attachment_staging_root,
            attachment_id=attachment_id,
        )
        if current_user is not None:
            tenant_id = str(record.tenant_id or "local_tenant")
            owner_user_id = str(record.owner_user_id or "")
            if tenant_id != current_user.tenant_id:
                raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
            if owner_user_id and owner_user_id != current_user.user_id:
                raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
        status = str(record.extract_status or "unsupported")
        filename = record.filename or attachment_id
        if status == "queued":
            pending.append(filename)
        elif status == "failed":
            failed.append(filename)
    if pending:
        raise ValueError(
            "첨부 파일 내용을 읽고 있어요. 완료된 뒤 문서를 만들어 주세요: "
            + ", ".join(pending[:3])
        )
    if failed:
        raise ValueError(
            "첨부 파일 내용을 읽지 못했어요. 파일을 확인한 뒤 다시 올려 주세요: "
            + ", ".join(failed[:3])
        )


def _general_report_payload_from_ai_source_text(
    request: GenerateDocumentRequest,
    *,
    attachment_text: str,
    source_metadata: dict[str, Any] | None = None,
    model_profile=None,
    template_style_flow_prompt: str = "",
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    reference_date = _reference_date_for_request(request)
    draft_source_text = _general_report_ai_source_text(
        instruction=request.source_text or "",
        attachment_text=attachment_text,
        reference_date=reference_date,
    )
    page_goal = _resolve_general_report_page_goal(
        instruction=request.source_text or "",
        draft_source_text=draft_source_text,
        model_profile=model_profile,
    )
    page_goal = _apply_general_report_default_page_goal(page_goal)
    if page_goal.target_page_count is not None:
        draft_source_text = (
            f"[분량 목표]\n{page_goal.target_page_count}페이지 안에 완결\n\n"
            f"{draft_source_text}"
        )
    content_budget = (
        general_report_content_budget_for_target_pages(page_goal.target_page_count)
        if page_goal.target_page_count is not None
        else None
    )
    embedding_profile = _general_report_generation_embedding_profile()
    reranker_profile = _general_report_generation_reranker_profile()
    try:
        draft = generate_general_report_draft(
            draft_source_text,
            model=getattr(model_profile, "model", None),
            style_flow_prompt=template_style_flow_prompt,
            content_budget=content_budget,
            source_metadata=source_metadata,
            embedding_provider=(
                LLMProvider(embedding_profile) if embedding_profile is not None else None
            ),
            embedding_model=embedding_profile.model if embedding_profile is not None else None,
            rerank_provider=(
                LLMProvider(reranker_profile) if reranker_profile is not None else None
            ),
            rerank_model=reranker_profile.model if reranker_profile is not None else None,
            progress_callback=progress_callback,
            generation_backend="markdown" if stream_markdown else _generation_backend_from_admin_setting(),
            stream_markdown=stream_markdown,
            cancel_checker=cancel_checker,
        )
    except StructuredOutputLengthError as exc:
        raise RuntimeError(
            str(exc)
            or (
                "일반보고 초안이 길이 제한으로 중단됐어요. "
                "입력 자료를 줄이거나 핵심 항목만 남겨 다시 시도해 주세요."
            )
        ) from exc
    except GenerationCancelledError:
        raise
    except Exception as exc:
        if _is_llm_timeout_error(exc):
            raise RuntimeError(
                str(exc)
                or (
                    "일반보고 초안 생성 시간이 초과됐어요. "
                    "입력 자료를 줄이거나 잠시 후 다시 시도해 주세요."
                )
            ) from exc
        raise RuntimeError(
            "일반보고 AI 초안 생성에 실패했어요. "
            "모델 설정과 입력 자료를 확인한 뒤 다시 시도해 주세요."
        ) from exc
    explicit_title = _explicit_general_report_title_for_request(request)
    if explicit_title:
        draft = draft.model_copy(update={"title": explicit_title})
    payload = general_report_draft_to_payload(draft, reference_date=reference_date)
    payload["_general_report_generation"] = {
        "reference_date": reference_date.isoformat(),
        "page_goal": {
            **page_goal.model_dump(mode="json"),
            "source": _page_goal_metadata_source(page_goal),
        },
    }
    return payload


_GENERAL_REPORT_TITLE_DIRECTIVE_LABELS = (
    "보고서_제목",
    "보고서 제목",
    "문서 제목",
    "제목",
)
_GENERIC_GENERAL_REPORT_TITLES = {
    "일반보고",
    "일반 보고",
    "보고서",
    "일반보고 초안",
    "보고서 초안",
}
_QUOTED_TITLE_PATTERN = re.compile(r"[\"'“‘「『](?P<title>[^\"'”’」』]{2,80})[\"'”’」』]")


def _explicit_general_report_title_for_request(
    request: GenerateDocumentRequest,
) -> str:
    source_title = _clean_general_report_title_candidate(request.source_title or "")
    if source_title:
        return source_title
    return _explicit_general_report_title_from_text(request.source_text or "")


def _explicit_general_report_title_from_text(text: str) -> str:
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("-*•○◦▸ ").strip()
        if not line:
            continue
        if not any(label in line for label in _GENERAL_REPORT_TITLE_DIRECTIVE_LABELS):
            continue
        quoted = _QUOTED_TITLE_PATTERN.search(line)
        if quoted:
            title = _clean_general_report_title_candidate(quoted.group("title"))
            if title:
                return title
        for label in _GENERAL_REPORT_TITLE_DIRECTIVE_LABELS:
            title = _general_report_title_after_label(line, label)
            if title:
                return title
    return ""


def _general_report_title_after_label(line: str, label: str) -> str:
    if label not in line:
        return ""
    tail = line.split(label, 1)[1].strip()
    tail = re.sub(r"^(?:은|는|:|：|\s|반드시)+", "", tail).strip()
    if not tail:
        return ""
    tail = re.split(r"\s+(?:로|으로|이다|입니다|한다|작성한다)[.。]?$", tail, maxsplit=1)[0]
    return _clean_general_report_title_candidate(tail)


def _clean_general_report_title_candidate(value: str) -> str:
    title = str(value or "").strip()
    title = title.strip(" \t\r\n\"'“”‘’「」『』:：.,。")
    title = re.sub(r"\s+", " ", title)
    if not title or title in _GENERIC_GENERAL_REPORT_TITLES:
        return ""
    if len(title) > 80:
        return ""
    return title


def _general_report_ai_source_text(
    *,
    instruction: str,
    attachment_text: str,
    reference_date: date,
) -> str:
    parts: list[str] = []
    parts.append(
        "[작성 기준]\n"
        f"기준일자: {reference_date.isoformat()}\n"
        "연도가 없는 일시·날짜는 기준일자의 연도로 해석합니다."
    )
    if instruction.strip():
        parts.append(f"[작성 지시사항]\n{instruction.strip()}")
    if attachment_text.strip():
        parts.append(f"[참고 자료]\n{attachment_text.strip()}")
    return "\n\n".join(parts)


def _is_llm_timeout_error(exc: Exception) -> bool:
    current: BaseException | None = exc
    while current is not None:
        name = current.__class__.__name__.lower()
        if "timeout" in name or "timedout" in name:
            return True
        current = current.__cause__ or current.__context__
    return False


def _resolve_general_report_page_goal(
    *,
    instruction: str,
    draft_source_text: str,
    model_profile=None,
) -> GeneralReportPageGoalIntent:
    rule_target = _target_page_count_from_text(instruction)
    if rule_target is not None:
        return GeneralReportPageGoalIntent(
            target_page_count=rule_target,
            confidence="high",
            reason="rule",
        )
    if not instruction.strip():
        return GeneralReportPageGoalIntent(
            target_page_count=None,
            confidence="low",
            reason="no_instruction",
        )
    try:
        return _classify_general_report_page_goal_with_llm(
            instruction=instruction,
            draft_source_text=draft_source_text,
            model_profile=model_profile,
        )
    except Exception:
        return GeneralReportPageGoalIntent(
            target_page_count=None,
            confidence="low",
            reason="llm_unavailable",
        )


def _classify_general_report_page_goal_with_llm(
    *,
    instruction: str,
    draft_source_text: str,
    model_profile=None,
) -> GeneralReportPageGoalIntent:
    profile = _general_report_page_goal_model_profile(model_profile)
    if profile is None:
        return GeneralReportPageGoalIntent(
            target_page_count=None,
            confidence="low",
            reason="model_profile_unavailable",
        )
    provider = LLMProvider(profile)
    result = provider.generate_structured(
        [
            {
                "role": "system",
                "content": (
                    "너는 일반보고 작성 요청에서 분량 목표만 판별한다. "
                    "반드시 1~3페이지의 명시적 목표가 있을 때만 target_page_count를 채운다. "
                    "'요약해'만으로는 페이지 목표가 아니다. "
                    "'한 장짜리', '1장 분량', '원페이지', '두 쪽 분량'처럼 페이지나 장수 목표가 "
                    "표현된 경우에만 해당 숫자를 반환한다. "
                    "문서 내용 자체를 작성하거나 사실을 추가하지 않는다."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "instruction": instruction,
                        "source_context": draft_source_text[:4000],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            },
        ],
        response_schema=GeneralReportPageGoalIntent,
        temperature=0.0,
        max_tokens=_env_int(
            GENERAL_REPORT_PAGE_GOAL_MAX_TOKENS_ENV,
            DEFAULT_GENERAL_REPORT_PAGE_GOAL_MAX_TOKENS,
        ),
    )
    return GeneralReportPageGoalIntent.model_validate(result)


def _general_report_page_goal_model_profile(model_profile=None):
    configured_profile = _configured_role_model_profile(
        "general_report_page_goal",
        profile_id="general-report-page-goal",
        label="일반보고 분량 목표 판단",
    )
    return configured_profile or model_profile


def _apply_general_report_default_page_goal(
    intent: GeneralReportPageGoalIntent,
) -> GeneralReportPageGoalIntent:
    if intent.target_page_count is not None:
        return intent
    return GeneralReportPageGoalIntent(
        target_page_count=_general_report_default_target_page_count(),
        confidence="medium",
        reason="default",
    )


def _general_report_default_target_page_count() -> int:
    try:
        return get_general_report_default_target_page_count(
            document_index_path(DEFAULT_SESSION_ROOT)
        )
    except Exception:
        return DEFAULT_GENERAL_REPORT_TARGET_PAGE_COUNT


def _page_goal_metadata_source(
    intent: GeneralReportPageGoalIntent,
) -> Literal["rule", "llm", "default", "none"]:
    if intent.reason == "rule":
        return "rule"
    if intent.reason == "default":
        return "default"
    if intent.target_page_count is not None:
        return "llm"
    return "none"


def _target_page_count_from_text(text: str) -> int | None:
    compact = re.sub(r"\s+", "", text or "").lower()
    if not compact:
        return None
    match = re.search(r"([1-3])\s*(?:쪽|페이지|page)", text, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))
    korean_targets = {
        "원페이지": 1,
        "한페이지": 1,
        "한쪽": 1,
        "한장": 1,
        "두페이지": 2,
        "두쪽": 2,
        "세페이지": 3,
        "세쪽": 3,
    }
    for token, page_count in korean_targets.items():
        if token in compact:
            return page_count
    return None


def _sync_press_release_body_payload(payload: dict[str, Any], json_path: str) -> dict[str, Any]:
    if not _is_press_release_body_section_path(json_path):
        return payload
    updated = dict(payload)
    _sync_press_release_legacy_sections(updated, json_path)
    body_parts = _press_release_body_parts(updated)
    if body_parts:
        updated["본문"] = "\n\n".join(body_parts)
    return updated


_PROTECTED_PARAGRAPH_DELETE_FIELDS = {
    "보고서_제목",
    "제목",
    "부서명",
    "작성일자",
    "보도시점",
    "온라인방송보도시점",
}
_NON_PARAGRAPH_DELETE_CONTAINERS = {"tables", "rows", "_markdown_tables", "markdown_tables"}


def _delete_payload_paragraph_at_json_path(
    payload: dict[str, Any],
    json_path: str,
) -> dict[str, Any]:
    tokens = parse_json_path(json_path)
    if _is_protected_paragraph_delete_path(tokens):
        raise ValueError("선택한 대상은 문단 단위 삭제를 지원하지 않아요.")
    if _is_payload_list_block_container_path(tokens):
        updated = copy.deepcopy(payload)
        _delete_payload_list_block_container_at_tokens(updated, tokens)
        return updated
    if len(tokens) >= 3 and isinstance(tokens[-1], str) and isinstance(tokens[-2], int):
        field_name = tokens[-1]
        list_name = tokens[-3]
        is_list_block_item = list_name == "리스트항목목록" and field_name == "리스트항목"
        if not isinstance(list_name, str) or list_name in _NON_PARAGRAPH_DELETE_CONTAINERS:
            raise ValueError("선택한 대상은 문단 단위 삭제를 지원하지 않아요.")
        updated = copy.deepcopy(payload)
        parent = _value_by_tokens(updated, tokens[:-3])
        item_index = tokens[-2]
        if not isinstance(parent, dict):
            raise ValueError("문단 목록 위치를 확인하지 못했어요.")
        items = parent.get(list_name)
        if not isinstance(items, list) or item_index >= len(items):
            raise ValueError("삭제할 문단을 찾지 못했어요.")
        if not isinstance(items[item_index], dict) or not isinstance(
            items[item_index].get(field_name),
            str,
        ):
            raise ValueError("선택한 대상은 텍스트 문단이 아니에요.")
        if is_list_block_item and len(items) == 1:
            _delete_payload_list_block_at_tokens(updated, tokens)
            return updated
        del items[item_index]
        return updated

    if len(tokens) >= 2 and isinstance(tokens[-1], int) and isinstance(tokens[-2], str):
        list_name = tokens[-2]
        if list_name in _NON_PARAGRAPH_DELETE_CONTAINERS:
            raise ValueError("선택한 대상은 문단 단위 삭제를 지원하지 않아요.")
        updated = copy.deepcopy(payload)
        parent = _value_by_tokens(updated, tokens[:-2])
        item_index = tokens[-1]
        if not isinstance(parent, dict):
            raise ValueError("문단 목록 위치를 확인하지 못했어요.")
        items = parent.get(list_name)
        if not isinstance(items, list) or item_index >= len(items):
            raise ValueError("삭제할 문단을 찾지 못했어요.")
        if not isinstance(items[item_index], str):
            raise ValueError("선택한 대상은 텍스트 문단이 아니에요.")
        del items[item_index]
        return updated

    raise ValueError("선택한 대상은 문단 단위 삭제를 지원하지 않아요.")


def _delete_payload_table_at_json_path(
    payload: dict[str, Any],
    json_path: str,
) -> dict[str, Any]:
    tokens = parse_json_path(json_path)
    if not _is_payload_table_path(tokens):
        raise ValueError("선택한 대상은 표 삭제를 지원하지 않아요.")
    updated = copy.deepcopy(payload)
    parent = _value_by_tokens(updated, tokens[:-2])
    list_name = tokens[-2]
    table_index = tokens[-1]
    if not isinstance(parent, dict):
        raise ValueError("표 목록 위치를 확인하지 못했어요.")
    tables = parent.get(list_name)
    if not isinstance(tables, list) or table_index >= len(tables):
        raise ValueError("삭제할 표를 찾지 못했어요.")
    del tables[table_index]
    if not tables:
        parent.pop(list_name, None)
    return updated


def _table_delete_before_text(current_value: Any, *, display_path: str) -> str:
    if isinstance(current_value, str):
        return current_value.strip() or "표"
    if not _is_table_payload(current_value):
        raise ValueError(f"선택한 위치가 표가 아니에요: {display_path}")
    rows = current_value.get("rows")
    if not isinstance(rows, list):
        return "표"
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, list):
            continue
        line = " | ".join(str(cell or "").strip() for cell in row).strip()
        if line:
            lines.append(line)
    return "\n".join(lines) or "빈 표"


def _is_payload_table_path(tokens: list[str | int]) -> bool:
    return (
        len(tokens) >= 2
        and isinstance(tokens[-2], str)
        and tokens[-2] in {"tables", "_tables", "_markdown_tables", "markdown_tables"}
        and isinstance(tokens[-1], int)
    )


def _paragraph_delete_before_text(current_value: Any, *, json_path: str, display_path: str) -> str:
    if isinstance(current_value, str):
        return current_value
    if _is_payload_list_block_container_path(parse_json_path(json_path)) and isinstance(
        current_value,
        dict,
    ):
        return _list_block_delete_preview_text(current_value) or "리스트블록"
    raise ValueError(f"선택한 위치가 텍스트 문단이 아니에요: {display_path}")


def _list_block_delete_preview_text(list_block: dict[str, Any]) -> str:
    items = list_block.get("리스트항목목록")
    if not isinstance(items, list):
        return ""
    lines: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("리스트항목")
        if isinstance(text, str) and text.strip():
            lines.append(text)
    return "\n".join(lines)


def _is_protected_paragraph_delete_path(tokens: list[str | int]) -> bool:
    if not tokens:
        return True
    if any(token in _NON_PARAGRAPH_DELETE_CONTAINERS for token in tokens if isinstance(token, str)):
        return True
    if len(tokens) == 1 and tokens[0] in _PROTECTED_PARAGRAPH_DELETE_FIELDS:
        return True
    return bool(tokens[-1] in _PROTECTED_PARAGRAPH_DELETE_FIELDS)


def _is_payload_list_block_container_path(tokens: list[str | int]) -> bool:
    return len(tokens) >= 2 and tokens[-2] == "리스트블록" and isinstance(tokens[-1], int)


def _delete_payload_list_block_at_tokens(
    payload: dict[str, Any],
    tokens: list[str | int],
) -> None:
    if len(tokens) < 5 or tokens[-5] != "리스트블록" or not isinstance(tokens[-4], int):
        raise ValueError("리스트블록 위치를 확인하지 못했어요.")
    _delete_payload_list_block_container_at_tokens(payload, tokens[:-3])


def _delete_payload_list_block_container_at_tokens(
    payload: dict[str, Any],
    tokens: list[str | int],
) -> None:
    if not _is_payload_list_block_container_path(tokens):
        raise ValueError("리스트블록 위치를 확인하지 못했어요.")
    parent = _value_by_tokens(payload, tokens[:-2])
    if not isinstance(parent, dict):
        raise ValueError("리스트블록 위치를 확인하지 못했어요.")
    list_blocks = parent.get("리스트블록")
    list_block_index = tokens[-1]
    if not isinstance(list_blocks, list) or list_block_index >= len(list_blocks):
        raise ValueError("삭제할 리스트블록을 찾지 못했어요.")
    del list_blocks[list_block_index]


def _value_by_tokens(data: Any, tokens: list[str | int]) -> Any:
    current = data
    for token in tokens:
        current = current[token]
    return current


def _sync_press_release_body_payload_after_delete(
    payload: dict[str, Any],
    json_path: str,
) -> dict[str, Any]:
    paragraph_match = re.fullmatch(r"문단목록\[(\d+)\]\.내용", json_path or "")
    legacy_match = re.fullmatch(r"_press_release_body_sections\[(\d+)\]\.text", json_path or "")
    if paragraph_match:
        updated = dict(payload)
        index = int(paragraph_match.group(1))
        sections = updated.get("_press_release_body_sections")
        if isinstance(sections, list) and index < len(sections):
            del sections[index]
        body_parts = _press_release_body_parts(updated)
        updated["본문"] = "\n\n".join(body_parts)
        return updated
    if legacy_match:
        updated = dict(payload)
        index = int(legacy_match.group(1))
        paragraphs = updated.get("문단목록")
        if isinstance(paragraphs, list) and index < len(paragraphs):
            del paragraphs[index]
        body_parts = _press_release_body_parts(updated)
        updated["본문"] = "\n\n".join(body_parts)
        return updated
    return payload


def _is_press_release_body_section_path(json_path: str) -> bool:
    return bool(
        re.fullmatch(r"_press_release_body_sections\[\d+\]\.text", json_path or "")
        or re.fullmatch(r"문단목록\[\d+\]\.내용", json_path or "")
    )


def _sync_press_release_legacy_sections(payload: dict[str, Any], json_path: str) -> None:
    paragraph_match = re.fullmatch(r"문단목록\[(\d+)\]\.내용", json_path or "")
    legacy_match = re.fullmatch(r"_press_release_body_sections\[(\d+)\]\.text", json_path or "")
    if paragraph_match:
        index = int(paragraph_match.group(1))
        paragraphs = payload.get("문단목록")
        sections = payload.get("_press_release_body_sections")
        if (
            isinstance(paragraphs, list)
            and index < len(paragraphs)
            and isinstance(paragraphs[index], dict)
            and isinstance(sections, list)
        ):
            while len(sections) <= index:
                sections.append({})
            if isinstance(sections[index], dict):
                sections[index]["text"] = str(paragraphs[index].get("내용") or "")
                if not str(sections[index].get("label") or "").strip():
                    sections[index]["label"] = str(paragraphs[index].get("문단명") or "")
        return
    if legacy_match:
        index = int(legacy_match.group(1))
        sections = payload.get("_press_release_body_sections")
        paragraphs = payload.get("문단목록")
        if (
            isinstance(sections, list)
            and index < len(sections)
            and isinstance(sections[index], dict)
            and isinstance(paragraphs, list)
        ):
            while len(paragraphs) <= index:
                paragraphs.append({})
            if isinstance(paragraphs[index], dict):
                paragraphs[index]["내용"] = str(sections[index].get("text") or "")
                if not str(paragraphs[index].get("문단명") or "").strip():
                    paragraphs[index]["문단명"] = str(sections[index].get("label") or "")


def _press_release_body_parts(payload: dict[str, Any]) -> list[str]:
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list):
        parts = [
            str(item.get("내용") or "").strip()
            for item in paragraphs
            if isinstance(item, dict) and str(item.get("내용") or "").strip()
        ]
        if parts:
            return parts
    sections = payload.get("_press_release_body_sections")
    if not isinstance(sections, list):
        return []
    body_parts = [
        str(section.get("text") or "").strip()
        for section in sections
        if isinstance(section, dict) and str(section.get("text") or "").strip()
    ]
    return body_parts


def _press_release_evidence_context(
    session,
    manifest: dict[str, Any],
    *,
    require_source: bool = True,
) -> dict[str, Any]:
    metadata = manifest.get("generation_metadata") or {}
    context = metadata.get("press_release_evidence_context")
    if not isinstance(context, dict):
        context = {}
    context = dict(context)
    context.pop("source_text", None)
    context["supplements"] = [
        {
            key: value
            for key, value in item.items()
            if key != "supplement_text"
        }
        for item in (context.get("supplements") or [])
        if isinstance(item, dict)
    ]
    source_text = _transient_press_release_evidence_source(session.session_id)
    if source_text:
        context["source_text"] = source_text
    if require_source and not source_text:
        raise ValueError(
            "재검증에 사용할 원문이 남아 있지 않아요. 원문을 다시 입력하거나 업로드해 검증해 주세요."
        )
    return context


def _press_release_category_major(context: dict[str, Any]) -> Literal["행사", "수사", "정책", "홍보"]:
    value = str(context.get("category_major") or "").strip()
    if value in {"행사", "수사", "정책", "홍보"}:
        return value  # type: ignore[return-value]
    raise ValueError("보도자료 유형 정보를 찾지 못해 재검증을 실행할 수 없어요.")


def _press_release_category_major_from_payload_context(
    payload: dict[str, Any],
    context: dict[str, Any],
) -> Literal["행사", "수사", "정책", "홍보"]:
    context_value = str(context.get("category_major") or "").strip()
    if context_value in {"행사", "수사", "정책", "홍보"}:
        return context_value  # type: ignore[return-value]
    generation = payload.get("_press_release_generation")
    if isinstance(generation, dict):
        classification = generation.get("classification")
        if isinstance(classification, dict):
            value = str(classification.get("category_major") or "").strip()
            if value in {"행사", "수사", "정책", "홍보"}:
                return value  # type: ignore[return-value]
    return "수사"


def _press_release_publication_audit_message(audit: dict[str, Any]) -> dict[str, Any]:
    status = str(audit.get("status") or "")
    findings = audit.get("findings") if isinstance(audit.get("findings"), list) else []
    if status == "failed":
        content = "검증을 완료하지 못했어요. 모델 연결이나 검증 설정을 확인한 뒤 다시 시도해 주세요."
    elif status == "skipped":
        content = audit.get("summary") or "검증에 필요한 보도자료 본문을 찾지 못했어요."
    elif findings:
        content = "공보 규칙 검토가 완료되었습니다. 배포 전 아래 내용을 확인해 주세요."
    else:
        content = "공보 규칙 검토를 마쳤습니다. 배포 전 추가로 확인할 항목은 보이지 않습니다."
    return {
        "role": "assistant",
        "content": str(content),
        "publication_audit": audit,
    }


def _normalized_press_release_publication_audit_payload(audit: dict[str, Any]) -> dict[str, Any]:
    try:
        normalized = normalize_press_release_publication_audit(
            PressReleasePublicationAudit.model_validate(audit)
        )
    except Exception:
        return audit
    return normalized.model_dump(mode="json")


def _press_release_source_text_with_supplement(
    context: dict[str, Any],
    supplement_text: str,
) -> str:
    parts = [str(context.get("source_text") or "").strip()]
    parts.append(f"[새 보완 원문]\n{supplement_text.strip()}")
    return "\n\n".join(part for part in parts if part)


def _press_release_context_with_supplement(
    context: dict[str, Any],
    *,
    request: PressReleaseEvidenceSupplementPreviewRequest,
    supplement_text: str,
) -> dict[str, Any]:
    supplements = [
        item
        for item in (context.get("supplements") or [])
        if isinstance(item, dict)
    ]
    return {
        **context,
        "source_text": "",
        "supplements": [
            *supplements,
            {
                "section_label": request.section_label,
                "requirement_id": request.requirement_id,
                "supplement_text_chars": len(supplement_text.strip()),
            },
        ],
    }


def _press_release_evidence_requirement_context(
    *,
    category_major: str,
    section_label: str,
    requirement_id: str,
) -> str:
    requirements = load_press_release_structure_requirements(category_major)
    matched = next(
        (
            item
            for item in requirements
            if item.requirement_id == requirement_id
            or (
                not requirement_id.strip()
                and item.section_label.strip() == section_label.strip()
            )
        ),
        None,
    )
    if matched is None:
        return (
            "[보강 기준]\n"
            f"문단: {section_label or '본문'}\n"
            "필요한 내용: 선택 문단의 부족한 근거를 보완"
        )
    return (
        "[보강 기준]\n"
        f"문단: {matched.section_label}\n"
        f"필요한 내용: {matched.description}"
    )


def _press_release_section_text_by_label(
    payload: dict[str, Any],
    section_label: str,
) -> tuple[str, str]:
    requested_label = _normalize_press_release_section_label(section_label)
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list):
        for index, paragraph in enumerate(paragraphs):
            if not isinstance(paragraph, dict):
                continue
            paragraph_label = (
                str(paragraph.get("문단명") or paragraph.get("label") or "").strip()
                or _press_release_preview_section_label(payload, index)
            )
            if _press_release_section_labels_match(paragraph_label, requested_label):
                text = str(paragraph.get("내용") or paragraph.get("text") or "")
                if text.strip():
                    return f"문단목록[{index}].내용", text
    sections = payload.get("_press_release_body_sections")
    if isinstance(sections, list):
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            section_label_value = (
                str(section.get("label") or "").strip()
                or _press_release_preview_section_label(payload, index)
            )
            if _press_release_section_labels_match(section_label_value, requested_label):
                paragraph_path, paragraph_text = _press_release_paragraph_text_at_index(
                    payload,
                    index,
                )
                if paragraph_text.strip():
                    return paragraph_path, paragraph_text
                text = str(section.get("text") or "")
                if text.strip():
                    return f"_press_release_body_sections[{index}].text", text
    body_text = str(payload.get("본문") or "")
    if body_text.strip():
        return "본문", body_text
    raise ValueError("보완할 보도자료 본문 문단을 찾지 못했어요.")


def _normalize_press_release_section_label(label: str) -> str:
    return re.sub(r"\s+", "", str(label or "").strip())


def _press_release_section_labels_match(label: str, requested_label: str) -> bool:
    if not requested_label:
        return False
    return _normalize_press_release_section_label(label) == requested_label


def _press_release_preview_section_label(payload: dict[str, Any], index: int) -> str:
    labels = payload.get("_preview_section_labels")
    if not isinstance(labels, dict):
        return ""
    return str(labels.get(f"본문#{index}") or "").strip()


def _press_release_paragraph_text_at_index(
    payload: dict[str, Any],
    index: int,
) -> tuple[str, str]:
    paragraphs = payload.get("문단목록")
    if (
        isinstance(paragraphs, list)
        and 0 <= index < len(paragraphs)
        and isinstance(paragraphs[index], dict)
    ):
        return (
            f"문단목록[{index}].내용",
            str(paragraphs[index].get("내용") or paragraphs[index].get("text") or ""),
        )
    return "", ""


def _press_release_labeled_body_section_text(
    payload: dict[str, Any],
    section_label: str,
) -> tuple[str, str]:
    requested_label = _normalize_press_release_section_label(section_label)
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list):
        for index, paragraph in enumerate(paragraphs):
            if not isinstance(paragraph, dict):
                continue
            paragraph_label = (
                str(paragraph.get("문단명") or paragraph.get("label") or "").strip()
                or _press_release_preview_section_label(payload, index)
            )
            if _press_release_section_labels_match(paragraph_label, requested_label):
                text = str(paragraph.get("내용") or paragraph.get("text") or "")
                if text.strip():
                    return f"문단목록[{index}].내용", text
    sections = payload.get("_press_release_body_sections")
    if isinstance(sections, list):
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            section_label_value = (
                str(section.get("label") or "").strip()
                or _press_release_preview_section_label(payload, index)
            )
            if _press_release_section_labels_match(section_label_value, requested_label):
                paragraph_path, paragraph_text = _press_release_paragraph_text_at_index(
                    payload,
                    index,
                )
                if paragraph_text.strip():
                    return paragraph_path, paragraph_text
                text = str(section.get("text") or "")
                if text.strip():
                    return f"_press_release_body_sections[{index}].text", text
    raise ValueError(f"{section_label} 문단을 찾지 못했어요.")


def _rhwp_compact_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip())


def _rhwp_selection_context_is_body(selection_context: dict[str, Any]) -> bool:
    if not isinstance(selection_context, dict):
        return False
    source = str(selection_context.get("source") or "body").strip()
    if source and source != "body":
        return False
    for key in ("start", "end"):
        position = selection_context.get(key)
        if not isinstance(position, dict):
            return False
        if position.get("parentParaIndex") is not None:
            return False
        if position.get("controlIndex") is not None or position.get("cellIndex") is not None:
            return False
        if position.get("cellParaIndex") is not None:
            return False
        if isinstance(position.get("cellPath"), list) and position["cellPath"]:
            return False
    return True


def _rhwp_selection_paragraph_text(
    selection_context: dict[str, Any],
    selected_text: str,
) -> str:
    if isinstance(selection_context, dict):
        paragraph_text = str(selection_context.get("paragraphText") or "").strip()
        if paragraph_text:
            return paragraph_text
    return selected_text


def _rhwp_text_likely_matches(candidate_text: str, reference_text: str, *, min_length: int = 4) -> bool:
    candidate = _rhwp_compact_text(candidate_text)
    reference = _rhwp_compact_text(reference_text)
    if not candidate or not reference:
        return False
    if candidate == reference:
        return True
    if min(len(candidate), len(reference)) < min_length:
        return False
    return candidate in reference or reference in candidate


def _validate_rhwp_title_selection_context(
    *,
    selected_text: str,
    selection_context: dict[str, Any],
) -> None:
    if not _rhwp_selection_context_is_body(selection_context):
        raise ValueError("제목 영역을 다시 선택해 주세요.")
    if len(_rhwp_compact_text(selected_text)) > 200:
        raise ValueError("제목으로 보기에는 선택 범위가 너무 길어요. 제목만 다시 선택해 주세요.")


def _validate_rhwp_direct_quote_selection_context(
    *,
    payload: dict[str, Any],
    selected_text: str,
    selection_context: dict[str, Any],
) -> tuple[str, str]:
    if not _rhwp_selection_context_is_body(selection_context):
        raise ValueError("기관 입장 문단을 다시 선택해 주세요.")
    if selection_context.get("sameParagraph") is False:
        raise ValueError("직접 인용 전환은 기관 입장 한 문단을 선택했을 때만 사용할 수 있어요.")
    json_path, institutional_text = _press_release_labeled_body_section_text(payload, "기관 입장")
    paragraph_text = _rhwp_selection_paragraph_text(selection_context, selected_text)
    if not (
        _rhwp_text_likely_matches(paragraph_text, institutional_text, min_length=8)
        or _rhwp_text_likely_matches(selected_text, institutional_text, min_length=8)
    ):
        raise ValueError("선택한 문단이 기관 입장 문단과 일치하지 않아요. 문단을 다시 선택해 주세요.")
    return json_path, institutional_text


def _press_release_structured_provider(
    *,
    session,
    preferred_provider: Any,
):
    return _structured_generation_provider(
        session=session,
        preferred_provider=preferred_provider,
    )


def _press_release_text_provider(
    *,
    session,
    preferred_provider: Any,
):
    if preferred_provider is not None and hasattr(preferred_provider, "generate_text"):
        return preferred_provider
    manifest = read_manifest(session)
    return LLMProvider(
        resolve_model_profile(
            document_index_path(DEFAULT_SESSION_ROOT),
            session.template_id,
            owner_user_id=str(manifest.get("owner_user_id") or manifest.get("user_id") or ""),
            tenant_id=str(manifest.get("tenant_id") or "local_tenant"),
        )
    )


def _structured_generation_provider(
    *,
    session,
    preferred_provider: Any,
):
    if preferred_provider is not None and hasattr(preferred_provider, "generate_structured"):
        return preferred_provider
    manifest = read_manifest(session)
    return LLMProvider(
        resolve_model_profile(
            document_index_path(DEFAULT_SESSION_ROOT),
            session.template_id,
            owner_user_id=str(manifest.get("owner_user_id") or manifest.get("user_id") or ""),
            tenant_id=str(manifest.get("tenant_id") or "local_tenant"),
        )
    )


def _general_report_title_body_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for headline in _general_report_title_headlines(payload):
        _append_general_report_title_headline(lines, headline)
    appendices = payload.get("붙임목록")
    if isinstance(appendices, list):
        for appendix_index, appendix in enumerate(appendices, start=1):
            if not isinstance(appendix, dict):
                continue
            appendix_title = _title_context_text(appendix.get("붙임명"))
            if appendix_title:
                lines.append(f"붙임 {appendix_index}: {appendix_title}")
            for headline in appendix.get("헤드라인목록") or []:
                if isinstance(headline, dict):
                    _append_general_report_title_headline(lines, headline)
    return _limited_title_context("\n".join(line for line in lines if line.strip()))


def _general_report_title_headlines(payload: dict[str, Any]) -> list[dict[str, Any]]:
    body = payload.get("본문")
    if isinstance(body, list):
        body_headlines: list[dict[str, Any]] = []
        for body_item in body:
            if not isinstance(body_item, dict):
                continue
            headlines = body_item.get("헤드라인목록")
            if isinstance(headlines, list):
                body_headlines.extend(item for item in headlines if isinstance(item, dict))
        if body_headlines:
            return body_headlines
    headlines = payload.get("헤드라인목록")
    if isinstance(headlines, list):
        return [item for item in headlines if isinstance(item, dict)]
    return []


def _append_general_report_title_headline(
    lines: list[str],
    headline: dict[str, Any],
) -> None:
    heading = _title_context_text(headline.get("헤드라인"))
    if heading:
        lines.append(f"□ {heading}")
    upper_items = headline.get("상위항목목록")
    if not isinstance(upper_items, list):
        return
    for upper in upper_items:
        if not isinstance(upper, dict):
            continue
        upper_text = _title_context_text(upper.get("상위항목"))
        if upper_text:
            lines.append(f"◦ {upper_text}")
        _append_general_report_title_tables(lines, upper.get("tables"))
        lower_items = upper.get("하위항목목록")
        if isinstance(lower_items, list):
            for lower in lower_items:
                if not isinstance(lower, dict):
                    continue
                lower_text = _title_context_text(lower.get("하위항목"))
                if lower_text:
                    lines.append(f"- {lower_text}")
                _append_general_report_title_tables(lines, lower.get("tables"))
        _append_general_report_title_list_blocks(lines, upper.get("리스트블록"))


def _append_general_report_title_tables(lines: list[str], value: Any) -> None:
    if not isinstance(value, list):
        return
    for table in value:
        if not isinstance(table, dict):
            continue
        rows = table.get("rows")
        if not isinstance(rows, list):
            continue
        for row in rows[:6]:
            if not isinstance(row, list):
                continue
            row_text = " | ".join(
                text for text in (_title_context_text(cell) for cell in row) if text
            )
            if row_text:
                lines.append(row_text)


def _append_general_report_title_list_blocks(lines: list[str], value: Any) -> None:
    if not isinstance(value, list):
        return
    for block in value:
        if not isinstance(block, dict):
            continue
        items = block.get("리스트항목목록")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            text = _title_context_text(item.get("리스트항목"))
            if text:
                lines.append(f"▸ {text}")


def _title_context_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _limited_title_context(value: str, *, max_chars: int = 12000) -> str:
    text = value.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip()


def _is_press_release_paragraph_append_request(message: str) -> bool:
    text = str(message or "").strip()
    if not text:
        return False
    has_append_action = any(token in text for token in ("추가", "덧붙", "넣어", "넣고", "포함"))
    has_paragraph_target = any(token in text for token in ("문단", "한문단", "말미", "마지막", "끝에"))
    return has_append_action and has_paragraph_target


def _merge_press_release_section_audit(
    current_audit: Any,
    section_audit: dict[str, Any],
    section_label: str,
) -> dict[str, Any]:
    current_findings = (
        current_audit.get("findings")
        if isinstance(current_audit, dict) and isinstance(current_audit.get("findings"), list)
        else []
    )
    next_findings = [
        item
        for item in current_findings
        if isinstance(item, dict) and str(item.get("section_label") or "") != section_label
    ]
    next_findings.extend(
        item
        for item in (section_audit.get("findings") or [])
        if isinstance(item, dict)
    )
    actionable_count = sum(
        1
        for item in next_findings
        if isinstance(item, dict) and item.get("status") in {"missing", "weak"}
    )
    return {
        "status": "completed",
        "findings": next_findings,
        "summary": (
            f"{section_label} 문단을 다시 검토했어요. 보완이 필요한 항목 {actionable_count}개가 남아 있어요."
            if actionable_count
            else f"{section_label} 문단의 보완 원문 재검토를 완료했어요."
        ),
        "error_message": "",
    }


def _set_press_release_payload_audit(
    payload: dict[str, Any],
    audit: dict[str, Any],
) -> dict[str, Any]:
    updated = dict(payload)
    generation = dict(updated.get("_press_release_generation") or {})
    generation["evidence_audit"] = audit
    updated["_press_release_generation"] = generation
    return updated


def _append_general_report_explanation(
    payload: dict[str, Any],
    json_path: str,
    explanation_text: str,
) -> dict[str, Any]:
    target = _general_report_explanation_target(json_path)
    normalized_text = _normalize_general_report_explanation_text(explanation_text)
    if not normalized_text:
        raise ValueError("추가할 설명 문구가 비어 있어요.")

    updated = copy.deepcopy(payload)
    headlines = _general_report_headlines(
        updated,
        prefer_body=json_path.startswith("본문[0]."),
    )
    try:
        upper_item = headlines[target.headline_index]["상위항목목록"][target.upper_index]
    except (IndexError, KeyError, TypeError) as exc:
        raise ValueError(f"선택한 항목을 찾을 수 없어요: {json_path}") from exc
    if not isinstance(upper_item, dict):
        raise ValueError(f"선택한 항목 구조가 올바르지 않아요: {json_path}")
    if target.level == "upper":
        explanation_owner = upper_item
        explanation_key = "상위_부가설명"
    else:
        try:
            explanation_owner = upper_item["하위항목목록"][target.lower_index]
        except (IndexError, KeyError, TypeError) as exc:
            raise ValueError(f"선택한 하위항목을 찾을 수 없어요: {json_path}") from exc
        if not isinstance(explanation_owner, dict):
            raise ValueError(f"선택한 하위항목 구조가 올바르지 않아요: {json_path}")
        explanation_key = "하위_부가설명"
    explanations = explanation_owner.setdefault(explanation_key, [])
    if not isinstance(explanations, list):
        raise ValueError("선택한 항목의 설명 필드가 목록이 아니에요.")
    explanations.append(normalized_text)
    _sync_general_report_body_headlines(updated, headlines)
    return _canonicalize_general_report_payload(updated)


def _normalize_general_report_explanation_text(explanation_text: str) -> str:
    normalized = " ".join(explanation_text.strip().split())
    normalized = _normalize_unmarked_first_triangle_item(normalized)
    return _TRAILING_EXPLANATION_PUNCT_PATTERN.sub("", normalized).strip()


def _normalize_unmarked_first_triangle_item(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        item = " ".join(match.group("item").split())
        return f"{match.group('connector')} ▵{item} ▵"

    return _UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN.sub(replace, value)


def _uses_public_document_rewrite_normalization(template_id: str | None) -> bool:
    return not (
        is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID)
        or is_template_id(template_id, SPEECH_MATERIAL_TEMPLATE_ID)
    )


@dataclass(frozen=True)
class _RewritePreviewResult:
    session_id: str
    json_path: str
    before_text: str
    after_text: str
    patch: DocumentPatch | None
    patch_preview: PatchPreview
    preview: PreviewDocument
    pending_patch: PendingPatch | None
    warnings: list[str]
    provider: RewriteProviderInfo


@dataclass(frozen=True)
class _GeneralReportExplanationTarget:
    level: Literal["upper", "lower"]
    headline_index: int
    upper_index: int
    lower_index: int | None = None


def _general_report_explanation_target(json_path: str) -> _GeneralReportExplanationTarget:
    tokens = parse_json_path(json_path)
    if (
        len(tokens) == 5
        and tokens[0] == "헤드라인목록"
        and isinstance(tokens[1], int)
        and tokens[2] == "상위항목목록"
        and isinstance(tokens[3], int)
        and tokens[4] == "상위항목"
    ):
        return _GeneralReportExplanationTarget(
            level="upper",
            headline_index=tokens[1],
            upper_index=tokens[3],
        )
    if (
        len(tokens) == 7
        and tokens[0] == "헤드라인목록"
        and isinstance(tokens[1], int)
        and tokens[2] == "상위항목목록"
        and isinstance(tokens[3], int)
        and tokens[4] == "하위항목목록"
        and isinstance(tokens[5], int)
        and tokens[6] == "하위항목"
    ):
        return _GeneralReportExplanationTarget(
            level="lower",
            headline_index=tokens[1],
            upper_index=tokens[3],
            lower_index=tokens[5],
        )
    if (
        len(tokens) == 7
        and tokens[0] == "본문"
        and tokens[1] == 0
        and tokens[2] == "헤드라인목록"
        and isinstance(tokens[3], int)
        and tokens[4] == "상위항목목록"
        and isinstance(tokens[5], int)
        and tokens[6] == "상위항목"
    ):
        return _GeneralReportExplanationTarget(
            level="upper",
            headline_index=tokens[3],
            upper_index=tokens[5],
        )
    if (
        len(tokens) == 9
        and tokens[0] == "본문"
        and tokens[1] == 0
        and tokens[2] == "헤드라인목록"
        and isinstance(tokens[3], int)
        and tokens[4] == "상위항목목록"
        and isinstance(tokens[5], int)
        and tokens[6] == "하위항목목록"
        and isinstance(tokens[7], int)
        and tokens[8] == "하위항목"
    ):
        return _GeneralReportExplanationTarget(
            level="lower",
            headline_index=tokens[3],
            upper_index=tokens[5],
            lower_index=tokens[7],
        )
    raise ValueError("설명 추가는 일반보고의 상위 문단이나 하위 문단에서만 사용할 수 있어요.")


def _general_report_headlines(
    payload: dict[str, Any],
    *,
    prefer_body: bool = False,
) -> list[Any]:
    body = payload.get("본문")
    body_headlines = None
    if (
        isinstance(body, list)
        and body
        and isinstance(body[0], dict)
        and isinstance(body[0].get("헤드라인목록"), list)
    ):
        body_headlines = body[0]["헤드라인목록"]
    if prefer_body and body_headlines is not None:
        return body_headlines
    headlines = payload.get("헤드라인목록")
    if isinstance(headlines, list):
        return headlines
    if body_headlines is not None:
        return body_headlines
    raise ValueError("일반보고 본문 구조에서 헤드라인 목록을 찾을 수 없어요.")


def _sync_general_report_body_headlines(
    payload: dict[str, Any],
    headlines: list[Any],
) -> None:
    body = payload.get("본문")
    if not isinstance(body, list) or not body:
        payload["본문"] = [{"헤드라인목록": headlines}]
        return
    if not isinstance(body[0], dict):
        body[0] = {"헤드라인목록": headlines}
        return
    body[0]["헤드라인목록"] = headlines


def _canonicalize_general_report_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Use the template schema shape: body wrapper first, no top-level headline alias."""

    normalized = copy.deepcopy(payload)
    body = normalized.get("본문")
    if (
        isinstance(body, list)
        and body
        and isinstance(body[0], dict)
        and isinstance(body[0].get("헤드라인목록"), list)
    ):
        normalized.pop("헤드라인목록", None)
        return normalized
    headlines = normalized.get("헤드라인목록")
    if isinstance(headlines, list):
        _sync_general_report_body_headlines(normalized, headlines)
        normalized.pop("헤드라인목록", None)
        return normalized
    return normalized


def _resolve_payload_json_path(template_id: str, payload: dict[str, Any], json_path: str) -> str:
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return _resolve_press_release_json_path(payload, json_path)
    if not is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID) or not json_path.startswith("헤드라인목록["):
        return json_path
    try:
        get_value_by_json_path(payload, json_path)
        return json_path
    except Exception:
        body_path = f"본문[0].{json_path}"
        get_value_by_json_path(payload, body_path)
        return body_path


def _resolve_press_release_json_path(payload: dict[str, Any], json_path: str) -> str:
    try:
        get_value_by_json_path(payload, json_path)
        return json_path
    except Exception:
        match = re.fullmatch(r"_press_release_body_sections\[(\d+)\]\.text", json_path or "")
        if match is None:
            raise
        paragraph_path = f"문단목록[{int(match.group(1))}].내용"
        get_value_by_json_path(payload, paragraph_path)
        return paragraph_path


def _region_police_photo_payloads_from_staged_attachments(
    *,
    attachment_staging_root: Path,
    attachment_ids: list[str],
) -> list[dict[str, str]]:
    photos: list[dict[str, str]] = []
    for attachment_id in attachment_ids:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
        except FileNotFoundError:
            continue
        if Path(record.filename).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        temp_path = _materialize_attachment_for_active_operation(record)
        photos.append(
            {
                "path": str(temp_path),
                "caption": record.filename,
            }
        )
    return photos[:2]


def _general_report_image_appendix_assets_from_staged_attachments(
    *,
    attachment_staging_root: Path,
    attachment_ids: list[str],
) -> list[dict[str, str]]:
    assets: list[dict[str, str]] = []
    for attachment_id in attachment_ids:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
        except FileNotFoundError:
            continue
        if Path(record.filename).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        metadata = attachment_metadata(record)
        temp_path = _materialize_attachment_for_active_operation(record)
        filename = record.filename
        caption = _general_report_image_caption_from_attachment_metadata(
            metadata,
            filename=filename,
        )
        assets.append(
            {
                "path": str(temp_path),
                "title": filename,
                "caption": caption,
                "attachment_id": attachment_id,
            }
        )
    return assets


def _general_report_image_caption_from_attachment_metadata(
    metadata: dict[str, Any],
    *,
    filename: str,
) -> str:
    for key in (
        "caption",
        "description",
        "image_caption",
        "vlm_caption",
        "one_line_summary",
    ):
        value = str(metadata.get(key) or "").strip()
        if value:
            return value
    return f"{filename} 이미지 자료"


def _analyze_general_report_images_for_request(
    request: GenerateDocumentRequest,
    *,
    attachment_staging_root: Path,
    progress_callback: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    cancel_checker: Callable[[], bool] | None = None,
) -> bool:
    if (
        not request.live_llm
        or not is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
        or not request.attachment_ids
    ):
        return False
    targets = _general_report_image_analysis_targets(
        attachment_staging_root=attachment_staging_root,
        attachment_ids=request.attachment_ids,
    )
    if not targets:
        return False
    provider = _general_report_image_analysis_provider()
    if provider is None:
        raise RuntimeError(
            "이미지 참고자료를 확인할 모델 설정이 필요해요. "
            "설정 화면에서 일반보고 이미지 설명에 사용할 모델을 선택해 주세요."
        )
    items = [
        {"title": target["filename"], "caption": "이미지 설명을 준비하고 있어요."}
        for target in targets
    ]
    if progress_callback is not None:
        progress_callback(
            "image_analysis_started",
            "이미지 참고자료를 확인하고 있어요.",
            {
                "image_analysis": {
                    "status": "writing",
                    "count": len(items),
                    "items": items,
                }
            },
        )
    for target in targets:
        if cancel_checker is not None and cancel_checker():
            raise GenerationCancelledError("문서 작성을 중단했어요.")
        caption = _analyze_general_report_image(
            provider,
            image_path=target["stored_path"],
            filename=target["filename"],
            instruction=request.source_text or request.user_prompt or "",
            cancel_checker=cancel_checker,
        )
        _write_general_report_image_caption_metadata(
            target["record"],
            caption=caption,
            provider=provider,
        )
    return True


def _general_report_image_analysis_targets(
    *,
    attachment_staging_root: Path,
    attachment_ids: list[str],
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for attachment_id in attachment_ids:
        try:
            record = get_staged_attachment(
                staging_root=attachment_staging_root,
                attachment_id=attachment_id,
            )
        except FileNotFoundError:
            continue
        if Path(record.filename).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        metadata = attachment_metadata(record)
        filename = record.filename
        caption = _general_report_image_caption_from_attachment_metadata(
            metadata,
            filename=filename,
        )
        if caption and caption != f"{filename} 이미지 자료":
            continue
        temp_path = _materialize_attachment_for_active_operation(record)
        targets.append(
            {
                "attachment_id": attachment_id,
                "record": record,
                "stored_path": temp_path,
                "filename": filename,
            }
        )
    return targets


def _general_report_image_analysis_provider() -> LLMProvider | None:
    profile = _configured_role_model_profile(
        "general_report_image_analysis",
        profile_id="general-report-image-analysis",
        label="일반보고 이미지 설명",
    )
    if profile is None:
        profile = _configured_role_model_profile(
            "general_report_draft",
            profile_id="general-report-image-analysis",
            label="일반보고 이미지 설명",
        )
    return LLMProvider(profile) if profile is not None else None


def _analyze_general_report_image(
    provider: LLMProvider,
    *,
    image_path: Path,
    filename: str,
    instruction: str,
    cancel_checker: Callable[[], bool] | None,
) -> str:
    response = provider.generate_text(
        [
            {
                "role": "system",
                "content": GENERAL_REPORT_IMAGE_ANALYSIS_SYSTEM_PROMPT,
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "filename": filename,
                                "user_instruction": instruction.strip(),
                                "output": (
                                    "일반보고 본문과 붙임 설명에 함께 쓸 구체적인 이미지 설명"
                                ),
                            },
                            ensure_ascii=False,
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": _image_data_url(image_path)},
                    },
                ],
            },
        ],
        temperature=0.0,
        max_tokens=_env_int(
            GENERAL_REPORT_IMAGE_ANALYSIS_MAX_TOKENS_ENV,
            DEFAULT_GENERAL_REPORT_IMAGE_ANALYSIS_MAX_TOKENS,
        ),
        cancel_checker=cancel_checker,
    )
    caption = re.sub(r"\s+", " ", str(response or "")).strip()
    if not caption:
        raise RuntimeError(f"{filename} 이미지 설명을 만들지 못했어요.")
    return caption[:1200]


def _image_data_url(image_path: Path) -> str:
    media_type = mimetypes.guess_type(str(image_path))[0] or "image/png"
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:{media_type};base64,{encoded}"


def _write_general_report_image_caption_metadata(
    record: AttachmentRecord,
    *,
    caption: str,
    provider: LLMProvider,
) -> None:
    update_attachment_metadata(
        record,
        {
            "vlm_caption": caption,
            "vlm_caption_source": "general_report_image_analysis",
            "vlm_model": str(getattr(provider.profile, "model", "") or ""),
            "vlm_profile_id": str(getattr(provider.profile, "profile_id", "") or ""),
            "vlm_analyzed_at": datetime.now(tz=UTC).isoformat(),
        },
    )


def _with_general_report_image_evidence_text(
    attachment_text: str,
    assets: list[dict[str, str]],
) -> str:
    evidence_blocks = _general_report_image_evidence_blocks(assets)
    return "\n\n".join(
        part for part in [attachment_text.strip(), *evidence_blocks] if part.strip()
    )


def _general_report_image_evidence_blocks(assets: list[dict[str, str]]) -> list[str]:
    blocks: list[str] = []
    for asset in assets:
        title = str(asset.get("title") or Path(str(asset.get("path") or "")).name).strip()
        if not title:
            title = "이미지"
        caption = str(asset.get("caption") or "").strip()
        if not caption or caption == f"{title} 이미지 자료":
            continue
        blocks.append(
            "\n".join(
                [
                    f"[참고파일: {title}]",
                    "[이미지 설명]",
                    caption,
                ]
            )
        )
    return blocks


def _emit_general_report_image_analysis_progress(
    *,
    generation_request: GenerateDocumentRequest,
    attachment_staging_root: Path,
    queue_event: Callable[[str, str, dict[str, Any] | None], None],
    emit_started: bool = True,
) -> None:
    if queue_event is None:
        return
    if not is_template_id(generation_request.template_id, GENERAL_REPORT_TEMPLATE_ID):
        return
    assets = _general_report_image_appendix_assets_from_staged_attachments(
        attachment_staging_root=attachment_staging_root,
        attachment_ids=generation_request.attachment_ids,
    )
    if not assets:
        return

    items = [
        {
            "title": str(
                asset.get("title") or Path(str(asset.get("path") or "")).name
            ),
            "caption": str(asset.get("caption") or "").strip(),
        }
        for asset in assets
    ]
    analysis_payload = {
        "image_analysis": {
            "status": "writing",
            "count": len(items),
            "items": items,
        }
    }
    if emit_started:
        queue_event(
            "image_analysis_started",
            "이미지 참고자료를 확인하고 있어요.",
            analysis_payload,
        )
    markdown = _general_report_image_analysis_markdown(items)
    for delta in markdown.splitlines(keepends=True):
        queue_event(
            "image_analysis_delta",
            "이미지 참고자료를 확인하고 있어요.",
            {
                "delta": delta,
                **analysis_payload,
            },
        )
    queue_event(
        "image_analysis_ready",
        "이미지 참고자료를 붙임 설명으로 정리했어요.",
        {
            "image_analysis": {
                "status": "done",
                "count": len(items),
                "items": items,
            }
        },
    )


def _general_report_image_analysis_markdown(items: list[dict[str, str]]) -> str:
    lines = [
        "### 이미지 참고자료 확인",
        "",
        f"- 이미지 {len(items)}개를 붙임 자료로 확인했습니다.",
    ]
    for item in items:
        title = item.get("title") or "이미지"
        caption = item.get("caption") or ""
        default_caption = f"{title} 이미지 자료"
        if caption == default_caption:
            detail = "이미지 설명이 아직 없어 파일명 기준으로 붙임 설명을 준비합니다."
        else:
            detail = caption
        lines.append(f"- **{title}**: {detail}")
    return "\n".join(lines) + "\n"


def _with_general_report_image_appendix_assets(
    payload: dict[str, Any],
    assets: list[dict[str, str]],
) -> dict[str, Any]:
    updated = copy.deepcopy(payload)
    existing = []
    for key in ("_image_appendix_assets", "image_appendix_assets", "이미지붙임목록"):
        value = updated.get(key)
        if isinstance(value, list):
            existing = value
            break
    updated["_image_appendix_assets"] = [*existing, *assets]
    return updated


def _payload_from_source_text(template_id: str, source_text: str) -> dict[str, Any]:
    if is_region_police_template_id(template_id):
        return region_police_draft_to_payload(_minimal_region_police_draft_from_text(source_text))
    if is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return _general_report_payload_from_source_text(source_text)
    if is_template_id(template_id, PRESS_RESULT_ANALYSIS_TEMPLATE_ID):
        return _press_result_analysis_payload_from_source_text(source_text)
    if is_template_id(template_id, ISSUE_ANALYSIS_TEMPLATE_ID):
        return _issue_analysis_payload_from_source_text(source_text)
    return _scalar_template_payload_from_source_text(template_id, source_text)


def _scalar_template_payload_from_source_text(template_id: str, source_text: str) -> dict[str, Any]:
    """Fill the selected template's scalar title/body fields from editor source text."""

    payload = default_payload_for_template(template_id)
    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    if not lines:
        return payload
    title_key = _first_string_key(payload, ("제목", "보고서_제목", "문서제목", "타이틀"))
    body_key = _first_string_key(payload, ("본문", "내용", "주요내용", "상세내용"))
    if title_key is not None:
        payload[title_key] = lines[0]
    if body_key is not None:
        payload[body_key] = "\n\n".join(lines[1:] or [lines[0]])
    return payload


def _general_report_payload_from_source_text(source_text: str) -> dict[str, Any]:
    parsed_payload, _warnings = parse_general_report_markdown_payload(source_text)
    if _has_general_report_body(parsed_payload):
        return _canonicalize_general_report_payload(parsed_payload)

    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    title = lines[0] if lines else "문서 초안"
    body_lines = lines[1:] or [title]
    headline_items = [
        {
            "헤드라인": "주요 내용",
            "상위항목목록": [
                {"상위항목": line}
                for line in body_lines
            ],
        }
    ]
    payload: dict[str, Any] = {
        "보고서_제목": title,
        "본문": [{"헤드라인목록": headline_items}],
    }
    for key in ("부서명", "작성일자"):
        if isinstance(parsed_payload.get(key), str):
            payload[key] = parsed_payload[key]
    return payload


def _has_general_report_body(payload: dict[str, Any]) -> bool:
    body = payload.get("본문")
    if isinstance(body, list) and body:
        return True
    headlines = payload.get("헤드라인목록")
    return isinstance(headlines, list) and bool(headlines)


def _first_string_key(payload: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    for key in candidates:
        if isinstance(payload.get(key), str):
            return key
    return None


def _press_result_analysis_payload_from_source_text(source_text: str) -> dict[str, Any]:
    payload = default_payload_for_template(PRESS_RESULT_ANALYSIS_TEMPLATE_ID)
    lines = _content_lines_from_source_text(source_text)
    if not lines:
        return payload
    title = lines[0]
    body = " ".join(lines[1:] or [title])
    payload.update(
        {
            "보도자료_키워드": _keyword_summary(title),
            "보도자료명": title,
            "종합평가": _sentence(
                f"제공 자료 기준으로 {title} 관련 보도 흐름과 후속 쟁점을 점검할 필요가 있습니다.",
                fallback=body,
            ),
            "기사_수": "확인 필요",
            "언론사_수": "확인 필요",
            "향후대응방안목록": [
                {
                    "내용": _sentence(
                        f"{body} 내용을 바탕으로 추가 사실관계를 확인합니다.",
                        fallback=body,
                    )
                },
                {"내용": "주요 쟁점과 예상 질의에 맞춘 설명자료를 함께 준비합니다."},
            ],
        }
    )
    return payload


def _issue_analysis_payload_from_source_text(source_text: str) -> dict[str, Any]:
    payload = default_payload_for_template(ISSUE_ANALYSIS_TEMPLATE_ID)
    lines = _content_lines_from_source_text(source_text)
    if not lines:
        return payload
    title = lines[0]
    body_lines = lines[1:] or [title]
    body = " ".join(body_lines)
    item = {
        "뉴스명": title,
        "키워드": _keyword_summary(title),
        "주요내용": _sentence(body, fallback=title),
        "부가설명": "첨부 자료를 기준으로 쟁점과 파급 가능성을 우선 정리했습니다.",
        "부가내용": _sentence(" ".join(body_lines[:2]), fallback=body),
        "리스트": [
            {"항목": _sentence(line, fallback=line)}
            for line in body_lines[:3]
        ],
    }
    payload["경찰관련보도목록"] = [item]
    payload["기타보도목록"] = []
    return payload


def _content_lines_from_source_text(source_text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in source_text.splitlines():
        line = raw_line.strip()
        if not line or re.match(r"^\[참고파일:", line):
            continue
        cleaned = _clean_content_line(line)
        if cleaned:
            lines.append(cleaned)
    return lines


def _clean_content_line(value: str) -> str:
    cleaned = re.sub(r"^[□■\-–—•●○◦▪▫▸▶▷>]+\s*", "", value.strip())
    return " ".join(cleaned.strip(" -□■◦\t").split())


def _keyword_summary(value: str, limit: int = 24) -> str:
    tokens = re.findall(r"[가-힣A-Za-z0-9]{2,}", value)
    summary = " ".join(tokens[:4]).strip() or value.strip()
    return _truncate_text(summary, limit)


def _sentence(value: str, *, fallback: str, limit: int = 180) -> str:
    text = " ".join((value or fallback).split())
    if not text:
        text = fallback
    return _truncate_text(text.rstrip(".。"), limit)


def _minimal_region_police_draft_from_text(source_text: str) -> RegionPoliceReportDraft:
    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("112 종결내용을 입력해 주세요.")
    return _region_police_draft_from_112_closure(lines)


def _region_police_draft_from_closure_and_context(
    *,
    source_text: str,
    context_text: str,
    model_profile,
    template_style_flow_prompt: str = "",
) -> RegionPoliceReportDraft:
    if model_profile is None:
        raise ValueError("상황 설명 메모를 정리할 모델 설정을 찾지 못했어요.")
    closure_text = _mask_region_police_sensitive_text(source_text.strip())
    memo_text = _mask_region_police_sensitive_text(context_text.strip())
    if not (closure_text or memo_text):
        raise ValueError("112 종결내용이나 상황 설명 메모를 입력해 주세요.")
    provider = LLMProvider(model_profile)
    reference_samples = load_region_police_reference_samples(
        "\n".join([closure_text, memo_text]),
        max_samples=3,
    )
    draft = provider.generate_structured(
        _region_police_context_messages(
            closure_text=closure_text,
            memo_text=memo_text,
            include_good_point=_region_police_context_requests_good_point(memo_text),
            reference_examples=format_region_police_reference_samples(reference_samples),
            template_style_flow_prompt=template_style_flow_prompt,
        ),
        response_schema=RegionPoliceReportDraft,
        temperature=0.2,
        max_tokens=_env_int(REGION_POLICE_DRAFT_MAX_TOKENS_ENV, DEFAULT_REGION_POLICE_DRAFT_MAX_TOKENS),
    )
    return _normalize_region_police_ai_draft(
        draft,
        include_good_point=_region_police_context_requests_good_point(memo_text),
    )


def _region_police_context_messages(
    *,
    closure_text: str,
    memo_text: str,
    include_good_point: bool,
    reference_examples: str = "",
    template_style_flow_prompt: str = "",
) -> list[dict[str, str]]:
    good_point_rule = (
        "사용자가 잘한 점 작성을 명시적으로 요청했으므로 '잘한 점' 박스를 최대 1개만 포함한다."
        if include_good_point
        else "'잘한 점' 박스는 생성하지 않는다."
    )
    system_prompt = "\n".join(
        [
            "너는 부산 지역경찰 원페이지 보고서 초안을 구조화하는 도우미다.",
            "출력은 반드시 RegionPoliceReportDraft JSON schema에 맞춘다.",
            "112 종결내용의 사실관계를 최우선으로 삼고, 상황 설명 메모는 현장 흐름과 문장 보강에 사용한다.",
            "개연성 있는 연결 문장은 보충할 수 있으나, 범죄명·폭행 여부·피해 정도처럼 법적 판단에 큰 영향을 주는 사실은 입력 근거 없이 새로 단정하지 않는다.",
            "사건개요는 주체, 일시, 장소, 확인된 행위 또는 상황, 조치 결과를 포함해 실제 보고서 문장으로 한 문단 작성한다.",
            "시간대별 조치사항은 2~4개로 작성하고, 시간값이 있는 내용은 반드시 시간순으로 정렬한다.",
            "time 필드는 '00:30'처럼 HH:MM 형식만 사용하고, '경'은 쓰지 않는다.",
            "시간이 명확하지 않은 조치는 앞뒤 내용상 가장 자연스러운 시간으로 보수적으로 추정한다.",
            "고정 순서에 맞추지 말고 입력과 메모의 시간 흐름을 우선한다.",
            template_style_flow_prompt_block(
                REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
                template_style_flow_prompt,
            ),
            "요약은 제목 아래 요약표에서 두 줄 정도 차도록 확인된 사실과 조치 의미를 담은 2개 핵심 문장 또는 긴 한 문장으로 작성한다.",
            "시간대별조치사항목록[].notes는 전체 보고서 기준 최소 1개 이상 포함하고, 현장상황 또는 잘한 점 최소 1개가 나오게 한다.",
            "대상자 인적사항에는 주민등록번호와 전화번호를 쓰지 않는다. 기본 표기는 김 O O (남, 21세)처럼 이름 글자 사이를 한 칸씩 띄우고 성별과 나이를 괄호 안에 쓴다.",
            region_police_box_policy_text(include_good_point=include_good_point),
            good_point_rule,
            "notes는 최소 박스 요건을 만족한 뒤 꼭 필요한 경우에만 추가해 원페이지 분량을 지킨다.",
            "상세주소는 입력에 마스킹된 표기를 그대로 유지한다.",
            "익명화 참고 사례는 문체와 구조만 참고하고, 참고 사례의 사실관계를 현재 사건 사실처럼 옮기지 않는다.",
        ]
    )
    user_prompt = "\n\n".join(
        [
            "[112 종결내용]",
            closure_text or "(입력 없음)",
            "[상황 설명 메모]",
            memo_text or "(입력 없음)",
            "[익명화 참고 사례]",
            reference_examples or "(사용 가능한 익명화 참고 사례 없음)",
            "[작성 원칙]",
            "\n".join(
                [
                    "- 제목은 입력에서 확인되는 핵심 상황과 조치 결과를 34자 안팎으로 압축한다.",
                    "- 요약은 제목 아래 표에서 두 줄 정도 보이도록 확인된 사실, 현장 판단, 후속 조치를 충분히 연결한다.",
                    "- 시간대별 조치사항은 실제 시간 흐름을 따르고, 불명확한 내용은 단정하지 않는다.",
                    "- 사건개요, 조치사항, 부가설명 박스는 객관적 보고서 문체로 쓰고 주요 문장은 명사형 어구로 마무리한다.",
                    "- 부가설명 박스는 현장상황 또는 잘한 점 중 최소 1개를 포함하되, 잘한 점은 사용자가 요청한 경우에만 쓴다.",
                    "- 대상자 인적사항은 주민등록번호와 전화번호를 제외하고 김 O O (남, 21세) 형식으로 쓴다.",
                    "- 참고 사례는 문체와 구조만 참고하며 현재 입력에 없는 고유 사실을 옮기지 않는다.",
                ]
            ),
        ]
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _normalize_region_police_ai_draft(
    draft: RegionPoliceReportDraft,
    *,
    include_good_point: bool,
) -> RegionPoliceReportDraft:
    payload = draft.model_dump(mode="json")
    timeline = payload.get("시간대별조치사항목록")
    if isinstance(timeline, list):
        payload["시간대별조치사항목록"] = _sort_region_police_timeline_items(
            [
                _normalize_region_police_timeline_item(
                    item,
                    include_good_point=include_good_point,
                )
                for item in timeline
                if isinstance(item, dict)
            ]
        )
    return RegionPoliceReportDraft.model_validate(payload)


def _normalize_region_police_timeline_item(
    item: dict[str, Any],
    *,
    include_good_point: bool,
) -> dict[str, Any]:
    normalized = dict(item)
    normalized["time"] = _normalize_region_police_ai_time(str(normalized.get("time") or ""))
    notes = normalized.get("notes")
    kept_notes: list[dict[str, Any]] = []
    good_point_seen = False
    if isinstance(notes, list):
        for note in notes:
            if not isinstance(note, dict):
                continue
            label = str(note.get("label") or "")
            if label == "잘한 점":
                if not include_good_point or good_point_seen:
                    continue
                good_point_seen = True
            kept_notes.append(note)
    normalized["notes"] = kept_notes
    return normalized


def _normalize_region_police_ai_time(value: str) -> str:
    match = re.search(r"(\d{1,2})[:：](\d{2})", value)
    if match:
        return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"
    return "00:00"


def _sort_region_police_timeline_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda item: tuple(int(part) for part in str(item.get("time") or "00:00").split(":")[:2]),
    )


def _region_police_context_requests_good_point(value: str) -> bool:
    if re.search(r"잘한\s*점|잘한점|우수\s*사례|강조할\s*점", value):
        if re.search(r"잘한\s*점은\s*(?:쓰지|넣지|작성하지)\s*않", value):
            return False
        return True
    return False


def _region_police_draft_from_112_closure(lines: list[str]) -> RegionPoliceReportDraft:
    masked_lines = [_mask_region_police_sensitive_text(line) for line in lines]
    people: list[dict[str, str]] = []
    body_lines: list[str] = []
    action_lines: list[str] = []
    in_action_section = False
    for line in masked_lines:
        if re.fullmatch(r"조치\s*:?", line):
            in_action_section = True
            continue
        person = _parse_region_police_person_line(line)
        if person is not None:
            people.append(person)
            continue
        if in_action_section:
            cleaned_action = _clean_content_line(line)
            if cleaned_action:
                action_lines.append(cleaned_action)
            continue
        body_lines.append(line)

    body = _normalize_region_police_closure_body(" ".join(body_lines) or " ".join(masked_lines))
    incident_time_place = _region_police_incident_time_place(body)
    action_text = " / ".join(action_lines) if action_lines else "발생보고서 작성 및 관련부서 인계"
    return RegionPoliceReportDraft.model_validate(
        {
            "기준일자": "작성일자",
            "제목": _region_police_title_from_closure(body, action_text),
            "지파명": "지역관서",
            "팀번호": "",
            "요약": _region_police_summary_from_closure(body),
            "일시_장소": incident_time_place,
            "사건개요": _truncate_text(body, 180),
            "지파명_full": "담당 관서",
            "주공": "담당자",
            "부공": "",
            "대상자목록": people,
            "시간대별조치사항목록": [
                {
                    "time": _region_police_time_from_incident_time_place(incident_time_place),
                    "action": _truncate_text(body, 70),
                    "notes": [],
                },
                {
                    "time": _region_police_followup_time_from_incident_time_place(incident_time_place),
                    "action": _truncate_text(action_text, 70),
                    "notes": [],
                },
            ],
        }
    )


def _parse_region_police_person_line(line: str) -> dict[str, str] | None:
    match = re.match(r"^(?P<role>피혐의자|피해자|신고자|대상자)\s*[:：]\s*(?P<body>.+)$", line)
    if match is None:
        return None
    body = match.group("body").strip()
    details = ""
    details_match = re.match(r"^(?P<name>[^()（）]+)\((?P<details>.+)\)$", body)
    if details_match is not None:
        name = details_match.group("name").strip()
        details = _region_police_person_public_details(details_match.group("details").strip())
    else:
        name = body
    return {
        "role": match.group("role"),
        "name": _format_region_police_person_name_for_report(name),
        "details": details,
    }


def _region_police_person_public_details(value: str) -> str:
    parts = [
        part.strip()
        for part in re.split(r"[,/]", value)
        if part.strip()
    ]
    kept: list[str] = []
    for part in parts:
        if re.search(r"\d{6}-\d{7}|○{6}-○{7}", part):
            continue
        if re.search(r"\b010-[\d○]{3,4}-[\d○]{4}\b", part):
            continue
        if re.search(r"(?:남|여|남성|여성|세|나이|연령)", part):
            kept.append(part)
    return ", ".join(kept)


def _mask_region_police_sensitive_text(value: str) -> str:
    masked = re.sub(r"\b\d{6}-\d{7}\b", "○○○○○○-○○○○○○○", value)
    masked = re.sub(r"\b010-\d{3,4}-\d{4}\b", "010-○○○○-○○○○", masked)
    masked = re.sub(
        r"(?P<prefix>(?:피혐의자|피해자|신고자|대상자)\s*[:：]\s*)(?P<name>[가-힣]{2,4})",
        lambda match: f"{match.group('prefix')}{_mask_region_police_person_name(match.group('name'))}",
        masked,
    )
    masked = re.sub(
        r"(부산\s+[가-힣]+구)\s+[가-힣0-9]+로\d*번길\s*\d+(?:\s*,?\s*\d+호)?",
        r"\1 ○○로 ○○번길 소재 주거지",
        masked,
    )
    return masked


def _mask_region_police_person_name(value: str) -> str:
    compact = " ".join(value.split()).replace(" ", "")
    if not compact:
        return ""
    if "○" in compact or "*" in compact:
        return compact
    if len(compact) == 1:
        return f"{compact}○○"
    return f"{compact[0]}○○"


def _format_region_police_person_name_for_report(value: str) -> str:
    compact = " ".join(value.split()).replace(" ", "")
    if not compact:
        return ""
    return f"{compact[0]} O O"


def _normalize_region_police_closure_body(value: str) -> str:
    normalized = " ".join(value.replace("피혐ㅇ의자", "피혐의자").split())
    normalized = normalized.replace("밖으로나오지", "밖으로 나오지")
    normalized = normalized.replace("하였고,", "하였으며,")
    return normalized


def _region_police_incident_time_place(body: str) -> str:
    date_match = re.search(
        r"((?:\d{2}|\d{4})\.\s*\d{1,2}\.\s*\d{1,2}\.\s*\d{1,2}:\d{2}경)",
        body,
    )
    place_match = re.search(
        r"주거지인\s+(?P<place>부산\s+[가-힣]+구\s+○○로\s+○○번길\s+소재\s+주거지)",
        body,
    )
    if date_match and place_match:
        return f"{date_match.group(1)}, {place_match.group('place')}"
    if date_match:
        return date_match.group(1)
    if place_match:
        return place_match.group("place")
    return "일시 및 장소 확인 필요"


def _region_police_time_from_incident_time_place(value: str) -> str:
    match = re.search(r"(\d{1,2}:\d{2})경", value)
    return match.group(1) if match else "확인"


def _region_police_followup_time_from_incident_time_place(value: str) -> str:
    match = re.search(r"(\d{1,2}):(\d{2})경", value)
    if match is None:
        return "확인 후"
    hour = int(match.group(1))
    minute = int(match.group(2)) + 10
    hour = (hour + minute // 60) % 24
    minute %= 60
    return f"{hour:02d}:{minute:02d}"


def _region_police_title_from_closure(body: str, action_text: str) -> str:
    core_terms = _region_police_core_terms(body, action_text)
    title = " ".join(core_terms[:4])
    if title:
        return _truncate_text(title, 34)
    return _truncate_text(body, 34)


def _region_police_summary_from_closure(body: str) -> str:
    return _truncate_text(body, 90)


def _region_police_core_terms(body: str, action_text: str) -> list[str]:
    source = " ".join([body, action_text])
    terms: list[str] = []
    if "신고" in source:
        terms.append("신고")
    if re.search(r"확인|사실|진술|대면|발생|상황|조치", source):
        terms.append("사안확인")
    if re.search(r"현장|출동|도착", source):
        terms.append("현장확인")
    if re.search(r"분리|보호|귀가|인계|응급|입원|체포|임의동행|발생보고|보고서", source):
        terms.append("후속조치")
    if re.search(r"위험|우려|재신고|이력|판단", source):
        terms.append("위험성판단")
    if not terms:
        first_sentence = re.split(r"[.!?。]\s*", source.strip(), maxsplit=1)[0]
        compact = re.sub(r"\s+", " ", first_sentence).strip()
        if compact:
            terms.append(compact)
    return terms


def _truncate_text(text: str, limit: int) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: max(limit - 1, 0)].rstrip()}…"


def _download_filename(filename: str | None, *, fallback: str) -> str:
    candidate = filename or fallback
    safe_name = Path(candidate.strip()).name.replace("/", " ").replace("\\", " ")
    safe_name = "".join(" " if char in ':*?"<>|' else char for char in safe_name)
    safe_name = " ".join(safe_name.split()).strip() or fallback
    if not safe_name.lower().endswith(".hwpx"):
        safe_name = f"{safe_name}.hwpx"
    return safe_name


def _looks_like_region_police_assembly_payload(payload: dict[str, Any]) -> bool:
    if "일시 및 장소" in payload:
        return True
    timeline = payload.get("시간대별조치사항목록")
    if isinstance(timeline, list) and timeline:
        first_item = timeline[0]
        return isinstance(first_item, dict) and "시간" in first_item and "조치사항" in first_item
    return False


app = create_app()


_EDITOR_STYLE_ORDER = (
    "header",
    "title",
    "headline",
    "upper-body",
    "lower-body",
    "list-block",
    "body-note",
    "footnote",
    "appendix-title",
    "table-body",
)

_EDITOR_STYLE_LABELS = {
    "header": "머리말",
    "title": "제목",
    "subtitle": "부제",
    "headline": "헤드라인",
    "body": "본문",
    "upper-body": "상위항목",
    "lower-body": "하위항목",
    "list-block": "리스트블록",
    "body-note": "보조 설명",
    "footnote": "각주",
    "appendix-title": "붙임 제목",
    "table-body": "표 본문",
}

_EDITOR_STYLE_DESCRIPTIONS = {
    "header": "부서명, 작성일자 등 머리말 표에 쓰는 문단과 글자 모양",
    "title": "보고서 제목에 쓰는 문단과 글자 모양",
    "subtitle": "보도자료 부제에 쓰는 문단과 글자 모양",
    "headline": "큰 항목 제목에 쓰는 문단과 글자 모양",
    "body": "보고서 본문 항목에 쓰는 문단과 글자 모양",
    "upper-body": "상위항목 본문에 쓰는 문단과 글자 모양",
    "lower-body": "하위항목 본문에 쓰는 문단과 글자 모양",
    "list-block": "템플릿 표 자산으로 감싸는 리스트블록",
    "body-note": "본문 보조 설명에 쓰는 문단과 글자 모양",
    "footnote": "각주와 참고 설명에 쓰는 문단과 글자 모양",
    "appendix-title": "붙임 제목에 쓰는 문단과 글자 모양",
    "table-body": "표 안 본문에 쓰는 문단과 글자 모양",
}

_EDITOR_STYLE_DEFAULT_ALIGNMENTS = {
    "body": "split",
    "upper-body": "split",
    "lower-body": "split",
}

_EDITOR_STYLE_PREFIX_MARKERS = {"□", "◦", "-", "※", "*", "▸", "•", "∙"}

_EDITOR_STYLE_MATCH_RULES = (
    ("header", ("머리말", "헤더", "header", "부서명", "소속부서", "작성일자", "작성일", "상단정보")),
    ("appendix-title", ("붙임", "첨부", "부록", "appendix")),
    ("headline", ("헤드라인", "headline", "큰제목")),
    ("footnote", ("각주", "주석", "footnote")),
    ("body-note", ("부가설명", "보조설명", "보조 설명", "설명문", "note")),
    ("table-body", ("표본문", "표 본문", "tablebody", "table body")),
    ("title", ("보고서제목", "문서제목", "제목", "title")),
    ("list-block", ("리스트블록", "리스트항목", "listblock", "list item")),
    ("upper-body", ("상위항목", "상위본문", "upperbody", "upper item")),
    ("lower-body", ("하위항목", "하위본문", "lowerbody", "lower item")),
    ("body", ("본문", "내용", "문단", "body")),
)

_PRESS_RELEASE_EDITOR_STYLE_FIELDS = (
    ("title", "제목", "both"),
    ("subtitle", "부제", "both"),
    ("body", "내용", "body_paragraph"),
)

_PRESS_RELEASE_EDITOR_STYLE_DESCRIPTIONS = {
    "title": "보도자료 제목에 쓰는 문단과 글자 모양",
    "subtitle": "보도자료 부제에 쓰는 문단과 글자 모양",
    "body": "보도자료 본문에 쓰는 문단과 글자 모양",
}


def _normalize_editor_style_match_text(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", value).lower()


def _single_ref(values: list[str]) -> str | None:
    refs = _unique_refs(values)
    return refs[0] if len(refs) == 1 else None


def _unique_refs(values: list[str]) -> list[str]:
    refs: list[str] = []
    for value in values:
        ref = str(value).strip()
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _append_unique_refs(target: list[str], values: list[str]) -> None:
    for ref in _unique_refs(values):
        if ref not in target:
            target.append(ref)


def _editor_style_semantic_key(field_key: str, field_label: str) -> str | None:
    haystack = _normalize_editor_style_match_text(f"{field_key} {field_label}")
    for semantic_key, keywords in _EDITOR_STYLE_MATCH_RULES:
        if any(_normalize_editor_style_match_text(keyword) in haystack for keyword in keywords):
            return semantic_key
    return None


def _editor_style_applicability(style_summary: dict[str, Any]) -> Literal["body_paragraph", "table_cell_paragraph", "both"]:
    container_types = {str(value) for value in style_summary.get("container_types", [])}
    if container_types == {"body_paragraph"}:
        return "body_paragraph"
    if container_types == {"table_cell"}:
        return "table_cell_paragraph"
    return "both"


def _editor_style_json_object(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    return dict(value) if isinstance(value, dict) else None


def _first_editor_style_occurrence(field: Any) -> Any | None:
    occurrences = getattr(field, "occurrences", None)
    return occurrences[0] if isinstance(occurrences, list) and occurrences else None


def _editor_style_target_marker(prefix_text: str, bullet_text: str) -> str | None:
    if bullet_text.strip():
        marker = bullet_text.strip()
        return marker if marker in _EDITOR_STYLE_PREFIX_MARKERS else None
    stripped = prefix_text.strip()
    if not stripped:
        return None
    marker = stripped[0]
    return marker if marker in _EDITOR_STYLE_PREFIX_MARKERS else None


def _editor_style_source_prefixes(detail: TemplatePackageDetail) -> list[str]:
    prefixes: list[str] = []

    def append(value: str | None, *, marker: str | None) -> None:
        if not value or marker not in _EDITOR_STYLE_PREFIX_MARKERS:
            return
        for candidate in (value, value.lstrip()):
            if candidate and candidate not in prefixes:
                prefixes.append(candidate)

    for field in detail.style_profile.fields:
        occurrences = getattr(field, "occurrences", None)
        if not isinstance(occurrences, list):
            continue
        for occurrence in occurrences:
            prefix_text = str(getattr(occurrence, "prefix_text", "") or "")
            bullet_text = str(getattr(occurrence, "bullet_text", "") or "")
            marker = _editor_style_target_marker(prefix_text, bullet_text)
            append(prefix_text, marker=marker)
            append(bullet_text, marker=marker)
    return prefixes


def _editor_style_prefix_rule(
    field: Any,
    *,
    source_prefixes: list[str],
) -> TemplateEditorStylePrefixRule | None:
    occurrence = _first_editor_style_occurrence(field)
    if occurrence is None:
        return None
    prefix_text = str(getattr(occurrence, "prefix_text", "") or "")
    bullet_text = str(getattr(occurrence, "bullet_text", "") or "")
    target_marker = _editor_style_target_marker(prefix_text, bullet_text)
    target_prefix = prefix_text or bullet_text
    if not target_prefix or target_marker is None:
        return None
    return TemplateEditorStylePrefixRule(
        target_prefix=target_prefix,
        target_marker=target_marker,
        source_prefixes=list(source_prefixes),
    )


def _repeat_block_by_id(detail: TemplatePackageDetail, block_id: str | None) -> Any | None:
    if not block_id:
        return None
    return next((block for block in detail.content_schema.repeat_blocks if block.block_id == block_id), None)


def _editor_style_transform_metadata(
    *,
    semantic_key: str,
    field: Any,
    detail: TemplatePackageDetail,
    source_prefixes: list[str],
) -> dict[str, Any]:
    prefix_rule = _editor_style_prefix_rule(field, source_prefixes=source_prefixes)

    if semantic_key not in {"title", "list-block", "appendix-title"}:
        return {"prefix_rule": prefix_rule} if prefix_rule is not None else {}

    occurrence = _first_editor_style_occurrence(field)
    repeat_block = _repeat_block_by_id(detail, getattr(field, "block_id", None))
    table_context = _editor_style_json_object(getattr(repeat_block, "table_context", None))
    if table_context is None and occurrence is not None:
        table_context = _editor_style_json_object(getattr(occurrence, "table_context", None))
    if table_context is None:
        return {}

    return {
        "transform_kind": "wrap_in_template_table",
        "repeat_block_id": getattr(repeat_block, "block_id", None),
        "source_scope_path": (
            getattr(occurrence, "scope_path", None)
            if semantic_key == "appendix-title" and occurrence is not None
            else None
        )
        or getattr(repeat_block, "scope_path", None)
        or getattr(field, "scope_path", None)
        or (getattr(occurrence, "scope_path", None) if occurrence is not None else None),
        "target_field_key": getattr(field, "key", None),
        "table_context": table_context,
        "prefix_rule": prefix_rule,
        "applicability": "body_paragraph",
    }


def _editor_style_leading_parenthetical_text_color(semantic_key: str) -> str | None:
    if semantic_key in {"body", "upper-body", "lower-body"}:
        return DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR
    return None


def _template_editor_style_from_field(
    *,
    semantic_key: str,
    field: Any,
    transform_metadata: dict[str, Any] | None = None,
    description: str | None = None,
    applicability: Literal["body_paragraph", "table_cell_paragraph", "both"] | None = None,
    use_general_report_body_rules: bool = True,
) -> TemplateEditorStyle | None:
    style_id_ref = _single_ref(getattr(field, "style_id_refs", None) or [])
    para_pr_id_ref = _single_ref(getattr(field, "para_pr_id_refs", None) or [])
    char_pr_id_ref = _single_ref(getattr(field, "char_pr_id_refs", None) or [])
    if para_pr_id_ref is None and char_pr_id_ref is None and style_id_ref is None:
        return None

    transform_metadata = transform_metadata or {}
    return TemplateEditorStyle(
        key=semantic_key,
        label=_EDITOR_STYLE_LABELS[semantic_key],
        description=description or _EDITOR_STYLE_DESCRIPTIONS[semantic_key],
        source_field_keys=[],
        transform_kind=transform_metadata.get("transform_kind"),
        repeat_block_id=transform_metadata.get("repeat_block_id"),
        source_scope_path=transform_metadata.get("source_scope_path"),
        target_field_key=transform_metadata.get("target_field_key"),
        table_context=transform_metadata.get("table_context"),
        prefix_rule=transform_metadata.get("prefix_rule"),
        leading_parenthetical_text_color=(
            _editor_style_leading_parenthetical_text_color(semantic_key)
            if use_general_report_body_rules
            else None
        ),
        style_id_ref=style_id_ref,
        para_pr_id_ref=para_pr_id_ref,
        char_pr_id_ref=char_pr_id_ref,
        match_style_id_refs=_unique_refs(getattr(field, "style_id_refs", None) or []),
        match_para_pr_id_refs=_unique_refs(getattr(field, "para_pr_id_refs", None) or []),
        match_char_pr_id_refs=_unique_refs(getattr(field, "char_pr_id_refs", None) or []),
        default_alignment=(
            _EDITOR_STYLE_DEFAULT_ALIGNMENTS.get(semantic_key)
            if use_general_report_body_rules
            else None
        ),
        font_faces=list(getattr(field, "font_faces", None) or []),
        font_size_pt=list(getattr(field, "font_size_pt", None) or []),
        spacing=list(getattr(field, "spacing", None) or []),
        ratio=list(getattr(field, "ratio", None) or []),
        alignment=list(getattr(field, "alignment", None) or []),
        line_spacing_type=list(getattr(field, "line_spacing_type", None) or []),
        line_spacing_value=list(getattr(field, "line_spacing_value", None) or []),
        margin_left_hwpunit=list(getattr(field, "margin_left_hwpunit", None) or []),
        margin_right_hwpunit=list(getattr(field, "margin_right_hwpunit", None) or []),
        indentation_hwpunit=list(getattr(field, "indentation_hwpunit", None) or []),
        spacing_before_hwpunit=list(getattr(field, "spacing_before_hwpunit", None) or []),
        spacing_after_hwpunit=list(getattr(field, "spacing_after_hwpunit", None) or []),
        bold=field.bold,
        italic=field.italic,
        text_color=list(getattr(field, "text_color", None) or []),
        applicability=applicability
        or transform_metadata.get("applicability")
        or _editor_style_applicability(field.style_summary),
    )


def _general_report_template_editor_styles(detail: TemplatePackageDetail) -> list[TemplateEditorStyle]:
    selected: dict[str, TemplateEditorStyle] = {}
    source_prefixes = _editor_style_source_prefixes(detail)

    for field in detail.style_profile.fields:
        semantic_key = _editor_style_semantic_key(field.key, field.label)
        if semantic_key is None:
            continue
        style_id_ref = _single_ref(getattr(field, "style_id_refs", None) or [])
        para_pr_id_ref = _single_ref(getattr(field, "para_pr_id_refs", None) or [])
        char_pr_id_ref = _single_ref(getattr(field, "char_pr_id_refs", None) or [])
        if para_pr_id_ref is None and char_pr_id_ref is None and style_id_ref is None:
            continue
        transform_metadata = _editor_style_transform_metadata(
            semantic_key=semantic_key,
            field=field,
            detail=detail,
            source_prefixes=source_prefixes,
        )
        if semantic_key not in selected:
            entry = _template_editor_style_from_field(
                semantic_key=semantic_key,
                field=field,
                transform_metadata=transform_metadata,
            )
            if entry is None:
                continue
            selected[semantic_key] = entry
        entry = selected[semantic_key]
        _append_unique_refs(entry.match_style_id_refs, getattr(field, "style_id_refs", None) or [])
        _append_unique_refs(entry.match_para_pr_id_refs, getattr(field, "para_pr_id_refs", None) or [])
        _append_unique_refs(entry.match_char_pr_id_refs, getattr(field, "char_pr_id_refs", None) or [])
        if field.key not in entry.source_field_keys:
            entry.source_field_keys.append(field.key)

    return [selected[key] for key in _EDITOR_STYLE_ORDER if key in selected]


def _template_style_field_by_key(detail: TemplatePackageDetail, field_key: str) -> Any | None:
    return next((field for field in detail.style_profile.fields if field.key == field_key), None)


def _press_release_template_editor_styles(detail: TemplatePackageDetail) -> list[TemplateEditorStyle]:
    selected: dict[str, TemplateEditorStyle] = {}
    source_prefixes = _editor_style_source_prefixes(detail)

    for semantic_key, field_key, applicability in _PRESS_RELEASE_EDITOR_STYLE_FIELDS:
        field = _template_style_field_by_key(detail, field_key)
        if field is None:
            continue
        prefix_rule = _editor_style_prefix_rule(field, source_prefixes=source_prefixes)
        entry = _template_editor_style_from_field(
            semantic_key=semantic_key,
            field=field,
            transform_metadata={"prefix_rule": prefix_rule} if prefix_rule is not None else {},
            description=_PRESS_RELEASE_EDITOR_STYLE_DESCRIPTIONS[semantic_key],
            applicability=applicability,
            use_general_report_body_rules=False,
        )
        if entry is None:
            continue
        entry.source_field_keys.append(field.key)
        selected[semantic_key] = entry

    return [selected[semantic_key] for semantic_key, _, _ in _PRESS_RELEASE_EDITOR_STYLE_FIELDS if semantic_key in selected]


def _template_editor_styles(detail: TemplatePackageDetail) -> list[TemplateEditorStyle]:
    template_id = detail.summary.template_id
    if is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return _general_report_template_editor_styles(detail)
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return _press_release_template_editor_styles(detail)
    return []


def _detail_for_editor_styles(detail: TemplatePackageDetail) -> TemplatePackageDetail:
    return detail


def _template_summary(summary: TemplatePackageSummary) -> TemplateSummary:
    return TemplateSummary(
        template_id=summary.template_id,
        template_name=summary.template_name,
        status=summary.status,  # type: ignore[arg-type]
        schema_version=summary.schema_version,
        field_count=summary.field_count,
        occurrence_count=summary.occurrence_count,
        updated_at=summary.updated_at,
        has_sample_payload=summary.has_sample_payload,
        catalog_visibility=summary.catalog_visibility,
        owner_service=summary.owner_service,
    )


def _template_detail(detail: TemplatePackageDetail) -> TemplateDetail:
    editor_style_detail = _detail_for_editor_styles(detail)
    return TemplateDetail(
        summary=_template_summary(detail.summary),
        manifest=detail.manifest.model_dump(mode="json"),
        fields=[
            TemplateFieldSummary(
                key=field.key,
                label=field.label,
                description=field.description,
                type=field.type,
                required=field.required,
                writer=getattr(field, "writer", "ai"),
                grounding_required=getattr(field, "grounding_required", True),
                examples=list(field.examples),
                occurrence_count=field.occurrence_count,
            )
            for field in detail.content_schema.fields
        ],
        repeat_blocks=[
            TemplateRepeatBlockSummary(
                block_id=block.block_id,
                label=block.label,
                description=getattr(block, "description", None),
                repeat_target=block.repeat_target,
                item_count=len(block.item_schema),
                example_count=getattr(block, "example_count", None),
            )
            for block in detail.content_schema.repeat_blocks
        ],
        style_field_count=len(editor_style_detail.style_profile.fields),
        editor_styles=_template_editor_styles(editor_style_detail),
        sample_payload=detail.sample_payload,
    )


def _merge_template_schema_overrides(
    content_schema: TemplateContentSchema,
    schema_draft: TemplateSchemaOverrideRequest,
) -> TemplateContentSchema:
    suggested_fields = {field.key: field for field in schema_draft.fields}
    suggested_blocks = {block.block_id: block for block in schema_draft.repeat_blocks}

    merged_fields = []
    for field in content_schema.fields:
        suggestion = suggested_fields.get(field.key)
        if suggestion is None:
            merged_fields.append(field)
            continue
        example = suggestion.example.strip()
        examples = list(field.examples)
        if example:
            examples = [example] + [item for item in examples if item != example]
        merged_fields.append(
            field.model_copy(
                update={
                    "label": suggestion.label.strip() or field.label,
                    "description": suggestion.description.strip() or field.description,
                    "required": suggestion.required,
                    "writer": suggestion.writer,
                    "grounding_required": suggestion.grounding_required,
                    "examples": examples,
                }
            )
        )

    merged_blocks = []
    for block in content_schema.repeat_blocks:
        suggestion = suggested_blocks.get(block.block_id)
        if suggestion is None:
            merged_blocks.append(block)
            continue
        merged_blocks.append(
            block.model_copy(
                update={
                    "label": suggestion.label.strip() or block.label,
                    "description": suggestion.description.strip() or getattr(block, "description", None),
                    "example_count": suggestion.example_count,
                }
            )
        )

    return content_schema.model_copy(update={"fields": merged_fields, "repeat_blocks": merged_blocks})


def _template_schema_draft(
    detail: TemplatePackageDetail,
    draft: TemplateSchemaAssistantOutput,
    *,
    provider: Any,
) -> TemplateSchemaDraftResponse:
    suggested_fields = {field.key: field for field in draft.fields}
    suggested_blocks = {block.block_id: block for block in draft.repeat_blocks}
    warnings = list(draft.warnings)
    known_field_keys = {field.key for field in detail.content_schema.fields}
    unknown_fields = sorted(set(suggested_fields) - known_field_keys)
    if unknown_fields:
        warnings.append("AI가 원본 양식에 없는 작성 항목을 제안해 제외했어요.")
    known_block_ids = {block.block_id for block in detail.content_schema.repeat_blocks}
    unknown_blocks = sorted(set(suggested_blocks) - known_block_ids)
    if unknown_blocks:
        warnings.append("AI가 원본 양식에 없는 반복 항목을 제안해 제외했어요.")
    return TemplateSchemaDraftResponse(
        summary=_template_summary(detail.summary),
        fields=[
            TemplateSchemaDraftField(
                key=field.key,
                label=(suggested_fields.get(field.key).label if field.key in suggested_fields else field.label)
                or field.label,
                type=field.type,
                required=field.required,
                occurrence_count=field.occurrence_count,
                description=(
                    suggested_fields.get(field.key).description
                    if field.key in suggested_fields
                    else field.description
                )
                or field.description
                or "",
                writer=(suggested_fields.get(field.key).writer if field.key in suggested_fields else "ai"),
                grounding_required=(
                    suggested_fields.get(field.key).grounding_required
                    if field.key in suggested_fields
                    else True
                ),
                example=(suggested_fields.get(field.key).example if field.key in suggested_fields else "")
                or "",
            )
            for field in detail.content_schema.fields
        ],
        repeat_blocks=[
            TemplateSchemaDraftRepeatBlock(
                block_id=block.block_id,
                label=(
                    suggested_blocks.get(block.block_id).label
                    if block.block_id in suggested_blocks
                    else block.label
                )
                or block.label,
                repeat_target=block.repeat_target,
                item_count=len(block.item_schema),
                description=(
                    suggested_blocks.get(block.block_id).description
                    if block.block_id in suggested_blocks
                    else ""
                )
                or "",
                example_count=max(
                    1,
                    int(
                        suggested_blocks.get(block.block_id).example_count
                        if block.block_id in suggested_blocks
                        else 2
                    ),
                ),
            )
            for block in detail.content_schema.repeat_blocks
        ],
        sample_payload=_filter_template_sample_payload(detail, draft.sample_payload),
        style_prompt=draft.style_prompt,
        provider=_template_schema_provider_info(provider),
        warnings=warnings,
    )


def _filter_template_sample_payload(
    detail: TemplatePackageDetail,
    sample_payload: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(sample_payload, dict):
        return {}
    allowed_field_keys = {field.key for field in detail.content_schema.fields}
    allowed_repeat_blocks = {block.block_id: block for block in detail.content_schema.repeat_blocks}
    filtered: dict[str, Any] = {
        key: value
        for key, value in sample_payload.items()
        if key in allowed_field_keys
    }
    for block_id, block in allowed_repeat_blocks.items():
        raw_items = sample_payload.get(block_id)
        if not isinstance(raw_items, list):
            continue
        item_keys = {item.key for item in block.item_schema}
        filtered[block_id] = [
            {
                key: value
                for key, value in item.items()
                if key in item_keys
            }
            for item in raw_items
            if isinstance(item, dict)
        ][:5]
    return filtered


def _template_schema_provider_info(provider: Any) -> dict[str, Any]:
    profile = getattr(provider, "profile", None)
    return {
        "name": str(
            getattr(provider, "provider_name", None)
            or getattr(profile, "provider", None)
            or provider.__class__.__name__
        ),
        "model": str(getattr(profile, "model", "") or ""),
        "profile_id": str(getattr(profile, "profile_id", "") or ""),
    }


def _template_stage(
    stage: TemplateStage,
    *,
    detail: TemplatePackageDetail | None = None,
) -> TemplateStageResponse:
    return TemplateStageResponse(
        stage_id=stage.stage_id,
        source_filename=stage.source_filename,
        source_hwpx_path=str(stage.source_hwpx_path),
        validation_report=stage.validation_report.model_dump(mode="json"),
        extracted_template_id=(
            canonical_template_id(stage.extracted_template_id)
            if stage.extracted_template_id
            else None
        ),
        detail=_template_detail(detail) if detail else None,
    )


def _template_apply_result(result: TemplateApplyResult) -> TemplateApplyResponse:
    return TemplateApplyResponse(
        template_id=result.template_id,
        detail=_template_detail(result.detail),
        archived_path=str(result.archived_path) if result.archived_path else None,
        warnings=result.warnings,
    )


def _attachment_response(
    record: AttachmentRecord,
    *,
    job_id: str = "",
    status_url: str = "",
) -> AttachmentResponse:
    return AttachmentResponse(
        attachment_id=record.attachment_id,
        filename=record.filename,
        size_bytes=record.size_bytes,
        content_type=record.content_type,
        extract_status=record.extract_status,
        job_id=job_id,
        status_url=status_url,
        extract_excerpt=_attachment_excerpt(record),
        warnings=record.warnings,
        is_truncated=record.is_truncated,
        original_text_chars=record.original_text_chars,
        used_text_chars=record.used_text_chars,
    )


def _image_attachment_content_response(record: AttachmentRecord) -> Response:
    suffix = Path(record.filename).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg"}:
        raise ValueError("이미지 첨부 파일만 원본 미리보기를 열 수 있어요.")
    media_type = record.content_type or mimetypes.guess_type(record.filename)[0] or "image/png"
    return Response(
        content=attachment_content(record),
        media_type=media_type,
    )


def _validate_generate_request_limits(request: GenerateDocumentRequest) -> None:
    if len(request.attachment_ids) > MAX_ATTACHMENT_COUNT:
        raise ValueError(f"첨부 파일은 한 번에 {MAX_ATTACHMENT_COUNT}개까지 추가할 수 있어요.")
    _validate_user_text_length("상황 설명 메모", request.region_police_context_text)
    for label, value in _speech_material_context_text_fields(request.speech_material_context):
        _validate_user_text_length(label, value)


def _speech_material_context_summary(context: dict[str, Any] | None) -> str:
    if not isinstance(context, dict):
        return ""
    parts = [
        str(context.get("event_name") or ""),
        str(context.get("event_type") or ""),
        str(context.get("event_datetime") or ""),
        str(context.get("venue") or ""),
        str(context.get("speaker_title") or ""),
        str(context.get("agency_name") or ""),
        str(context.get("audience_notes") or ""),
        str(context.get("core_request") or ""),
        str(context.get("program_notes") or ""),
    ]
    return "\n".join(part for part in parts if part.strip())


def _speech_material_context_text_fields(context: dict[str, Any] | None) -> list[tuple[str, str]]:
    if not isinstance(context, dict):
        return []
    return [
        ("행사명", str(context.get("event_name") or "")),
        ("행사 성격", str(context.get("event_type") or "")),
        ("일시", str(context.get("event_datetime") or "")),
        ("장소", str(context.get("venue") or "")),
        ("발화자 직위", str(context.get("speaker_title") or "")),
        ("참석자 메모", str(context.get("audience_notes") or "")),
        ("핵심 자료", str(context.get("core_request") or "")),
        ("식순", str(context.get("program_notes") or "")),
    ]


def _validate_chat_request_limits(request: ChatRequest) -> None:
    if len(request.attached_files) > MAX_ATTACHMENT_COUNT:
        raise ValueError(f"첨부 파일은 한 번에 {MAX_ATTACHMENT_COUNT}개까지 추가할 수 있어요.")
    _validate_user_text_length("요청 내용", request.message)


def _validate_user_text_length(label: str, value: str | None) -> None:
    if value is not None and len(value) > MAX_USER_TEXT_CHARS:
        raise ValueError(
            f"{label}은 {MAX_USER_TEXT_CHARS:,}자까지 입력할 수 있어요. "
            "핵심 내용만 줄여서 다시 보내 주세요."
        )


def _active_workflow_cancel_checker() -> Callable[[], bool] | None:
    return _ACTIVE_WORKFLOW_CANCEL_CHECKER.get()


def _should_use_main_chat_tools(
    *,
    chat_tool_selector: ChatToolSelector | None,
    rewrite_provider: EditRewriteProvider | None,
    document_rewrite_provider: DocumentRewriteProvider | None,
    page_fit_planner_provider: PageFitPlanner | None,
) -> bool:
    if chat_tool_selector is not None:
        return True
    return _main_chat_tools_enabled()


def _main_chat_tools_enabled() -> bool:
    try:
        return get_main_chat_tools_enabled(document_index_path(DEFAULT_SESSION_ROOT))
    except Exception:
        return False


def _generation_backend_from_admin_setting() -> Literal["markdown"]:
    return "markdown"


def _chat_intent_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    templates: TemplateRepository,
    rewrite_provider: EditRewriteProvider | None,
    document_rewrite_provider: DocumentRewriteProvider | None,
    explanation_annotation_provider: ExplanationAnnotationProvider | None,
    page_fit_planner_provider: PageFitPlanner | None,
    chat_intent_router: ChatIntentRouter | None,
    chat_tool_selector: ChatToolSelector | None,
) -> ChatResponse:
    intent_request = _chat_intent_request_for_context(
        session=session,
        request=request,
        payload=payload,
        snippets=snippets,
        attached_target=attached_target,
    )
    selection = _route_chat_intent(
        intent_request,
        chat_intent_router=chat_intent_router,
        chat_tool_selector=chat_tool_selector,
    )
    return _dispatch_main_chat_tool(
        selection=selection,
        session=session,
        request=request,
        http_request=http_request,
        payload=payload,
        snippets=snippets,
        attached_target=attached_target,
        templates=templates,
        rewrite_provider=rewrite_provider,
        document_rewrite_provider=document_rewrite_provider,
        explanation_annotation_provider=explanation_annotation_provider,
        page_fit_planner_provider=page_fit_planner_provider,
    )


def _chat_intent_request_for_context(
    *,
    session,
    request: ChatRequest,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
) -> ChatIntentRequest:
    context_kind = _chat_context_kind(attached_target)
    candidate_tools = _candidate_tools_for_chat_context(session.template_id, context_kind)
    selected_text_excerpt = None
    if attached_target is not None:
        selected_text_excerpt = _chat_target_text_excerpt(payload, session.template_id, attached_target)
    return ChatIntentRequest(
        instruction=request.message,
        template_id=session.template_id,
        context_kind=context_kind,
        attached_target_kind=getattr(attached_target, "target_kind", None),
        attached_target_json_path=getattr(attached_target, "json_path", None),
        selected_text_excerpt=selected_text_excerpt,
        current_page_count=_current_rhwp_page_count(session),
        reference_snippet_count=len(snippets),
        attachment_count=len(request.attached_files),
        attachment_summaries=_chat_attachment_summaries(session, request),
        candidate_tools=candidate_tools,
    )


def _chat_attachment_summaries(session, request: ChatRequest) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for item in request.attached_files:
        record = get_session_attachment(session, item.attachment_id)
        summaries.append(
            {
                "attachment_id": record.attachment_id,
                "filename": record.filename,
                "content_type": record.content_type,
                "extract_status": record.extract_status,
                "is_truncated": record.is_truncated,
                "original_text_chars": record.original_text_chars,
                "used_text_chars": record.used_text_chars,
                "warning_count": len(record.warnings),
            }
        )
    return summaries


def _chat_context_kind(attached_target) -> str:
    if attached_target is None:
        return "whole_document"
    if getattr(attached_target, "target_kind", None) == "table":
        return "selected_table"
    return "selected_text"


def _candidate_tools_for_chat_context(template_id: str, context_kind: str) -> list[str]:
    candidates = candidate_chat_intent_tools(context_kind)  # type: ignore[arg-type]
    if context_kind == "whole_document" and not is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return [item for item in candidates if item != APPEND_PRESS_RELEASE_PARAGRAPH_TOOL]
    if context_kind == "selected_text" and not is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return [
            item
            for item in candidates
            if item not in {ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL, REWRITE_DOCUMENT_PAYLOAD_TOOL}
        ]
    if context_kind == "selected_table" and not is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return [item for item in candidates if item != TRANSPOSE_SELECTED_TABLE_TOOL]
    return candidates


def _chat_target_text_excerpt(payload: dict[str, Any], template_id: str, attached_target) -> str:
    text = str(getattr(attached_target, "text", "") or "")
    if not text and getattr(attached_target, "json_path", None):
        try:
            json_path = _resolve_payload_json_path(template_id, payload, attached_target.json_path)
            value = get_value_by_json_path(payload, json_path)
            if isinstance(value, str):
                text = value
        except Exception:
            text = ""
    return text[:500]


def _route_chat_intent(
    request: ChatIntentRequest,
    *,
    chat_intent_router: ChatIntentRouter | None,
    chat_tool_selector: ChatToolSelector | None,
) -> ChatIntentSelection:
    if chat_intent_router is not None:
        return validate_chat_intent_selection(request, chat_intent_router.route(request))
    if chat_tool_selector is not None:
        legacy = chat_tool_selector.select_tool(
            ChatToolSelectionRequest(
                instruction=request.instruction,
                template_id=request.template_id,
                has_attached_target=request.context_kind != "whole_document",
                attached_target_kind=request.attached_target_kind,
                current_page_count=request.current_page_count,
                reference_snippet_count=request.reference_snippet_count,
                candidate_tools=request.candidate_tools,
            )
        )
        return validate_chat_intent_selection(
            request,
            ChatIntentSelection(
                name=legacy.name,
                arguments=legacy.arguments,
                confidence=1.0,
                response_id=legacy.response_id,
            ),
        )
    if _main_chat_tools_enabled():
        try:
            return get_chat_intent_router().route(request)
        except Exception:
            return validate_chat_intent_selection(request, _local_chat_intent_selection(request))
    return validate_chat_intent_selection(request, _local_chat_intent_selection(request))


def _local_chat_intent_selection(request: ChatIntentRequest) -> ChatIntentSelection:
    message = request.instruction or ""
    if _is_document_inspect_request(message):
        return ChatIntentSelection(name=INSPECT_DOCUMENT_CONTEXT_TOOL, arguments={"reason": message})
    if request.context_kind == "selected_text":
        if _is_one_line_reduction_request(message):
            return ChatIntentSelection(
                name=REDUCE_SELECTED_TEXT_ONE_LINE_TOOL,
                arguments={"instruction": message},
            )
        style_key = _selected_style_transform_key(message)
        if (
            TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL in request.candidate_tools
            and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
            and style_key is not None
            and _is_selected_style_transform_request(message)
        ):
            return ChatIntentSelection(
                name=TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
                arguments={"instruction": message, "target_style_key": style_key},
            )
        if _is_selected_text_to_table_request(message):
            return ChatIntentSelection(
                name=CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
                arguments={"instruction": message},
            )
        if ADJUST_SELECTED_TEXT_SPACING_TOOL in request.candidate_tools and _is_selected_text_spacing_request(message):
            return ChatIntentSelection(
                name=ADJUST_SELECTED_TEXT_SPACING_TOOL,
                arguments={"instruction": message},
            )
        if DELETE_SELECTED_PARAGRAPH_TOOL in request.candidate_tools and _is_selected_paragraph_delete_request(message):
            return ChatIntentSelection(
                name=DELETE_SELECTED_PARAGRAPH_TOOL,
                arguments={"instruction": message},
            )
        if ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL in request.candidate_tools and _is_explanation_annotation_request(message):
            return ChatIntentSelection(
                name=ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
                arguments={"instruction": message},
            )
        if (
            REWRITE_DOCUMENT_PAYLOAD_TOOL in request.candidate_tools
            and is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID)
            and _is_general_report_appendix_request(message)
        ):
            return ChatIntentSelection(
                name=REWRITE_DOCUMENT_PAYLOAD_TOOL,
                arguments={"instruction": message},
            )
        if _is_text_edit_request(message):
            return ChatIntentSelection(
                name=REWRITE_SELECTED_TEXT_TOOL,
                arguments={"instruction": message, "layout_intent": "default"},
            )
        return ChatIntentSelection(
            name=UNSUPPORTED_CHAT_REQUEST_TOOL,
            arguments={"unsupported_reason": "selected_text_intent_not_supported"},
            unsupported_reason="selected_text_intent_not_supported",
        )
    if request.context_kind == "selected_table":
        if DELETE_SELECTED_TABLE_TOOL in request.candidate_tools and _is_selected_table_delete_request(message):
            return ChatIntentSelection(
                name=DELETE_SELECTED_TABLE_TOOL,
                arguments={"instruction": message},
            )
        if TRANSPOSE_SELECTED_TABLE_TOOL in request.candidate_tools and _is_table_transpose_request(message):
            return ChatIntentSelection(
                name=TRANSPOSE_SELECTED_TABLE_TOOL,
                arguments={"instruction": message},
            )
        if _is_table_edit_request(message):
            return ChatIntentSelection(
                name=EDIT_TABLE_PAYLOAD_TOOL,
                arguments={"instruction": message},
            )
        return ChatIntentSelection(
            name=UNSUPPORTED_CHAT_REQUEST_TOOL,
            arguments={"unsupported_reason": "selected_table_intent_not_supported"},
            unsupported_reason="selected_table_intent_not_supported",
        )
    if APPEND_PRESS_RELEASE_PARAGRAPH_TOOL in request.candidate_tools and _is_press_release_paragraph_append_request(message):
        return ChatIntentSelection(
            name=APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
            arguments={"instruction": message},
        )
    target_page_count = _target_page_count_from_message(message)
    if _is_page_fit_request(message) and target_page_count is not None:
        return ChatIntentSelection(
            name=ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
            arguments={"instruction": message, "target_page_count": target_page_count},
        )
    if _is_page_fit_request(message):
        return ChatIntentSelection(
            name=FIT_DOCUMENT_TO_PAGE_TOOL,
            arguments={"instruction": message},
        )
    if _is_measurement_request(message):
        return ChatIntentSelection(name=MEASURE_RENDERED_HWPX_TOOL, arguments={})
    if _is_text_edit_request(message):
        return ChatIntentSelection(
            name=REWRITE_DOCUMENT_PAYLOAD_TOOL,
            arguments={"instruction": message},
        )
    return ChatIntentSelection(
        name=UNSUPPORTED_CHAT_REQUEST_TOOL,
        arguments={"unsupported_reason": "whole_document_intent_not_supported"},
        unsupported_reason="whole_document_intent_not_supported",
    )


def _main_chat_tool_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    templates: TemplateRepository,
    rewrite_provider: EditRewriteProvider | None,
    document_rewrite_provider: DocumentRewriteProvider | None,
    explanation_annotation_provider: ExplanationAnnotationProvider | None = None,
    page_fit_planner_provider: PageFitPlanner | None,
    chat_tool_selector: ChatToolSelector | None,
) -> ChatResponse:
    selector = chat_tool_selector or get_chat_tool_selector()
    selection = selector.select_tool(
        ChatToolSelectionRequest(
            instruction=request.message,
            template_id=session.template_id,
            has_attached_target=attached_target is not None,
            attached_target_kind=getattr(attached_target, "target_kind", None),
            current_page_count=_current_rhwp_page_count(session),
            reference_snippet_count=len(snippets),
        )
    )
    return _dispatch_main_chat_tool(
        selection=selection,
        session=session,
        request=request,
        http_request=http_request,
        payload=payload,
        snippets=snippets,
        attached_target=attached_target,
        templates=templates,
        rewrite_provider=rewrite_provider,
        document_rewrite_provider=document_rewrite_provider,
        explanation_annotation_provider=explanation_annotation_provider,
        page_fit_planner_provider=page_fit_planner_provider,
    )


def _dispatch_main_chat_tool(
    *,
    selection: ChatToolSelection,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    templates: TemplateRepository,
    rewrite_provider: EditRewriteProvider | None,
    document_rewrite_provider: DocumentRewriteProvider | None,
    explanation_annotation_provider: ExplanationAnnotationProvider | None,
    page_fit_planner_provider: PageFitPlanner | None,
) -> ChatResponse:
    tool_instruction = str(selection.arguments.get("instruction") or request.message).strip()
    snippets = _chat_snippets_for_tool(
        session=session,
        tool_name=selection.name,
        request=request,
        payload=payload,
        attached_target=attached_target,
        existing_snippets=snippets,
    )
    if selection.name == UNSUPPORTED_CHAT_REQUEST_TOOL:
        return _unsupported_chat_response(
            session=session,
            request=request,
            payload=payload,
            unsupported_reason=getattr(selection, "unsupported_reason", None)
            or str(selection.arguments.get("unsupported_reason") or ""),
        )
    if selection.name == INSPECT_DOCUMENT_CONTEXT_TOOL:
        page_count = _current_rhwp_page_count(session)
        template_name = _template_display_name(session.template_id)
        summary = (
            f"현재 문서는 {template_name} 양식입니다. "
            f"렌더 기준 페이지 수는 {page_count}쪽입니다."
            if page_count
            else f"현재 문서는 {template_name} 양식입니다."
        )
        return ChatResponse(
            session_id=request.session_id,
            messages=[
                {"role": "user", "content": request.message},
                {"role": "assistant", "content": summary},
            ],
            preview=read_preview(session),
            warnings=[],
            document_edit={
                "status": "inspected",
                "summary": summary,
                "tool_calls": [selection.name],
                "before_payload": payload,
                "after_payload": payload,
                "active_payload": "before",
            },
        )
    if selection.name == MEASURE_RENDERED_HWPX_TOOL:
        target_page_count = _optional_target_page_count(selection.arguments)
        measurement = measure_rendered_hwpx(
            session.hwpx_path,
            target_page_count=target_page_count,
        )
        summary = f"렌더 기준으로 현재 문서는 {measurement.page_count}쪽입니다."
        return ChatResponse(
            session_id=request.session_id,
            messages=[
                {"role": "user", "content": request.message},
                {"role": "assistant", "content": summary},
            ],
            preview=read_preview(session),
            warnings=list(measurement.warnings),
            document_edit={
                "status": "measured",
                "summary": summary,
                "tool_calls": [selection.name],
                "diagnostics": measurement.model_dump(mode="json"),
                "before_payload": payload,
                "after_payload": payload,
                "active_payload": "before",
            },
        )
    if selection.name == REWRITE_DOCUMENT_PAYLOAD_TOOL:
        return _document_rewrite_chat_response(
            session=session,
            request=request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            templates=templates,
            document_rewrite_provider=document_rewrite_provider,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == REWRITE_SELECTED_TEXT_TOOL:
        return _selected_text_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            rewrite_provider=rewrite_provider,
            instruction=tool_instruction,
            layout_intent=_selected_text_layout_intent(selection.arguments),
            tool_name=selection.name,
        )
    if selection.name == REDUCE_SELECTED_TEXT_ONE_LINE_TOOL:
        return _selected_text_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            rewrite_provider=rewrite_provider,
            instruction=tool_instruction,
            layout_intent="one_line_reduction",
            tool_name=selection.name,
        )
    if selection.name == ADJUST_SELECTED_TEXT_SPACING_TOOL:
        return _selected_text_spacing_chat_response(
            session=session,
            request=request,
            attached_target=attached_target,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == DELETE_SELECTED_PARAGRAPH_TOOL:
        return _selected_paragraph_delete_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            attached_target=attached_target,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL:
        return _selected_text_explanation_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            explanation_annotation_provider=explanation_annotation_provider,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == EDIT_TABLE_PAYLOAD_TOOL:
        return _selected_table_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            document_rewrite_provider=document_rewrite_provider,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == DELETE_SELECTED_TABLE_TOOL:
        return _selected_table_delete_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            attached_target=attached_target,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == TRANSPOSE_SELECTED_TABLE_TOOL:
        return _selected_table_transpose_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            attached_target=attached_target,
            instruction=tool_instruction,
            tool_name=selection.name,
        )
    if selection.name == CONVERT_SELECTED_TEXT_TO_TABLE_TOOL:
        return _selected_text_to_table_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            document_rewrite_provider=document_rewrite_provider,
            instruction=tool_instruction,
            table_title=str(selection.arguments.get("table_title") or ""),
            tool_name=selection.name,
        )
    if selection.name == TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL:
        return _selected_paragraph_style_transform_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            attached_target=attached_target,
            instruction=tool_instruction,
            target_style_key=str(selection.arguments.get("target_style_key") or ""),
            tool_name=selection.name,
        )
    if selection.name == APPEND_PRESS_RELEASE_PARAGRAPH_TOOL:
        if not is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
            return _unsupported_chat_response(
                session=session,
                request=request,
                payload=payload,
                unsupported_reason="press_release_append_requires_press_release_template",
            )
        edit = _append_press_release_paragraph_from_chat(
            session=session,
            current_payload=payload,
            instruction=tool_instruction,
            attachment_snippets=snippets,
            rewrite_provider=rewrite_provider,
            render_options=_render_options_for_request(http_request),
        )
        document_edit = edit["document_edit"]
        document_edit["tool_calls"] = [
            selection.name,
            *document_edit.get("tool_calls", []),
        ]
        return ChatResponse(
            session_id=request.session_id,
            messages=[
                {"role": "user", "content": request.message},
                {
                    "role": "assistant",
                    "content": "참고 보도자료를 바탕으로 마지막 문단 추가안을 준비했어요.",
                    "document_edit": document_edit,
                },
            ],
            preview=read_preview(session),
            pending_patch=edit["pending_patch"],
            warnings=document_edit["warnings"],
            document_edit=document_edit,
        )
    if selection.name == FIT_DOCUMENT_TO_PAGE_TOOL:
        return _page_fit_chat_response(
            session=session,
            request=request,
            http_request=http_request,
            payload=payload,
            snippets=snippets,
            attached_target=attached_target,
            rewrite_provider=rewrite_provider,
            planner_provider=page_fit_planner_provider,
        )
    if selection.name == ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL:
        return _target_page_adjust_chat_response(
            session=session,
            request=request,
            payload=payload,
            snippets=snippets,
            templates=templates,
            document_rewrite_provider=document_rewrite_provider,
            instruction=tool_instruction,
            target_page_count=_required_target_page_count(selection.arguments),
            tool_name=selection.name,
        )
    if selection.name == PREVIEW_PAYLOAD_PATCH_TOOL:
        raise ValueError("미리보기는 수정 도구가 후보 payload를 만든 뒤에만 실행할 수 있어요.")
    raise ValueError(f"지원하지 않는 채팅 도구입니다: {selection.name}")


def _chat_snippets_for_tool(
    *,
    session,
    tool_name: str,
    request: ChatRequest,
    payload: dict[str, Any],
    attached_target,
    existing_snippets: list[str],
) -> list[str]:
    if existing_snippets:
        return existing_snippets
    attachment_ids = [item.attachment_id for item in request.attached_files]
    if not attachment_ids or not _tool_uses_attachment_snippets(tool_name):
        return []
    return search_attachment_snippets(
        session,
        attachment_ids=attachment_ids,
        query=_chat_snippet_query(
            session=session,
            tool_name=tool_name,
            request=request,
            payload=payload,
            attached_target=attached_target,
        ),
    )


def _tool_uses_attachment_snippets(tool_name: str) -> bool:
    return tool_name in {
        REWRITE_DOCUMENT_PAYLOAD_TOOL,
        REWRITE_SELECTED_TEXT_TOOL,
        EDIT_TABLE_PAYLOAD_TOOL,
        CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
        ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
        APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
        FIT_DOCUMENT_TO_PAGE_TOOL,
        ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
    }


def _chat_snippet_query(
    *,
    session,
    tool_name: str,
    request: ChatRequest,
    payload: dict[str, Any],
    attached_target,
) -> str:
    parts = [request.message]
    if attached_target is not None:
        target_text = str(getattr(attached_target, "text", "") or "")
        if not target_text and getattr(attached_target, "json_path", None):
            try:
                target_path = _resolve_payload_json_path(
                    session.template_id,
                    payload,
                    attached_target.json_path,
                )
                value = get_value_by_json_path(payload, target_path)
                if isinstance(value, str):
                    target_text = value
                elif isinstance(value, dict):
                    target_text = json.dumps(value, ensure_ascii=False)
            except Exception:
                target_text = ""
        if target_text:
            parts.append(target_text)
    elif tool_name == APPEND_PRESS_RELEASE_PARAGRAPH_TOOL:
        parts.append(_press_release_payload_summary_for_attachment_query(payload))
    else:
        parts.append(_payload_outline_for_attachment_query(payload))
    return "\n".join(part for part in parts if part.strip())


def _payload_outline_for_attachment_query(payload: dict[str, Any]) -> str:
    title = str(payload.get("제목") or payload.get("보고서_제목") or "").strip()
    body = str(payload.get("본문") or "").strip()
    if body:
        return f"{title}\n{body[:1000]}".strip()
    return json.dumps(_compact_payload_outline(payload), ensure_ascii=False)


def _press_release_payload_summary_for_attachment_query(payload: dict[str, Any]) -> str:
    title = str(payload.get("제목") or "").strip()
    paragraphs = payload.get("문단목록")
    texts: list[str] = []
    if isinstance(paragraphs, list):
        for paragraph in paragraphs[:3]:
            if not isinstance(paragraph, dict):
                continue
            texts.append(str(paragraph.get("내용") or "")[:350])
    return "\n".join([title, *texts]).strip()


def _compact_payload_outline(value: Any, *, limit: int = 12) -> Any:
    if isinstance(value, dict):
        outline: dict[str, Any] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= limit:
                outline["_truncated"] = True
                break
            outline[str(key)] = _compact_payload_outline(child, limit=limit)
        return outline
    if isinstance(value, list):
        return [_compact_payload_outline(item, limit=limit) for item in value[:3]]
    if isinstance(value, str):
        return value[:160]
    return value


def _unsupported_chat_response(
    *,
    session,
    request: ChatRequest,
    payload: dict[str, Any],
    unsupported_reason: str | None = None,
) -> ChatResponse:
    message = (
        "처리할 수 없는 명령입니다. 문단을 줄이기, 표로 정리하기, 선택한 문단 "
        "다듬기처럼 문서에 적용할 수 있는 요청으로 다시 말씀해 주세요."
    )
    document_edit = {
        "status": "unsupported_intent",
        "summary": message,
        "changed_paths": [],
        "warnings": [],
        "unsupported_reason": unsupported_reason or "unsupported_chat_request",
        "before_payload": payload,
        "after_payload": payload,
        "active_payload": "before",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": message,
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=None,
        warnings=[],
        document_edit=document_edit,
    )


def _document_rewrite_chat_response(
    *,
    session,
    request: ChatRequest,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    templates: TemplateRepository,
    document_rewrite_provider: DocumentRewriteProvider | None,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    rewrite_instruction = _document_rewrite_instruction_for_context(
        session=session,
        payload=payload,
        instruction=instruction,
        attached_target=attached_target,
    )
    edit = _rewrite_whole_document_payload(
        session=session,
        current_payload=payload,
        instruction=rewrite_instruction,
        reference_snippets=snippets,
        templates=templates,
        rewrite_provider=document_rewrite_provider,
    )
    preview = read_preview(session)
    document_edit = edit["document_edit"]
    document_edit["tool_calls"] = [tool_name, *document_edit.get("tool_calls", [])]
    pending_patch = edit["pending_patch"]
    assistant_content = _whole_document_chat_message(document_edit)
    warnings = [
        *document_edit.get("warnings", []),
        *([f"참고 자료에서 관련 문장 {len(snippets)}개를 반영했어요."] if snippets else []),
    ]
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": assistant_content,
                "document_edit": document_edit,
            },
        ],
        preview=preview,
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _document_rewrite_instruction_for_context(
    *,
    session,
    payload: dict[str, Any],
    instruction: str,
    attached_target,
) -> str:
    if attached_target is None:
        return instruction
    if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        return instruction
    if not _is_general_report_appendix_request(instruction):
        return instruction
    raw_path = str(getattr(attached_target, "json_path", "") or "").strip()
    if not raw_path:
        return instruction
    target_text = str(getattr(attached_target, "text", "") or "").strip()
    resolved_path = raw_path
    if not target_text:
        try:
            resolved_path = _resolve_payload_json_path(session.template_id, payload, raw_path)
            value = get_value_by_json_path(payload, resolved_path)
            if isinstance(value, str):
                target_text = value.strip()
            elif isinstance(value, dict):
                target_text = json.dumps(value, ensure_ascii=False)
        except Exception:
            target_text = ""
    if not target_text:
        return instruction
    return (
        f"{instruction.strip()}\n\n"
        "[선택 대상]\n"
        f"위치: {resolved_path}\n"
        "텍스트:\n"
        f"{target_text}\n\n"
        "[처리 방향]\n"
        "선택 대상의 상세 내용은 새 붙임목록 항목으로 분리하세요. "
        "본문에는 필요한 경우 짧은 참조 문장만 남기고 같은 내용을 반복하지 마세요. "
        "선택 텍스트와 참고 자료에 없는 사실, 수치, 기관, 일정은 만들지 마세요."
    )


def _selected_text_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    rewrite_provider: EditRewriteProvider | None,
    instruction: str,
    layout_intent: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 텍스트가 없어 선택 영역 수정 도구를 실행할 수 없어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    if not isinstance(current_value, str):
        raise ValueError(f"선택한 위치가 텍스트가 아니에요: {attached_target.json_path}")
    render_options = _render_options_for_layout_intent(layout_intent, http_request)
    rewrite = _build_rewrite_preview(
        session=session,
        json_path=json_path,
        instruction=instruction or "선택한 항목을 자연스럽게 다듬어 주세요.",
        selected_text=attached_target.text or current_value,
        reference_snippets=snippets,
        rewrite_provider=rewrite_provider,
        render_options=render_options,
        stored_render_options=(
            render_options.model_dump(mode="json")
            if layout_intent == "one_line_reduction"
            else None
        ),
    )
    pending_patch = rewrite.pending_patch
    preview = rewrite.preview
    updated_payload = set_value_by_json_path(payload, json_path, rewrite.after_text)
    updated_payload = _sync_press_release_body_payload(updated_payload, json_path)
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {"role": "assistant", "content": "선택한 문단을 다듬고 미리보기를 갱신했어요."},
        ],
        preview=preview,
        pending_patch=pending_patch,
        warnings=[
            *rewrite.warnings,
            *([f"참고 자료에서 관련 문장 {len(snippets)}개를 반영했어요."] if snippets else []),
            "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
        ],
        document_edit={
            "status": "selected_text_rewrite",
            "summary": "선택한 문단 수정안을 준비했어요.",
            "changed_paths": [json_path],
            "warnings": list(rewrite.warnings),
            "provider": rewrite.provider.model_dump(mode="json"),
            "tool_calls": [tool_name],
            "before_payload": payload,
            "after_payload": updated_payload,
            "active_payload": "pending",
        },
    )


def _selected_text_spacing_chat_response(
    *,
    session,
    request: ChatRequest,
    attached_target,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 텍스트가 없어 자간 조정 도구를 실행할 수 없어요.")
    patch_request = PatchDocumentRequest(
        json_path=attached_target.json_path,
        instruction=instruction or request.message,
        mode="spacing",
    )
    response = _preview_spacing_patch(session_id=session.session_id, request=patch_request)
    document_edit = {
        "status": "selected_text_spacing",
        "summary": "선택한 문단의 자간 조정안을 준비했어요.",
        "changed_paths": [],
        "warnings": list(response.warnings),
        "tool_calls": [tool_name],
        "before_payload": read_payload(session),
        "after_payload": read_payload(session),
        "active_payload": "pending" if response.pending_patch else "before",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 문단의 자간 조정안을 준비했어요.",
                "document_edit": document_edit,
            },
        ],
        preview=response.preview,
        pending_patch=response.pending_patch,
        warnings=response.warnings,
        document_edit=document_edit,
    )


def _selected_paragraph_delete_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    attached_target,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 문단이 없어 삭제 도구를 실행할 수 없어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    before_text = _paragraph_delete_before_text(
        current_value,
        json_path=json_path,
        display_path=attached_target.json_path,
    )
    updated_payload = _delete_payload_paragraph_at_json_path(payload, json_path)
    updated_payload = _sync_press_release_body_payload_after_delete(updated_payload, json_path)
    warnings = ["문단 삭제 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."]
    pending_patch = _build_pending_payload_patch(
        session=session,
        kind="paragraph_delete",
        before_payload=payload,
        after_payload=updated_payload,
        changed_paths=[json_path],
        before_text=before_text,
        after_text="",
        warnings=warnings,
        render_options=_render_options_for_request(http_request),
    )
    document_edit = {
        "status": "paragraph_delete",
        "summary": "선택한 문단 삭제안을 준비했어요.",
        "changed_paths": [json_path],
        "warnings": warnings,
        "tool_calls": [tool_name],
        "before_payload": payload,
        "after_payload": updated_payload,
        "active_payload": "pending",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 문단 삭제안을 준비했어요.",
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


@dataclass(frozen=True)
class _SelectedStyleTransformResult:
    updated_payload: dict[str, Any]
    changed_paths: list[str]
    before_text: str
    after_text: str
    status: str
    summary: str


def _selected_paragraph_style_transform_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    attached_target,
    instruction: str,
    target_style_key: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 문단이 없어 스타일 변환 도구를 실행할 수 없어요.")
    if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        raise ValueError("스타일 변환은 일반보고 문서에서만 사용할 수 있어요.")
    raw_json_paths = [
        str(path).strip()
        for path in getattr(attached_target, "json_paths", [])
        if str(path).strip()
    ]
    raw_primary_path = str(attached_target.json_path or "").strip()
    if raw_primary_path and raw_primary_path not in raw_json_paths:
        raw_json_paths.insert(0, raw_primary_path)
    if not raw_json_paths:
        raise ValueError("선택한 문단의 위치를 확인하지 못했어요.")
    json_paths = [
        _resolve_payload_json_path(session.template_id, payload, raw_path)
        for raw_path in raw_json_paths
    ]
    json_path = json_paths[0]
    current_values: list[str] = []
    for raw_path, resolved_path in zip(raw_json_paths, json_paths, strict=True):
        current_value = get_value_by_json_path(payload, resolved_path)
        if not isinstance(current_value, str):
            raise ValueError(f"선택한 위치가 텍스트 문단이 아니에요: {raw_path}")
        current_values.append(current_value)
    selected_text = "\n".join(value.strip() for value in current_values if value.strip()).strip()
    transform = _transform_general_report_selected_style_payload(
        payload=payload,
        json_path=json_path,
        json_paths=json_paths,
        selected_text=selected_text,
        target_style_key=target_style_key,
    )
    warnings = [
        f"{transform.summary} 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    pending_patch = _build_pending_payload_patch(
        session=session,
        kind="style_transform",
        before_payload=payload,
        after_payload=transform.updated_payload,
        changed_paths=transform.changed_paths,
        before_text=transform.before_text,
        after_text=transform.after_text,
        warnings=warnings,
        render_options=_render_options_for_request(http_request),
    )
    document_edit = {
        "status": transform.status,
        "summary": transform.summary,
        "changed_paths": transform.changed_paths,
        "warnings": warnings,
        "tool_calls": [tool_name],
        "target_style_key": target_style_key,
        "instruction": instruction,
        "before_payload": payload,
        "after_payload": transform.updated_payload,
        "active_payload": "pending",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": transform.summary,
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _transform_general_report_selected_style_payload(
    *,
    payload: dict[str, Any],
    json_path: str,
    json_paths: list[str] | None = None,
    selected_text: str,
    target_style_key: str,
) -> _SelectedStyleTransformResult:
    text = selected_text.strip()
    if not text:
        raise ValueError("스타일을 바꿀 선택 문단의 텍스트를 찾지 못했어요.")
    normalized_style = _normalize_selected_style_transform_key(target_style_key)
    if normalized_style == "body":
        raise ValueError(
            "본문 스타일은 문서 안에서 바로 적용하는 문단/글자 스타일입니다. "
            "구조 변환 미리보기로는 상위항목, 하위항목, 제목, 붙임 제목, 각주, 리스트블록만 지원해요."
        )
    if normalized_style in {"upper-body", "lower-body"} and len(json_paths or [json_path]) != 1:
        raise ValueError("상위항목/하위항목 변환은 한 문단씩 선택해 주세요.")
    if normalized_style == "upper-body":
        return _transform_general_report_paragraph_to_upper_body(
            payload=payload,
            json_path=json_path,
            text=text,
        )
    if normalized_style == "lower-body":
        return _transform_general_report_paragraph_to_lower_body(
            payload=payload,
            json_path=json_path,
            text=text,
        )
    if normalized_style == "list-block":
        return _transform_general_report_lower_items_to_list_block(
            payload=payload,
            json_paths=json_paths or [json_path],
            selected_text=text,
        )
    if normalized_style == "footnote":
        return _transform_general_report_lower_item_to_upper_footnote(
            payload=payload,
            json_path=json_path,
            text=text,
        )
    if normalized_style == "title":
        return _transform_general_report_paragraph_to_title(
            payload=payload,
            json_path=json_path,
            text=text,
        )
    if normalized_style == "appendix-title":
        return _transform_general_report_paragraph_to_appendix_title(
            payload=payload,
            json_path=json_path,
            text=text,
        )
    raise ValueError(
        "지원하지 않는 스타일 변환입니다. 상위항목, 하위항목, 제목, 붙임 제목, 각주, 리스트블록 중 하나를 선택해 주세요."
    )


def _normalize_selected_style_transform_key(value: str) -> str:
    compact = re.sub(r"[\s_\-]+", "", value or "").lower()
    if compact in {"appendixtitle", "붙임제목", "붙임명", "첨부제목", "부록제목"}:
        return "appendix-title"
    if compact in {"title", "제목", "타이틀"}:
        return "title"
    if compact in {"footnote", "각주"}:
        return "footnote"
    if compact in {"list-block", "listblock", "리스트블록", "리스트항목"}:
        return "list-block"
    if compact in {"upperbody", "상위항목", "상위본문", "상위문단"}:
        return "upper-body"
    if compact in {"lowerbody", "하위항목", "하위본문", "하위문단"}:
        return "lower-body"
    if compact in {"body", "본문", "문단"}:
        return "body"
    return compact


def _transform_general_report_lower_items_to_list_block(
    *,
    payload: dict[str, Any],
    json_paths: list[str],
    selected_text: str,
) -> _SelectedStyleTransformResult:
    source_paths = list(dict.fromkeys(path for path in json_paths if path))
    if not source_paths:
        raise ValueError("리스트블록으로 옮길 선택 문단의 위치를 확인하지 못했어요.")
    source_entries: list[tuple[str, list[str | int], str]] = []
    for source_path in source_paths:
        tokens = parse_json_path(source_path)
        if not _is_general_report_lower_item_path(tokens):
            raise ValueError(
                "리스트블록 변환 대상은 하위항목 문단만 지원합니다"
            )
        value = get_value_by_json_path(payload, source_path)
        if not isinstance(value, str):
            raise ValueError(f"선택한 위치가 텍스트 문단이 아니에요: {source_path}")
        text = value.strip()
        if not text:
            raise ValueError("리스트블록으로 옮길 선택 문단의 텍스트를 찾지 못했어요.")
        source_entries.append((source_path, tokens, text))

    source_entries.sort(key=lambda entry: entry[1][-2])
    upper_tokens = source_entries[0][1][:-3]
    if any(tokens[:-3] != upper_tokens for _, tokens, _ in source_entries):
        raise ValueError(
            "여러 문단을 리스트블록으로 바꾸려면 같은 상위항목 안의 하위항목만 선택해 주세요."
        )
    if len(source_entries) == 1 and selected_text.strip():
        item_texts = [selected_text.strip()]
    else:
        item_texts = [text for _, _, text in source_entries]

    updated_payload = copy.deepcopy(payload)
    upper_item = _value_by_tokens(updated_payload, upper_tokens)
    if not isinstance(upper_item, dict):
        raise ValueError("리스트블록을 넣을 상위항목 위치를 확인하지 못했어요.")
    lower_items = upper_item.get("하위항목목록")
    if not isinstance(lower_items, list):
        raise ValueError("선택한 하위항목 목록 위치를 확인하지 못했어요.")
    list_blocks = upper_item.setdefault("리스트블록", [])
    if not isinstance(list_blocks, list):
        raise ValueError("리스트블록 위치가 목록 형태가 아니에요.")
    list_block_index = len(list_blocks)
    list_blocks.append(
        {"리스트항목목록": [{"리스트항목": item_text} for item_text in item_texts]}
    )
    for _, tokens, _ in sorted(source_entries, key=lambda entry: entry[1][-2], reverse=True):
        item_index = tokens[-2]
        if not isinstance(item_index, int) or item_index >= len(lower_items):
            raise ValueError("선택한 하위항목 문단을 찾지 못했어요.")
        del lower_items[item_index]
    new_paths = [
        _json_path_from_tokens(
            [*upper_tokens, "리스트블록", list_block_index, "리스트항목목록", index, "리스트항목"]
        )
        for index in range(len(item_texts))
    ]
    joined_text = "\n".join(item_texts)
    summary = (
        "선택한 문단들을 리스트블록 양식으로 옮긴 수정안을 준비했어요."
        if len(item_texts) > 1
        else "선택한 문단을 리스트블록 양식으로 옮긴 수정안을 준비했어요."
    )
    return _SelectedStyleTransformResult(
        updated_payload=updated_payload,
        changed_paths=[*[path for path, _, _ in source_entries], *new_paths],
        before_text=joined_text,
        after_text=joined_text,
        status="selected_paragraph_style_transform",
        summary=summary,
    )


def _transform_general_report_lower_item_to_upper_footnote(
    *,
    payload: dict[str, Any],
    json_path: str,
    text: str,
) -> _SelectedStyleTransformResult:
    tokens = parse_json_path(json_path)
    if not _is_general_report_lower_item_path(tokens):
        raise ValueError("각주 변환은 일반보고의 하위항목 한 문단에서만 안전하게 지원합니다.")
    upper_tokens = tokens[:-3]
    updated_payload = copy.deepcopy(payload)
    upper_item = _value_by_tokens(updated_payload, upper_tokens)
    if not isinstance(upper_item, dict):
        raise ValueError("각주를 넣을 상위항목 위치를 확인하지 못했어요.")
    footnotes = upper_item.setdefault("상위_각주", [])
    if not isinstance(footnotes, list):
        raise ValueError("각주 위치가 목록 형태가 아니에요.")
    footnote_index = len(footnotes)
    footnotes.append(text)
    new_path = _json_path_from_tokens([*upper_tokens, "상위_각주", footnote_index])
    updated_payload = _delete_payload_paragraph_at_json_path(updated_payload, json_path)
    return _SelectedStyleTransformResult(
        updated_payload=updated_payload,
        changed_paths=[json_path, new_path],
        before_text=text,
        after_text=text,
        status="selected_paragraph_style_transform",
        summary="선택한 문단을 각주 양식으로 옮긴 수정안을 준비했어요.",
    )


def _transform_general_report_paragraph_to_upper_body(
    *,
    payload: dict[str, Any],
    json_path: str,
    text: str,
) -> _SelectedStyleTransformResult:
    tokens = parse_json_path(json_path)
    if _is_general_report_upper_item_path(tokens):
        updated_payload = set_value_by_json_path(payload, json_path, text)
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path],
            before_text=str(get_value_by_json_path(payload, json_path) or ""),
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 상위항목 양식으로 준비했어요.",
        )
    if _is_general_report_lower_item_path(tokens):
        upper_tokens = tokens[:-3]
        headline_tokens = tokens[:-5]
        upper_index = tokens[-4]
        lower_index = tokens[-2]
        if not isinstance(upper_index, int) or not isinstance(lower_index, int):
            raise ValueError("선택한 하위항목 위치를 확인하지 못했어요.")
        updated_payload = copy.deepcopy(payload)
        source_upper_item = _value_by_tokens(updated_payload, upper_tokens)
        headline_item = _value_by_tokens(updated_payload, headline_tokens)
        if not isinstance(source_upper_item, dict) or not isinstance(headline_item, dict):
            raise ValueError("상위항목으로 옮길 위치를 확인하지 못했어요.")
        lower_items = source_upper_item.get("하위항목목록")
        upper_items = headline_item.get("상위항목목록")
        if not isinstance(lower_items, list) or lower_index >= len(lower_items):
            raise ValueError("선택한 하위항목 문단을 찾지 못했어요.")
        if not isinstance(upper_items, list) or upper_index >= len(upper_items):
            raise ValueError("상위항목 목록 위치를 확인하지 못했어요.")
        del lower_items[lower_index]
        new_index = upper_index + 1
        upper_items.insert(new_index, {"상위항목": text})
        new_path = _json_path_from_tokens([*headline_tokens, "상위항목목록", new_index, "상위항목"])
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path, new_path],
            before_text=text,
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 상위항목 양식으로 옮긴 수정안을 준비했어요.",
        )
    if _is_general_report_list_item_path(tokens):
        upper_tokens = tokens[:-5]
        headline_tokens = tokens[:-7]
        upper_index = tokens[-6]
        if not isinstance(upper_index, int):
            raise ValueError("리스트항목의 상위항목 위치를 확인하지 못했어요.")
        updated_payload = _delete_payload_paragraph_at_json_path(payload, json_path)
        headline_item = _value_by_tokens(updated_payload, headline_tokens)
        if not isinstance(headline_item, dict):
            raise ValueError("상위항목으로 옮길 헤드라인 위치를 확인하지 못했어요.")
        upper_items = headline_item.get("상위항목목록")
        if not isinstance(upper_items, list) or upper_index >= len(upper_items):
            raise ValueError("상위항목 목록 위치를 확인하지 못했어요.")
        new_index = upper_index + 1
        upper_items.insert(new_index, {"상위항목": text})
        new_path = _json_path_from_tokens([*headline_tokens, "상위항목목록", new_index, "상위항목"])
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path, new_path],
            before_text=text,
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 상위항목 양식으로 옮긴 수정안을 준비했어요.",
        )
    raise ValueError("상위항목 변환은 일반보고의 상위항목, 하위항목, 리스트항목에서만 지원합니다.")


def _transform_general_report_paragraph_to_lower_body(
    *,
    payload: dict[str, Any],
    json_path: str,
    text: str,
) -> _SelectedStyleTransformResult:
    tokens = parse_json_path(json_path)
    if _is_general_report_lower_item_path(tokens):
        updated_payload = set_value_by_json_path(payload, json_path, text)
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path],
            before_text=str(get_value_by_json_path(payload, json_path) or ""),
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 하위항목 양식으로 준비했어요.",
        )
    if _is_general_report_list_item_path(tokens):
        upper_tokens = tokens[:-5]
        updated_payload = _delete_payload_paragraph_at_json_path(payload, json_path)
        upper_item = _value_by_tokens(updated_payload, upper_tokens)
        if not isinstance(upper_item, dict):
            raise ValueError("하위항목으로 옮길 상위항목 위치를 확인하지 못했어요.")
        lower_items = upper_item.setdefault("하위항목목록", [])
        if not isinstance(lower_items, list):
            raise ValueError("하위항목 목록 위치가 목록 형태가 아니에요.")
        new_index = len(lower_items)
        lower_items.append({"하위항목": text})
        new_path = _json_path_from_tokens([*upper_tokens, "하위항목목록", new_index, "하위항목"])
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path, new_path],
            before_text=text,
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 하위항목 양식으로 옮긴 수정안을 준비했어요.",
        )
    if _is_general_report_upper_item_path(tokens):
        _ensure_style_transform_source_can_be_deleted(payload, tokens)
        upper_index = tokens[-2]
        headline_tokens = tokens[:-3]
        if not isinstance(upper_index, int):
            raise ValueError("선택한 상위항목 위치를 확인하지 못했어요.")
        if upper_index <= 0:
            raise ValueError("첫 상위항목은 어느 항목의 하위항목인지 안전하게 정할 수 없어요.")
        updated_payload = copy.deepcopy(payload)
        headline_item = _value_by_tokens(updated_payload, headline_tokens)
        if not isinstance(headline_item, dict):
            raise ValueError("하위항목으로 옮길 헤드라인 위치를 확인하지 못했어요.")
        upper_items = headline_item.get("상위항목목록")
        if not isinstance(upper_items, list) or upper_index >= len(upper_items):
            raise ValueError("상위항목 목록 위치를 확인하지 못했어요.")
        del upper_items[upper_index]
        parent_upper_item = upper_items[upper_index - 1]
        if not isinstance(parent_upper_item, dict):
            raise ValueError("하위항목을 넣을 상위항목 위치를 확인하지 못했어요.")
        lower_items = parent_upper_item.setdefault("하위항목목록", [])
        if not isinstance(lower_items, list):
            raise ValueError("하위항목 목록 위치가 목록 형태가 아니에요.")
        new_index = len(lower_items)
        lower_items.append({"하위항목": text})
        new_path = _json_path_from_tokens(
            [*headline_tokens, "상위항목목록", upper_index - 1, "하위항목목록", new_index, "하위항목"]
        )
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path, new_path],
            before_text=text,
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 하위항목 양식으로 옮긴 수정안을 준비했어요.",
        )
    raise ValueError("하위항목 변환은 일반보고의 상위항목, 하위항목, 리스트항목에서만 지원합니다.")


def _transform_general_report_paragraph_to_title(
    *,
    payload: dict[str, Any],
    json_path: str,
    text: str,
) -> _SelectedStyleTransformResult:
    tokens = parse_json_path(json_path)
    if tokens == ["보고서_제목"]:
        updated_payload = set_value_by_json_path(payload, "보고서_제목", text)
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=["보고서_제목"],
            before_text=str(payload.get("보고서_제목") or ""),
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 보고서 제목 양식으로 준비했어요.",
        )
    _ensure_style_transform_source_can_be_deleted(payload, tokens)
    updated_payload = set_value_by_json_path(payload, "보고서_제목", text)
    updated_payload = _delete_payload_paragraph_at_json_path(updated_payload, json_path)
    return _SelectedStyleTransformResult(
        updated_payload=updated_payload,
        changed_paths=[json_path, "보고서_제목"],
        before_text=text,
        after_text=text,
        status="selected_paragraph_style_transform",
        summary="선택한 문단을 보고서 제목 양식으로 옮긴 수정안을 준비했어요.",
    )


def _transform_general_report_paragraph_to_appendix_title(
    *,
    payload: dict[str, Any],
    json_path: str,
    text: str,
) -> _SelectedStyleTransformResult:
    tokens = parse_json_path(json_path)
    if (
        len(tokens) == 3
        and tokens[0] == "붙임목록"
        and isinstance(tokens[1], int)
        and tokens[2] == "붙임명"
    ):
        updated_payload = set_value_by_json_path(payload, json_path, text)
        return _SelectedStyleTransformResult(
            updated_payload=updated_payload,
            changed_paths=[json_path],
            before_text=str(get_value_by_json_path(payload, json_path) or ""),
            after_text=text,
            status="selected_paragraph_style_transform",
            summary="선택한 문단을 붙임 제목 양식으로 준비했어요.",
        )

    _ensure_style_transform_source_can_be_deleted(payload, tokens)
    updated_payload = copy.deepcopy(payload)
    appendices = updated_payload.setdefault("붙임목록", [])
    if not isinstance(appendices, list):
        raise ValueError("붙임목록 위치가 목록 형태가 아니에요.")
    appendix_index = len(appendices)
    appendices.append({"붙임명": text})
    new_path = _json_path_from_tokens(["붙임목록", appendix_index, "붙임명"])
    updated_payload = _delete_payload_paragraph_at_json_path(updated_payload, json_path)
    return _SelectedStyleTransformResult(
        updated_payload=updated_payload,
        changed_paths=[json_path, new_path],
        before_text=text,
        after_text=text,
        status="selected_paragraph_style_transform",
        summary="선택한 문단을 붙임 제목 양식으로 옮긴 수정안을 준비했어요.",
    )


def _ensure_style_transform_source_can_be_deleted(
    payload: dict[str, Any],
    tokens: list[str | int],
) -> None:
    if _is_general_report_lower_item_path(tokens) or _is_general_report_list_item_path(tokens):
        return
    if _is_general_report_upper_item_path(tokens):
        upper_item = _value_by_tokens(payload, tokens[:-1])
        if not isinstance(upper_item, dict):
            raise ValueError("선택 문단 위치를 확인하지 못했어요.")
        child_keys = (
            "하위항목목록",
            "리스트블록",
            "상위_각주",
            "tables",
            "_tables",
            "_markdown_tables",
            "markdown_tables",
        )
        if any(_payload_child_has_content(upper_item.get(key)) for key in child_keys):
            raise ValueError(
                "하위 내용이 있는 상위항목은 제목으로 옮기면 다른 내용까지 사라질 수 있어요. "
                "하위항목 한 문단을 선택해 주세요."
            )
        return
    raise ValueError("선택한 문단은 이 스타일 변환을 안전하게 지원하지 않아요.")


def _payload_child_has_content(value: Any) -> bool:
    if value in (None, "", [], {}):
        return False
    if isinstance(value, list):
        return any(_payload_child_has_content(item) for item in value)
    if isinstance(value, dict):
        return any(_payload_child_has_content(item) for item in value.values())
    return True


def _is_general_report_upper_item_path(tokens: list[str | int]) -> bool:
    normalized = _general_report_body_relative_tokens(tokens)
    return (
        len(normalized) == 5
        and normalized[0] == "헤드라인목록"
        and isinstance(normalized[1], int)
        and normalized[2] == "상위항목목록"
        and isinstance(normalized[3], int)
        and normalized[4] == "상위항목"
    )


def _is_general_report_lower_item_path(tokens: list[str | int]) -> bool:
    normalized = _general_report_body_relative_tokens(tokens)
    return (
        len(normalized) == 7
        and normalized[0] == "헤드라인목록"
        and isinstance(normalized[1], int)
        and normalized[2] == "상위항목목록"
        and isinstance(normalized[3], int)
        and normalized[4] == "하위항목목록"
        and isinstance(normalized[5], int)
        and normalized[6] == "하위항목"
    )


def _is_general_report_list_item_path(tokens: list[str | int]) -> bool:
    normalized = _general_report_body_relative_tokens(tokens)
    return (
        len(normalized) == 9
        and normalized[0] == "헤드라인목록"
        and isinstance(normalized[1], int)
        and normalized[2] == "상위항목목록"
        and isinstance(normalized[3], int)
        and normalized[4] == "리스트블록"
        and isinstance(normalized[5], int)
        and normalized[6] == "리스트항목목록"
        and isinstance(normalized[7], int)
        and normalized[8] == "리스트항목"
    )


def _general_report_body_relative_tokens(tokens: list[str | int]) -> list[str | int]:
    if len(tokens) >= 2 and tokens[0] == "본문" and tokens[1] == 0:
        return tokens[2:]
    return tokens


def _json_path_from_tokens(tokens: list[str | int]) -> str:
    parts: list[str] = []
    for token in tokens:
        if isinstance(token, int):
            parts.append(f"[{token}]")
        elif parts:
            parts.append(f".{token}")
        else:
            parts.append(str(token))
    return "".join(parts)


def _selected_text_explanation_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    explanation_annotation_provider: ExplanationAnnotationProvider | None,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 텍스트가 없어 설명 추가 도구를 실행할 수 없어요.")
    if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        raise ValueError("설명 추가는 일반보고 문서에서만 사용할 수 있어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    if not isinstance(current_value, str):
        raise ValueError(f"선택한 위치가 텍스트가 아니에요: {attached_target.json_path}")
    _general_report_explanation_target(json_path)
    provider = explanation_annotation_provider or get_explanation_annotation_provider()
    result = provider.generate_explanation(
        ExplanationAnnotationProviderRequest(
            current_text=current_value,
            instruction=instruction or request.message,
            json_path=json_path,
            template_id=session.template_id,
            reference_snippets=snippets,
        )
    )
    explanation_text = _normalize_general_report_explanation_text(result.explanation_text)
    updated_payload = _append_general_report_explanation(payload, json_path, explanation_text)
    provider_info = RewriteProviderInfo(
        name=result.provider,
        model=result.model,
        reason=result.reason,
    )
    warnings = [
        *list(result.warnings),
        *([f"참고 자료에서 관련 문장 {len(snippets)}개를 반영했어요."] if snippets else []),
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    pending_patch = _build_pending_payload_patch(
        session=session,
        kind="explanation_annotation",
        before_payload=payload,
        after_payload=updated_payload,
        changed_paths=[json_path],
        before_text=current_value,
        after_text=explanation_text,
        provider=provider_info,
        warnings=warnings,
        render_options=_render_options_for_request(http_request),
    )
    document_edit = {
        "status": "explanation_annotation",
        "summary": "선택한 항목에 설명 추가안을 준비했어요.",
        "changed_paths": [json_path],
        "warnings": warnings,
        "provider": provider_info.model_dump(mode="json"),
        "tool_calls": [tool_name],
        "before_payload": payload,
        "after_payload": updated_payload,
        "active_payload": "pending",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 항목에 설명 추가안을 준비했어요.",
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _selected_table_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    document_rewrite_provider: DocumentRewriteProvider | None,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 표가 없어 표 수정 도구를 실행할 수 없어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    if not _is_table_payload(current_value):
        raise ValueError(f"선택한 위치가 표가 아니에요: {attached_target.json_path}")
    table_edit = _rewrite_selected_table_payload(
        session=session,
        current_payload=payload,
        json_path=json_path,
        current_table=current_value,
        instruction=instruction or "선택한 표를 자연스럽게 다듬어 주세요.",
        reference_snippets=snippets,
        rewrite_provider=document_rewrite_provider,
        render_options=_render_options_for_request(http_request),
    )
    table_edit["document_edit"]["tool_calls"] = [
        tool_name,
        *table_edit["document_edit"].get("tool_calls", []),
    ]
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 표의 수정안을 준비했어요.",
                "document_edit": table_edit["document_edit"],
            },
        ],
        preview=read_preview(session),
        pending_patch=table_edit["pending_patch"],
        warnings=table_edit["document_edit"]["warnings"],
        document_edit=table_edit["document_edit"],
    )


def _selected_table_delete_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    attached_target,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 표가 없어 표 삭제 도구를 실행할 수 없어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    before_text = _table_delete_before_text(current_value, display_path=attached_target.json_path)
    updated_payload = _delete_payload_table_at_json_path(payload, json_path)
    warnings = ["표 삭제 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."]
    pending_patch = _build_pending_payload_patch(
        session=session,
        kind="table_delete",
        before_payload=payload,
        after_payload=updated_payload,
        changed_paths=[json_path],
        before_text=before_text,
        after_text="",
        warnings=warnings,
        render_options=_render_options_for_request(http_request),
    )
    document_edit = {
        "status": "table_delete",
        "summary": "선택한 표 삭제안을 준비했어요.",
        "changed_paths": [json_path],
        "warnings": warnings,
        "tool_calls": [tool_name],
        "before_payload": payload,
        "after_payload": updated_payload,
        "active_payload": "pending",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 표 삭제안을 준비했어요.",
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _selected_table_transpose_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    attached_target,
    instruction: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 표가 없어 표 전치 도구를 실행할 수 없어요.")
    if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        raise ValueError("표 회전은 일반보고 문서의 구조화된 표에서만 사용할 수 있어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    if not isinstance(current_value, dict):
        raise ValueError(f"선택한 위치가 표 데이터가 아니에요: {attached_target.json_path}")
    replacement_table = transpose_table_payload(current_value)
    updated_payload = set_value_by_json_path(payload, json_path, replacement_table)
    warnings = ["표 방향을 바꾼 수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."]
    pending_patch = _build_pending_payload_patch(
        session=session,
        kind="table_transpose",
        before_payload=payload,
        after_payload=updated_payload,
        changed_paths=[json_path],
        warnings=warnings,
        render_options=_render_options_for_request(http_request),
    )
    document_edit = {
        "status": "table_transpose",
        "summary": "선택한 표의 방향 변경안을 준비했어요.",
        "changed_paths": [json_path],
        "warnings": warnings,
        "tool_calls": [tool_name],
        "before_payload": payload,
        "after_payload": updated_payload,
        "active_payload": "pending",
    }
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 표의 방향 변경안을 준비했어요.",
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _selected_text_to_table_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    document_rewrite_provider: DocumentRewriteProvider | None,
    instruction: str,
    table_title: str,
    tool_name: str,
) -> ChatResponse:
    if attached_target is None:
        raise ValueError("선택한 문단이 없어 표 변환 도구를 실행할 수 없어요.")
    json_path = _resolve_payload_json_path(
        session.template_id,
        payload,
        attached_target.json_path,
    )
    current_value = get_value_by_json_path(payload, json_path)
    if not isinstance(current_value, str):
        raise ValueError(f"선택한 위치가 텍스트가 아니에요: {attached_target.json_path}")
    table_edit = _convert_selected_text_to_table_payload(
        session=session,
        current_payload=payload,
        json_path=json_path,
        selected_text=attached_target.text or current_value,
        instruction=instruction or request.message,
        table_title=table_title,
        reference_snippets=snippets,
        rewrite_provider=document_rewrite_provider,
        render_options=_render_options_for_request(http_request),
    )
    table_edit["document_edit"]["tool_calls"] = [
        tool_name,
        *table_edit["document_edit"].get("tool_calls", []),
    ]
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": "선택한 내용을 표로 정리한 수정안을 준비했어요.",
                "document_edit": table_edit["document_edit"],
            },
        ],
        preview=read_preview(session),
        pending_patch=table_edit["pending_patch"],
        warnings=table_edit["document_edit"]["warnings"],
        document_edit=table_edit["document_edit"],
    )


def _target_page_adjust_chat_response(
    *,
    session,
    request: ChatRequest,
    payload: dict[str, Any],
    snippets: list[str],
    templates: TemplateRepository,
    document_rewrite_provider: DocumentRewriteProvider | None,
    instruction: str,
    target_page_count: int,
    tool_name: str,
) -> ChatResponse:
    measurement = measure_rendered_hwpx(session.hwpx_path, target_page_count=target_page_count)
    edit = _rewrite_whole_document_payload(
        session=session,
        current_payload=payload,
        instruction=_target_page_rewrite_instruction(
            instruction=instruction or request.message,
            current_page_count=measurement.page_count,
            target_page_count=target_page_count,
        ),
        reference_snippets=snippets,
        templates=templates,
        rewrite_provider=document_rewrite_provider,
    )
    pending_patch = edit["pending_patch"]
    pending_patch.kind = "target_page_adjust"
    after_measurement = _measure_pending_patch_candidate(
        session,
        pending_patch,
        target_page_count=target_page_count,
    )
    document_edit = edit["document_edit"]
    diagnostics = {
        "basis": "rhwp_layer",
        "before_page_count": measurement.page_count,
        "after_page_count": after_measurement.page_count,
        "target_page_count": target_page_count,
        "target_met": after_measurement.target_met,
        "before_page_delta": measurement.page_delta,
        "after_page_delta": after_measurement.page_delta,
    }
    document_edit["status"] = (
        "target_page_adjust_ready"
        if after_measurement.target_met
        else "target_page_adjust_partial"
    )
    document_edit["diagnostics"] = diagnostics
    document_edit["tool_calls"] = [tool_name, *document_edit.get("tool_calls", [])]
    document_edit["summary"] = (
        f"렌더 기준 {measurement.page_count}쪽 문서를 "
        f"{after_measurement.page_count}쪽 후보로 조정했어요."
    )
    warnings = [
        *document_edit.get("warnings", []),
        *after_measurement.warnings,
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": document_edit["summary"],
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _target_page_rewrite_instruction(
    *,
    instruction: str,
    current_page_count: int,
    target_page_count: int,
) -> str:
    return (
        f"{instruction}\n\n"
        f"현재 rhwp 측정 페이지 수는 {current_page_count}쪽이고 목표는 "
        f"{target_page_count}쪽입니다. 템플릿 payload 계층에서만 내용을 조정하세요. "
        "목표보다 길면 중복 표현과 하위 세부 내용을 줄이고, 목표보다 짧으면 원문과 "
        "참고자료에 근거한 운영 기준, 검토 사항, 향후 계획을 보강하세요. "
        "HWPX XML, 자간, 장평, 줄간격 조정은 지시하지 마세요."
    )


def _measure_pending_patch_candidate(
    session,
    pending_patch: PendingPatch,
    *,
    target_page_count: int,
):
    if not pending_patch.pending_patch_id:
        raise ValueError("쪽수 측정용 후보 문서가 만들어지지 않았어요.")
    safe_id = "".join(
        char for char in pending_patch.pending_patch_id if char.isalnum() or char in {"-", "_"}
    ).strip("-_")
    candidate_hwpx = session.session_dir / "pending_patches" / safe_id / "assembled.hwpx"
    return measure_rendered_hwpx(candidate_hwpx, target_page_count=target_page_count)


def _current_rhwp_page_count(session) -> int | None:
    try:
        return measure_rendered_hwpx(session.hwpx_path).page_count
    except Exception:
        return None


def _required_target_page_count(arguments: dict[str, Any]) -> int:
    raw_value = arguments.get("target_page_count")
    if not isinstance(raw_value, int):
        raise ValueError("목표 페이지 수가 필요해요.")
    if raw_value < 1 or raw_value > 3:
        raise ValueError("목표 페이지 수는 1~3쪽만 지원합니다.")
    return raw_value


def _optional_target_page_count(arguments: dict[str, Any]) -> int | None:
    raw_value = arguments.get("target_page_count")
    if raw_value is None:
        return None
    if not isinstance(raw_value, int):
        raise ValueError("목표 페이지 수가 숫자가 아니에요.")
    if raw_value < 1 or raw_value > 3:
        raise ValueError("목표 페이지 수는 1~3쪽만 지원합니다.")
    return raw_value


def _is_page_fit_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    fit_tokens = ("페이지", "쪽", "page", "넘어가", "넘치", "한장", "한쪽")
    action_tokens = ("줄여", "줄이", "맞춰", "맞추", "안넘", "안넘", "넘어가지않", "압축")
    return any(token in compact for token in fit_tokens) and any(
        token in compact for token in action_tokens
    )


def _is_document_inspect_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    return any(token in compact for token in ("문서상태", "현재문서", "상태알려", "몇쪽", "몇페이지", "페이지수", "문서정보"))


def _is_measurement_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    return any(token in compact for token in ("측정", "페이지수", "몇쪽", "몇페이지", "렌더"))


def _is_text_edit_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    return any(
        token in compact
        for token in (
            "다듬",
            "수정",
            "바꿔",
            "변경",
            "고쳐",
            "줄여",
            "늘려",
            "요약",
            "정리",
            "보완",
            "업데이트",
            "추가",
            "넣어",
            "작성",
            "삭제",
            "없애",
            "제거",
            "빼",
            "만들",
            "다시써",
            "rewrite",
        )
    )


def _is_general_report_appendix_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    appendix_tokens = ("붙임", "별첨", "첨부자료", "appendix", "부록")
    action_tokens = (
        "빼",
        "분리",
        "옮겨",
        "이동",
        "돌려",
        "추가",
        "넣어",
        "작성",
        "만들",
        "묶",
    )
    return any(token in compact for token in appendix_tokens) and any(
        token in compact for token in action_tokens
    )


def _is_selected_text_spacing_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    spacing_tokens = ("자간", "글자간격", "letterspacing", "spacing")
    action_tokens = ("줄여", "좁", "조정", "맞춰", "압축")
    return any(token in compact for token in spacing_tokens) and any(
        token in compact for token in action_tokens
    )


def _is_selected_paragraph_delete_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    delete_tokens = ("삭제", "지워", "없애", "제거")
    paragraph_tokens = ("문단", "항목", "선택")
    return any(token in compact for token in delete_tokens) and any(
        token in compact for token in paragraph_tokens
    )


def _is_explanation_annotation_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    explanation_tokens = ("설명", "부가설명", "보충설명", "해설")
    action_tokens = ("추가", "붙여", "넣어", "달아", "작성")
    return any(token in compact for token in explanation_tokens) and any(
        token in compact for token in action_tokens
    )


def _is_table_transpose_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    table_tokens = ("표", "table")
    transpose_tokens = ("전치", "행열", "가로세로", "방향", "회전", "가로를세로", "세로를가로")
    return any(token in compact for token in table_tokens) and any(
        token in compact for token in transpose_tokens
    )


def _is_selected_table_delete_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    delete_tokens = ("삭제", "지워", "없애", "제거")
    table_tokens = ("표", "테이블", "table", "선택")
    return any(token in compact for token in delete_tokens) and any(
        token in compact for token in table_tokens
    )


def _is_table_edit_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    return "표" in compact or _is_text_edit_request(message)


def _target_page_count_from_message(message: str) -> int | None:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return None
    if "한쪽" in compact or "한장" in compact:
        return 1
    match = re.search(r"([1-3])(?:쪽|페이지|page)", compact)
    return int(match.group(1)) if match else None


_INLINE_REFERENCE_PATTERN = re.compile(
    r"^\s*참조\s*:\s*(?P<label>[^\n]+?)\s*\n"
    r"(?P<reference>.*?)"
    r"(?:\n\s*(?:->|→)\s*(?P<instruction>.+))\s*$",
    re.DOTALL,
)


def _inline_reference_chat_request(
    *,
    request: ChatRequest,
    template_id: str,
    payload: dict[str, Any],
) -> ChatRequest | None:
    """Resolve a pasted chat reference block to an existing editable payload target."""

    match = _INLINE_REFERENCE_PATTERN.match(request.message or "")
    if match is None:
        return None
    instruction = str(match.group("instruction") or "").strip()
    if not instruction:
        return None
    reference_text = _strip_chat_reference_text(match.group("reference") or "")
    target = _chat_reference_target_for_label(
        template_id=template_id,
        payload=payload,
        label=str(match.group("label") or ""),
        reference_text=reference_text,
    )
    if target is None:
        return None
    return request.model_copy(
        update={
            "message": instruction,
            "attached_target": target,
        }
    )


def _chat_reference_target_for_label(
    *,
    template_id: str,
    payload: dict[str, Any],
    label: str,
    reference_text: str,
) -> ChatTargetAttachment | None:
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return _press_release_reference_target_for_label(
            payload=payload,
            label=label,
            reference_text=reference_text,
        )
    return None


def _press_release_reference_target_for_label(
    *,
    payload: dict[str, Any],
    label: str,
    reference_text: str,
) -> ChatTargetAttachment | None:
    normalized_label = _normalize_chat_reference_label(label)
    paragraphs = payload.get("문단목록")
    if not isinstance(paragraphs, list):
        return None
    for index, paragraph in enumerate(paragraphs):
        if not isinstance(paragraph, dict):
            continue
        paragraph_label = _normalize_chat_reference_label(str(paragraph.get("문단명") or ""))
        paragraph_text = str(paragraph.get("내용") or "")
        if normalized_label and paragraph_label == normalized_label:
            return ChatTargetAttachment(
                json_path=f"문단목록[{index}].내용",
                text=reference_text or paragraph_text,
                target_kind="text",
            )
    if not reference_text:
        return None
    for index, paragraph in enumerate(paragraphs):
        if not isinstance(paragraph, dict):
            continue
        paragraph_text = str(paragraph.get("내용") or "")
        if _chat_reference_text_matches(paragraph_text, reference_text):
            return ChatTargetAttachment(
                json_path=f"문단목록[{index}].내용",
                text=reference_text,
                target_kind="text",
            )
    return None


def _strip_chat_reference_text(value: str) -> str:
    text = value.strip()
    quote_pairs = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))
    for opening, closing in quote_pairs:
        if text.startswith(opening) and text.endswith(closing):
            return text[len(opening):-len(closing)].strip()
    return text


def _normalize_chat_reference_label(value: str) -> str:
    return re.sub(r"\s+", " ", _strip_chat_reference_text(value)).strip()


def _normalize_chat_reference_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _chat_reference_text_matches(candidate_text: str, reference_text: str) -> bool:
    candidate = _normalize_chat_reference_text(candidate_text)
    reference = _normalize_chat_reference_text(reference_text)
    if len(reference) < 20 or not candidate:
        return False
    return reference in candidate or candidate in reference


def _is_selected_text_to_table_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    table_tokens = ("표", "table")
    action_tokens = ("정리", "만들", "변환", "바꿔", "요약", "구성")
    return any(token in compact for token in table_tokens) and any(
        token in compact for token in action_tokens
    )


def _is_selected_style_transform_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    action_tokens = ("스타일", "양식", "서식", "바꿔", "변경", "변환", "적용", "옮겨", "만들")
    return any(token in compact for token in action_tokens)


def _selected_style_transform_key(message: str) -> str | None:
    compact = re.sub(r"\s+", "", message or "").lower()
    if any(
        token in compact
        for token in (
            "붙임제목",
            "붙임명",
            "첨부제목",
            "부록제목",
            "appendixtitle",
            "appendixheading",
        )
    ):
        return "appendix-title"
    if any(token in compact for token in ("리스트블록", "리스트항목", "listblock", "listitem")):
        return "list-block"
    if any(token in compact for token in ("상위항목", "상위본문", "upperbody", "upperitem")):
        return "upper-body"
    if any(token in compact for token in ("하위항목", "하위본문", "lowerbody", "loweritem")):
        return "lower-body"
    if any(token in compact for token in ("각주", "footnote")):
        return "footnote"
    if any(token in compact for token in ("제목", "타이틀", "title")):
        return "title"
    return None


def _is_one_line_reduction_request(message: str) -> bool:
    compact = re.sub(r"\s+", "", message or "").lower()
    if not compact:
        return False
    if not re.search(r"(?:1|한)(?:줄|라인|line)", compact):
        return False
    action_tokens = ("줄여", "줄이", "덜", "감소", "차지", "맞춰", "맞추")
    return any(token in compact for token in action_tokens)


def _page_fit_chat_response(
    *,
    session,
    request: ChatRequest,
    http_request: Request,
    payload: dict[str, Any],
    snippets: list[str],
    attached_target,
    rewrite_provider: EditRewriteProvider | None,
    planner_provider: PageFitPlanner | None,
) -> ChatResponse:
    try:
        result = run_page_fit_plan(
            session,
            request.message,
            current_payload=payload,
            attached_target=attached_target,
            reference_snippets=snippets,
            rewrite_provider=rewrite_provider,
            planner_provider=planner_provider,
            render_options=_render_options_for_request(http_request),
        )
    except Exception as exc:
        failed = _failed_page_fit_document_edit(before_payload=payload, message=str(exc))
        return ChatResponse(
            session_id=request.session_id,
            messages=[
                {"role": "user", "content": request.message},
                {
                    "role": "assistant",
                    "content": "문서 분량을 줄이는 수정안을 만들지 못했어요. 원문은 그대로 두었습니다.",
                    "document_edit": failed,
                },
            ],
            preview=read_preview(session),
            warnings=failed["warnings"],
            document_edit=failed,
        )

    document_edit = _page_fit_document_edit(result)
    warnings = [
        *result.warnings,
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    pending_patch = _build_pending_payload_patch(
        session,
        kind="page_fit_text_spacing",
        before_payload=result.before_payload,
        after_payload=result.after_payload,
        changed_paths=result.changed_paths,
        patch=result.patch,
        patch_preview=result.patch_preview,
        provider=RewriteProviderInfo(
            name=result.provider_name,
            model=result.provider_model,
            reason=result.provider_reason,
        ),
        warnings=warnings,
        render_options=result.render_options or _render_options_for_request(http_request),
        stored_render_options=result.render_options,
    )
    return ChatResponse(
        session_id=request.session_id,
        messages=[
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": result.summary,
                "document_edit": document_edit,
            },
        ],
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        document_edit=document_edit,
    )


def _page_fit_document_edit(result) -> dict[str, Any]:
    diagnostics = result.diagnostics.model_dump(mode="json") if result.diagnostics else {}
    return {
        "status": result.status,
        "summary": result.summary,
        "changed_paths": result.changed_paths,
        "list_change_count": 0,
        "warnings": list(result.warnings),
        "diagnostics": diagnostics,
        "before_payload": result.before_payload,
        "after_payload": result.after_payload,
        "active_payload": "before",
        "provider": {
            "name": result.provider_name,
            "model": result.provider_model,
            "reason": result.provider_reason,
        },
    }


def _failed_page_fit_document_edit(*, before_payload: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "status": "page_fit_failed",
        "summary": "문서 분량을 줄이는 수정안을 적용하지 못했어요.",
        "changed_paths": [],
        "list_change_count": 0,
        "warnings": [message],
        "before_payload": before_payload,
        "after_payload": before_payload,
        "active_payload": "before",
    }


def _attachment_excerpt(record: AttachmentRecord, limit: int = 260) -> str:
    text = re.sub(r"\s+", " ", attachment_text(record)).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def _render_options_for_request(request: Request):
    current_user = resolve_current_user(request)
    return render_options_from_settings(load_render_settings(user_id=current_user.user_id))


def _render_options_for_patch_request(
    patch_request: PatchDocumentRequest,
    http_request: Request,
) -> TemplateRenderOptions:
    return _render_options_for_layout_intent(patch_request.layout_intent, http_request)


def _render_options_for_layout_intent(
    layout_intent: str,
    http_request: Request,
) -> TemplateRenderOptions:
    render_options = _render_options_for_request(http_request)
    if layout_intent != "one_line_reduction":
        return render_options
    return render_options.model_copy(
        update={
            "auto_spacing_line_reduction": render_options.auto_spacing_line_reduction,
            "auto_spacing_step": 1,
            "auto_spacing_target_line_delta": 1,
            "max_negative_spacing": render_options.max_negative_spacing,
        }
    )


def _selected_text_layout_intent(arguments: dict[str, Any]) -> Literal["default", "one_line_reduction"]:
    value = str(arguments.get("layout_intent") or "default").strip()
    if value in {"default", "one_line_reduction"}:
        return value  # type: ignore[return-value]
    raise ValueError("지원하지 않는 선택 문단 레이아웃 요청이에요.")




def _rewrite_whole_document_payload(
    *,
    session,
    current_payload: dict[str, Any],
    instruction: str,
    reference_snippets: list[str],
    templates: TemplateRepository,
    rewrite_provider: DocumentRewriteProvider | None,
) -> dict[str, Any]:
    provider = rewrite_provider or get_document_rewrite_provider()
    template_detail = templates.get(session.template_id)
    result = provider.rewrite_document(
        DocumentRewriteRequest(
            current_payload=current_payload,
            content_schema=template_detail.content_schema.model_dump(mode="json"),
            instruction=instruction,
            template_id=session.template_id,
            reference_snippets=reference_snippets,
            cancel_checker=_active_workflow_cancel_checker(),
        )
    )
    if result.tool_calls:
        return _apply_document_tool_calls(
            session=session,
            before_payload=(
                _canonicalize_general_report_payload(current_payload)
                if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID)
                else current_payload
            ),
            result=result,
        )
    candidate_payload = result.replacement_payload
    if not isinstance(candidate_payload, dict):
        raise DocumentRewriteError("문서 전체 편집 결과가 JSON 객체가 아니에요.")
    if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID) and isinstance(candidate_payload.get("헤드라인목록"), list):
        candidate_payload = copy.deepcopy(candidate_payload)
        _sync_general_report_body_headlines(candidate_payload, candidate_payload["헤드라인목록"])
        candidate_payload = _canonicalize_general_report_payload(candidate_payload)

    before_payload = (
        _canonicalize_general_report_payload(current_payload)
        if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID)
        else current_payload
    )
    full_warnings = list(result.warnings)
    if _payload_shape_matches(before_payload, candidate_payload):
        applied_payload = candidate_payload
        applied_mode = "full"
    else:
        applied_payload = _apply_string_leaf_changes(before_payload, candidate_payload)
        applied_mode = "partial_text_only"
        full_warnings.append(
            "일부 구조 변경은 템플릿과 맞지 않아 건너뛰고, 안전한 문구 변경만 반영했어요."
        )

    changed_paths = _changed_string_paths(before_payload, applied_payload)
    list_change_count = _list_change_count(before_payload, applied_payload)
    if not changed_paths and list_change_count == 0 and before_payload != applied_payload:
        list_change_count = 1
    if not changed_paths and list_change_count == 0:
        raise DocumentRewriteError("적용할 수 있는 문서 전체 수정안이 없어요.")

    provider_info = {"name": result.provider, "model": result.model}
    document_edit = {
        "status": applied_mode,
        "summary": _document_edit_summary(
            result.change_summary,
            changed_paths=changed_paths,
            list_change_count=list_change_count,
        ),
        "changed_paths": changed_paths,
        "list_change_count": list_change_count,
        "warnings": full_warnings,
        "reason": result.reason,
        "provider": provider_info,
        "before_payload": before_payload,
        "after_payload": applied_payload,
        "active_payload": "pending",
    }
    pending_patch = _build_pending_payload_patch(
        session,
        kind="document_rewrite",
        before_payload=before_payload,
        after_payload=applied_payload,
        changed_paths=changed_paths,
        provider=RewriteProviderInfo(
            name=result.provider,
            model=result.model,
            reason=result.reason,
        ),
        warnings=[
            *full_warnings,
            "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
        ],
    )
    return {"pending_patch": pending_patch, "document_edit": document_edit}


def _append_press_release_paragraph_from_chat(
    *,
    session,
    current_payload: dict[str, Any],
    instruction: str,
    attachment_snippets: list[str],
    rewrite_provider: EditRewriteProvider | None,
    render_options=None,
) -> dict[str, Any]:
    manifest = read_manifest(session)
    reference_snippets = _press_release_reference_snippets_for_append(
        manifest,
        instruction=instruction,
    )
    provider = _press_release_structured_provider(
        session=session,
        preferred_provider=rewrite_provider,
    )
    result = generate_press_release_append_paragraph(
        provider=provider,
        request=PressReleaseParagraphAppendRequest(
            current_payload=current_payload,
            instruction=instruction,
            reference_snippets=[*reference_snippets, *attachment_snippets],
        ),
    )
    before_payload = current_payload
    after_payload, new_index = _append_press_release_body_paragraph(
        before_payload,
        label=result.paragraph_label,
        text=result.paragraph_text,
    )
    changed_paths = [
        f"문단목록[{new_index}].내용",
        f"_press_release_body_sections[{new_index}].text",
        "본문",
    ]
    warnings = [
        *result.warnings,
        f"참고 보도자료 원문 {len(reference_snippets)}개를 반영했어요.",
        *(
            [f"첨부 자료에서 관련 문장 {len(attachment_snippets)}개를 함께 반영했어요."]
            if attachment_snippets
            else []
        ),
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    provider_info = {"name": result.provider, "model": result.model}
    document_edit = {
        "status": "press_release_paragraph_appended",
        "summary": "마지막에 보도자료 본문 문단 1개를 추가했어요.",
        "changed_paths": changed_paths,
        "list_change_count": _list_change_count(before_payload, after_payload),
        "warnings": warnings,
        "reason": result.reason,
        "provider": provider_info,
        "before_payload": before_payload,
        "after_payload": after_payload,
        "active_payload": "pending",
    }
    pending_patch = _build_pending_payload_patch(
        session,
        kind="press_release_paragraph_append",
        before_payload=before_payload,
        after_payload=after_payload,
        changed_paths=changed_paths,
        after_text=result.paragraph_text,
        provider=RewriteProviderInfo(
            name=result.provider,
            model=result.model,
            reason=result.reason,
        ),
        warnings=warnings,
        render_options=render_options,
    )
    return {"pending_patch": pending_patch, "document_edit": document_edit}


def _append_press_release_body_paragraph(
    payload: dict[str, Any],
    *,
    label: str,
    text: str,
) -> tuple[dict[str, Any], int]:
    paragraph_label = label.strip() or "예방 수칙"
    paragraph_text = text.strip()
    if not paragraph_text:
        raise PressReleaseParagraphAppendError("추가할 문단이 비어 있어요.")
    updated = copy.deepcopy(payload)
    paragraphs = updated.get("문단목록")
    if not isinstance(paragraphs, list):
        paragraphs = [
            {"문단명": "", "내용": part}
            for part in _press_release_body_parts(updated)
        ]
        updated["문단목록"] = paragraphs
    sections = updated.get("_press_release_body_sections")
    if not isinstance(sections, list):
        sections = [
            {"label": str(item.get("문단명") or ""), "text": str(item.get("내용") or "")}
            for item in paragraphs
            if isinstance(item, dict)
        ]
        updated["_press_release_body_sections"] = sections
    paragraphs.append({"문단명": paragraph_label, "내용": paragraph_text})
    sections.append({"label": paragraph_label, "text": paragraph_text})
    updated["본문"] = "\n\n".join(_press_release_body_parts(updated))
    return updated, len(paragraphs) - 1


def _convert_selected_text_to_table_payload(
    *,
    session,
    current_payload: dict[str, Any],
    json_path: str,
    selected_text: str,
    instruction: str,
    table_title: str,
    reference_snippets: list[str],
    rewrite_provider: DocumentRewriteProvider | None,
    render_options=None,
) -> dict[str, Any]:
    provider = rewrite_provider or get_document_rewrite_provider()
    result = provider.rewrite_document(
        DocumentRewriteRequest(
            current_payload={
                "selected_text": selected_text,
                "table_title": table_title,
            },
            content_schema=TableSpec.model_json_schema(),
            instruction=(
                "선택된 텍스트에서 확인되는 사실만 사용해 TableSpec 호환 표 payload를 만드세요. "
                "새로운 수치, 기관, 사례는 만들지 마세요. "
                f"사용자 요청: {instruction}"
            ),
            template_id=session.template_id,
            reference_snippets=reference_snippets,
            cancel_checker=_active_workflow_cancel_checker(),
        )
    )
    table_payload = result.replacement_payload
    if not isinstance(table_payload, dict):
        raise DocumentRewriteError("표 변환 결과가 JSON 객체가 아니에요.")
    table = _validated_table_payload(table_payload)
    before_payload = current_payload
    after_payload, changed_paths = _attach_table_to_selected_text_payload(
        before_payload,
        json_path=json_path,
        table=table,
    )
    warnings = [
        *result.warnings,
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    document_edit = {
        "status": "selected_text_table_ready",
        "summary": "선택한 내용을 표로 정리했어요.",
        "changed_paths": changed_paths,
        "list_change_count": _list_change_count(before_payload, after_payload),
        "warnings": warnings,
        "reason": result.reason,
        "provider": {"name": result.provider, "model": result.model},
        "before_payload": before_payload,
        "after_payload": after_payload,
        "active_payload": "pending",
    }
    pending_patch = _build_pending_payload_patch(
        session,
        kind="selected_text_to_table",
        before_payload=before_payload,
        after_payload=after_payload,
        changed_paths=changed_paths,
        provider=RewriteProviderInfo(
            name=result.provider,
            model=result.model,
            reason=result.reason,
        ),
        warnings=warnings,
        render_options=render_options,
    )
    return {"pending_patch": pending_patch, "document_edit": document_edit}


def _attach_table_to_selected_text_payload(
    payload: dict[str, Any],
    *,
    json_path: str,
    table: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    press_release_match = re.fullmatch(r"문단목록\[(\d+)\]\.내용", json_path)
    section_match = re.fullmatch(r"_press_release_body_sections\[(\d+)\]\.text", json_path)
    if press_release_match or section_match:
        index = int((press_release_match or section_match).group(1))
        updated = copy.deepcopy(payload)
        paragraphs = updated.get("문단목록")
        if not isinstance(paragraphs, list) or index >= len(paragraphs) or not isinstance(paragraphs[index], dict):
            raise DocumentRewriteError("표를 붙일 보도자료 본문 문단을 찾지 못했어요.")
        tables = paragraphs[index].setdefault("tables", [])
        if not isinstance(tables, list):
            raise DocumentRewriteError("선택한 보도자료 문단의 표 영역을 확인하지 못했어요.")
        tables.append(table)
        changed_paths = [f"문단목록[{index}].tables[{len(tables) - 1}]"]
        sections = updated.get("_press_release_body_sections")
        if isinstance(sections, list) and index < len(sections) and isinstance(sections[index], dict):
            section_tables = sections[index].setdefault("tables", [])
            if isinstance(section_tables, list):
                section_tables.append(copy.deepcopy(table))
                changed_paths.append(f"_press_release_body_sections[{index}].tables[{len(section_tables) - 1}]")
        return updated, changed_paths
    raise DocumentRewriteError("선택한 위치에는 아직 표를 붙일 수 없어요.")


def _press_release_reference_snippets_for_append(
    manifest: dict[str, Any],
    *,
    instruction: str,
    limit: int = 3,
) -> list[str]:
    metadata = manifest.get("generation_metadata") or {}
    reference_items = metadata.get("reference_items")
    if not isinstance(reference_items, list):
        raise PressReleaseParagraphAppendError("참고 보도자료 원문을 찾지 못했어요.")
    query_tokens = _simple_korean_tokens(instruction)
    candidates: list[tuple[int, str, str]] = []
    fallback_chunks: list[tuple[str, str]] = []
    for item in reference_items:
        if not isinstance(item, dict):
            continue
        sample_id = str(item.get("sample_id") or "").strip()
        if not sample_id:
            continue
        try:
            detail = load_press_release_reference_detail(sample_id)
        except FileNotFoundError:
            continue
        title = str(detail.get("title") or sample_id)
        chunks = _reference_text_chunks(str(detail.get("full_text") or ""))
        for chunk in chunks:
            if len(fallback_chunks) < limit:
                fallback_chunks.append((title, chunk))
            score = _simple_token_score(chunk, query_tokens)
            if score > 0:
                candidates.append((score, title, chunk))
    if candidates:
        candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
        return [f"{title}: {chunk}" for _score, title, chunk in candidates[:limit]]
    if fallback_chunks:
        return [f"{title}: {chunk}" for title, chunk in fallback_chunks[:limit]]
    raise PressReleaseParagraphAppendError("참고 보도자료 원문을 찾지 못했어요.")


def _reference_text_chunks(text: str, *, max_chars: int = 900) -> list[str]:
    chunks: list[str] = []
    for raw_chunk in re.split(r"\n{2,}|\r\n{2,}", text):
        cleaned = re.sub(r"\s+", " ", raw_chunk).strip()
        if not cleaned:
            continue
        while len(cleaned) > max_chars:
            chunks.append(cleaned[:max_chars].strip())
            cleaned = cleaned[max_chars:].strip()
        if cleaned:
            chunks.append(cleaned)
    return chunks


def _simple_korean_tokens(text: str) -> set[str]:
    return {token.lower() for token in re.findall(r"[가-힣A-Za-z0-9]{2,}", text or "")}


def _simple_token_score(text: str, query_tokens: set[str]) -> int:
    if not query_tokens:
        return 0
    chunk_tokens = _simple_korean_tokens(text)
    return len(query_tokens & chunk_tokens)


def _rewrite_selected_table_payload(
    *,
    session,
    current_payload: dict[str, Any],
    json_path: str,
    current_table: dict[str, Any],
    instruction: str,
    reference_snippets: list[str],
    rewrite_provider: DocumentRewriteProvider | None,
    render_options=None,
) -> dict[str, Any]:
    before_table = _validated_table_payload(current_table)
    provider = rewrite_provider or get_document_rewrite_provider()
    result = provider.rewrite_document(
        DocumentRewriteRequest(
            current_payload=before_table,
            content_schema=TableSpec.model_json_schema(),
            instruction=_selected_table_rewrite_instruction(instruction),
            template_id=session.template_id,
            reference_snippets=reference_snippets,
            cancel_checker=_active_workflow_cancel_checker(),
        )
    )
    candidate_table = result.replacement_payload
    if not isinstance(candidate_table, dict):
        raise DocumentRewriteError("표 수정 결과가 JSON 객체가 아니에요.")
    after_table = _normalize_rewritten_table_payload(
        before_table=before_table,
        candidate_table=candidate_table,
    )
    if after_table == before_table:
        raise DocumentRewriteError("선택한 표에 적용할 수 있는 수정안이 없어요.")

    before_payload = (
        _canonicalize_general_report_payload(current_payload)
        if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID)
        else current_payload
    )
    after_payload = set_value_by_json_path(before_payload, json_path, after_table)
    changed_paths = _changed_string_paths(before_payload, after_payload)
    if before_table.get("rows") != after_table.get("rows") and json_path not in changed_paths:
        changed_paths.append(json_path)
    list_change_count = _list_change_count(before_payload, after_payload)
    warnings = [
        *result.warnings,
        "표 구조와 셀 형식을 검증한 수정안만 반영했어요.",
    ]
    document_edit = {
        "status": "table_rewrite",
        "summary": _document_edit_summary(
            result.change_summary or ["선택한 표를 수정했어요."],
            changed_paths=changed_paths,
            list_change_count=list_change_count,
        ),
        "changed_paths": changed_paths,
        "list_change_count": list_change_count,
        "warnings": warnings,
        "reason": result.reason,
        "provider": {"name": result.provider, "model": result.model},
        "before_payload": before_payload,
        "after_payload": after_payload,
        "active_payload": "pending",
    }
    pending_patch = _build_pending_payload_patch(
        session,
        kind="table_rewrite",
        before_payload=before_payload,
        after_payload=after_payload,
        changed_paths=changed_paths,
        provider=RewriteProviderInfo(
            name=result.provider,
            model=result.model,
            reason=result.reason,
        ),
        warnings=[*warnings, "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다."],
        render_options=render_options,
    )
    return {"pending_patch": pending_patch, "document_edit": document_edit}


def _selected_table_rewrite_instruction(instruction: str) -> str:
    return (
        "선택된 표 JSON만 수정하세요. HWPX XML은 만들지 마세요. "
        "사용자가 셀 내용 수정을 요청하면 기존 행/열 수와 순서를 유지하세요. "
        "사용자가 열/행 추가, 삭제, 몇 열로 변경, 특정 열 제거처럼 표 구조 변경을 명시한 경우에만 "
        "rows와 cell_aligns 구조를 함께 바꾸세요. rows는 반드시 직사각형 2차원 배열이어야 하고, "
        "cell_aligns를 제공한다면 rows와 같은 크기여야 합니다. table_id, width_policy, "
        "style_transform, treat_as_char는 특별한 이유가 없으면 유지하세요.\n\n"
        f"사용자 요청: {instruction}"
    )


def _is_table_payload(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("rows"), list)


def _validated_table_payload(table: dict[str, Any]) -> dict[str, Any]:
    table_spec = TableSpec.model_validate(table)
    return table_spec.model_dump(mode="json")


def _normalize_rewritten_table_payload(
    *,
    before_table: dict[str, Any],
    candidate_table: dict[str, Any],
) -> dict[str, Any]:
    replacement = copy.deepcopy(before_table)
    replacement.update(copy.deepcopy(candidate_table))
    if replacement.get("table_id") != before_table.get("table_id"):
        replacement["table_id"] = before_table.get("table_id")
    for key in ("width_policy", "style_transform", "treat_as_char"):
        if key not in candidate_table and key in before_table:
            replacement[key] = before_table[key]
    rows = replacement.get("rows")
    if not isinstance(rows, list) or not rows:
        raise DocumentRewriteError("표 수정 결과의 rows가 비어 있어요.")
    row_count = len(rows)
    col_count = len(rows[0]) if isinstance(rows[0], list) else 0
    replacement["header_row_count"] = min(
        max(int(replacement.get("header_row_count") or 0), 0),
        row_count,
    )
    replacement["header_col_count"] = min(
        max(int(replacement.get("header_col_count") or 0), 0),
        col_count,
    )
    try:
        table_spec = TableSpec.model_validate(replacement)
    except Exception as exc:
        raise DocumentRewriteError(
            "표 수정 결과의 행/열 구조가 맞지 않아요. 모든 행은 같은 열 수여야 합니다."
        ) from exc
    return table_spec.model_dump(mode="json")


def _apply_document_tool_calls(
    *,
    session,
    before_payload: dict[str, Any],
    result,
) -> dict[str, Any]:
    applied_payload = copy.deepcopy(before_payload)
    full_warnings = list(result.warnings)
    tool_summaries: list[str] = []
    applied_tool_names: list[str] = []

    for tool_call in result.tool_calls:
        normalized_call = _normalize_document_tool_call(tool_call)
        if normalized_call.name not in {
            ADD_GENERAL_REPORT_APPENDIX_TOOL,
            UPSERT_GENERAL_REPORT_BODY_TOOL,
        }:
            raise DocumentRewriteError(f"지원하지 않는 문서 편집 도구입니다: {normalized_call.name}")
        if not is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
            raise DocumentRewriteError("일반보고 편집 도구는 일반보고 템플릿에서만 사용할 수 있어요.")
        if normalized_call.name == ADD_GENERAL_REPORT_APPENDIX_TOOL:
            applied_payload, summary, warnings = _apply_add_general_report_appendix_tool(
                before_payload=applied_payload,
                tool_call=normalized_call,
            )
        else:
            applied_payload, summary, warnings = _apply_upsert_general_report_body_tool(
                before_payload=applied_payload,
                tool_call=normalized_call,
            )
        applied_tool_names.append(normalized_call.name)
        if summary:
            tool_summaries.append(summary)
        full_warnings.extend(warnings)

    changed_paths = _changed_string_paths(before_payload, applied_payload)
    list_change_count = _list_change_count(before_payload, applied_payload)
    if not changed_paths and list_change_count == 0 and before_payload != applied_payload:
        list_change_count = 1
    if not changed_paths and list_change_count == 0:
        raise DocumentRewriteError("적용할 수 있는 붙임자료 생성 결과가 없어요.")

    provider_info = {"name": result.provider, "model": result.model}
    document_edit = {
        "status": (
            "tool_appendix_added"
            if applied_tool_names and set(applied_tool_names) == {ADD_GENERAL_REPORT_APPENDIX_TOOL}
            else "tool_content_updated"
        ),
        "summary": "\n".join(tool_summaries) or "요청한 내용을 붙임자료로 추가했어요.",
        "changed_paths": changed_paths,
        "list_change_count": list_change_count,
        "warnings": full_warnings,
        "reason": result.reason,
        "provider": provider_info,
        "tool_calls": applied_tool_names,
        "before_payload": before_payload,
        "after_payload": applied_payload,
        "active_payload": "pending",
    }
    pending_patch = _build_pending_payload_patch(
        session,
        kind="document_tool",
        before_payload=before_payload,
        after_payload=applied_payload,
        changed_paths=changed_paths,
        provider=RewriteProviderInfo(
            name=result.provider,
            model=result.model,
            reason=result.reason,
        ),
        warnings=[
            *full_warnings,
            "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
        ],
    )
    return {"pending_patch": pending_patch, "document_edit": document_edit}


def _normalize_document_tool_call(tool_call: Any) -> DocumentToolCall:
    if isinstance(tool_call, DocumentToolCall):
        return tool_call
    if isinstance(tool_call, dict):
        name = tool_call.get("name")
        arguments = tool_call.get("arguments") or {}
        if isinstance(name, str) and isinstance(arguments, dict):
            return DocumentToolCall(name=name, arguments=arguments)
    raise DocumentRewriteError("문서 편집 도구 호출 형식이 올바르지 않아요.")


def _apply_add_general_report_appendix_tool(
    *,
    before_payload: dict[str, Any],
    tool_call: DocumentToolCall,
) -> tuple[dict[str, Any], str, list[str]]:
    arguments = tool_call.arguments
    appendices = _validate_general_report_appendices(arguments.get("appendices"))
    updated_payload = before_payload
    warnings: list[str] = []

    body_updates = arguments.get("body_updates")
    if body_updates is not None:
        if not isinstance(body_updates, dict):
            raise DocumentRewriteError("붙임자료 도구의 body_updates가 JSON 객체가 아니에요.")
        candidate_payload = _strip_appendix_updates(body_updates, before_payload=before_payload)
        if isinstance(candidate_payload.get("헤드라인목록"), list):
            candidate_payload = copy.deepcopy(candidate_payload)
            _sync_general_report_body_headlines(candidate_payload, candidate_payload["헤드라인목록"])
            candidate_payload = _canonicalize_general_report_payload(candidate_payload)
        if _payload_shape_matches(before_payload, candidate_payload):
            updated_payload = candidate_payload
        else:
            updated_payload = _apply_string_leaf_changes(before_payload, candidate_payload)
            warnings.append(
                "본문 구조 변경은 템플릿과 맞지 않아 건너뛰고, 안전한 문구 변경만 반영했어요."
            )

    updated_payload = copy.deepcopy(updated_payload)
    existing_appendices = updated_payload.get("붙임목록")
    if existing_appendices is None:
        updated_payload["붙임목록"] = appendices
    elif isinstance(existing_appendices, list):
        updated_payload["붙임목록"] = [*existing_appendices, *appendices]
    else:
        raise DocumentRewriteError("현재 문서의 붙임목록 구조가 목록이 아니에요.")

    reason = str(arguments.get("reason") or "").strip()
    tool_warnings = arguments.get("warnings")
    if isinstance(tool_warnings, list):
        warnings.extend(str(item) for item in tool_warnings if str(item).strip())
    summary = reason or f"붙임자료 {len(appendices)}개를 추가했어요."
    return updated_payload, summary, warnings


def _apply_upsert_general_report_body_tool(
    *,
    before_payload: dict[str, Any],
    tool_call: DocumentToolCall,
) -> tuple[dict[str, Any], str, list[str]]:
    arguments = tool_call.arguments
    content_update = arguments.get("content_update")
    if not isinstance(content_update, dict):
        raise DocumentRewriteError("본문 수정 도구의 content_update가 JSON 객체가 아니에요.")
    mode = str(content_update.get("mode") or "append_headlines")
    if mode not in {"append_headlines", "replace_headlines", "update_metadata_only"}:
        raise DocumentRewriteError("본문 수정 도구의 mode가 올바르지 않아요.")

    updated_payload = _canonicalize_general_report_payload(before_payload)
    updated_payload = copy.deepcopy(updated_payload)
    metadata_changed: list[str] = []
    for key in ("보고서_제목", "부서명", "작성일자"):
        value = content_update.get(key)
        if isinstance(value, str) and value.strip():
            normalized_value = value.strip()
            if key == "작성일자":
                normalized_value = normalize_dates_in_text(normalized_value)
            updated_payload[key] = normalized_value
            metadata_changed.append(key)

    raw_headlines = content_update.get("헤드라인목록")
    headlines: list[dict[str, Any]] = []
    if isinstance(raw_headlines, list) and raw_headlines:
        headlines = _validate_general_report_headlines(raw_headlines, context="본문 수정")

    if mode == "update_metadata_only":
        if headlines:
            raise DocumentRewriteError("메타데이터만 수정할 때는 헤드라인목록을 함께 넣을 수 없어요.")
        if not metadata_changed:
            raise DocumentRewriteError("본문 수정 도구가 바꿀 제목, 부서명, 작성일자를 만들지 못했어요.")
    else:
        if not headlines:
            raise DocumentRewriteError("본문 수정 도구가 추가하거나 교체할 헤드라인목록을 만들지 못했어요.")
        current_headlines = copy.deepcopy(_general_report_headlines(updated_payload, prefer_body=True))
        next_headlines = headlines if mode == "replace_headlines" else [*current_headlines, *headlines]
        _sync_general_report_body_headlines(updated_payload, next_headlines)
        updated_payload = _canonicalize_general_report_payload(updated_payload)

    reason = str(arguments.get("reason") or "").strip()
    tool_warnings = arguments.get("warnings")
    warnings = []
    if isinstance(tool_warnings, list):
        warnings = [str(item) for item in tool_warnings if str(item).strip()]
    if reason:
        summary = reason
    elif mode == "replace_headlines":
        summary = f"본문 헤드라인 {len(headlines)}개로 다시 구성했어요."
    elif mode == "append_headlines":
        summary = f"본문 헤드라인 {len(headlines)}개를 추가했어요."
    else:
        summary = "문서 기본 정보를 수정했어요."
    return updated_payload, summary, warnings


def _validate_general_report_appendices(raw_appendices: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_appendices, list) or not raw_appendices:
        raise DocumentRewriteError("붙임자료 도구가 추가할 붙임목록을 만들지 못했어요.")
    appendices: list[dict[str, Any]] = []
    for index, raw_appendix in enumerate(raw_appendices):
        if not isinstance(raw_appendix, dict):
            raise DocumentRewriteError(f"붙임자료 {index + 1}번 구조가 JSON 객체가 아니에요.")
        appendix = copy.deepcopy(raw_appendix)
        title = appendix.get("붙임명")
        headlines = appendix.get("헤드라인목록")
        if not isinstance(title, str) or not title.strip():
            raise DocumentRewriteError(f"붙임자료 {index + 1}번의 붙임명이 비어 있어요.")
        if not isinstance(headlines, list) or not headlines:
            raise DocumentRewriteError(f"붙임자료 {index + 1}번의 헤드라인목록이 비어 있어요.")
        appendix["헤드라인목록"] = _validate_general_report_headlines(
            headlines,
            context=f"붙임자료 {index + 1}번",
        )
        appendices.append(appendix)
    return appendices


def _validate_general_report_headlines(raw_headlines: Any, *, context: str) -> list[dict[str, Any]]:
    if not isinstance(raw_headlines, list) or not raw_headlines:
        raise DocumentRewriteError(f"{context}의 헤드라인목록이 비어 있어요.")
    headlines: list[dict[str, Any]] = []
    for headline_index, raw_headline in enumerate(raw_headlines):
        if not isinstance(raw_headline, dict):
            raise DocumentRewriteError(
                f"{context}의 헤드라인 {headline_index + 1}번 구조가 올바르지 않아요."
            )
        headline = copy.deepcopy(raw_headline)
        if not isinstance(headline.get("헤드라인"), str) or not headline["헤드라인"].strip():
            raise DocumentRewriteError(
                f"{context}의 헤드라인 {headline_index + 1}번 제목이 비어 있어요."
            )
        upper_items = headline.get("상위항목목록")
        if not isinstance(upper_items, list) or not upper_items:
            raise DocumentRewriteError(
                f"{context}의 헤드라인 {headline_index + 1}번 항목이 비어 있어요."
            )
        for upper_index, upper_item in enumerate(upper_items):
            if not isinstance(upper_item, dict):
                raise DocumentRewriteError(
                    f"{context}의 상위항목 {upper_index + 1}번 구조가 올바르지 않아요."
                )
            if (
                not isinstance(upper_item.get("상위항목"), str)
                or not upper_item["상위항목"].strip()
            ):
                raise DocumentRewriteError(
                    f"{context}의 상위항목 {upper_index + 1}번 내용이 비어 있어요."
                )
        headlines.append(headline)
    return headlines


def _strip_appendix_updates(
    candidate_payload: dict[str, Any],
    *,
    before_payload: dict[str, Any],
) -> dict[str, Any]:
    stripped = copy.deepcopy(candidate_payload)
    if "붙임목록" not in stripped:
        return stripped
    if "붙임목록" in before_payload:
        stripped["붙임목록"] = before_payload["붙임목록"]
    else:
        stripped.pop("붙임목록", None)
    return stripped


def _failed_document_edit(*, before_payload: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "status": "tool_failed" if "붙임" in message else "failed",
        "summary": "문서 전체 수정안을 적용하지 못했어요.",
        "changed_paths": [],
        "list_change_count": 0,
        "warnings": [message],
        "before_payload": before_payload,
        "after_payload": before_payload,
        "active_payload": "before",
    }


def _build_pending_payload_patch(
    session,
    *,
    kind: str,
    before_payload: dict[str, Any],
    after_payload: dict[str, Any],
    changed_paths: list[str] | None = None,
    before_text: str | None = None,
    after_text: str | None = None,
    patch: DocumentPatch | None = None,
    patch_preview: PatchPreview | None = None,
    provider: RewriteProviderInfo | None = None,
    warnings: list[str] | None = None,
    render_options=None,
    stored_render_options: dict[str, Any] | None = None,
    metadata_updates: dict[str, Any] | None = None,
) -> PendingPatch:
    projection = payload_projection_info_from_manifest(read_manifest(session))
    if projection["status"] != "current":
        raise HTTPException(
            status_code=409,
            detail=projection["user_message"]
            or "문서 구조화 편집을 준비하지 못했어요. 문서를 다시 열거나 HWPX로 저장한 뒤 시도해 주세요.",
        )
    pending_patch_id = f"pending-{uuid.uuid4().hex[:12]}"
    proposal_owner_job_id = _ACTIVE_WORKFLOW_JOB_ID.get() or pending_patch_id
    base_revision = session_revision(session)
    expires_at = (datetime.now(tz=UTC) + timedelta(hours=24)).isoformat()
    changed = (
        changed_paths
        if changed_paths is not None
        else _changed_string_paths(before_payload, after_payload)
    )
    expire_edit_proposals(_workflow_db_path())
    if _has_active_pending_patch(session):
        raise HTTPException(
            status_code=409,
            detail="이미 준비된 수정안이 있어요. 먼저 적용하거나 취소해 주세요.",
        )
    try:
        reserve_edit_proposal(
            _workflow_db_path(),
            session_id=session.session_id,
            owner_job_id=proposal_owner_job_id,
            base_revision=base_revision,
            target_paths=changed,
        )
    except WorkflowLeaseConflict as exc:
        _raise_lock_conflict(exc)
    try:
        candidate_preview = build_candidate_preview(
            session,
            payload=after_payload,
            render_options=render_options,
            candidate_artifact_id=pending_patch_id,
        )
        pending_patch = PendingPatch(
            pending_patch_id=pending_patch_id,
            kind=kind,
            undo_mode=_pending_patch_undo_mode(kind),
            base_revision=base_revision,
            expires_at=expires_at,
            before_text=before_text,
            after_text=after_text,
            changed_paths=changed,
            patch=patch,
            patch_preview=patch_preview,
            provider=provider,
            warnings=list(warnings or []),
            candidate_preview=candidate_preview,
        )
        _write_pending_payload_patch_record(
            session=session,
            pending_patch=pending_patch,
            before_payload=before_payload,
            after_payload=after_payload,
            metadata_updates=metadata_updates or {},
            render_options=stored_render_options,
            candidate_artifact_id=pending_patch_id,
        )
        return pending_patch
    finally:
        release_edit_proposal(
            _workflow_db_path(),
            session_id=session.session_id,
            owner_job_id=proposal_owner_job_id,
        )


_TEXT_UNDO_PATCH_KINDS = {
    "general_report_title_rewrite",
    "press_release_title_rewrite",
    "text_replace",
    "text_rewrite",
}


def _pending_patch_undo_mode(kind: str) -> Literal["text", "payload"]:
    if kind in _TEXT_UNDO_PATCH_KINDS:
        return "text"
    return "payload"


def _is_uploaded_hwpx_session_for_payload_policy(session) -> bool:
    if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID):
        return True
    try:
        manifest = read_manifest(session)
    except (OSError, ValueError):
        return False
    return str(manifest.get("source_kind") or "") in {"uploaded_hwpx", "editor_exported_hwpx"}


def _write_pending_payload_patch_record(
    *,
    session,
    pending_patch: PendingPatch,
    before_payload: dict[str, Any],
    after_payload: dict[str, Any],
    metadata_updates: dict[str, Any],
    render_options: dict[str, Any] | None,
    candidate_artifact_id: str,
) -> None:
    patch_dir = session.session_dir / "pending_patches" / candidate_artifact_id
    patch_dir.mkdir(parents=True, exist_ok=True)
    record = pending_patch.model_dump(mode="json")
    is_uploaded_hwpx = _is_uploaded_hwpx_session_for_payload_policy(session)
    if is_uploaded_hwpx:
        record["before_text"] = None
        record["patch"] = None
        record["patch_preview"] = None
        record.pop("candidate_preview", None)
    record.update(
        {
            "before_payload": None if is_uploaded_hwpx else copy.deepcopy(before_payload),
            "after_payload": None if is_uploaded_hwpx else copy.deepcopy(after_payload),
            "metadata_updates": copy.deepcopy(metadata_updates),
            "render_options": copy.deepcopy(render_options),
            "candidate_artifact_id": candidate_artifact_id,
            "payload_policy": (
                "derived_from_candidate_hwpx"
                if is_uploaded_hwpx
                else "persisted_payload_snapshot"
            ),
        }
    )
    record_path = patch_dir / "pending_patch.json"
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=patch_dir,
        prefix=".pending_patch.",
        suffix=".tmp",
        delete=False,
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        temp_file.flush()
        os.fsync(temp_file.fileno())
    temp_path.replace(record_path)


def _whole_document_chat_message(document_edit: dict[str, Any]) -> str:
    status = document_edit.get("status")
    changed_count = len(document_edit.get("changed_paths") or [])
    list_change_count = int(document_edit.get("list_change_count") or 0)
    if status == "tool_appendix_added":
        if any(not str(path).startswith("붙임목록") for path in document_edit.get("changed_paths") or []):
            return "본문을 간단히 정리하고 상세 내용은 붙임자료로 추가했어요."
        return "요청한 내용을 붙임자료로 추가했어요."
    if status == "tool_content_updated":
        return "요청한 문서 구성 수정안을 준비했어요. 미리보기에서 확인해 주세요."
    if status == "partial_text_only":
        return (
            f"문서 전체 요청을 안전한 문구 변경 {changed_count}곳에 반영했어요. "
            "구조가 맞지 않는 목록 변경은 건너뛰었습니다."
        )
    if list_change_count:
        return (
            f"문서 전체 요청을 반영했어요. 문구 {changed_count}곳과 목록 구성 "
            f"{list_change_count}곳을 미리보기에 적용했습니다."
        )
    return f"문서 전체 요청을 반영했어요. 문구 {changed_count}곳을 미리보기에 적용했습니다."


def _document_edit_summary(
    provider_summary: list[str],
    *,
    changed_paths: list[str],
    list_change_count: int,
) -> str:
    if provider_summary:
        return "\n".join(item.strip() for item in provider_summary if item.strip())[:600]
    changed_count = len(changed_paths)
    if list_change_count:
        return f"문구 {changed_count}곳과 목록 구성 {list_change_count}곳을 조정했어요."
    return f"문구 {changed_count}곳을 조정했어요."


def _payload_shape_matches(current: Any, candidate: Any) -> bool:
    if isinstance(current, str):
        return isinstance(candidate, str)
    if isinstance(current, bool):
        return isinstance(candidate, bool)
    if isinstance(current, int) and not isinstance(current, bool):
        return isinstance(candidate, int) and not isinstance(candidate, bool)
    if isinstance(current, float):
        return isinstance(candidate, (int, float)) and not isinstance(candidate, bool)
    if current is None:
        return candidate is None
    if isinstance(current, dict):
        if not isinstance(candidate, dict):
            return False
        for key, current_value in current.items():
            if key not in candidate:
                return False
            if not _payload_shape_matches(current_value, candidate[key]):
                return False
        return True
    if isinstance(current, list):
        if not isinstance(candidate, list):
            return False
        if not current:
            return True
        exemplar = current[0]
        return all(_payload_shape_matches(exemplar, item) for item in candidate)
    return type(candidate) is type(current)


def _apply_string_leaf_changes(
    current: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    updated = current
    for path, before_text in _iter_string_leaf_paths(current):
        try:
            after_text = get_value_by_json_path(candidate, path)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if isinstance(after_text, str) and after_text != before_text:
            updated = set_value_by_json_path(updated, path, after_text)
    return updated


def _iter_string_leaf_paths(value: Any, prefix: str = ""):
    if isinstance(value, str):
        yield prefix, value
        return
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from _iter_string_leaf_paths(child, child_prefix)
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            yield from _iter_string_leaf_paths(child, f"{prefix}[{index}]")


def _changed_string_paths(before_payload: Any, after_payload: Any) -> list[str]:
    changed: list[str] = []
    seen_paths: set[str] = set()
    for path, before_text in _iter_string_leaf_paths(before_payload):
        seen_paths.add(path)
        try:
            after_text = get_value_by_json_path(after_payload, path)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if isinstance(after_text, str) and after_text != before_text:
            changed.append(path)
    for path, after_text in _iter_string_leaf_paths(after_payload):
        if path in seen_paths:
            continue
        try:
            before_text = get_value_by_json_path(before_payload, path)
        except (KeyError, IndexError, TypeError, ValueError):
            changed.append(path)
            continue
        if not isinstance(before_text, str) or before_text != after_text:
            changed.append(path)
    return changed


def _list_change_count(before_payload: Any, after_payload: Any) -> int:
    count = 0
    seen_paths: set[str] = set()
    for path, before_length in _iter_list_lengths(before_payload):
        seen_paths.add(path)
        try:
            after_value = after_payload if not path else get_value_by_json_path(after_payload, path)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if isinstance(after_value, list) and len(after_value) != before_length:
            count += 1
    for path, after_length in _iter_list_lengths(after_payload):
        if path in seen_paths:
            continue
        try:
            before_value = before_payload if not path else get_value_by_json_path(before_payload, path)
        except (KeyError, IndexError, TypeError, ValueError):
            count += 1
            continue
        if not isinstance(before_value, list) or len(before_value) != after_length:
            count += 1
    return count


def _iter_list_lengths(value: Any, prefix: str = ""):
    if isinstance(value, list):
        yield prefix, len(value)
        for index, child in enumerate(value):
            yield from _iter_list_lengths(child, f"{prefix}[{index}]")
        return
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from _iter_list_lengths(child, child_prefix)


def _preview_spacing_patch(
    *,
    session_id: str,
    request: PatchDocumentRequest,
) -> PatchDocumentResponse:
    session = load_session(session_id)
    if is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID) or is_template_id(
        session.template_id,
        SPEECH_MATERIAL_TEMPLATE_ID,
    ):
        template_label = (
            "말씀자료"
            if is_template_id(session.template_id, SPEECH_MATERIAL_TEMPLATE_ID)
            else "보도자료"
        )
        quality_basis = (
            "낭독 문장 품질과 원고 흐름"
            if is_template_id(session.template_id, SPEECH_MATERIAL_TEMPLATE_ID)
            else "문장 품질과 원문 형식"
        )
        preview = read_preview(session)
        return PatchDocumentResponse(
            session_id=session_id,
            preview=preview,
            warnings=[
                f"{template_label}는 {quality_basis}을 우선해 자간 자동 조정을 사용하지 않습니다."
            ],
        )
    paragraph = _paragraph_for_json_path(session.hwpx_path, request.json_path)
    if paragraph is None:
        preview = read_preview(session)
        return PatchDocumentResponse(
            session_id=session_id,
            preview=preview,
            warnings=[
                "이 미리보기 블록은 아직 문단 ID와 연결되지 않았어요. "
                "자간 조정은 HWPX 문단과 연결된 영역에서만 제안할 수 있습니다."
            ],
        )
    suggested_spacing = _spacing_from_instruction(request.instruction)
    patch_preview = preview_patch(
        session.hwpx_path,
        paragraph.paragraph_id,
        suggested_spacing=suggested_spacing,
    )
    patch = build_patch(paragraph, suggested_spacing=patch_preview.after_spacing)
    preview = read_preview(session)
    payload = read_payload(session)
    warnings = [
        "자간 조정은 미리보기 정보로만 준비했어요. 입력 텍스트는 바꾸지 않았습니다.",
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    pending_patch = _build_pending_payload_patch(
        session,
        kind="spacing",
        before_payload=payload,
        after_payload=payload,
        changed_paths=[],
        patch=patch,
        patch_preview=patch_preview,
        warnings=warnings,
    )
    return PatchDocumentResponse(
        session_id=session_id,
        patch=patch,
        patch_preview=patch_preview,
        preview=preview,
        pending_patch=pending_patch,
        warnings=warnings,
    )


def _build_rewrite_preview(
    *,
    session,
    json_path: str,
    instruction: str,
    selected_text: str,
    reference_snippets: list[str],
    rewrite_provider: EditRewriteProvider | None,
    create_pending_patch: bool = True,
    render_options=None,
    stored_render_options: dict[str, Any] | None = None,
) -> _RewritePreviewResult:
    current_value = get_value_by_json_path(read_payload(session), json_path)
    if not isinstance(current_value, str):
        raise ValueError(f"선택한 위치가 텍스트가 아니에요: {json_path}")
    provider = rewrite_provider or get_edit_rewrite_provider()
    result = provider.rewrite(
        EditRewriteRequest(
            current_text=current_value,
            instruction=instruction,
            json_path=json_path,
            template_id=session.template_id,
            selected_text=selected_text,
            reference_snippets=reference_snippets,
            cancel_checker=_active_workflow_cancel_checker(),
        )
    )
    replacement_text = result.replacement_text
    if _uses_public_document_rewrite_normalization(session.template_id):
        replacement_text = _normalize_unmarked_first_triangle_item(replacement_text)
    patch, patch_preview = _build_text_patch_preview(
        session=session,
        json_path=json_path,
        before_text=current_value,
        after_text=replacement_text,
    )
    before_payload = read_payload(session)
    after_payload = set_value_by_json_path(before_payload, json_path, replacement_text)
    after_payload = _sync_press_release_body_payload(after_payload, json_path)
    provider_info = RewriteProviderInfo(
        name=result.provider,
        model=result.model,
        reason=result.reason,
    )
    warnings = [
        *result.warnings,
        "수정안을 준비했어요. 적용 전에는 문서가 바뀌지 않습니다.",
    ]
    pending_patch = None
    if create_pending_patch:
        pending_patch = _build_pending_payload_patch(
            session,
            kind="text_rewrite",
            before_payload=before_payload,
            after_payload=after_payload,
            changed_paths=[json_path],
            before_text=current_value,
            after_text=replacement_text,
            patch=patch,
            patch_preview=patch_preview,
            provider=provider_info,
            warnings=warnings,
            render_options=render_options,
            stored_render_options=stored_render_options,
        )
    return _RewritePreviewResult(
        session_id=session.session_id,
        json_path=json_path,
        before_text=current_value,
        after_text=replacement_text,
        patch=patch,
        patch_preview=patch_preview,
        preview=read_preview(session),
        pending_patch=pending_patch,
        warnings=warnings,
        provider=provider_info,
    )


def _build_text_patch_preview(
    *,
    session,
    json_path: str,
    before_text: str,
    after_text: str,
) -> tuple[DocumentPatch | None, PatchPreview]:
    paragraph = _paragraph_for_json_path(session.hwpx_path, json_path)
    if paragraph is None:
        patch = _build_payload_text_patch(
            json_path=json_path,
            before_text=before_text,
            after_text=after_text,
        )
        patch_preview = _payload_patch_preview(
            json_path=json_path,
            before_text=before_text,
            after_text=after_text,
        )
    else:
        patch = build_patch(paragraph, replacement_text=after_text)
        patch_preview = preview_for_patch(paragraph, patch)
    return patch, patch_preview


def _attachment_snippets_for_rewrite(
    *,
    session,
    attachment_ids: list[str],
    instruction: str,
    selected_text: str,
) -> list[str]:
    if not attachment_ids:
        return []
    return search_attachment_snippets(
        session,
        attachment_ids=attachment_ids,
        query=f"{instruction}\n{selected_text}",
    )


def _paragraph_for_json_path(source_hwpx_path: Path, json_path: str):
    document = load_document_from_source(source_hwpx_path)
    preview_session = load_session_from_hwpx_path(source_hwpx_path)
    preview = read_preview(preview_session)
    for page in preview.pages:
        for block in page.blocks:
            if block.json_path == json_path and block.paragraph_id:
                return get_paragraph_by_id(document, block.paragraph_id)
            if block.table is None:
                continue
            for row in block.table.rows:
                for cell in row.cells:
                    if cell.json_path == json_path and cell.paragraph_id:
                        return get_paragraph_by_id(document, cell.paragraph_id)
    return None


def load_session_from_hwpx_path(source_hwpx_path: Path):
    session_dir = source_hwpx_path.parent
    if session_dir.parent.name == "artifacts":
        session_dir = session_dir.parent.parent
    return load_session(session_dir.name)


def _spacing_from_instruction(instruction: str) -> int | None:
    if "-10" in instruction or "좁" in instruction:
        return -10
    return None


def _build_payload_text_patch(
    *,
    json_path: str,
    before_text: str,
    after_text: str,
) -> DocumentPatch:
    return DocumentPatch(
        patch_id=f"payload-{abs(hash((json_path, after_text))) % 10_000_000:07d}",
        target=PatchTarget(paragraph_id=json_path),
        operations=[
            PatchOperation(
                op="replace_text",
                field=json_path,
                from_value=before_text,
                to_value=after_text,
            )
        ],
        reason="선택한 문구를 미리보기 수정안으로 바꿉니다.",
    )


def _payload_patch_preview(
    *,
    json_path: str,
    before_text: str,
    after_text: str,
) -> PatchPreview:
    return PatchPreview(
        paragraph_id=json_path,
        before_text=before_text,
        after_text=after_text,
        before_spacing=0,
        after_spacing=0,
        before_ratio=100,
        after_ratio=100,
        changed_fields=[json_path],
    )
