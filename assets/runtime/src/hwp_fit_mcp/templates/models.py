"""Template catalog and validation models for placeholder-first HWPX extraction."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

ContainerType = Literal["body_paragraph", "table_cell"]
RepeatTarget = Literal["body_paragraph", "table_cell", "table_row"]
TemplateValidationSeverity = Literal["error", "warning"]
PaginationDirectiveAction = Literal["page_break_before"]
PaginationDirectiveTargetKind = Literal["paragraph", "table_host_paragraph"]
PageNumberDisplayOn = Literal["all_pages"]
PageNumberPosition = Literal["bottom_center"]


class TemplateManifest(BaseModel):
    """Small manifest stored next to the extracted template catalog."""

    template_id: str
    template_name: str
    schema_version: str
    source_filename: str
    source_hwpx_path: str
    generated_at: str
    field_count: int = 0
    occurrence_count: int = 0
    default_table_style_source: str | None = None
    postprocess: dict[str, Any] = Field(default_factory=dict)
    catalog_visibility: Literal["user", "service"] = "user"
    owner_service: str | None = None

    @model_validator(mode="after")
    def _require_service_owner(self) -> TemplateManifest:
        if self.catalog_visibility == "service" and not (self.owner_service or "").strip():
            raise ValueError("service templates require owner_service")
        return self


class TemplateFieldSchema(BaseModel):
    """LLM-facing schema entry for a single scalar or item field."""

    key: str
    label: str
    description: str | None = None
    type: str = "string"
    required: bool = True
    writer: Literal["ai", "user"] = "ai"
    grounding_required: bool = True
    examples: list[str] = Field(default_factory=list)
    occurrence_count: int = 0


class TableCellContext(BaseModel):
    """Location metadata for placeholders found inside table cells."""

    table_id: str
    table_index: int
    row: int
    col: int
    row_span: int = 1
    col_span: int = 1
    name: str | None = None
    table_width_hwpunit: int = 0
    table_height_hwpunit: int = 0
    table_border_fill_id_ref: str | None = None
    table_cell_spacing_hwpunit: int = 0
    table_margin_hwpunit: dict[str, int] = Field(default_factory=dict)
    cell_border_fill_id_ref: str | None = None
    cell_has_margin: bool | None = None
    cell_margin_hwpunit: dict[str, int] = Field(default_factory=dict)
    cell_text_direction: str | None = None
    cell_line_wrap: str | None = None
    cell_vertical_align: str | None = None
    width_hwpunit: int = 0
    height_hwpunit: int = 0
    treat_as_char: bool | None = None
    affect_lspacing: bool | None = None
    flow_with_text: bool | None = None
    allow_overlap: bool | None = None
    hold_anchor_and_so: bool | None = None
    vert_rel_to: str | None = None
    horz_rel_to: str | None = None
    vert_align: str | None = None
    horz_align: str | None = None
    effective_align: str | None = None
    vert_offset_hwpunit: int | None = None
    horz_offset_hwpunit: int | None = None
    text_wrap: str | None = None
    text_flow: str | None = None
    host_para_pr_id_ref: str | None = None
    host_para_align: str | None = None


class TemplateRepeatBlockSchema(BaseModel):
    """Repeatable paragraph block derived from one or more template paragraphs."""

    block_id: str
    label: str
    description: str | None = None
    example_count: int | None = None
    parent_block_id: str | None = None
    scope_path: str
    item_schema: list[TemplateFieldSchema] = Field(default_factory=list)
    anchor_occurrence_ids: list[str] = Field(default_factory=list)
    render_policy: dict[str, Any] = Field(default_factory=dict)
    start_section_index: int
    start_paragraph_index: int
    end_paragraph_index: int
    repeat_target: RepeatTarget = "body_paragraph"
    container_type: ContainerType = "body_paragraph"
    table_context: TableCellContext | None = None
    heading_context: str | None = None
    clone_source_paragraph_ids: list[str] = Field(default_factory=list)
    paragraph_scope_paths: list[str] = Field(default_factory=list)
    marker_scope_paths: list[str] = Field(default_factory=list)
    heading_scope_paths: list[str] = Field(default_factory=list)
    row_scope_paths: list[str] = Field(default_factory=list)
    cell_scope_paths: list[str] = Field(default_factory=list)
    row_anchor_scope_paths: list[str] = Field(default_factory=list)


class TemplatePaginationDirective(BaseModel):
    """One pagination instruction extracted from template control paragraphs."""

    directive_id: str
    scope_path: str
    action: PaginationDirectiveAction = "page_break_before"
    target_kind: PaginationDirectiveTargetKind
    repeat_block_id: str | None = None


class TemplateHeaderPolicy(BaseModel):
    """Template-level header visibility rules."""

    first_page_only: bool = False
    odd_only: bool = False


class TemplatePageNumberPolicy(BaseModel):
    """Template-level page number rendering rules."""

    min_total_pages: int = 1
    display_on: PageNumberDisplayOn = "all_pages"
    position: PageNumberPosition = "bottom_center"


class TemplateContentSchema(BaseModel):
    """Lightweight content schema for LLM prompt assembly."""

    template_id: str
    template_name: str
    source_hwpx_path: str
    description: str | None = None
    header_policy: TemplateHeaderPolicy | None = None
    page_number_policy: TemplatePageNumberPolicy | None = None
    fields: list[TemplateFieldSchema] = Field(default_factory=list)
    repeat_blocks: list[TemplateRepeatBlockSchema] = Field(default_factory=list)
    pagination_directives: list[TemplatePaginationDirective] = Field(default_factory=list)


class ResolvedPlaceholderStyle(BaseModel):
    """Predictor-friendly style values resolved from HWPX style refs."""

    font_faces: list[str] = Field(default_factory=list)
    font_face: str | None = None
    font_size_pt: float | None = None
    spacing: int | None = None
    ratio: int | None = None
    rel_sz: int | None = None
    bold: bool = False
    italic: bool = False
    text_color: str | None = None
    alignment: str | None = None
    line_spacing_type: str | None = None
    line_spacing_value: int | None = None
    margin_left_hwpunit: int | None = None
    margin_right_hwpunit: int | None = None
    indentation_hwpunit: int | None = None
    spacing_before_hwpunit: int | None = None
    spacing_after_hwpunit: int | None = None
    border_fill_id_ref: str | None = None
    char_pr_id_ref: str | None = None
    para_pr_id_ref: str | None = None
    style_id_ref: str | None = None


class PlaceholderOccurrence(BaseModel):
    """One concrete placeholder location found in the template HWPX."""

    occurrence_id: str
    raw_token: str
    raw_label: str
    field_name: str
    description: str | None = None
    normalized_field_key: str
    section_index: int
    paragraph_index: int
    paragraph_id: str | None = None
    scope_path: str
    container_type: ContainerType
    prefix_text: str = ""
    suffix_text: str = ""
    paragraph_role: str | None = None
    bullet_kind: str | None = None
    bullet_text: str | None = None
    heading_context: str | None = None
    repeatable: bool = False
    repeat_root_label: str | None = None
    repeat_root_key: str | None = None
    repeat_block_id: str | None = None
    shared_key: str | None = None
    clone_source_paragraph_id: str | None = None
    table_context: TableCellContext | None = None
    char_pr_id_ref: str | None = None
    para_pr_id_ref: str | None = None
    style_id_ref: str | None = None
    resolved_style: ResolvedPlaceholderStyle = Field(default_factory=ResolvedPlaceholderStyle)


class TemplateFieldStyleProfile(BaseModel):
    """Aggregated style metadata for one logical placeholder field."""

    key: str
    label: str
    scope_path: str | None = None
    block_id: str | None = None
    repeatable: bool = False
    occurrence_count: int = 0
    char_pr_id_refs: list[str] = Field(default_factory=list)
    para_pr_id_refs: list[str] = Field(default_factory=list)
    style_id_refs: list[str] = Field(default_factory=list)
    font_faces: list[str] = Field(default_factory=list)
    font_size_pt: list[float] = Field(default_factory=list)
    spacing: list[int] = Field(default_factory=list)
    ratio: list[int] = Field(default_factory=list)
    rel_sz: list[int] = Field(default_factory=list)
    bold: bool = False
    italic: bool = False
    text_color: list[str] = Field(default_factory=list)
    alignment: list[str] = Field(default_factory=list)
    line_spacing_type: list[str] = Field(default_factory=list)
    line_spacing_value: list[int] = Field(default_factory=list)
    margin_left_hwpunit: list[int] = Field(default_factory=list)
    margin_right_hwpunit: list[int] = Field(default_factory=list)
    indentation_hwpunit: list[int] = Field(default_factory=list)
    spacing_before_hwpunit: list[int] = Field(default_factory=list)
    spacing_after_hwpunit: list[int] = Field(default_factory=list)
    border_fill_id_ref: list[str] = Field(default_factory=list)
    style_summary: dict[str, Any] = Field(default_factory=dict)
    occurrences: list[PlaceholderOccurrence] = Field(default_factory=list)


class TemplatePageLayout(BaseModel):
    """Page geometry extracted from the template HWPX in HWPUNIT."""

    measurement_unit: Literal["HWPUNIT"] = "HWPUNIT"
    section_index: int = 0
    section_property_index: int = 0
    paper_width_hwpunit: int
    paper_height_hwpunit: int
    landscape: str | None = None
    gutter_type: str | None = None
    margin_hwpunit: dict[str, int] = Field(default_factory=dict)
    body_width_hwpunit: int = 0
    body_height_hwpunit: int = 0


class TemplateStyleProfile(BaseModel):
    """Predictor-facing style profile extracted from placeholder styles."""

    template_id: str
    template_name: str
    source_hwpx_path: str
    page_layout: TemplatePageLayout | None = None
    section_page_layouts: list[TemplatePageLayout] = Field(default_factory=list)
    fields: list[TemplateFieldStyleProfile] = Field(default_factory=list)


class TemplateCatalog(BaseModel):
    """Bundle returned by the template extractor."""

    source_hwpx_path: str
    manifest: TemplateManifest
    content_schema: TemplateContentSchema
    style_profile: TemplateStyleProfile


class TemplateValidationIssue(BaseModel):
    """One structural or syntax issue found while validating a template."""

    severity: TemplateValidationSeverity
    code: str
    message: str
    part_name: str | None = None
    scope_path: str | None = None
    section_index: int | None = None
    paragraph_index: int | None = None


class TemplateValidationReport(BaseModel):
    """Structured integrity report for an uploaded HWPX template."""

    source_hwpx_path: str
    is_valid: bool
    error_count: int = 0
    warning_count: int = 0
    issues: list[TemplateValidationIssue] = Field(default_factory=list)
    checked_parts: list[str] = Field(default_factory=list)
