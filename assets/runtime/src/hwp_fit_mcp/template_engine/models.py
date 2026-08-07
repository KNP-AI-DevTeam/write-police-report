"""Internal models for template assembly."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from hwp_fit_mcp.domain import DocumentIR
from hwp_fit_mcp.templates.models import (
    ContainerType,
    PaginationDirectiveAction,
    PaginationDirectiveTargetKind,
    RepeatTarget,
    TableCellContext,
    TemplateHeaderPolicy,
    TemplatePageNumberPolicy,
)

_SUPPORTED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
_HEX_COLOR_PATTERN = re.compile(r"^#?[0-9A-Fa-f]{6}$")
DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR = "#4962A0"


class ImageFieldValue(BaseModel):
    """Validated image payload accepted by template assembly."""

    path: str
    type: Literal["image"] | None = None
    fit: Literal["contain"] | None = "contain"

    @model_validator(mode="after")
    def _validate_payload(self) -> ImageFieldValue:
        resolved_path = Path(self.path).expanduser().resolve()
        if resolved_path.suffix.lower() not in _SUPPORTED_IMAGE_SUFFIXES:
            raise ValueError("Image payload path must point to a local PNG or JPEG file.")
        if not resolved_path.exists():
            raise ValueError(f"Image payload path does not exist: {resolved_path}")
        if not resolved_path.is_file():
            raise ValueError(f"Image payload path is not a file: {resolved_path}")
        return self

    @property
    def resolved_path(self) -> Path:
        return Path(self.path).expanduser().resolve()


class AssemblyOccurrence(BaseModel):
    """One concrete placeholder location used during assembly."""

    occurrence_id: str
    raw_token: str
    field_key: str
    field_label: str
    section_index: int
    paragraph_index: int
    paragraph_id: str | None = None
    scope_path: str
    container_type: ContainerType
    table_context: TableCellContext | None = None
    prefix_text: str = ""
    suffix_text: str = ""
    paragraph_role: str | None = None
    bullet_kind: str | None = None
    bullet_text: str | None = None


class ScopedFieldRef(BaseModel):
    """One scalar or repeat item field scoped to a concrete template region."""

    key: str
    label: str
    scope_path: str | None = None
    block_id: str | None = None
    repeatable: bool = False
    occurrences: list[AssemblyOccurrence] = Field(default_factory=list)


class RepeatBlockSpec(BaseModel):
    """Runtime assembly contract for one repeat block."""

    block_id: str
    label: str
    parent_block_id: str | None = None
    scope_path: str
    start_section_index: int
    start_paragraph_index: int
    end_paragraph_index: int
    repeat_target: RepeatTarget = "body_paragraph"
    container_type: ContainerType
    table_context: TableCellContext | None = None
    heading_context: str | None = None
    clone_source_paragraph_ids: list[str] = Field(default_factory=list)
    paragraph_scope_paths: list[str] = Field(default_factory=list)
    marker_scope_paths: list[str] = Field(default_factory=list)
    heading_scope_paths: list[str] = Field(default_factory=list)
    row_scope_paths: list[str] = Field(default_factory=list)
    cell_scope_paths: list[str] = Field(default_factory=list)
    row_anchor_scope_paths: list[str] = Field(default_factory=list)
    render_policy: dict[str, Any] = Field(default_factory=dict)


class AssemblyBlock(BaseModel):
    """Repeat block plus its item fields."""

    spec: RepeatBlockSpec
    item_fields: list[ScopedFieldRef] = Field(default_factory=list)


class PaginationDirectiveSpec(BaseModel):
    """Runtime pagination directive resolved from template metadata."""

    directive_id: str
    scope_path: str
    action: PaginationDirectiveAction = "page_break_before"
    target_kind: PaginationDirectiveTargetKind
    repeat_block_id: str | None = None


class TemplateAssemblyPlan(BaseModel):
    """Fully resolved assembly plan derived from a template catalog."""

    template_id: str
    template_name: str
    header_policy: TemplateHeaderPolicy | None = None
    page_number_policy: TemplatePageNumberPolicy | None = None
    scalar_fields: list[ScopedFieldRef] = Field(default_factory=list)
    repeat_blocks: list[AssemblyBlock] = Field(default_factory=list)
    pagination_directives: list[PaginationDirectiveSpec] = Field(default_factory=list)


class TemplateRenderOptions(BaseModel):
    """Optional runtime overrides layered on top of render config defaults."""

    shrink_parenthetical_text: bool = True
    parenthetical_font_delta_pt: float = 2.0
    leading_parenthetical_enabled: bool = True
    leading_parenthetical_bold: bool = True
    leading_parenthetical_text_color: str | None = DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR
    auto_hanging_indent: bool = True
    hanging_indent_include_bullets: bool = True
    hanging_indent_include_footnotes: bool = True
    footnote_marker_style: Literal["stars", "arabic_paren"] = "stars"
    inline_footnote_marker_superscript: bool = True
    auto_spacing_line_reduction: bool = True
    auto_spacing_step: int = 1
    auto_spacing_target_line_delta: int = 1
    max_negative_spacing: int = -10
    layout_backend: Literal["heuristic", "rhwp_layer"] = "rhwp_layer"
    render_layer_backend: Literal["disabled", "rhwp_layer"] = "rhwp_layer"
    markdown_table_column_width_policy: Literal["measured_text_width", "equal_split"] = (
        "measured_text_width"
    )
    markdown_table_treat_as_char: bool = True
    repeat_markdown_table_insert_before_footnotes: bool = True
    repeat_markdown_table_column_width_policy: Literal["measured_text_width", "equal_split"] = (
        "measured_text_width"
    )
    repeat_markdown_table_treat_as_char: bool = True
    repeat_markdown_table_width_mode: Literal["prototype", "previous_bullet_indent"] = (
        "previous_bullet_indent"
    )
    repeat_markdown_table_width_fallback: Literal["prototype"] = "prototype"
    repeat_markdown_table_page_width_basis: Literal["page_minus_side_margins"] = (
        "page_minus_side_margins"
    )
    include_header_table: bool = True

    @field_validator("leading_parenthetical_text_color")
    @classmethod
    def _normalize_leading_parenthetical_text_color(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized or normalized.lower() == "none":
            return None
        if _HEX_COLOR_PATTERN.fullmatch(normalized) is None:
            raise ValueError(
                "leading_parenthetical_text_color must be a hex RGB string like "
                "'#4962A0' or 'none'."
            )
        if not normalized.startswith("#"):
            normalized = f"#{normalized}"
        return normalized.upper()

    @field_validator("auto_spacing_step", "auto_spacing_target_line_delta")
    @classmethod
    def _validate_positive_render_option_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Render option values must be positive integers.")
        return value

    @field_validator("max_negative_spacing")
    @classmethod
    def _validate_max_negative_spacing(cls, value: int) -> int:
        if not -30 <= value <= 0:
            raise ValueError("max_negative_spacing must be between -30 and 0.")
        return value


class AssembledDocumentArtifact(BaseModel):
    """Output produced by the template assembly engine."""

    template_id: str
    template_name: str
    template_dir: str
    output_hwpx_path: str
    assembled_field_count: int = 0
    rendered_repeat_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    document_ir: DocumentIR
    assembly_plan: TemplateAssemblyPlan
    diagnostics: dict[str, Any] = Field(default_factory=dict)
