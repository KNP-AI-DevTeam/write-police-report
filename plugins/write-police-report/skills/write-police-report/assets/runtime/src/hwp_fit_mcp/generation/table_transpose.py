"""Preview-first helpers for transposing general-report table payloads."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TableTransposeResult:
    """Result of a payload-only table transpose operation."""

    replacement_payload: dict[str, Any]
    change_summary: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def transpose_general_report_tables(
    payload: dict[str, Any],
    *,
    table_ids: list[str] | None = None,
    mode: str = "horizontal_to_vertical",
    preserve_style: bool = True,
) -> TableTransposeResult:
    """Return a replacement payload with selected TableSpec-compatible table content transposed."""

    if mode != "horizontal_to_vertical":
        raise ValueError(f"Unsupported table transpose mode: {mode}")
    target_ids = set(table_ids or [])
    replacement = deepcopy(payload)
    change_summary: list[str] = []
    warnings: list[str] = []
    changed_count = 0

    for table in _iter_table_payloads(replacement):
        table_id = str(table.get("table_id") or "")
        if target_ids and table_id not in target_ids:
            continue
        if not preserve_style and table.get("style_transform") == "transpose":
            warnings.append(f"'{table_id or '(unnamed)'}' 표는 이미 세로형으로 표시되어 건너뛰었어요.")
            continue
        rows = table.get("rows")
        if not _is_rectangular_matrix(rows):
            warnings.append(f"'{table_id or '(unnamed)'}' 표의 행/열 구조가 맞지 않아 변환하지 않았어요.")
            continue

        table["rows"] = _transpose_matrix(rows)
        cell_aligns = table.get("cell_aligns")
        if _is_rectangular_matrix(cell_aligns):
            table["cell_aligns"] = _transpose_matrix(cell_aligns)
        if not preserve_style:
            header_row_count = int(table.get("header_row_count") or 0)
            table["header_row_count"] = 0
            table["header_col_count"] = max(header_row_count, 1)
            table["style_transform"] = "transpose"
        changed_count += 1
        change_summary.append(f"'{table_id or '(unnamed)'}' 표 내용을 전치")

    if target_ids:
        changed_ids = {
            _extract_table_id_from_summary(summary)
            for summary in change_summary
            if _extract_table_id_from_summary(summary)
        }
        for table_id in sorted(target_ids - changed_ids):
            warnings.append(f"'{table_id}' 표를 찾지 못했거나 변환하지 못했어요.")
    if changed_count == 0 and not warnings:
        warnings.append("변환할 표를 찾지 못했어요.")
    return TableTransposeResult(
        replacement_payload=replacement,
        change_summary=change_summary,
        warnings=warnings,
    )


def _iter_table_payloads(node: Any):
    yield from _iter_table_payloads_inner(node, seen=set())


def _iter_table_payloads_inner(node: Any, *, seen: set[int]):
    if isinstance(node, dict):
        for key in ("table", "tables", "_tables"):
            value = node.get(key)
            if isinstance(value, dict):
                if id(value) not in seen:
                    seen.add(id(value))
                    yield value
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and id(item) not in seen:
                        seen.add(id(item))
                        yield item
        for value in node.values():
            yield from _iter_table_payloads_inner(value, seen=seen)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_table_payloads_inner(item, seen=seen)


def _is_rectangular_matrix(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    if not all(isinstance(row, list) for row in value):
        return False
    width = len(value[0])
    if width <= 0:
        return False
    return all(len(row) == width for row in value)


def _transpose_matrix(matrix: list[list[Any]]) -> list[list[Any]]:
    return [list(column) for column in zip(*matrix, strict=True)]


def transpose_table_payload(table: dict[str, Any], *, preserve_style: bool = True) -> dict[str, Any]:
    """Return one TableSpec-compatible table payload with content transposed.

    By default this is a content-only operation: rows and cell alignments are
    transposed, while style-driving fields such as header counts and
    ``style_transform`` stay as they are. That keeps the current table design
    anchored to target cell positions instead of rotating borders/fills with
    the content.
    """

    rows = table.get("rows")
    if not _is_rectangular_matrix(rows):
        table_id = str(table.get("table_id") or "(unnamed)")
        raise ValueError(f"'{table_id}' 표의 행/열 구조가 맞지 않아 변환할 수 없어요.")

    replacement = deepcopy(table)
    replacement["rows"] = _transpose_matrix(rows)
    cell_aligns = replacement.get("cell_aligns")
    if _is_rectangular_matrix(cell_aligns):
        replacement["cell_aligns"] = _transpose_matrix(cell_aligns)
    if not preserve_style:
        header_row_count = int(replacement.get("header_row_count") or 0)
        replacement["header_row_count"] = 0
        replacement["header_col_count"] = max(header_row_count, 1)
        replacement["style_transform"] = "transpose"
    return replacement


def _extract_table_id_from_summary(summary: str) -> str | None:
    if not summary.startswith("'"):
        return None
    try:
        return summary.split("'", 2)[1]
    except IndexError:
        return None
