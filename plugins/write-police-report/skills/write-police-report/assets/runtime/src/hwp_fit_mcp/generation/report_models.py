"""Structured LLM draft contracts for report generation."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hwp_fit_mcp.templates.identity import GENERAL_REPORT_TEMPLATE_ID
from hwp_fit_mcp.text.section_annotations import section_heading_has_role_annotation

_FENCED_BLOCK_PATTERN = re.compile(r"```")
_PIPE_TABLE_ROW_PATTERN = re.compile(r"^\s*\|.+\|\s*$", re.MULTILINE)
_STRUCTURAL_MARKER_PATTERN = re.compile(r"^\s*(?:□|◦|▸|※|\*\s+|-\s+)")
_JSON_RESIDUE_PATTERN = re.compile(r"[{}]|\]\s*,\s*\[|\]\s*,\s*\{|\}\s*,\s*\{")
_SPACED_MIDDLE_DOT_PATTERN = re.compile(r"\s+·\s+")


class ReportDraftValidationError(ValueError):
    """Raised when a report draft contains legacy markdown-shaped content."""


class _NoLegacyMarkdownModel(BaseModel):
    """Base model that rejects markdown table/fence syntax in string fields."""

    model_config = ConfigDict(extra="forbid")

    @field_validator("*", mode="before", check_fields=False)
    @classmethod
    def _reject_legacy_markdown_strings(cls, value: object) -> object:
        if isinstance(value, str):
            _validate_no_legacy_markdown(value)
            _validate_no_json_residue(value)
        return value


class ReportTableCell(_NoLegacyMarkdownModel):
    """Structured table cell content emitted by the LLM draft layer."""

    text: str = ""
    lines: list[str] = Field(default_factory=list)
    bullet_items: list[str] = Field(default_factory=list)
    align: Literal["left", "center", "right"] | None = None

    @model_validator(mode="after")
    def _validate_cell_content(self) -> ReportTableCell:
        if not self.text.strip() and not self.lines and not self.bullet_items:
            return self
        for value in [self.text, *self.lines, *self.bullet_items]:
            _validate_no_legacy_markdown(value)
        return self


ReportTableRow = Annotated[list[ReportTableCell], Field(min_length=1)]


class ReportTable(_NoLegacyMarkdownModel):
    """Rectangular table draft that can be lowered to a TableSpec payload."""

    table_id: str
    headers: list[ReportTableCell] = Field(min_length=1)
    rows: list[ReportTableRow] = Field(min_length=1)
    header_row_count: int = 1
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    orientation: Literal["horizontal", "vertical"] = "horizontal"

    @model_validator(mode="after")
    def _validate_table_shape(self) -> ReportTable:
        if not self.table_id.strip():
            raise ValueError("table_id must not be empty.")
        if not self.headers:
            raise ValueError("headers must contain at least one cell.")
        if self.orientation == "horizontal":
            _validate_horizontal_table_shape(self.headers, self.rows)
        else:
            _validate_vertical_table_shape(self.headers, self.rows)
        if not any(_report_table_cell_has_content(cell) for row in self.rows for cell in row):
            raise ValueError("ReportTable rows must contain at least one non-empty body cell.")
        if self.header_row_count < 0:
            raise ValueError("header_row_count must be zero or positive.")
        if self.header_row_count > len(self.rows) + 1:
            raise ValueError("header_row_count cannot exceed the total table row count.")
        return self


def _report_table_cell_has_content(cell: ReportTableCell) -> bool:
    if cell.text.strip():
        return True
    if any(line.strip() for line in cell.lines):
        return True
    return any(item.strip() for item in cell.bullet_items)


def _validate_horizontal_table_shape(
    headers: list[ReportTableCell],
    rows: list[ReportTableRow],
) -> None:
    column_count = len(headers)
    for row_index, row in enumerate(rows):
        if len(row) != column_count:
            raise ValueError(
                "ReportTable rows must be rectangular; "
                f"headers have {column_count} column(s) but row {row_index} has {len(row)}."
            )


def _validate_vertical_table_shape(
    headers: list[ReportTableCell],
    rows: list[ReportTableRow],
) -> None:
    column_count = len(headers)
    can_transpose_horizontal_source = all(len(row) == column_count for row in rows)
    if can_transpose_horizontal_source:
        return
    can_use_native_vertical_source = len(rows) == column_count and len(
        {len(row) for row in rows}
    ) == 1
    if can_use_native_vertical_source:
        return
    row_shapes = ", ".join(
        f"row {row_index} has {len(row)}"
        for row_index, row in enumerate(rows)
    )
    raise ValueError(
        "ReportTable vertical rows must be either transposable or native-vertical; "
        f"headers have {column_count} column(s), {row_shapes}."
    )


class GeneralReportLowerItem(_NoLegacyMarkdownModel):
    """Lower-level bullet content for a general report."""

    text: str
    notes: list[str] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)
    tables: list[ReportTable] = Field(default_factory=list)

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("lower item text must not be empty.")
        _validate_no_structural_marker(value)
        return value

    @field_validator("notes", "footnotes")
    @classmethod
    def _validate_string_list(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            stripped = value.strip()
            if not stripped:
                continue
            _validate_no_structural_marker(stripped)
            normalized.append(stripped)
        return normalized

class GeneralReportUpperItem(_NoLegacyMarkdownModel):
    """Upper-level bullet content for a general report."""

    summary_label: str | None = Field(
        default=None,
        description="Short parenthetical label such as 업무혁신 or 통합체계.",
    )
    text: str
    lower_items: list[GeneralReportLowerItem] = Field(
        default_factory=list,
        description=(
            "Optional supporting paragraphs. Leave empty when the upper item is sufficient."
        ),
    )
    list_items: list[str] = Field(
        default_factory=list,
        description=(
            "Prefer only for same-level details that need a separate multi-line list."
        ),
    )
    notes: list[str] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)
    tables: list[ReportTable] = Field(default_factory=list)

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("upper item text must not be empty.")
        _validate_no_structural_marker(value)
        return value

    @field_validator("summary_label")
    @classmethod
    def _normalize_summary_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        return normalized.strip("()（）")

    @field_validator("list_items", "notes", "footnotes")
    @classmethod
    def _validate_string_list(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            stripped = value.strip()
            if not stripped:
                continue
            _validate_no_structural_marker(stripped)
            normalized.append(stripped)
        return normalized

    @model_validator(mode="after")
    def _demote_single_list_item(self) -> GeneralReportUpperItem:
        if len(self.list_items) != 1:
            return self
        single_item = self.list_items[0]
        split_items = _split_inline_single_list_item(single_item)
        if len(split_items) >= 2:
            self.list_items = split_items
            return self
        if single_item and single_item not in {item.text for item in self.lower_items}:
            self.lower_items.append(GeneralReportLowerItem(text=single_item))
        self.list_items = []
        return self


class GeneralReportSection(_NoLegacyMarkdownModel):
    """One headline section in a general report."""

    heading: str
    upper_items: list[GeneralReportUpperItem]

    @model_validator(mode="after")
    def _validate_section(self) -> GeneralReportSection:
        self.heading = self.heading.strip()
        if not self.heading:
            raise ValueError("section heading must not be empty.")
        _validate_no_structural_marker(self.heading)
        _validate_no_section_role_annotation(self.heading)
        if not self.upper_items:
            raise ValueError("section upper_items must not be empty.")
        return self


class GeneralReportEvidenceCitation(_NoLegacyMarkdownModel):
    """Internal evidence trace emitted by the section writer."""

    chunk_index: int = Field(ge=1)
    used_for: str

    @model_validator(mode="after")
    def _validate_citation(self) -> GeneralReportEvidenceCitation:
        self.used_for = self.used_for.strip()
        if not self.used_for:
            raise ValueError("citation used_for must not be empty.")
        _validate_no_structural_marker(self.used_for)
        return self


class GeneralReportOutlineSectionPlan(_NoLegacyMarkdownModel):
    """Plan for one section before body drafting."""

    heading: str
    objective: str
    evidence_summary: str = ""
    retrieval_queries: list[str] = Field(
        default_factory=list,
        description="Short search queries used to route source evidence to this section.",
    )
    must_cover: list[str] = Field(
        default_factory=list,
        description="Key points that should be checked when routing section evidence.",
    )

    @model_validator(mode="after")
    def _validate_plan(self) -> GeneralReportOutlineSectionPlan:
        self.heading = self.heading.strip()
        self.objective = self.objective.strip()
        self.evidence_summary = self.evidence_summary.strip()
        if not self.heading:
            raise ValueError("section plan heading must not be empty.")
        if not self.objective:
            raise ValueError("section plan objective must not be empty.")
        _validate_no_structural_marker(self.heading)
        _validate_no_section_role_annotation(self.heading)
        _validate_no_structural_marker(self.objective)
        if self.evidence_summary:
            _validate_no_structural_marker(self.evidence_summary)
        self.retrieval_queries = _normalize_plain_string_list(self.retrieval_queries)
        self.must_cover = _normalize_plain_string_list(self.must_cover)
        return self


class GeneralReportOutline(_NoLegacyMarkdownModel):
    """Short outline used to split general-report generation into sections."""

    template_id: Literal["general-report", "일반보고"] = GENERAL_REPORT_TEMPLATE_ID
    title: str
    department_name: str | None = None
    written_date: str | None = None
    sections: list[GeneralReportOutlineSectionPlan] = Field(min_length=2, max_length=5)

    @model_validator(mode="after")
    def _validate_outline(self) -> GeneralReportOutline:
        self.title = self.title.strip()
        if self.department_name is not None:
            self.department_name = self.department_name.strip() or None
        if self.written_date is not None:
            self.written_date = self.written_date.strip() or None
        if not self.title:
            raise ValueError("outline title must not be empty.")
        _validate_no_structural_marker(self.title)
        return self


class GeneralReportSectionDraft(_NoLegacyMarkdownModel):
    """Structured response for exactly one general-report section."""

    section: GeneralReportSection
    citations: list[GeneralReportEvidenceCitation]
    unsupported_claims: list[str]

    @model_validator(mode="after")
    def _validate_evidence_notes(self) -> GeneralReportSectionDraft:
        self.unsupported_claims = _normalize_plain_string_list(self.unsupported_claims)
        return self


class GeneralReportCompactUpperItem(_NoLegacyMarkdownModel):
    """Minimal upper-level content for length-limit recovery."""

    summary_label: str | None = None
    text: str

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("compact upper item text must not be empty.")
        _validate_no_structural_marker(value)
        return value

    @field_validator("summary_label")
    @classmethod
    def _normalize_summary_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        return normalized.strip("()（）")

    def to_upper_item(self) -> GeneralReportUpperItem:
        return GeneralReportUpperItem(
            summary_label=self.summary_label,
            text=self.text,
        )


class GeneralReportCompactSection(_NoLegacyMarkdownModel):
    """Minimal section content used only for compact retry."""

    heading: str
    upper_items: list[GeneralReportCompactUpperItem] = Field(min_length=1, max_length=1)

    @model_validator(mode="after")
    def _validate_section(self) -> GeneralReportCompactSection:
        self.heading = self.heading.strip()
        if not self.heading:
            raise ValueError("compact section heading must not be empty.")
        _validate_no_structural_marker(self.heading)
        _validate_no_section_role_annotation(self.heading)
        return self

    def to_section(self) -> GeneralReportSection:
        return GeneralReportSection(
            heading=self.heading,
            upper_items=[item.to_upper_item() for item in self.upper_items],
        )


class GeneralReportCompactSectionDraft(_NoLegacyMarkdownModel):
    """Smaller structured response used only after section length-limit failures."""

    section: GeneralReportCompactSection
    citations: list[GeneralReportEvidenceCitation]
    unsupported_claims: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_evidence_notes(self) -> GeneralReportCompactSectionDraft:
        self.unsupported_claims = _normalize_plain_string_list(self.unsupported_claims)
        return self

    def to_section_draft(self) -> GeneralReportSectionDraft:
        return GeneralReportSectionDraft(
            section=self.section.to_section(),
            citations=self.citations,
            unsupported_claims=self.unsupported_claims,
        )


class GeneralReportAppendix(_NoLegacyMarkdownModel):
    """Structured appendix content for the general report template."""

    title: str
    sections: list[GeneralReportSection] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_appendix_shape(self) -> GeneralReportAppendix:
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("appendix title must not be empty.")
        _validate_no_structural_marker(self.title)
        return self


class GeneralReportDraft(_NoLegacyMarkdownModel):
    """Structured JSON-first draft for the general report template."""

    template_id: Literal["general-report", "일반보고"] = GENERAL_REPORT_TEMPLATE_ID
    title: str
    department_name: str | None = None
    written_date: str | None = None
    sections: list[GeneralReportSection]
    appendices: list[GeneralReportAppendix] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_general_report_shape(self) -> GeneralReportDraft:
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("title must not be empty.")
        _validate_no_structural_marker(self.title)
        if not self.sections:
            raise ValueError("sections must not be empty.")
        return self


def _validate_no_legacy_markdown(value: str) -> None:
    if _FENCED_BLOCK_PATTERN.search(value):
        raise ReportDraftValidationError("Legacy markdown fenced blocks are not allowed.")
    if _PIPE_TABLE_ROW_PATTERN.search(value):
        raise ReportDraftValidationError("Legacy markdown pipe tables are not allowed.")


def _validate_no_json_residue(value: str) -> None:
    if _JSON_RESIDUE_PATTERN.search(value):
        raise ReportDraftValidationError("JSON structural residue is not allowed in text values.")


def _validate_no_structural_marker(value: str) -> None:
    _validate_no_legacy_markdown(value)
    _validate_no_json_residue(value)
    if _STRUCTURAL_MARKER_PATTERN.search(value):
        raise ReportDraftValidationError("Legacy markdown bullet markers are not allowed.")


def _validate_no_section_role_annotation(value: str) -> None:
    if section_heading_has_role_annotation(value):
        raise ReportDraftValidationError(
            "Section role annotations are not allowed in section headings."
        )


def _split_inline_single_list_item(value: str) -> list[str]:
    normalized = " ".join(value.split())
    if "▵" in normalized:
        raw_parts = normalized.split("▵")
    elif len(_SPACED_MIDDLE_DOT_PATTERN.findall(normalized)) >= 2:
        raw_parts = _SPACED_MIDDLE_DOT_PATTERN.split(normalized)
    else:
        return []

    items: list[str] = []
    for raw_part in raw_parts:
        item = raw_part.strip(" ,·▵")
        if not item or item in items:
            continue
        _validate_no_structural_marker(item)
        items.append(item)
    return items


def _normalize_plain_string_list(values: list[str]) -> list[str]:
    normalized: list[str] = []
    for value in values:
        stripped = value.strip()
        if not stripped:
            continue
        _validate_no_structural_marker(stripped)
        normalized.append(stripped)
    return normalized
