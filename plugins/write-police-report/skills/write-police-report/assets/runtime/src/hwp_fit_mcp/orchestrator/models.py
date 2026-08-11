"""Shared models for document tool orchestration."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hwp_fit_mcp.domain import DocumentPatch, PatchPreview

AllowedPageFitToolName = Literal[
    "inspect_document",
    "estimate_page_count",
    "select_compression_candidates",
    "rewrite_text_for_fit",
    "propose_spacing_patch",
    "preview_payload_patch",
    "verify_page_fit",
]


class ToolStep(BaseModel):
    """One allowed planner step."""

    model_config = ConfigDict(extra="forbid")

    tool: AllowedPageFitToolName
    input: dict[str, Any] = Field(default_factory=dict)

    @field_validator("tool", mode="before")
    @classmethod
    def _reject_apply_tools(cls, value: Any) -> Any:
        if isinstance(value, str) and "apply" in value:
            raise ValueError("apply tools are not allowed in preview-first plans.")
        return value


class ToolPlan(BaseModel):
    """Structured LLM plan for a page-fit task."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal["page_fit"] = "page_fit"
    target_page_count: int | None = Field(default=None, ge=1)
    target_scope: Literal["document", "selected"] = "document"
    reason: str = ""
    steps: list[ToolStep]

    @field_validator("steps")
    @classmethod
    def _steps_must_not_be_empty(cls, value: list[ToolStep]) -> list[ToolStep]:
        if not value:
            raise ValueError("tool plan must include at least one step.")
        return value


class ToolExecutionResult(BaseModel):
    """Small execution record for diagnostics and tests."""

    tool: str
    status: Literal["ok", "skipped", "failed"]
    summary: str = ""
    output: dict[str, Any] = Field(default_factory=dict)


class PageFitGoal(BaseModel):
    """Resolved page-fit objective."""

    current_page_count: int
    target_page_count: int
    explicit_target: bool = False


class PageFitDiagnostics(BaseModel):
    """Before/after height summary for a page-fit proposal."""

    before_page_count: int
    after_page_count: int
    target_page_count: int
    before_overflow_hwpunit: int = 0
    after_overflow_hwpunit: int = 0
    improved: bool = False
    target_met: bool = False


class PageFitExecutionResult(BaseModel):
    """Service result consumed by API adapters."""

    status: Literal["page_fit_ready", "page_fit_partial", "page_fit_failed"]
    summary: str
    before_payload: dict[str, Any]
    after_payload: dict[str, Any]
    changed_paths: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    diagnostics: PageFitDiagnostics | None = None
    patch: DocumentPatch | None = None
    patch_preview: PatchPreview | None = None
    provider_name: str = "page_fit"
    provider_model: str | None = None
    provider_reason: str | None = None
    render_options: dict[str, Any] | None = None
    tool_results: list[ToolExecutionResult] = Field(default_factory=list)
