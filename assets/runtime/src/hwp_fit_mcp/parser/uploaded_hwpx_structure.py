"""Structure extraction for assistant-provided HWPX documents."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.domain import ParagraphIR
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.hwpx_xml_text import text_node_content as _text_node_content
from hwp_fit_mcp.parser.hwpx_xml_parser import (
    hwpx_section_xml_names,
    parse_hwpx_document,
    read_hwpx_xml_part,
)

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
TEXT_HASH_VERSION = "sha256-normalized-visible-text-v1"


def build_uploaded_hwpx_payload(
    source: str | Path,
    *,
    source_filename: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return editable payload and assistant-facing structure summary for an HWPX."""

    source_path = Path(source)
    document_ir = parse_hwpx_document(source_path)
    xml_paragraphs, table_summaries, warnings = _xml_structure(source_path)
    paragraph_entries: list[dict[str, Any]] = []
    for index, paragraph_ir in enumerate(document_ir.paragraphs):
        xml_info = xml_paragraphs[index] if index < len(xml_paragraphs) else {}
        role = _paragraph_role(paragraph_ir, xml_info)
        paragraph_entries.append(
            {
                "text": paragraph_ir.text,
                "_anchor": {
                    "kind": "paragraph",
                    "paragraph_id": paragraph_ir.paragraph_id,
                    "source_index": paragraph_ir.source_index,
                    "section_index": xml_info.get("section_index"),
                    "section_paragraph_index": xml_info.get("section_paragraph_index"),
                    "text_hash": _text_hash(paragraph_ir.text),
                    "role": role,
                    "container": xml_info.get("container") or "body",
                    "table": xml_info.get("table"),
                    "style": _style_payload(paragraph_ir),
                    "editable": xml_info.get("container") not in {"header", "footer"},
                },
            }
        )

    payload = {
        "_uploaded_hwpx": {
            "schema_version": "uploaded_hwpx_payload_v1",
            "source_filename": source_filename,
            "text_hash_version": TEXT_HASH_VERSION,
            "paragraph_count": len(paragraph_entries),
            "table_count": len(table_summaries),
        },
        "paragraphs": paragraph_entries,
        "tables": [
            {
                "table_id": table["table_id"],
                "kind": table["kind"],
                "rows": table["rows"],
                "_anchor": {
                    "table_id": table["table_id"],
                    "section_index": table["section_index"],
                    "host_paragraph_id": table.get("host_paragraph_id") or "",
                    "paragraph_ids": table["paragraph_ids"],
                    "editable": table["kind"] == "body_table",
                },
            }
            for table in table_summaries
        ],
    }
    structure = uploaded_hwpx_structure_summary(
        payload,
        warnings=[*document_ir.warnings, *warnings],
    )
    return payload, structure


def uploaded_hwpx_structure_summary(
    payload: dict[str, Any],
    *,
    warnings: list[str] | None = None,
    detail: str = "summary",
) -> dict[str, Any]:
    """Build the structure JSON exposed to assistant-service."""

    paragraphs = payload.get("paragraphs") if isinstance(payload.get("paragraphs"), list) else []
    tables = payload.get("tables") if isinstance(payload.get("tables"), list) else []
    paragraph_summaries = []
    for index, item in enumerate(paragraphs):
        if not isinstance(item, dict):
            continue
        anchor = item.get("_anchor") if isinstance(item.get("_anchor"), dict) else {}
        text = str(item.get("text") or "")
        paragraph_summaries.append(
            {
                "index": index,
                "anchor": {
                    "json_path": f"paragraphs[{index}].text",
                    "paragraph_id": str(anchor.get("paragraph_id") or ""),
                    "source_index": anchor.get("source_index"),
                    "section_index": anchor.get("section_index"),
                    "section_paragraph_index": anchor.get("section_paragraph_index"),
                },
                "role": str(anchor.get("role") or "body"),
                "container": str(anchor.get("container") or "body"),
                "text": text if detail == "full" else _excerpt(text),
                "text_hash": str(anchor.get("text_hash") or _text_hash(text)),
                "style": anchor.get("style") if isinstance(anchor.get("style"), dict) else {},
                "table": anchor.get("table") if isinstance(anchor.get("table"), dict) else None,
                "editable": bool(anchor.get("editable", True)),
            }
        )
    table_summaries = []
    for index, item in enumerate(tables):
        if not isinstance(item, dict):
            continue
        anchor = item.get("_anchor") if isinstance(item.get("_anchor"), dict) else {}
        rows = item.get("rows") if isinstance(item.get("rows"), list) else []
        table_summaries.append(
            {
                "index": index,
                "anchor": {
                    "json_path": f"tables[{index}]",
                    "table_id": str(anchor.get("table_id") or item.get("table_id") or ""),
                    "host_paragraph_id": str(anchor.get("host_paragraph_id") or ""),
                    "paragraph_ids": [
                        str(paragraph_id)
                        for paragraph_id in (anchor.get("paragraph_ids") or [])
                    ],
                },
                "kind": str(item.get("kind") or "body_table"),
                "row_count": len(rows),
                "column_count": max((len(row) for row in rows if isinstance(row, list)), default=0),
                "rows": rows if detail == "full" else rows[:3],
                "editable": bool(anchor.get("editable", False)),
            }
        )
    insertion_candidates = [
        {
            "json_path": paragraph["anchor"]["json_path"],
            "paragraph_id": paragraph["anchor"]["paragraph_id"],
            "position": "after",
            "role": paragraph["role"],
            "style_source": _style_source_label(paragraph),
        }
        for paragraph in paragraph_summaries
        if paragraph.get("editable") and paragraph.get("container") == "body"
    ]
    return {
        "schema_version": "uploaded_hwpx_structure_v1",
        "text_hash_version": TEXT_HASH_VERSION,
        "source_filename": str(
            (payload.get("_uploaded_hwpx") or {}).get("source_filename") or ""
        ),
        "paragraph_count": len(paragraph_summaries),
        "table_count": len(table_summaries),
        "paragraphs": paragraph_summaries if detail == "full" else paragraph_summaries[:80],
        "tables": table_summaries if detail == "full" else table_summaries[:20],
        "insertion_candidates": insertion_candidates[:80],
        "warnings": list(warnings or []),
        "confidence": {
            "structure": "medium" if warnings else "high",
            "style": "medium",
            "target_mapping": "high" if paragraph_summaries else "low",
        },
    }


def _xml_structure(
    source_path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    try:
        with ZipFile(source_path) as archive:
            section_names = hwpx_section_xml_names(archive, source_path)
            section_roots = [read_hwpx_xml_part(archive, name) for name in section_names]
    except Exception as exc:
        raise DocumentReadError(f"Failed to read HWPX XML structure: {source_path}") from exc

    paragraph_infos: list[dict[str, Any]] = []
    table_summaries: list[dict[str, Any]] = []
    paragraph_id_by_element_path: dict[str, str] = {}
    for section_index, section_root in enumerate(section_roots):
        for paragraph_index, paragraph in enumerate(section_root.xpath(".//hp:p", namespaces=NS)):
            paragraph_id = f"p-{len(paragraph_infos) + 1:03d}"
            paragraph_id_by_element_path[_element_path_key(paragraph)] = paragraph_id
            paragraph_infos.append(
                {
                    "section_index": section_index,
                    "section_paragraph_index": paragraph_index,
                    "container": _paragraph_container(paragraph),
                    "table": _paragraph_table_anchor(paragraph),
                }
            )

    for section_index, section_root in enumerate(section_roots):
        for table_index, table in enumerate(section_root.xpath(".//hp:tbl", namespaces=NS)):
            if _ancestor_by_local_name(table, "tbl") is not None:
                continue
            if _inside_control(table, "header"):
                kind = "header_table"
            elif _inside_control(table, "footer"):
                kind = "footer_table"
            else:
                kind = "body_table"
            rows: list[list[str]] = []
            paragraph_ids: list[str] = []
            for row in table.xpath("./hp:tr", namespaces=NS):
                row_texts: list[str] = []
                for cell in row.xpath("./hp:tc", namespaces=NS):
                    cell_parts: list[str] = []
                    for paragraph in cell.xpath(".//hp:p", namespaces=NS):
                        paragraph_id = paragraph_id_by_element_path.get(
                            _element_path_key(paragraph)
                        )
                        if paragraph_id:
                            paragraph_ids.append(paragraph_id)
                        text = _paragraph_direct_text(paragraph).strip()
                        if text:
                            cell_parts.append(text)
                    row_texts.append("\n".join(cell_parts))
                if any(cell.strip() for cell in row_texts):
                    rows.append(row_texts)
            table_summaries.append(
                {
                    "table_id": table.get("id") or f"s{section_index}-table{table_index}",
                    "kind": kind,
                    "section_index": section_index,
                    "rows": rows,
                    "paragraph_ids": paragraph_ids,
                    "host_paragraph_id": _host_paragraph_id(
                        table,
                        paragraph_id_by_element_path,
                    ),
                }
            )
    return paragraph_infos, table_summaries, []


def _paragraph_role(paragraph: ParagraphIR, xml_info: dict[str, Any]) -> str:
    text = paragraph.text.strip()
    if not text:
        return "blank"
    if xml_info.get("table"):
        return "table_cell"
    if _looks_like_list(text):
        return "list"
    if paragraph.style_profile.size_pt >= 15 or _looks_like_heading(text):
        return "heading"
    return "body"


def _style_payload(paragraph: ParagraphIR) -> dict[str, Any]:
    return {
        "font": paragraph.style_profile.font,
        "font_size_pt": paragraph.style_profile.size_pt,
        "spacing": paragraph.style_profile.spacing,
        "ratio": paragraph.style_profile.ratio,
        "container_width_hwpunit": paragraph.container_width_hwpunit,
        "left_margin_hwpunit": paragraph.paragraph_layout.left_margin_hwpunit,
        "right_margin_hwpunit": paragraph.paragraph_layout.right_margin_hwpunit,
        "indentation_hwpunit": paragraph.paragraph_layout.indentation_hwpunit,
    }


def _style_source_label(paragraph: dict[str, Any]) -> str:
    style = paragraph.get("style") if isinstance(paragraph.get("style"), dict) else {}
    return (
        f"{paragraph.get('role') or 'body'} "
        f"{style.get('font') or ''} {style.get('font_size_pt') or ''}pt"
    ).strip()


def _text_hash(text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _excerpt(text: str, limit: int = 180) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "..."


def _section_sort_key(part_name: str) -> tuple[int, str]:
    match = re.search(r"section(\d+)\.xml$", part_name)
    if match is None:
        return (0, part_name)
    return (int(match.group(1)), part_name)


def _paragraph_direct_text(paragraph: etree._Element) -> str:
    parts: list[str] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            if etree.QName(child).localname == "t":
                parts.append(_text_node_content(child))
    return "".join(parts)


def _paragraph_container(paragraph: etree._Element) -> str:
    if _inside_control(paragraph, "header"):
        return "header"
    if _inside_control(paragraph, "footer"):
        return "footer"
    if _ancestor_by_local_name(paragraph, "tc") is not None:
        return "table_cell"
    return "body"


def _paragraph_table_anchor(paragraph: etree._Element) -> dict[str, Any] | None:
    cell = _ancestor_by_local_name(paragraph, "tc")
    if cell is None:
        return None
    row = _ancestor_by_local_name(cell, "tr")
    table = _ancestor_by_local_name(row, "tbl") if row is not None else None
    return {
        "table_id": table.get("id") if table is not None else "",
        "row_index": _sibling_index(row, "tr") if row is not None else None,
        "cell_index": _sibling_index(cell, "tc"),
    }


def _host_paragraph_id(
    table: etree._Element,
    paragraph_id_by_element_path: dict[str, str],
) -> str:
    paragraph = _ancestor_by_local_name(table, "p")
    if paragraph is None:
        return ""
    return paragraph_id_by_element_path.get(_element_path_key(paragraph), "")


def _element_path_key(element: etree._Element) -> str:
    return element.getroottree().getpath(element)


def _ancestor_by_local_name(
    element: etree._Element | None,
    local_name: str,
) -> etree._Element | None:
    current = element.getparent() if element is not None else None
    while current is not None:
        if etree.QName(current).localname == local_name:
            return current
        current = current.getparent()
    return None


def _inside_control(element: etree._Element, control_name: str) -> bool:
    current = element
    while current is not None:
        if etree.QName(current).localname == control_name:
            return True
        current = current.getparent()
    return False


def _sibling_index(element: etree._Element | None, local_name: str) -> int | None:
    if element is None or element.getparent() is None:
        return None
    siblings = [
        child
        for child in element.getparent()
        if etree.QName(child).localname == local_name
    ]
    try:
        return siblings.index(element)
    except ValueError:
        return None


def _looks_like_heading(text: str) -> bool:
    stripped = text.strip()
    return bool(
        re.match(r"^(?:제\s*\d+\s*[장절]|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.|\d+\.|[가-힣]\.)\s*\S", stripped)
        or (len(stripped) <= 35 and not stripped.endswith((".", "다", "요")))
    )


def _looks_like_list(text: str) -> bool:
    return bool(re.match(r"^\s*(?:[-–—•●○◦▪▫▸▶▷※]|\d+\)|[가-힣]\))\s*", text))
