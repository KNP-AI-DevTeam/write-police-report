"""Request and response schemas for the interactive editor API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from hwp_fit_mcp.domain import DocumentPatch, PatchPreview
from hwp_fit_mcp.preview import PreviewDocument
from hwp_fit_mcp.templates.identity import DEFAULT_TEMPLATE_ID


class GenerateDocumentRequest(BaseModel):
    template_id: str = DEFAULT_TEMPLATE_ID
    source_title: str | None = None
    source_text: str | None = None
    region_police_context_text: str | None = None
    speech_material_context: dict[str, Any] | None = None
    user_prompt: str | None = None
    agency_name: str | None = None
    generation_mode: Literal["baseline", "dynamic"] = "dynamic"
    reference_limit: int = Field(default=2, ge=1, le=4)
    attachment_ids: list[str] = Field(default_factory=list)
    payload: dict[str, Any] | None = None
    user_department: str | None = None
    written_date: str | None = None
    filename_date: str | None = None
    reference_date: str | None = None
    live_llm: bool = False


class DocumentMarkdownView(BaseModel):
    format: Literal["markdown"] = "markdown"
    content: str = ""
    payload_revision: int = 0
    projection_version: str = "payload_markdown_v1"
    template_id: str = ""
    source: Literal["render_payload_projection"] = "render_payload_projection"


PayloadProjectionStatus = Literal["current", "stale", "failed", "unsupported"]
SourceOfTruth = Literal["template_payload", "hwpx_artifact"]


class PayloadProjectionInfo(BaseModel):
    status: PayloadProjectionStatus = "current"
    revision: int = 0
    error: str = ""
    user_message: str = ""


class GenerateDocumentResponse(BaseModel):
    session_id: str
    template_id: str
    preview: PreviewDocument
    revision: int = 0
    warnings: list[str] = Field(default_factory=list)
    generation_metadata: dict[str, Any] = Field(default_factory=dict)
    markdown_view: DocumentMarkdownView | None = None
    output_safety_receipt: dict[str, Any] = Field(default_factory=dict)


class WorkflowJobCreateResponse(BaseModel):
    job_id: str
    job_type: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "expired"]
    idempotency_key: str = ""
    session_id: str | None = None
    base_revision: int | None = None
    status_url: str
    progress_stream_url: str | None = None
    cancel_url: str | None = None
    resume_url: str = ""
    result_url: str | None = None
    queue_position: int | None = None
    estimated_wait_seconds: int | None = None
    estimated_wait_label: str | None = None
    display: dict[str, Any] = Field(default_factory=dict)
    controls: dict[str, Any] = Field(default_factory=dict)


class WorkflowJobResponse(BaseModel):
    job_id: str
    job_type: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "expired"]
    session_id: str | None = None
    base_revision: int | None = None
    attempt_count: int = 0
    max_attempts: int = 1
    lease_expires_at: str = ""
    progress: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    controls: dict[str, Any] = Field(default_factory=dict)
    queue_position: int | None = None
    estimated_wait_seconds: int | None = None
    estimated_wait_label: str | None = None
    resume_url: str = ""
    result_url: str | None = None
    display: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    expires_at: str = ""


class SpeechMaterialEventBriefExtractRequest(BaseModel):
    attachment_ids: list[str] = Field(default_factory=list)
    source_text: str | None = None
    current_context: dict[str, Any] | None = None


class SpeechMaterialEventBriefExtractResponse(BaseModel):
    status: Literal["completed", "needs_review"] = "needs_review"
    brief: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class RenderSettingsRequest(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


class RenderSettingsResponse(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


class UserDocumentSettingsRequest(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


class UserDocumentSettingsResponse(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)
    detected_department_name: str = ""
    effective_department_name: str = ""


class TemplatePromptSetting(BaseModel):
    template_id: str
    template_name: str
    default_prompt: str
    saved_prompt: str | None = None
    effective_prompt: str
    uses_default: bool = True


class UserTemplatePromptSettingsRequest(BaseModel):
    prompts: dict[str, str] = Field(default_factory=dict)


class UserTemplatePromptSettingsResponse(BaseModel):
    prompts: list[TemplatePromptSetting] = Field(default_factory=list)


class CurrentUserResponse(BaseModel):
    user_id: str
    tenant_id: str = "local_tenant"
    display_name: str = ""
    department: str = ""
    team: str = ""
    report_department: str = ""
    role: str = "user"
    is_admin: bool = False
    editor_state_storage_key: str


class DocumentHistoryItem(BaseModel):
    item_type: Literal["session", "job"] = "session"
    session_id: str
    job_id: str = ""
    job_type: str = ""
    template_id: str
    template_name: str = ""
    title: str = ""
    updated_at: str
    saved_at: str | None = None
    preview_version: str
    warning_count: int = 0
    attachment_count: int = 0
    model_name: str = ""
    model_provider: str = ""
    generation_mode: str = ""
    status: Literal[
        "ready",
        "missing",
        "failed",
        "processing",
        "queued",
        "running",
        "succeeded",
        "cancelled",
        "expired",
    ] = "ready"
    status_url: str = ""
    cancel_url: str = ""
    resume_url: str = ""
    result_url: str | None = None
    queue_position: int | None = None
    estimated_wait_seconds: int | None = None
    estimated_wait_label: str | None = None
    progress: dict[str, Any] | None = None


class RuntimeBuildDiagnostic(BaseModel):
    status: Literal["unconfigured", "actual_unknown", "matched", "different"] = "unconfigured"
    expected: dict[str, str] = Field(default_factory=dict)
    actual: dict[str, str] = Field(default_factory=dict)
    differing_fields: list[str] = Field(default_factory=list)
    first_mismatch_path: str = ""
    blocking: Literal[False] = False


class PublicationCleanupDiagnostic(BaseModel):
    status: Literal["completed", "warning"] = "completed"
    code: str = ""
    message: str = ""
    error_type: str = ""
    persistence_error_type: str = ""
    blocking: Literal[False] = False


class DocumentSessionDetail(BaseModel):
    session_id: str
    template_id: str
    title: str = ""
    preview: PreviewDocument
    revision: int = 0
    source_of_truth: SourceOfTruth = "template_payload"
    payload_projection: PayloadProjectionInfo = Field(default_factory=PayloadProjectionInfo)
    attachments: list[AttachmentResponse] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    generation_metadata: dict[str, Any] = Field(default_factory=dict)
    runtime_provenance: dict[str, str] = Field(default_factory=dict)
    runtime_build_diagnostic: RuntimeBuildDiagnostic = Field(
        default_factory=RuntimeBuildDiagnostic
    )
    saved_at: str | None = None
    template_status: dict[str, Any] = Field(default_factory=dict)
    status: Literal["ready", "missing", "failed", "processing"] = "ready"
    active_pending_patch: "PendingPatch | None" = None
    markdown_view: DocumentMarkdownView | None = None


TutorialDocumentKind = Literal["press-release", "general-report"]


class TutorialDocumentSessionRequest(BaseModel):
    document_kind: TutorialDocumentKind
    reset: bool = False


class SaveDocumentResponse(BaseModel):
    session_id: str
    template_id: str
    saved_at: str
    updated_at: str
    revision: int = 0
    source_of_truth: SourceOfTruth = "template_payload"
    payload_projection: PayloadProjectionInfo = Field(default_factory=PayloadProjectionInfo)


class EditorHwpxSaveResponse(BaseModel):
    session_id: str
    template_id: str
    preview: PreviewDocument
    saved_at: str
    updated_at: str
    revision: int = 0
    source_of_truth: SourceOfTruth = "hwpx_artifact"
    payload_projection: PayloadProjectionInfo = Field(default_factory=PayloadProjectionInfo)
    download_url: str
    warnings: list[str] = Field(default_factory=list)
    runtime_provenance: dict[str, str] = Field(default_factory=dict)
    runtime_build_diagnostic: RuntimeBuildDiagnostic = Field(
        default_factory=RuntimeBuildDiagnostic
    )
    publication_cleanup: PublicationCleanupDiagnostic = Field(
        default_factory=PublicationCleanupDiagnostic
    )


class PatchDocumentRequest(BaseModel):
    json_path: str
    instruction: str
    mode: Literal["rewrite", "spacing", "replace"] = "rewrite"
    layout_intent: Literal["default", "one_line_reduction"] = "default"
    preview_only: bool = False


class DirectPatchApplyRequest(BaseModel):
    json_path: str
    replacement_text: str
    expected_revision: int | None = None
    expected_before_text: str | None = None


class ParagraphDeletePreviewRequest(BaseModel):
    json_path: str


class TableDeletePreviewRequest(BaseModel):
    json_path: str


class TableTransposePreviewRequest(BaseModel):
    json_path: str


class RewriteProviderInfo(BaseModel):
    name: str
    model: str | None = None
    reason: str | None = None


class RhwpSelectionRewriteRequest(BaseModel):
    selected_text: str
    instruction: str
    layout_intent: Literal["default", "one_line_reduction"] = "default"
    action_kind: Literal["default", "press_release_direct_quote"] = "default"
    selection_context: dict[str, Any] | None = Field(default_factory=dict)


class RhwpSelectionRewriteResponse(BaseModel):
    session_id: str
    replacement_text: str
    provider: RewriteProviderInfo | None = None
    warnings: list[str] = Field(default_factory=list)


class RhwpTitleRewriteRequest(BaseModel):
    selected_text: str
    instruction: str
    candidate_index: int | None = None
    candidate_text: str | None = None
    selection_context: dict[str, Any] | None = Field(default_factory=dict)


class RhwpTitleRewriteResponse(BaseModel):
    session_id: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    replacement_text: str = ""
    title_recommendations: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class PendingPatch(BaseModel):
    pending_patch_id: str
    kind: str
    undo_mode: Literal["text", "payload"] = "text"
    base_revision: int = 0
    expires_at: str
    before_text: str | None = None
    after_text: str | None = None
    changed_paths: list[str] = Field(default_factory=list)
    patch: DocumentPatch | None = None
    patch_preview: PatchPreview | None = None
    provider: RewriteProviderInfo | None = None
    warnings: list[str] = Field(default_factory=list)
    candidate_preview: PreviewDocument


class PatchDocumentResponse(BaseModel):
    session_id: str
    patch: DocumentPatch | None = None
    patch_preview: PatchPreview | None = None
    preview: PreviewDocument
    pending_patch: PendingPatch | None = None
    warnings: list[str] = Field(default_factory=list)


class UploadedHwpxSessionResponse(BaseModel):
    session_id: str
    template_id: str
    preview: PreviewDocument
    revision: int = 0
    structure: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    generation_metadata: dict[str, Any] = Field(default_factory=dict)


class UploadedHwpxStructureResponse(BaseModel):
    session_id: str
    revision: int = 0
    structure: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class UploadedHwpxParagraphInsertPreviewRequest(BaseModel):
    text: str
    anchor_json_path: str | None = None
    anchor_paragraph_id: str | None = None
    position: Literal["before", "after"] = "after"
    style_source_json_path: str | None = None
    style_source_paragraph_id: str | None = None
    expected_revision: int | None = None


class ExplanationAnnotationRequest(BaseModel):
    json_path: str
    instruction: str


class ExplanationAnnotationResponse(BaseModel):
    session_id: str
    json_path: str
    explanation_text: str
    preview: PreviewDocument
    pending_patch: PendingPatch | None = None
    warnings: list[str] = Field(default_factory=list)
    provider: RewriteProviderInfo


class PendingPatchApplyRequest(BaseModel):
    pending_patch_id: str | None = None
    expected_revision: int | None = None
    pending_patch: PendingPatch | None = None
    include_undo_payload: bool = False


class PendingPatchApplyResponse(BaseModel):
    session_id: str
    preview: PreviewDocument
    revision: int = 0
    patch: DocumentPatch | None = None
    patch_preview: PatchPreview | None = None
    warnings: list[str] = Field(default_factory=list)
    undo_payload: dict[str, Any] | None = None


class ChatTargetAttachment(BaseModel):
    json_path: str
    text: str | None = None
    target_kind: Literal["text", "table"] = "text"
    paragraph_id: str | None = None
    source_paragraph_id: str | None = None
    id_mapping: dict[str, str] | None = None
    preview_id: str | None = None
    json_paths: list[str] = Field(default_factory=list)
    selection_keys: list[str] = Field(default_factory=list)


class ChatFileAttachment(BaseModel):
    attachment_id: str
    filename: str | None = None


class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str
    attached_target: ChatTargetAttachment | None = None
    attached_files: list[ChatFileAttachment] = Field(default_factory=list)


class SelectedParagraphStyleTransformPreviewRequest(BaseModel):
    target_style_key: str
    attached_target: ChatTargetAttachment
    instruction: str = ""


class ChatResponse(BaseModel):
    session_id: str | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    preview: PreviewDocument | None = None
    pending_patch: PendingPatch | None = None
    warnings: list[str] = Field(default_factory=list)
    document_edit: dict[str, Any] | None = None


class PressReleaseEvidenceSupplementPreviewRequest(BaseModel):
    section_label: str
    requirement_id: str
    supplement_text: str
    attachment_ids: list[str] = Field(default_factory=list)


class PressReleaseEvidenceSupplementPreviewResponse(BaseModel):
    session_id: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    preview: PreviewDocument
    pending_patch: PendingPatch | None = None
    evidence_audit: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class PressReleasePublicationAuditRequest(BaseModel):
    refresh: bool = True


class PressReleasePublicationAuditResponse(BaseModel):
    session_id: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    publication_audit: dict[str, Any] = Field(default_factory=dict)
    generation_metadata: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class DocumentTitleCandidateRequest(BaseModel):
    instruction: str
    candidate_index: int | None = None
    candidate_text: str | None = None


class DocumentTitleCandidateResponse(BaseModel):
    session_id: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    preview: PreviewDocument
    pending_patch: PendingPatch | None = None
    title_recommendations: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class PressReleaseReferenceDetailResponse(BaseModel):
    sample_id: str
    title: str = ""
    category: str = ""
    sub_category: str = ""
    posted_at: str = ""
    department_name: str = ""
    detail_url: str = ""
    full_text: str


class MajorWorkDraftRequest(BaseModel):
    basis: dict[str, Any] = Field(default_factory=dict)
    selected_recommendation_ids: list[str] = Field(default_factory=list)
    memo: str = ""
    classified_tasks: list[dict[str, Any]] = Field(default_factory=list)
    department: str = ""
    team: str = ""
    live_llm: bool = False


class MajorWorkContextResponse(BaseModel):
    basis: dict[str, Any] = Field(default_factory=dict)
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    matched_blocks: list[dict[str, Any]] = Field(default_factory=list)
    reference_blocks: list[dict[str, Any]] = Field(default_factory=list)
    rag_status: str = ""
    embedding_model: str = ""
    warnings: list[str] = Field(default_factory=list)


class MajorWorkDraftResponse(BaseModel):
    basis: dict[str, Any] = Field(default_factory=dict)
    classified_tasks: list[dict[str, Any]] = Field(default_factory=list)
    matched_blocks: list[dict[str, Any]] = Field(default_factory=list)
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    reference_blocks: list[dict[str, Any]] = Field(default_factory=list)
    rag_status: str = ""
    embedding_model: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class RestorePayloadRequest(BaseModel):
    payload: dict[str, Any]
    expected_revision: int | None = None


class RestorePayloadResponse(BaseModel):
    session_id: str
    preview: PreviewDocument
    pending_patch: PendingPatch | None = None


class TemplateSummary(BaseModel):
    template_id: str
    template_name: str
    status: Literal["active", "archived"]
    schema_version: str
    field_count: int
    occurrence_count: int
    updated_at: str
    has_sample_payload: bool = False
    catalog_visibility: Literal["user", "service"] = "user"
    owner_service: str | None = None


class TemplateFieldSummary(BaseModel):
    key: str
    label: str
    description: str | None = None
    type: str = "string"
    required: bool = True
    writer: Literal["ai", "user"] = "ai"
    grounding_required: bool = True
    examples: list[str] = Field(default_factory=list)
    occurrence_count: int = 0


class TemplateRepeatBlockSummary(BaseModel):
    block_id: str
    label: str
    description: str | None = None
    repeat_target: str
    item_count: int = 0
    example_count: int | None = None


EditorStyleApplicability = Literal["body_paragraph", "table_cell_paragraph", "both"]
EditorStyleDefaultAlignment = Literal["justify", "left", "right", "center", "distribute", "split"]
EditorStyleTransformKind = Literal["wrap_in_template_table"]


class TemplateEditorStylePrefixRule(BaseModel):
    mode: Literal["replace_leading_prefix"] = "replace_leading_prefix"
    target_prefix: str
    target_marker: str
    source_prefixes: list[str] = Field(default_factory=list)

    @field_validator("target_prefix", "target_marker")
    @classmethod
    def _require_nonempty_text(cls, value: str) -> str:
        if not value:
            raise ValueError("prefix rule text must not be empty")
        return value

    @field_validator("source_prefixes")
    @classmethod
    def _require_nonempty_source_prefixes(cls, values: list[str]) -> list[str]:
        if any(not value for value in values):
            raise ValueError("source prefixes must not contain empty text")
        return values

    @model_validator(mode="after")
    def _require_marker_in_target_prefix(self) -> TemplateEditorStylePrefixRule:
        if self.target_marker not in self.target_prefix:
            raise ValueError("target marker must occur in target prefix")
        return self


class TemplateEditorStyle(BaseModel):
    key: str
    label: str
    description: str = ""
    source_field_keys: list[str] = Field(default_factory=list)
    transform_kind: EditorStyleTransformKind | None = None
    repeat_block_id: str | None = None
    source_scope_path: str | None = None
    target_field_key: str | None = None
    table_context: dict[str, Any] | None = None
    prefix_rule: TemplateEditorStylePrefixRule | None = None
    leading_parenthetical_text_color: str | None = None
    style_id_ref: str | None = None
    para_pr_id_ref: str | None = None
    char_pr_id_ref: str | None = None
    match_style_id_refs: list[str] = Field(default_factory=list)
    match_para_pr_id_refs: list[str] = Field(default_factory=list)
    match_char_pr_id_refs: list[str] = Field(default_factory=list)
    default_alignment: EditorStyleDefaultAlignment | None = None
    font_faces: list[str] = Field(default_factory=list)
    font_size_pt: list[float] = Field(default_factory=list)
    spacing: list[int] = Field(default_factory=list)
    ratio: list[int] = Field(default_factory=list)
    alignment: list[EditorStyleDefaultAlignment] = Field(default_factory=list)
    line_spacing_type: list[str] = Field(default_factory=list)
    line_spacing_value: list[int] = Field(default_factory=list)
    margin_left_hwpunit: list[int] = Field(default_factory=list)
    margin_right_hwpunit: list[int] = Field(default_factory=list)
    indentation_hwpunit: list[int] = Field(default_factory=list)
    spacing_before_hwpunit: list[int] = Field(default_factory=list)
    spacing_after_hwpunit: list[int] = Field(default_factory=list)
    bold: bool = False
    italic: bool = False
    text_color: list[str] = Field(default_factory=list)
    applicability: EditorStyleApplicability = "both"


class TemplateDetail(BaseModel):
    summary: TemplateSummary
    manifest: dict[str, Any]
    fields: list[TemplateFieldSummary] = Field(default_factory=list)
    repeat_blocks: list[TemplateRepeatBlockSummary] = Field(default_factory=list)
    style_field_count: int = 0
    editor_styles: list[TemplateEditorStyle] = Field(default_factory=list)
    sample_payload: dict[str, Any] | None = None


class TemplateStageResponse(BaseModel):
    stage_id: str
    source_filename: str
    source_hwpx_path: str
    validation_report: dict[str, Any]
    extracted_template_id: str | None = None
    detail: TemplateDetail | None = None
    warnings: list[str] = Field(default_factory=list)


class TemplateSchemaDraftRequest(BaseModel):
    style_prompt: str = ""


class TemplateSchemaDraftField(BaseModel):
    key: str
    label: str
    type: str = "string"
    required: bool = True
    occurrence_count: int = 0
    description: str = ""
    writer: Literal["ai", "user"] = "ai"
    grounding_required: bool = True
    example: str = ""


class TemplateSchemaDraftRepeatBlock(BaseModel):
    block_id: str
    label: str
    repeat_target: str
    item_count: int = 0
    description: str = ""
    example_count: int = 2


class TemplateSchemaOverrideRequest(BaseModel):
    fields: list[TemplateSchemaDraftField] = Field(default_factory=list)
    repeat_blocks: list[TemplateSchemaDraftRepeatBlock] = Field(default_factory=list)


class TemplateApplyRequest(BaseModel):
    template_id: str | None = None
    template_name: str = ""
    sample_payload: dict[str, Any] | None = None
    style_prompt: str = ""
    schema_draft: TemplateSchemaOverrideRequest | None = None


class TemplateApplyResponse(BaseModel):
    template_id: str
    detail: TemplateDetail
    archived_path: str | None = None
    warnings: list[str] = Field(default_factory=list)


class TemplateSamplePayloadRequest(BaseModel):
    payload: dict[str, Any]


class TemplateSchemaDraftResponse(BaseModel):
    summary: TemplateSummary
    fields: list[TemplateSchemaDraftField] = Field(default_factory=list)
    repeat_blocks: list[TemplateSchemaDraftRepeatBlock] = Field(default_factory=list)
    sample_payload: dict[str, Any] = Field(default_factory=dict)
    style_prompt: str = ""
    provider: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class TemplateExamplePreviewRequest(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


class AttachmentResponse(BaseModel):
    attachment_id: str
    filename: str
    size_bytes: int
    content_type: str | None = None
    extract_status: str
    job_id: str = ""
    status_url: str = ""
    extract_excerpt: str = ""
    warnings: list[str] = Field(default_factory=list)
    is_truncated: bool = False
    original_text_chars: int = 0
    used_text_chars: int = 0


class AttachmentExtractedTextResponse(BaseModel):
    attachment_id: str
    status: str
    text: str = ""
    original_char_count: int = 0
    is_truncated: bool = False


class ModelProfileResponse(BaseModel):
    profile_id: str
    label: str
    provider: str
    model: str
    base_url: str = ""
    timeout_seconds: float = 90
    api_key_env: str = "OPENAI_API_KEY"


class ModelConnectionCheckRequest(BaseModel):
    provider: Literal["openai", "openai-compatible"] = "openai-compatible"
    model: str
    base_url: str = ""
    timeout_seconds: float = 90
    api_key_env: str = "OPENAI_API_KEY"
    test_kind: Literal["models", "embedding", "reranker"] = "models"


class ModelConnectionCheckResponse(BaseModel):
    ok: bool = True
    provider: str
    model: str
    base_url: str = ""
    message: str = ""


class ModelSettingsRequest(BaseModel):
    default_profile_id: str
    template_profiles: dict[str, str] = Field(default_factory=dict)
    role_profiles: dict[str, str] = Field(default_factory=dict)
    main_chat_tools_enabled: bool = True
    general_report_default_target_page_count: int = Field(default=2, ge=1, le=3)
    legacy_json_generation_enabled: bool = False


class ModelSettingsResponse(BaseModel):
    default_profile_id: str
    template_profiles: dict[str, str] = Field(default_factory=dict)
    role_profiles: dict[str, str] = Field(default_factory=dict)
    profiles: list[ModelProfileResponse] = Field(default_factory=list)
    main_chat_tools_enabled: bool = True
    general_report_default_target_page_count: int = Field(default=2, ge=1, le=3)
    legacy_json_generation_enabled: bool = False


class EmbeddingDatasetStatus(BaseModel):
    dataset: Literal["press-release", "major-work", "speech-material"]
    label: str
    role_id: str
    profile_id: str = ""
    profile: ModelProfileResponse | None = None
    status: Literal["ready", "missing", "stale", "indexing", "failed"]
    embedding_model: str = ""
    embedding_dim: int = 0
    indexed_count: int = 0
    source_count: int = 0
    stale_count: int = 0
    last_indexed_at: str = ""
    last_job_id: str = ""
    last_error: dict[str, Any] = Field(default_factory=dict)
    progress: dict[str, Any] = Field(default_factory=dict)


class EmbeddingSettingsResponse(BaseModel):
    datasets: list[EmbeddingDatasetStatus] = Field(default_factory=list)


class DocumentSharingRequest(BaseModel):
    read_user_ids: list[str] = Field(default_factory=list)
    write_user_ids: list[str] = Field(default_factory=list)


class DocumentSharingResponse(BaseModel):
    session_id: str
    owner_user_id: str = ""
    tenant_id: str = "local_tenant"
    read_user_ids: list[str] = Field(default_factory=list)
    write_user_ids: list[str] = Field(default_factory=list)
    revision: int = 0
