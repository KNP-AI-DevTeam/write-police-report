"""Local document height estimation from HWPX XML and backend line counts."""

from __future__ import annotations

from math import ceil
from pathlib import Path
from typing import Literal
from zipfile import ZipFile

from lxml import etree
from pydantic import BaseModel, Field

from hwp_fit_mcp.domain import ParagraphIR
from hwp_fit_mcp.layout.page_geometry import hwpunit_to_mm, pt_to_hwpunit
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.layout_backends.registry import get_layout_backend
from hwp_fit_mcp.parser import parse_hwpx_document
from hwp_fit_mcp.rhwp_layer import RhwpRenderContext, RhwpSidecarError, get_or_create_render_context

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
DEFAULT_LINE_SPACING_PERCENT = 160


class ParagraphHeightEstimate(BaseModel):
    """Height estimate for one HWPX paragraph."""

    paragraph_id: str
    source_index: int
    text_preview: str
    container_width_hwpunit: int
    predicted_line_count: int
    font_size_pt: float
    line_spacing_type: str
    line_spacing_value: int
    line_height_hwpunit: int
    margin_top_hwpunit: int = 0
    margin_bottom_hwpunit: int = 0
    table_height_hwpunit: int = 0
    layout_backend: str = "rhwp_layer"
    estimated_height_hwpunit: int
    cumulative_height_hwpunit: int
    estimated_page_index: int
    included: bool = True
    reason: str | None = None


class DocumentHeightEstimate(BaseModel):
    """One-page fit estimate for an assembled HWPX artifact."""

    status: Literal["ok"] = "ok"
    source_path: str
    usable_page_height_hwpunit: int
    usable_page_height_mm: float
    estimated_content_height_hwpunit: int
    estimated_content_height_mm: float
    estimated_page_count: int
    overflows_one_page: bool
    overflow_hwpunit: int
    overflow_mm: float
    assumptions: list[str] = Field(default_factory=list)
    paragraph_estimates: list[ParagraphHeightEstimate] = Field(default_factory=list)


def estimate_hwpx_document_height(
    source: str | Path,
    *,
    layout_backend: LayoutBackendName | str | None = None,
) -> DocumentHeightEstimate:
    """Estimate whether *source* exceeds one page using wrap-derived line counts."""

    source_path = Path(source)
    document = parse_hwpx_document(source_path)
    backend = get_layout_backend(layout_backend)
    rhwp_context = (
        get_or_create_render_context(source_path) if backend.name == "rhwp_layer" else None
    )
    with ZipFile(source_path) as archive:
        header_root = etree.fromstring(archive.read("Contents/header.xml"))
        section_root = etree.fromstring(archive.read("Contents/section0.xml"))

    para_pr_catalog = _build_para_pr_catalog(header_root)
    usable_page_height_hwpunit = _usable_page_height_hwpunit(section_root)
    xml_paragraphs = section_root.xpath(".//hp:p", namespaces=NS)
    paragraph_estimates: list[ParagraphHeightEstimate] = []
    cumulative_height_hwpunit = 0
    occurrence_by_text: dict[str, int] = {}

    for source_index, xml_paragraph in enumerate(xml_paragraphs):
        paragraph = document.paragraphs[source_index]
        occurrence_key = _normalize_measurement_text(paragraph.text)
        occurrence_index = occurrence_by_text.get(occurrence_key, 0)
        if occurrence_key:
            occurrence_by_text[occurrence_key] = occurrence_index + 1
        table_height_hwpunit = _table_height_hwpunit(xml_paragraph)
        included, reason = _paragraph_inclusion(xml_paragraph, paragraph)
        style = para_pr_catalog.get(xml_paragraph.get("paraPrIDRef"), _default_para_style())
        predicted_line_count = (
            0
            if table_height_hwpunit > 0
            else _predict_line_count(
                paragraph,
                backend_name=backend.name,
                rhwp_context=rhwp_context,
                section_index=0,
                occurrence_index=occurrence_index,
            )
            if included
            else 0
        )
        font_size_pt = _max_font_size_pt(paragraph)
        line_height_hwpunit = _line_height_hwpunit(
            font_size_pt=font_size_pt,
            line_spacing_type=style["line_spacing_type"],
            line_spacing_value=style["line_spacing_value"],
        )
        estimated_height_hwpunit = 0
        if included:
            body_height_hwpunit = (
                table_height_hwpunit
                if table_height_hwpunit > 0
                else predicted_line_count * line_height_hwpunit
            )
            estimated_height_hwpunit = (
                body_height_hwpunit
                + style["margin_top_hwpunit"]
                + style["margin_bottom_hwpunit"]
            )
            cumulative_height_hwpunit += estimated_height_hwpunit

        estimated_page_index = max(
            ceil(cumulative_height_hwpunit / max(usable_page_height_hwpunit, 1)),
            1,
        )
        paragraph_estimates.append(
            ParagraphHeightEstimate(
                paragraph_id=paragraph.paragraph_id,
                source_index=source_index,
                text_preview=_preview(paragraph.text),
                container_width_hwpunit=paragraph.container_width_hwpunit,
                predicted_line_count=predicted_line_count,
                font_size_pt=font_size_pt,
                line_spacing_type=style["line_spacing_type"],
                line_spacing_value=style["line_spacing_value"],
                line_height_hwpunit=line_height_hwpunit,
                margin_top_hwpunit=style["margin_top_hwpunit"],
                margin_bottom_hwpunit=style["margin_bottom_hwpunit"],
                table_height_hwpunit=table_height_hwpunit,
                layout_backend=backend.name,
                estimated_height_hwpunit=estimated_height_hwpunit,
                cumulative_height_hwpunit=cumulative_height_hwpunit,
                estimated_page_index=estimated_page_index,
                included=included,
                reason=reason,
            )
        )

    estimated_page_count = max(
        ceil(cumulative_height_hwpunit / max(usable_page_height_hwpunit, 1)),
        1,
    )
    overflow_hwpunit = max(cumulative_height_hwpunit - usable_page_height_hwpunit, 0)
    return DocumentHeightEstimate(
        source_path=str(source_path),
        usable_page_height_hwpunit=usable_page_height_hwpunit,
        usable_page_height_mm=hwpunit_to_mm(usable_page_height_hwpunit),
        estimated_content_height_hwpunit=cumulative_height_hwpunit,
        estimated_content_height_mm=hwpunit_to_mm(cumulative_height_hwpunit),
        estimated_page_count=estimated_page_count,
        overflows_one_page=overflow_hwpunit > 0,
        overflow_hwpunit=overflow_hwpunit,
        overflow_mm=hwpunit_to_mm(overflow_hwpunit),
        assumptions=[
            f"Line count is measured by the {backend.name} layout backend.",
            "Line height is font_size_pt * lineSpacingPercent converted to HWPUNIT.",
            "Top-level table height uses hp:tbl/hp:sz/@height when available.",
            "Table-cell paragraphs are not counted again when the table host height is available.",
            "rhwp table measurement is required before treating table estimates as ground truth.",
            "Natural page-boundary behavior remains a Phase 2 rhwp measurement task.",
        ],
        paragraph_estimates=paragraph_estimates,
    )


def estimate_document_height(source: str | Path) -> DocumentHeightEstimate:
    """Public alias for Phase 2 preview workflows."""

    return estimate_hwpx_document_height(source)


def _predict_line_count(
    paragraph: ParagraphIR,
    *,
    backend_name: str | None = None,
    rhwp_context: RhwpRenderContext | None = None,
    section_index: int | None = None,
    occurrence_index: int | None = None,
) -> int:
    if not paragraph.text.strip():
        return 1
    if backend_name == "rhwp_layer":
        if rhwp_context is None:
            raise RhwpSidecarError(
                "rhwp_measure_failed",
                "rhwp 문서 높이 측정에는 assembled HWPX render context가 필요합니다.",
            )
        measurement = rhwp_context.measure_paragraph(
            {
                "section_index": section_index,
                "paragraph_index": None,
                "target_text": paragraph.text,
                "occurrence_index": occurrence_index,
            }
        )
        return measurement.line_count
    measurement = get_layout_backend(backend_name).measure_paragraph(
        text=paragraph.text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
    )
    return measurement.predicted_line_count


def _build_para_pr_catalog(header_root: etree._Element) -> dict[str | None, dict[str, int | str]]:
    catalog: dict[str | None, dict[str, int | str]] = {}
    for para_pr in header_root.xpath(".//*[local-name()='paraPr']"):
        catalog[para_pr.get("id")] = _extract_para_style(para_pr)
    return catalog


def _extract_para_style(para_pr: etree._Element) -> dict[str, int | str]:
    line_spacing = _first_descendant_by_local_name(para_pr, "lineSpacing")
    line_spacing_type = (
        line_spacing.get("type", "PERCENT") if line_spacing is not None else "PERCENT"
    )
    line_spacing_value = _int_attr(
        line_spacing,
        "value",
        default=DEFAULT_LINE_SPACING_PERCENT,
    )
    margin = _first_descendant_by_local_name(para_pr, "margin")
    return {
        "line_spacing_type": line_spacing_type,
        "line_spacing_value": line_spacing_value,
        "margin_top_hwpunit": _margin_child_value(margin, "prev"),
        "margin_bottom_hwpunit": _margin_child_value(margin, "next"),
    }


def _default_para_style() -> dict[str, int | str]:
    return {
        "line_spacing_type": "PERCENT",
        "line_spacing_value": DEFAULT_LINE_SPACING_PERCENT,
        "margin_top_hwpunit": 0,
        "margin_bottom_hwpunit": 0,
    }


def _line_height_hwpunit(
    *,
    font_size_pt: float,
    line_spacing_type: str,
    line_spacing_value: int,
) -> int:
    if line_spacing_type == "PERCENT":
        return pt_to_hwpunit(font_size_pt * line_spacing_value / 100.0)
    if line_spacing_type in {"HWPUNIT", "FIXED"}:
        return max(line_spacing_value, pt_to_hwpunit(font_size_pt))
    return pt_to_hwpunit(font_size_pt * DEFAULT_LINE_SPACING_PERCENT / 100.0)


def _max_font_size_pt(paragraph: ParagraphIR) -> float:
    sizes = [run.style_profile.size_pt for run in paragraph.runs if run.style_profile is not None]
    sizes.append(paragraph.style_profile.size_pt)
    return max(sizes)


def _usable_page_height_hwpunit(section_root: etree._Element) -> int:
    page_properties = section_root.xpath(".//hp:secPr[1]/hp:pagePr", namespaces=NS)
    if not page_properties:
        return 0
    page_property = page_properties[0]
    margin_nodes = page_property.xpath("./hp:margin", namespaces=NS)
    margin = margin_nodes[0] if margin_nodes else None
    return max(
        _int_attr(page_property, "height")
        - _int_attr(margin, "top")
        - _int_attr(margin, "bottom")
        - _int_attr(margin, "header")
        - _int_attr(margin, "footer"),
        0,
    )


def _paragraph_inclusion(
    paragraph_xml: etree._Element,
    paragraph: ParagraphIR,
) -> tuple[bool, str | None]:
    if paragraph_xml.xpath("ancestor::hp:header | ancestor::hp:footer", namespaces=NS):
        return False, "header_or_footer"
    if paragraph_xml.xpath("ancestor::hp:tbl", namespaces=NS):
        return False, "table_cell_counted_by_host"
    if _table_height_hwpunit(paragraph_xml) > 0:
        return True, "table_host_paragraph"
    if paragraph.text.strip():
        return True, None
    return False, "empty_paragraph"


def _table_height_hwpunit(paragraph_xml: etree._Element) -> int:
    table_heights = [
        _int_attr(table_size, "height")
        for table_size in paragraph_xml.xpath("./hp:run/hp:tbl/hp:sz", namespaces=NS)
    ]
    return sum(height for height in table_heights if height > 0)


def _first_descendant_by_local_name(
    element: etree._Element,
    local_name: str,
) -> etree._Element | None:
    matches = element.xpath(f".//*[local-name()='{local_name}']")
    return matches[0] if matches else None


def _margin_child_value(margin: etree._Element | None, child_name: str) -> int:
    if margin is None:
        return 0
    for child in margin:
        if etree.QName(child).localname == child_name:
            return _int_attr(child, "value")
    return 0


def _int_attr(element: etree._Element | None, name: str, *, default: int = 0) -> int:
    if element is None:
        return default
    raw_value = element.get(name)
    if raw_value in (None, ""):
        return default
    try:
        return int(raw_value)
    except ValueError:
        return default


def _preview(text: str, max_chars: int = 80) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 1] + "…"


def _normalize_measurement_text(value: str) -> str:
    return " ".join(str(value or "").split())
