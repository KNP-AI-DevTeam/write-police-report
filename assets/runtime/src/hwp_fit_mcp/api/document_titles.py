"""Document title extraction for editor history."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from hwp_fit_mcp.templates.identity import BUILTIN_TEMPLATE_ALIASES, canonical_template_id

TITLE_PAYLOAD_KEYS = ("보고서_제목", "제목", "문서제목", "타이틀")
_KNOWN_CANONICAL_TEMPLATE_IDS = {
    canonical_template_id(value) for value in BUILTIN_TEMPLATE_ALIASES.values()
}
_DATE_LIKE_RE = re.compile(r"^[’'`0-9.\s\u2007()/~:\-]+(?:[월화수목금토일])?$")
_FILENAME_DATE_PREFIX_RE = re.compile(r"^(?:\d{6}|\d{8})\s+(.+)$")
_TEXT_SIGNAL_RE = re.compile(r"[가-힣A-Za-z]")
_GENERIC_TEMPLATE_TITLES = {"범용 보고서", "업로드 문서", "지역경찰 우수사례"}


def document_title_from_payload_manifest(
    payload: dict[str, Any],
    manifest: dict[str, Any],
    *,
    repository_template_name: str = "",
) -> str:
    """Return the user-facing document title for history and session summaries."""

    payload_title = _title_from_payload(payload)
    if payload_title:
        return payload_title
    preview_title = _title_from_preview_manifest(manifest)
    if preview_title:
        return preview_title
    filename_title = _title_from_source_filename(manifest)
    if filename_title:
        return filename_title
    return str(
        manifest.get("template_name")
        or repository_template_name
        or manifest.get("template_id")
        or manifest.get("session_id")
        or "문서"
    )


def _title_from_payload(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in TITLE_PAYLOAD_KEYS:
        value = payload.get(key)
        if isinstance(value, str):
            title = _clean_title_text(value)
            if title:
                return title
    return ""


def _title_from_preview_manifest(manifest: dict[str, Any]) -> str:
    preview_path = Path(str(manifest.get("preview_path") or ""))
    if not preview_path.exists():
        return ""
    try:
        preview = json.loads(preview_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    return _extract_title_from_preview(preview)


def _title_from_source_filename(manifest: dict[str, Any]) -> str:
    raw_filename = str(manifest.get("source_filename") or "").strip()
    if not raw_filename:
        return ""
    stem = Path(raw_filename).name
    stem = re.sub(r"\.hwpx$", "", stem, flags=re.IGNORECASE)
    stem = _clean_title_text(stem)
    date_match = _FILENAME_DATE_PREFIX_RE.match(stem)
    if date_match:
        stem = _clean_title_text(date_match.group(1))
    return stem if _is_plausible_title_text(stem) else ""


def _extract_title_from_preview(preview: dict[str, Any]) -> str:
    direct_title = _first_title_key_text(preview)
    if direct_title:
        return direct_title
    for block in _first_page_blocks(preview):
        if str(block.get("role") or "") != "title_table":
            continue
        title = _title_from_first_title_table_cell(block)
        if title:
            return title
    for block in _first_page_blocks(preview):
        if str(block.get("role") or "") == "header_table":
            continue
        title = _title_from_single_cell_title_table(block)
        if title:
            return title
        text = _clean_title_text(str(block.get("text") or ""))
        if _is_plausible_title_text(text):
            return text
    return ""


def _title_from_first_title_table_cell(block: dict[str, Any]) -> str:
    table = block.get("table")
    if not isinstance(table, dict):
        return ""
    rows = table.get("rows")
    if not isinstance(rows, list) or not rows:
        return ""
    first_row = rows[0]
    cells = (
        first_row
        if isinstance(first_row, list)
        else first_row.get("cells")
        if isinstance(first_row, dict)
        else None
    )
    if not isinstance(cells, list):
        return ""
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        title = _clean_title_text(str(cell.get("text") or ""))
        if _is_plausible_title_text(title):
            return title
    return ""


def _first_title_key_text(node: Any) -> str:
    if isinstance(node, dict):
        json_path = str(node.get("json_path") or "")
        text = str(node.get("text") or "")
        if json_path in TITLE_PAYLOAD_KEYS:
            title = _clean_title_text(text)
            if title:
                return title
        for value in node.values():
            title = _first_title_key_text(value)
            if title:
                return title
    elif isinstance(node, list):
        for value in node:
            title = _first_title_key_text(value)
            if title:
                return title
    return ""


def _title_from_single_cell_title_table(block: dict[str, Any]) -> str:
    table = block.get("table")
    if not isinstance(table, dict):
        return ""
    rows = table.get("rows")
    if not isinstance(rows, list) or len(rows) != 1:
        return ""
    row = rows[0]
    cells = row if isinstance(row, list) else row.get("cells") if isinstance(row, dict) else None
    if not isinstance(cells, list) or len(cells) != 1:
        return ""
    cell = cells[0]
    if not isinstance(cell, dict):
        return ""
    title = _clean_title_text(str(cell.get("text") or ""))
    if not _is_plausible_title_text(title):
        return ""
    if str(cell.get("align") or "") == "center":
        return title
    table_layout = table.get("layout_pt") if isinstance(table.get("layout_pt"), dict) else {}
    block_layout = block.get("layout_pt") if isinstance(block.get("layout_pt"), dict) else {}
    if table_layout.get("table_align") == "center" or block_layout.get("table_align") == "center":
        return title
    return ""


def _first_page_blocks(preview: dict[str, Any]) -> Iterable[dict[str, Any]]:
    pages = preview.get("pages")
    if not isinstance(pages, list) or not pages:
        return ()
    blocks = pages[0].get("blocks") if isinstance(pages[0], dict) else None
    if not isinstance(blocks, list):
        return ()
    return (block for block in blocks if isinstance(block, dict))


def _clean_title_text(value: str) -> str:
    return " ".join(str(value or "").replace("\u2007", " ").split())


def _is_plausible_title_text(text: str) -> bool:
    if not text or len(text) < 4 or len(text) > 140:
        return False
    if not _TEXT_SIGNAL_RE.search(text):
        return False
    if _DATE_LIKE_RE.fullmatch(text):
        return False
    if canonical_template_id(text) in _KNOWN_CANONICAL_TEMPLATE_IDS:
        return False
    if text in _GENERIC_TEMPLATE_TITLES:
        return False
    return True
