"""Adapters from JSON-first general report drafts to assembly payloads."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from hwp_fit_mcp.generation.report_models import (
    GeneralReportDraft,
    GeneralReportLowerItem,
    GeneralReportUpperItem,
    ReportTable,
    ReportTableCell,
)
from hwp_fit_mcp.template_engine.date_normalizer import normalize_dates_in_text
from hwp_fit_mcp.template_engine.general_report_markdown import (
    parse_general_report_markdown_payload,
)


def validate_general_report_draft(
    payload: GeneralReportDraft | Mapping[str, Any],
) -> GeneralReportDraft:
    """Validate a raw payload as a JSON-first general report draft."""

    if isinstance(payload, GeneralReportDraft):
        return payload
    return GeneralReportDraft.model_validate(payload)


def general_report_draft_to_payload(
    draft: GeneralReportDraft,
    *,
    reference_date: date | datetime | None = None,
) -> dict[str, Any]:
    """Convert a structured draft into the existing general-report assembly payload."""

    validated = validate_general_report_draft(draft)
    headline_items = [_section_to_headline_payload(section) for section in validated.sections]
    payload: dict[str, Any] = {
        "보고서_제목": validated.title,
        "부서명": validated.department_name or "부서명",
        "작성일자": (
            normalize_dates_in_text(validated.written_date, reference_date=reference_date)
            if validated.written_date
            else "작성일자"
        ),
        "본문": [{"헤드라인목록": headline_items}],
    }
    if validated.appendices:
        payload["붙임목록"] = [
            {
                "붙임명": appendix.title,
                "헤드라인목록": [
                    _section_to_headline_payload(section)
                    for section in appendix.sections
                ],
            }
            for appendix in validated.appendices
        ]
    return _normalize_general_report_payload_dates(payload, reference_date=reference_date)


def general_report_markdown_to_draft(
    markdown: str,
    *,
    scalar_overrides: Mapping[str, str] | None = None,
    max_table_body_rows: int | None = 6,
) -> tuple[GeneralReportDraft, list[str]]:
    """Parse generated Markdown and validate it as a GeneralReportDraft."""

    payload, warnings = parse_general_report_markdown_payload(
        markdown,
        scalar_overrides=scalar_overrides,
        max_table_body_rows=max_table_body_rows,
    )
    return _general_report_payload_to_draft(payload), warnings


def _general_report_payload_to_draft(payload: Mapping[str, Any]) -> GeneralReportDraft:
    body = payload.get("본문")
    headline_items: list[Mapping[str, Any]] = []
    if isinstance(body, list) and body:
        first_body = body[0]
        if isinstance(first_body, Mapping):
            raw_headlines = first_body.get("헤드라인목록")
            if isinstance(raw_headlines, list):
                headline_items = [
                    item for item in raw_headlines if isinstance(item, Mapping)
                ]
    draft_payload = {
        "title": str(payload.get("보고서_제목") or "").strip(),
        "department_name": _optional_payload_text(payload.get("부서명")),
        "written_date": _optional_payload_text(payload.get("작성일자")),
        "sections": [_headline_payload_to_section(item) for item in headline_items],
        "appendices": _appendix_payloads_to_draft(payload.get("붙임목록")),
    }
    return GeneralReportDraft.model_validate(draft_payload)


def _section_to_headline_payload(section) -> dict[str, Any]:
    return {
        "헤드라인": section.heading,
        "상위항목목록": [_upper_item_to_payload(item) for item in section.upper_items],
    }


def _appendix_payloads_to_draft(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    appendices: list[dict[str, Any]] = []
    for appendix in value:
        if not isinstance(appendix, Mapping):
            continue
        raw_headlines = appendix.get("헤드라인목록")
        if not isinstance(raw_headlines, list):
            continue
        sections = [
            _headline_payload_to_section(item)
            for item in raw_headlines
            if isinstance(item, Mapping)
        ]
        if not sections:
            continue
        appendices.append(
            {
                "title": str(appendix.get("붙임명") or "").strip(),
                "sections": sections,
            }
        )
    return appendices


def _headline_payload_to_section(item: Mapping[str, Any]) -> dict[str, Any]:
    upper_items = item.get("상위항목목록")
    return {
        "heading": str(item.get("헤드라인") or "").strip(),
        "upper_items": [
            _upper_payload_to_item(upper_item)
            for upper_item in (upper_items if isinstance(upper_items, list) else [])
            if isinstance(upper_item, Mapping)
            and str(upper_item.get("상위항목") or "").strip()
        ],
    }


def _upper_payload_to_item(item: Mapping[str, Any]) -> dict[str, Any]:
    summary_label, text = _split_summary_label(str(item.get("상위항목") or ""))
    lower_items = item.get("하위항목목록")
    list_blocks = item.get("리스트블록")
    return {
        "summary_label": summary_label,
        "text": text,
        "lower_items": [
            _lower_payload_to_item(lower_item)
            for lower_item in (lower_items if isinstance(lower_items, list) else [])
            if isinstance(lower_item, Mapping)
            and str(lower_item.get("하위항목") or "").strip()
        ],
        "list_items": _list_items_from_payload(list_blocks),
        "notes": _string_list(item.get("상위_부가설명")),
        "footnotes": _string_list(item.get("상위_각주")),
        "tables": _report_tables_from_payload(item.get("tables")),
    }


def _lower_payload_to_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "text": str(item.get("하위항목") or "").strip(),
        "notes": _string_list(item.get("하위_부가설명")),
        "footnotes": _string_list(item.get("하위_각주")),
        "tables": _report_tables_from_payload(item.get("tables")),
    }


def _list_items_from_payload(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for block in value:
        if not isinstance(block, Mapping):
            continue
        raw_items = block.get("리스트항목목록")
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if isinstance(item, Mapping):
                text = str(item.get("리스트항목") or "").strip()
                if text:
                    items.append(text)
    return items


def _report_tables_from_payload(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    tables: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            continue
        rows = item.get("rows")
        if not isinstance(rows, list) or len(rows) < 2:
            continue
        header_cells = rows[0]
        body_rows = rows[1:]
        if not isinstance(header_cells, list) or not all(
            isinstance(row, list) for row in body_rows
        ):
            continue
        column_count = len(header_cells)
        if column_count <= 0:
            continue
        tables.append(
            {
                "table_id": str(item.get("table_id") or f"markdown_table_{index}"),
                "headers": [_report_table_cell(cell) for cell in header_cells],
                "rows": [
                    [
                        _report_table_cell(cell)
                        for cell in _rectangular_table_payload_row(
                            row,
                            column_count=column_count,
                        )
                    ]
                    for row in body_rows
                ],
                "header_row_count": int(item.get("header_row_count") or 1),
                "width_policy": item.get("width_policy") or "measured_text_width",
            }
        )
    return tables


def _rectangular_table_payload_row(row: list[Any], *, column_count: int) -> list[Any]:
    if len(row) == column_count:
        return row
    if len(row) < column_count:
        return [*row, *([""] * (column_count - len(row)))]
    return [*row[: column_count - 1], " | ".join(str(cell or "") for cell in row[column_count - 1 :])]


def _report_table_cell(value: Any) -> dict[str, Any]:
    lines = [line.strip() for line in str(value or "").split("\n")]
    text = lines[0] if lines else ""
    extra_lines = [line for line in lines[1:] if line]
    return {"text": text, "lines": extra_lines}


def _split_summary_label(value: str) -> tuple[str | None, str]:
    text = value.strip()
    if not text.startswith(("(", "（")):
        return None, text
    closing = ")" if text.startswith("(") else "）"
    close_index = text.find(closing)
    if close_index <= 1:
        return None, text
    label = text[1:close_index].strip()
    rest = text[close_index + 1 :].strip()
    if not label or not rest or len(label) > 8:
        return None, text
    return label, rest


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for item in value if (text := str(item or "").strip())]


def _optional_payload_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _normalize_general_report_payload_dates(
    value: Any,
    *,
    reference_date: date | datetime | None,
) -> Any:
    if reference_date is None:
        return value
    if isinstance(value, str):
        return normalize_dates_in_text(value, reference_date=reference_date)
    if isinstance(value, list):
        return [
            _normalize_general_report_payload_dates(item, reference_date=reference_date)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            key: _normalize_general_report_payload_dates(item, reference_date=reference_date)
            for key, item in value.items()
        }
    return value


def _upper_item_to_payload(item: GeneralReportUpperItem) -> dict[str, Any]:
    payload: dict[str, Any] = {"상위항목": _render_upper_text(item)}
    if item.lower_items:
        payload["하위항목목록"] = [
            _lower_item_to_payload(lower_item)
            for lower_item in item.lower_items
        ]
    if item.list_items:
        payload["리스트블록"] = [
            {
                "리스트항목목록": [
                    {"리스트항목": list_item}
                    for list_item in item.list_items
                ]
            }
        ]
    if item.notes:
        payload["상위_부가설명"] = list(item.notes)
    if item.footnotes:
        payload["상위_각주"] = list(item.footnotes)
    tables = [_report_table_to_table_spec_payload(table) for table in item.tables]
    if tables:
        payload["tables"] = tables
    return payload


def _lower_item_to_payload(item: GeneralReportLowerItem) -> dict[str, Any]:
    payload: dict[str, Any] = {"하위항목": item.text}
    if item.notes:
        payload["하위_부가설명"] = list(item.notes)
    if item.footnotes:
        payload["하위_각주"] = list(item.footnotes)
    tables = [_report_table_to_table_spec_payload(table) for table in item.tables]
    if tables:
        payload["tables"] = tables
    return payload


def _render_upper_text(item: GeneralReportUpperItem) -> str:
    if not item.summary_label:
        return item.text
    if item.text.startswith("(") or item.text.startswith("（"):
        return item.text
    return f"({item.summary_label}) {item.text}"


def _report_table_to_table_spec_payload(table: ReportTable) -> dict[str, Any]:
    if table.orientation == "vertical":
        rows, cell_aligns = _vertical_report_table_matrices(table)
        return {
            "table_id": table.table_id,
            "rows": rows,
            "cell_aligns": cell_aligns,
            "header_row_count": 0,
            "header_col_count": table.header_row_count,
            "width_policy": table.width_policy,
            "style_transform": "transpose",
            "treat_as_char": True,
        }
    rows = [
        [_render_cell(cell) for cell in table.headers],
        *[[_render_cell(cell) for cell in row] for row in table.rows],
    ]
    cell_aligns = [
        [cell.align for cell in table.headers],
        *[[cell.align for cell in row] for row in table.rows],
    ]
    return {
        "table_id": table.table_id,
        "rows": rows,
        "cell_aligns": cell_aligns,
        "header_row_count": table.header_row_count,
        "header_col_count": 0,
        "width_policy": table.width_policy,
        "style_transform": "none",
        "treat_as_char": True,
    }


def _vertical_report_table_matrices(
    table: ReportTable,
) -> tuple[list[list[str]], list[list[str | None]]]:
    header_width = len(table.headers)
    row_widths = [len(row) for row in table.rows]
    if row_widths and all(width == header_width for width in row_widths):
        rows = [
            [_render_cell(cell) for cell in table.headers],
            *[[_render_cell(cell) for cell in row] for row in table.rows],
        ]
        cell_aligns = [
            [cell.align for cell in table.headers],
            *[[cell.align for cell in row] for row in table.rows],
        ]
        return _transpose_matrix(rows), _transpose_matrix(cell_aligns)

    rows = [
        [_render_cell(header), *[_render_cell(cell) for cell in row]]
        for header, row in zip(table.headers, table.rows, strict=True)
    ]
    cell_aligns = [
        [header.align, *[cell.align for cell in row]]
        for header, row in zip(table.headers, table.rows, strict=True)
    ]
    return rows, cell_aligns


def _transpose_matrix(matrix: list[list[Any]]) -> list[list[Any]]:
    if not matrix:
        return []
    return [list(column) for column in zip(*matrix, strict=True)]


def _render_cell(cell: ReportTableCell) -> str:
    parts: list[str] = []
    if cell.text.strip():
        parts.append(cell.text.strip())
    parts.extend(line.strip() for line in cell.lines if line.strip())
    parts.extend(item.strip() for item in cell.bullet_items if item.strip())
    return "\n".join(parts)
