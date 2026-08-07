"""Extract reusable style metadata from HWPX table prototypes."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from zipfile import ZipFile

from lxml import etree
from pydantic import BaseModel, Field

from hwp_fit_mcp.editor.xml_utils import NS, find_child, int_attr, section_sort_key
from hwp_fit_mcp.errors import DocumentReadError


class ExtractedBorderSide(BaseModel):
    """One HWPX border edge resolved from a borderFill."""

    type: str = "NONE"
    width: str | None = None
    color: str | None = None


class ExtractedBorderEdges(BaseModel):
    """Four-way border edge metadata."""

    left: ExtractedBorderSide = Field(default_factory=ExtractedBorderSide)
    right: ExtractedBorderSide = Field(default_factory=ExtractedBorderSide)
    top: ExtractedBorderSide = Field(default_factory=ExtractedBorderSide)
    bottom: ExtractedBorderSide = Field(default_factory=ExtractedBorderSide)


class ExtractedCellMargins(BaseModel):
    """Cell text margins in HWPUNIT."""

    left_hwpunit: int | None = None
    right_hwpunit: int | None = None
    top_hwpunit: int | None = None
    bottom_hwpunit: int | None = None


class ExtractedFillStyle(BaseModel):
    """Cell fill metadata resolved from borderFill."""

    background_color: str | None = None


class ExtractedTableCellStyle(BaseModel):
    """One table cell style/geometry snapshot."""

    row: int
    col: int
    row_span: int = 1
    col_span: int = 1
    width_hwpunit: int = 0
    height_hwpunit: int = 0
    border_fill_id_ref: str | None = None
    border_edges: ExtractedBorderEdges = Field(default_factory=ExtractedBorderEdges)
    fill: ExtractedFillStyle | None = None
    para_pr_id_ref: str | None = None
    char_pr_id_refs: list[str] = Field(default_factory=list)
    horizontal_align: str | None = None
    vertical_align: str | None = None
    text_margin_hwpunit: ExtractedCellMargins = Field(default_factory=ExtractedCellMargins)
    sample_text: str = ""


class ExtractedTableStyleProfile(BaseModel):
    """Reusable style profile for one HWPX table prototype."""

    source_path: str
    table_index: int
    table_id: str | None = None
    row_count: int
    col_count: int
    table_width_hwpunit: int = 0
    table_height_hwpunit: int = 0
    border_fill_id_ref: str | None = None
    style_refs: dict[str, list[str]] = Field(default_factory=dict)
    cells: list[list[ExtractedTableCellStyle]]


def extract_table_style_profile(
    source: str | Path,
    *,
    table_index: int = 0,
) -> ExtractedTableStyleProfile:
    """Extract table geometry and cell style metadata from an HWPX source."""

    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"HWPX source does not exist: {source_path}")
    if source_path.suffix.lower() != ".hwpx":
        raise DocumentReadError(f"Table style extraction requires an HWPX source: {source_path}")

    try:
        with ZipFile(source_path) as archive:
            header_root = etree.fromstring(archive.read("Contents/header.xml"))
            section_names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.startswith("Contents/section") and name.endswith(".xml")
                ),
                key=section_sort_key,
            )
            section_roots = [etree.fromstring(archive.read(name)) for name in section_names]
    except Exception as exc:
        raise DocumentReadError(f"Failed to open HWPX source: {source_path}") from exc

    tables = [
        table
        for section_root in section_roots
        for table in section_root.xpath(".//hp:tbl[not(ancestor::hp:tbl)]", namespaces=NS)
    ]
    if table_index < 0 or table_index >= len(tables):
        raise DocumentReadError(
            f"Table index {table_index} is out of range for {source_path.name}."
        )

    table = tables[table_index]
    table_size = find_child(table, "sz")
    rows = table.xpath("./hp:tr", namespaces=NS)
    cells = [_extract_row_cells(row, header_root=header_root) for row in rows]
    return ExtractedTableStyleProfile(
        source_path=str(source_path),
        table_index=table_index,
        table_id=table.get("id"),
        row_count=len(rows),
        col_count=max((len(row_cells) for row_cells in cells), default=0),
        table_width_hwpunit=int_attr(table_size, "width"),
        table_height_hwpunit=int_attr(table_size, "height"),
        border_fill_id_ref=table.get("borderFillIDRef"),
        style_refs=_collect_style_refs(table),
        cells=cells,
    )


def _extract_row_cells(
    row: etree._Element,
    *,
    header_root: etree._Element,
) -> list[ExtractedTableCellStyle]:
    return [
        _extract_cell_style(cell, header_root=header_root)
        for cell in row.xpath("./hp:tc", namespaces=NS)
    ]


def _extract_cell_style(
    cell: etree._Element,
    *,
    header_root: etree._Element,
) -> ExtractedTableCellStyle:
    addr = find_child(cell, "cellAddr")
    span = find_child(cell, "cellSpan")
    size = find_child(cell, "cellSz")
    margin = find_child(cell, "cellMargin")
    sub_list = find_child(cell, "subList")
    first_paragraph = _first_cell_paragraph(cell)
    border_fill_id_ref = cell.get("borderFillIDRef")
    fill, border_edges = _extract_border_fill(header_root, border_fill_id_ref)
    return ExtractedTableCellStyle(
        row=int_attr(addr, "rowAddr"),
        col=int_attr(addr, "colAddr"),
        row_span=int_attr(span, "rowSpan") or 1,
        col_span=int_attr(span, "colSpan") or 1,
        width_hwpunit=int_attr(size, "width"),
        height_hwpunit=int_attr(size, "height"),
        border_fill_id_ref=border_fill_id_ref,
        border_edges=border_edges,
        fill=fill,
        para_pr_id_ref=first_paragraph.get("paraPrIDRef") if first_paragraph is not None else None,
        char_pr_id_refs=_cell_char_pr_refs(cell),
        horizontal_align=_paragraph_align(header_root, first_paragraph),
        vertical_align=_vertical_align(sub_list),
        text_margin_hwpunit=ExtractedCellMargins(
            left_hwpunit=int_attr(margin, "left"),
            right_hwpunit=int_attr(margin, "right"),
            top_hwpunit=int_attr(margin, "top"),
            bottom_hwpunit=int_attr(margin, "bottom"),
        ),
        sample_text=_normalize_space(" ".join(cell.xpath(".//hp:t/text()", namespaces=NS))),
    )


def _collect_style_refs(table: etree._Element) -> dict[str, list[str]]:
    refs: dict[str, set[str]] = {
        "paraPrIDRef": set(),
        "charPrIDRef": set(),
        "borderFillIDRef": set(),
        "styleIDRef": set(),
    }
    for element in table.iter():
        for name, value in element.attrib.items():
            if name in refs and value:
                refs[name].add(value)
    return {key: sorted(values, key=_natural_key) for key, values in refs.items()}


def _extract_border_fill(
    header_root: etree._Element,
    border_fill_id_ref: str | None,
) -> tuple[ExtractedFillStyle | None, ExtractedBorderEdges]:
    border_fill = _find_border_fill_element(header_root, border_fill_id_ref)
    if border_fill is None:
        return None, ExtractedBorderEdges()
    return (
        ExtractedFillStyle(background_color=_fill_color(border_fill)),
        ExtractedBorderEdges(
            left=_border_side(border_fill, "leftBorder"),
            right=_border_side(border_fill, "rightBorder"),
            top=_border_side(border_fill, "topBorder"),
            bottom=_border_side(border_fill, "bottomBorder"),
        ),
    )


def _border_side(border_fill: etree._Element, edge_name: str) -> ExtractedBorderSide:
    edge = find_child(border_fill, edge_name)
    if edge is None:
        return ExtractedBorderSide()
    return ExtractedBorderSide(
        type=edge.get("type", "NONE"),
        width=edge.get("width"),
        color=edge.get("color"),
    )


def _find_border_fill_element(
    header_root: etree._Element,
    border_fill_id_ref: str | None,
) -> etree._Element | None:
    if not border_fill_id_ref:
        return None
    for element in header_root.iter():
        if etree.QName(element).localname == "borderFill" and element.get("id") == border_fill_id_ref:
            return element
    return None


def _fill_color(border_fill: etree._Element) -> str | None:
    for child in border_fill.iter():
        if etree.QName(child).localname == "winBrush":
            color = child.get("faceColor")
            if color and color.lower() != "none":
                return color
    return None


def _first_cell_paragraph(cell: etree._Element) -> etree._Element | None:
    paragraphs = cell.xpath("./hp:subList/hp:p", namespaces=NS)
    return paragraphs[0] if paragraphs else None


def _cell_char_pr_refs(cell: etree._Element) -> list[str]:
    refs: list[str] = []
    for run in cell.xpath(".//hp:run", namespaces=NS):
        char_pr_id_ref = run.get("charPrIDRef")
        if char_pr_id_ref and char_pr_id_ref not in refs:
            refs.append(char_pr_id_ref)
    return refs


def _paragraph_align(
    header_root: etree._Element,
    paragraph: etree._Element | None,
) -> str | None:
    if paragraph is None:
        return None
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    if not para_pr_id_ref:
        return None
    para_pr = header_root.xpath(f'.//*[local-name()="paraPr"][@id="{para_pr_id_ref}"]')
    if not para_pr:
        return None
    align = para_pr[0].xpath('./*[local-name()="align"]')
    if not align:
        return None
    return align[0].get("horizontal")


def _vertical_align(sub_list: etree._Element | None) -> str | None:
    if sub_list is None:
        return None
    return sub_list.get("vertAlign") or sub_list.get("verticalAlign")


def _normalize_space(value: str) -> str:
    return " ".join(value.split())


def _natural_key(value: str) -> tuple[Any, ...]:
    parts: list[Any] = []
    current = ""
    current_is_digit: bool | None = None
    for char in value:
        is_digit = char.isdigit()
        if current and is_digit != current_is_digit:
            parts.append(int(current) if current_is_digit else current)
            current = ""
        current += char
        current_is_digit = is_digit
    if current:
        parts.append(int(current) if current_is_digit else current)
    return tuple(parts)
