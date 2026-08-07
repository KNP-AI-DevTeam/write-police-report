"""Parse HWPX XML archives into the shared document IR."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.document_ids import make_paragraph_id
from hwp_fit_mcp.domain import (
    DocumentIR,
    PageLayout,
    ParagraphIR,
    ParagraphLayout,
    StyleProfile,
    TextRun,
)
from hwp_fit_mcp.domain.models import DEFAULT_CONTAINER_WIDTH_HWPUNIT
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.hwpx_xml_text import text_node_content as _text_node_content
from hwp_fit_mcp.layout import calculate_line_width_metrics, decode_hwpunit_urc, hwpunit_to_mm
from hwp_fit_mcp.templates.models import ResolvedPlaceholderStyle

HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
FONT_ROLE_ORDER = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")
WIDE_TABLE_CELL_MARGIN_THRESHOLD_HWPUNIT = 6500
PAGE_LAYOUT_WARNING_TOLERANCE_HWPUNIT = 20
MAX_HWPX_XML_SECTION_COUNT = 200
MAX_HWPX_XML_PART_BYTES = 8 * 1024 * 1024
MAX_HWPX_XML_TOTAL_SECTION_BYTES = 32 * 1024 * 1024


def parse_hwpx_document(source: str | Path) -> DocumentIR:
    """Parse *source* HWPX XML directly into the internal document IR."""

    source_path = Path(source)
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")

    try:
        with ZipFile(source_path) as archive:
            header_root = read_hwpx_xml_part(archive, "Contents/header.xml")
            section_names = hwpx_section_xml_names(archive, source_path)
            if not section_names:
                raise DocumentReadError(f"No section XML parts found in {source_path}")
            section_roots = [read_hwpx_xml_part(archive, name) for name in section_names]
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError(f"Failed to parse HWPX XML source: {source_path}") from exc

    style_catalog = _build_style_catalog(header_root)
    paragraphs: list[ParagraphIR] = []
    warnings = _page_layout_warnings(section_roots=section_roots, section_names=section_names)
    source_index = 0
    for section_root in section_roots:
        page_layout = _page_layout_from_section(section_root)
        section_container_width_hwpunit = _section_container_width_hwpunit(page_layout)
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            paragraphs.append(
                _paragraph_ir_from_xml(
                    paragraph=paragraph,
                    source_index=source_index,
                    style_catalog=style_catalog,
                    fallback_container_width_hwpunit=section_container_width_hwpunit,
                )
            )
            source_index += 1

    return DocumentIR(
        document_id=source_path.stem,
        source_path=str(source_path),
        paragraphs=paragraphs,
        warnings=warnings,
    )


def _paragraph_ir_from_xml(
    *,
    paragraph: etree._Element,
    source_index: int | None,
    style_catalog: dict[str, Any],
    fallback_container_width_hwpunit: int,
) -> ParagraphIR:
    text_fragments = _collect_paragraph_fragments(paragraph)
    text = "".join(fragment["text"] for fragment in text_fragments)
    paragraph_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=paragraph.get("paraPrIDRef"),
    )
    paragraph_style_profile = _resolved_style_to_style_profile(
        _resolve_run_style(text_fragments, style_catalog)
    )
    runs = [
        TextRun(
            text=fragment["text"],
            style_ref=_safe_string(paragraph.get("styleIDRef")),
            char_pr_id_ref=fragment["char_pr_id_ref"],
            style_profile=_style_profile_from_char_pr_id(
                style_catalog=style_catalog,
                char_pr_id_ref=fragment["char_pr_id_ref"],
                fallback_style_profile=paragraph_style_profile,
            ),
        )
        for fragment in text_fragments
        if fragment["text"]
    ]
    return ParagraphIR(
        paragraph_id=make_paragraph_id(source_index or 0),
        text=text,
        container_width_hwpunit=_paragraph_container_width_hwpunit(
            paragraph=paragraph,
            fallback_container_width_hwpunit=fallback_container_width_hwpunit,
        ),
        style_profile=paragraph_style_profile,
        paragraph_layout=paragraph_layout,
        runs=runs,
        source_index=source_index,
    )


def _build_style_catalog(header_root: etree._Element) -> dict[str, Any]:
    char_pr: dict[str, dict[str, Any]] = {}
    para_pr: dict[str, dict[str, Any]] = {}
    font_faces_by_lang: dict[str, dict[str, str]] = {}
    max_char_pr_id = 0
    max_para_pr_id = 0
    for element in header_root.iter():
        local_name = etree.QName(element).localname
        if local_name == "fontface":
            font_faces_by_lang[element.get("lang", "").lower()] = {
                child.get("id", ""): child.get("face", "")
                for child in element
                if etree.QName(child).localname == "font" and child.get("id")
            }
            continue
        if local_name == "charPr" and element.get("id"):
            char_pr_id = element.get("id")
            char_pr[char_pr_id] = _serialize_element(element)
            try:
                max_char_pr_id = max(max_char_pr_id, int(char_pr_id))
            except ValueError:
                continue
        if local_name == "paraPr" and element.get("id"):
            para_pr_id = element.get("id")
            para_pr[para_pr_id] = _serialize_element(element)
            try:
                max_para_pr_id = max(max_para_pr_id, int(para_pr_id))
            except ValueError:
                continue
    return {
        "char_pr": char_pr,
        "para_pr": para_pr,
        "font_faces_by_lang": font_faces_by_lang,
        "next_char_pr_id": max_char_pr_id + 1,
        "next_para_pr_id": max_para_pr_id + 1,
    }


def _resolve_run_style(
    text_fragments: list[dict[str, Any]],
    style_catalog: dict[str, Any],
) -> ResolvedPlaceholderStyle:
    for fragment in text_fragments:
        char_pr_id_ref = fragment["char_pr_id_ref"]
        resolved_style = _resolve_char_style(
            char_pr_id_ref=char_pr_id_ref,
            style_catalog=style_catalog,
        )
        if resolved_style is not None:
            return resolved_style
    return ResolvedPlaceholderStyle()


def _resolve_char_style(
    *,
    char_pr_id_ref: str | None,
    style_catalog: dict[str, Any],
) -> ResolvedPlaceholderStyle | None:
    if not char_pr_id_ref or char_pr_id_ref not in style_catalog["char_pr"]:
        return None

    char_snapshot = style_catalog["char_pr"][char_pr_id_ref]
    font_faces = _resolve_font_faces(
        _child_snapshot(char_snapshot, "fontRef"),
        style_catalog["font_faces_by_lang"],
    )
    return ResolvedPlaceholderStyle(
        font_faces=font_faces,
        font_face=font_faces[0] if font_faces else None,
        font_size_pt=_height_to_pt(char_snapshot.get("attrs", {}).get("height")),
        spacing=_style_map_value(_child_snapshot(char_snapshot, "spacing")),
        ratio=_style_map_value(_child_snapshot(char_snapshot, "ratio")),
    )


def _resolved_style_to_style_profile(resolved_style: ResolvedPlaceholderStyle) -> StyleProfile:
    return StyleProfile(
        font=resolved_style.font_face or "맑은 고딕",
        size_pt=resolved_style.font_size_pt or 11.0,
        spacing=resolved_style.spacing or 0,
        ratio=resolved_style.ratio or 100,
    )


def _style_profile_from_char_pr_id(
    *,
    style_catalog: dict[str, Any],
    char_pr_id_ref: str | None,
    fallback_style_profile: StyleProfile,
) -> StyleProfile:
    resolved_style = _resolve_char_style(char_pr_id_ref=char_pr_id_ref, style_catalog=style_catalog)
    if resolved_style is None:
        return fallback_style_profile
    return _resolved_style_to_style_profile(resolved_style)


def _page_layout_from_section(section_root: etree._Element) -> PageLayout | None:
    section_properties = section_root.xpath(".//hp:secPr", namespaces=NS)
    if not section_properties:
        return None
    page_properties = section_properties[0].xpath("./hp:pagePr", namespaces=NS)
    if not page_properties:
        return None
    page_properties_node = page_properties[0]
    margin_nodes = page_properties_node.xpath("./hp:margin", namespaces=NS)
    if not margin_nodes:
        return None
    margin_node = margin_nodes[0]
    column_properties = section_root.xpath(".//hp:colPr", namespaces=NS)
    column_count = int(column_properties[0].get("colCount", "1")) if column_properties else 1
    column_spacing_hwpunit = (
        int(section_properties[0].get("spaceColumns", "0"))
        if column_properties
        else 0
    )
    return PageLayout(
        paper_width_hwpunit=int(page_properties_node.get("width")),
        paper_height_hwpunit=int(page_properties_node.get("height")),
        landscape=page_properties_node.get("landscape") == "WIDELY",
        left_margin_hwpunit=int(margin_node.get("left")),
        right_margin_hwpunit=int(margin_node.get("right")),
        top_margin_hwpunit=int(margin_node.get("top")),
        bottom_margin_hwpunit=int(margin_node.get("bottom")),
        header_length_hwpunit=int(margin_node.get("header")),
        footer_length_hwpunit=int(margin_node.get("footer")),
        gutter_length_hwpunit=int(margin_node.get("gutter")),
        gutter_type=0,
        column_count=column_count,
        column_spacing_hwpunit=column_spacing_hwpunit,
    )


def _page_layout_warnings(
    *,
    section_roots: list[etree._Element],
    section_names: list[str],
) -> list[str]:
    page_snapshots = [
        snapshot
        for section_root, section_name in zip(section_roots, section_names, strict=False)
        for snapshot in _iter_page_layout_snapshots(section_root, section_name)
    ]
    if len(page_snapshots) <= 1:
        return []

    warnings: list[str] = []
    if _page_definitions_differ(page_snapshots):
        details = "; ".join(_format_page_layout_snapshot(snapshot) for snapshot in page_snapshots)
        warnings.append(
            "문서 안에 서로 다른 용지 크기나 방향 설정이 있어요. "
            "머리말 여백만의 문제가 아닐 수 있으니 섹션별 용지 설정을 확인해 주세요. "
            f"감지한 설정: {details}"
        )

    if _page_margins_differ(page_snapshots):
        details = "; ".join(_format_page_margin_snapshot(snapshot) for snapshot in page_snapshots)
        warnings.append(
            "섹션별 본문 폭에 영향을 주는 여백 설정이 서로 달라요. "
            "폭 예측은 첫 섹션 기준으로 보일 수 있으니 "
            "미리보기와 실제 문서의 차이를 확인해 주세요. "
            f"감지한 여백: {details}"
        )
    return warnings


def _page_definitions_differ(page_snapshots: list[dict[str, Any]]) -> bool:
    if len({snapshot["landscape"] for snapshot in page_snapshots}) > 1:
        return True
    return any(
        _range_exceeds_tolerance(
            snapshot[key] for snapshot in page_snapshots
        )
        for key in ("width_hwpunit", "height_hwpunit")
    )


def _page_margins_differ(page_snapshots: list[dict[str, Any]]) -> bool:
    return any(
        _range_exceeds_tolerance(snapshot[key] for snapshot in page_snapshots)
        for key in (
            "left_margin_hwpunit",
            "right_margin_hwpunit",
            "header_length_hwpunit",
            "footer_length_hwpunit",
            "gutter_length_hwpunit",
        )
    )


def _range_exceeds_tolerance(values: Iterable[int]) -> bool:
    numeric_values = [int(value) for value in values]
    if not numeric_values:
        return False
    return max(numeric_values) - min(numeric_values) > PAGE_LAYOUT_WARNING_TOLERANCE_HWPUNIT


def _iter_page_layout_snapshots(
    section_root: etree._Element,
    section_name: str,
) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []
    for index, section_properties in enumerate(section_root.xpath(".//hp:secPr", namespaces=NS)):
        page_properties = section_properties.xpath("./hp:pagePr", namespaces=NS)
        if not page_properties:
            continue
        page_properties_node = page_properties[0]
        margin_nodes = page_properties_node.xpath("./hp:margin", namespaces=NS)
        margin_node = margin_nodes[0] if margin_nodes else None
        snapshots.append(
            {
                "section_name": section_name,
                "section_property_index": index,
                "width_hwpunit": _int_attr(page_properties_node, "width"),
                "height_hwpunit": _int_attr(page_properties_node, "height"),
                "landscape": page_properties_node.get("landscape") or "",
                "left_margin_hwpunit": _int_attr(margin_node, "left"),
                "right_margin_hwpunit": _int_attr(margin_node, "right"),
                "header_length_hwpunit": _int_attr(margin_node, "header"),
                "footer_length_hwpunit": _int_attr(margin_node, "footer"),
                "gutter_length_hwpunit": _int_attr(margin_node, "gutter"),
            }
        )
    return snapshots


def _format_page_layout_snapshot(snapshot: dict[str, Any]) -> str:
    width_hwpunit = snapshot["width_hwpunit"]
    height_hwpunit = snapshot["height_hwpunit"]
    return (
        f"{snapshot['section_name']}#{snapshot['section_property_index']}: "
        f"{width_hwpunit}x{height_hwpunit} HWPUNIT"
        f"({hwpunit_to_mm(width_hwpunit):.2f}x{hwpunit_to_mm(height_hwpunit):.2f}mm), "
        f"방향={snapshot['landscape'] or '미지정'}"
    )


def _format_page_margin_snapshot(snapshot: dict[str, Any]) -> str:
    return (
        f"{snapshot['section_name']}#{snapshot['section_property_index']}: "
        f"좌={snapshot['left_margin_hwpunit']}, 우={snapshot['right_margin_hwpunit']}, "
        f"머리말={snapshot['header_length_hwpunit']}, 꼬리말={snapshot['footer_length_hwpunit']}, "
        f"제본={snapshot['gutter_length_hwpunit']} HWPUNIT"
    )


def _section_container_width_hwpunit(page_layout: PageLayout | None) -> int:
    if page_layout is None:
        return DEFAULT_CONTAINER_WIDTH_HWPUNIT
    line_width_metrics = calculate_line_width_metrics(page_layout=page_layout)
    return int(round(line_width_metrics.column_width_hwpunit))


def _paragraph_layout_from_style_catalog(
    *,
    style_catalog: dict[str, Any],
    para_pr_id_ref: str | None,
) -> ParagraphLayout:
    if not para_pr_id_ref:
        return ParagraphLayout()
    paragraph_snapshot = style_catalog["para_pr"].get(para_pr_id_ref)
    if paragraph_snapshot is None:
        return ParagraphLayout()

    branch_name, margin_snapshot = _paragraph_margin_branch_snapshot(paragraph_snapshot)
    return ParagraphLayout(
        left_margin_hwpunit=_margin_value(margin_snapshot, "left", branch_name=branch_name),
        right_margin_hwpunit=_margin_value(margin_snapshot, "right", branch_name=branch_name),
        indentation_hwpunit=_margin_value(margin_snapshot, "intent", branch_name=branch_name),
    )


def _paragraph_margin_branch_snapshot(
    snapshot: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    switch_snapshot = _child_snapshot(snapshot, "switch")
    if switch_snapshot is not None:
        case_snapshot = _child_snapshot(switch_snapshot, "case")
        if case_snapshot is not None:
            margin_snapshot = _child_snapshot(case_snapshot, "margin")
            if margin_snapshot is not None:
                return "case", margin_snapshot
        default_snapshot = _child_snapshot(switch_snapshot, "default")
        if default_snapshot is not None:
            margin_snapshot = _child_snapshot(default_snapshot, "margin")
            if margin_snapshot is not None:
                return "default", margin_snapshot
    return "direct", _child_snapshot(snapshot, "margin")


def _margin_value(
    margin_snapshot: dict[str, Any] | None,
    tag: str,
    *,
    branch_name: str,
) -> int:
    if margin_snapshot is None:
        return 0
    value_snapshot = _child_snapshot(margin_snapshot, tag)
    if value_snapshot is None:
        return 0
    raw_value = value_snapshot.get("attrs", {}).get("value", 0)
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError):
        return 0
    if branch_name == "default":
        return decode_hwpunit_urc(parsed_value)
    return parsed_value


def _paragraph_container_width_hwpunit(
    *,
    paragraph: etree._Element,
    fallback_container_width_hwpunit: int,
) -> int:
    table_cell = _find_ancestor_by_local_name(paragraph, "tc")
    if table_cell is None:
        return fallback_container_width_hwpunit
    cell_size = _find_child(table_cell, "cellSz")
    if cell_size is None:
        return fallback_container_width_hwpunit
    raw_width = cell_size.get("width")
    if raw_width in (None, ""):
        return fallback_container_width_hwpunit
    try:
        container_width_hwpunit = int(raw_width)
    except ValueError:
        return fallback_container_width_hwpunit
    if container_width_hwpunit < WIDE_TABLE_CELL_MARGIN_THRESHOLD_HWPUNIT:
        return container_width_hwpunit
    cell_margin = _find_child(table_cell, "cellMargin")
    if cell_margin is None:
        return container_width_hwpunit
    try:
        left_margin_hwpunit = int(cell_margin.get("left", "0"))
        right_margin_hwpunit = int(cell_margin.get("right", "0"))
    except ValueError:
        return container_width_hwpunit
    return max(container_width_hwpunit - left_margin_hwpunit - right_margin_hwpunit, 0)


def _collect_paragraph_fragments(paragraph: etree._Element) -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        char_pr_id_ref = run.get("charPrIDRef")
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            text = _text_node_content(child)
            fragments.append({"text": text, "char_pr_id_ref": char_pr_id_ref})
    return fragments


def _resolve_font_faces(
    font_ref_snapshot: dict[str, Any] | None,
    font_faces_by_lang: dict[str, dict[str, str]],
) -> list[str]:
    if font_ref_snapshot is None:
        return []
    attrs = font_ref_snapshot.get("attrs", {})
    ordered_faces: list[str] = []
    for role in FONT_ROLE_ORDER:
        font_id = attrs.get(role)
        if not font_id:
            continue
        for language_map in font_faces_by_lang.values():
            face = language_map.get(font_id)
            if face and face not in ordered_faces:
                ordered_faces.append(face)
                break
    return ordered_faces


def hwpx_section_xml_names(archive: ZipFile, source_path: str | Path) -> list[str]:
    section_names = sorted(
        (
            name
            for name in archive.namelist()
            if name.startswith("Contents/section") and name.endswith(".xml")
        ),
        key=_section_sort_key,
    )
    if len(section_names) > MAX_HWPX_XML_SECTION_COUNT:
        raise DocumentReadError(
            f"HWPX section XML parts exceed {MAX_HWPX_XML_SECTION_COUNT}: {source_path}"
        )
    total_bytes = sum(_zip_part_size_bytes(archive, name) for name in section_names)
    if total_bytes > MAX_HWPX_XML_TOTAL_SECTION_BYTES:
        raise DocumentReadError(
            "HWPX section XML payload exceeds "
            f"{MAX_HWPX_XML_TOTAL_SECTION_BYTES // (1024 * 1024)}MB: {source_path}"
        )
    return section_names


def read_hwpx_xml_part(archive: ZipFile, part_name: str) -> etree._Element:
    part_size = _zip_part_size_bytes(archive, part_name)
    if part_size > MAX_HWPX_XML_PART_BYTES:
        raise DocumentReadError(
            f"HWPX XML part exceeds {MAX_HWPX_XML_PART_BYTES // (1024 * 1024)}MB: {part_name}"
        )
    return etree.fromstring(archive.read(part_name))


def _read_xml_part(archive: ZipFile, part_name: str) -> etree._Element:
    return read_hwpx_xml_part(archive, part_name)


def _zip_part_size_bytes(archive: ZipFile, part_name: str) -> int:
    try:
        return int(archive.getinfo(part_name).file_size)
    except KeyError as exc:
        raise DocumentReadError(f"HWPX XML part not found: {part_name}") from exc


def _int_attr(element: etree._Element | None, attr_name: str) -> int:
    if element is None:
        return 0
    try:
        return int(element.get(attr_name, "0"))
    except (TypeError, ValueError):
        return 0


def _section_sort_key(part_name: str) -> tuple[int, str]:
    match = re.search(r"section(\d+)\.xml$", part_name)
    if match is None:
        return (0, part_name)
    return (int(match.group(1)), part_name)


def _serialize_element(element: etree._Element) -> dict[str, Any]:
    return {
        "tag": etree.QName(element).localname,
        "attrs": dict(element.attrib),
        "children": [_serialize_element(child) for child in element],
    }


def _child_snapshot(snapshot: dict[str, Any], tag: str) -> dict[str, Any] | None:
    for child in snapshot.get("children", []):
        if child.get("tag") == tag:
            return child
    return None


def _style_map_value(snapshot: dict[str, Any] | None) -> int | None:
    if snapshot is None:
        return None
    attrs = snapshot.get("attrs", {})
    for role in FONT_ROLE_ORDER:
        if role in attrs:
            try:
                return int(attrs[role])
            except (TypeError, ValueError):
                return None
    return None


def _height_to_pt(raw_height: str | None) -> float | None:
    if raw_height in (None, ""):
        return None
    try:
        return round(int(raw_height) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def _find_ancestor_by_local_name(
    element: etree._Element,
    local_name: str,
) -> etree._Element | None:
    current = element.getparent()
    while current is not None:
        if etree.QName(current).localname == local_name:
            return current
        current = current.getparent()
    return None


def _find_child(element: etree._Element | None, local_name: str) -> etree._Element | None:
    if element is None:
        return None
    for child in element:
        if etree.QName(child).localname == local_name:
            return child
    return None


def _safe_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
