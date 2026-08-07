"""Pydantic models for the interactive editor preview contract."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PreviewTextAlign = Literal["left", "center", "right", "justify"]


class PreviewTableCell(BaseModel):
    preview_id: str | None = None
    json_path: str | None = None
    paragraph_id: str | None = None
    text: str
    row_span: int = 1
    col_span: int = 1
    align: PreviewTextAlign = "left"
    header: bool = False
    side_label: str | None = None
    selectable: bool = False
    style_pt: dict[str, Any] = Field(default_factory=dict)
    inline_runs: list["PreviewInlineRun"] = Field(default_factory=list)
    layout_pt: dict[str, Any] = Field(default_factory=dict)
    border: dict[str, Any] = Field(default_factory=dict)
    diagnostics_hwpunit: dict[str, Any] = Field(default_factory=dict)
    paragraphs: list["PreviewTableCellParagraph"] = Field(default_factory=list)
    nested_tables: list["PreviewTable"] = Field(default_factory=list)
    content_items: list["PreviewTableCellContentItem"] = Field(default_factory=list)
    selection_target: dict[str, Any] | None = None


class PreviewTableCellContentItem(BaseModel):
    type: Literal["paragraph", "table"]
    paragraph: "PreviewTableCellParagraph | None" = None
    table: "PreviewTable | None" = None


class PreviewTableCellParagraph(BaseModel):
    preview_id: str | None = None
    json_path: str | None = None
    paragraph_id: str | None = None
    text: str
    role: str | None = None
    align: PreviewTextAlign = "left"
    side_label: str | None = None
    selectable: bool = False
    style_pt: dict[str, Any] = Field(default_factory=dict)
    inline_runs: list["PreviewInlineRun"] = Field(default_factory=list)
    layout_pt: dict[str, Any] = Field(default_factory=dict)
    diagnostics_hwpunit: dict[str, Any] = Field(default_factory=dict)


class PreviewLineOverlay(BaseModel):
    preview_id: str | None = None
    json_path: str | None = None
    paragraph_id: str | None = None
    source_paragraph_id: str | None = None
    id_mapping: dict[str, str] = Field(default_factory=dict)
    side_label: str | None = None
    section_index: int | None = None
    paragraph_index: int | None = None
    cell_context: dict[str, Any] | None = None
    container_kind: str | None = None
    table_role: str | None = None
    line_index: int
    bbox: dict[str, float] = Field(default_factory=dict)
    text_range_utf16: list[int] = Field(default_factory=list)
    text: str = ""


class PreviewTableRow(BaseModel):
    cells: list[PreviewTableCell] = Field(default_factory=list)


class PreviewTable(BaseModel):
    rows: list[PreviewTableRow] = Field(default_factory=list)
    border_color: str = "#7f8a9a"
    header_background: str = "#eef2f7"
    style_pt: dict[str, Any] = Field(default_factory=dict)
    layout_pt: dict[str, Any] = Field(default_factory=dict)


class PreviewAction(BaseModel):
    id: str
    label: str
    target_kind: str
    target_json_path: str | None = None


class PreviewBlock(BaseModel):
    preview_id: str
    json_path: str | None = None
    paragraph_id: str | None = None
    text: str
    role: str
    marker: str | None = None
    side_label: str | None = None
    selectable: bool = True
    style_pt: dict[str, Any] = Field(default_factory=dict)
    inline_runs: list["PreviewInlineRun"] = Field(default_factory=list)
    layout_pt: dict[str, Any] = Field(default_factory=dict)
    diagnostics_hwpunit: dict[str, Any] = Field(default_factory=dict)
    table: PreviewTable | None = None
    actions: list[PreviewAction] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PreviewPage(BaseModel):
    page_id: str = "page-001"
    width_pt: float = 595.276
    height_pt: float = 841.89
    margin_pt: dict[str, float] = Field(
        default_factory=lambda: {
            "top": 80.334,
            "right": 56.693,
            "bottom": 80.334,
            "left": 56.693,
        }
    )
    diagnostics_hwpunit: dict[str, Any] = Field(default_factory=dict)
    render_layer: dict[str, Any] | None = None
    line_overlays: list[PreviewLineOverlay] = Field(default_factory=list)
    blocks: list[PreviewBlock] = Field(default_factory=list)


class PreviewDocument(BaseModel):
    preview_version: str = "editor_preview.v1"
    title: str = ""
    template_id: str
    unit: Literal["pt"] = "pt"
    diagnostic_unit: Literal["hwpunit"] = "hwpunit"
    pages: list[PreviewPage] = Field(default_factory=list)
    source: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class PreviewInlineRun(BaseModel):
    text: str
    kind: Literal["text", "image"] = "text"
    style_pt: dict[str, Any] = Field(default_factory=dict)
    image: dict[str, Any] | None = None
