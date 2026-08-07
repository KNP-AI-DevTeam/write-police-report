"""Shared XML helpers for HWPX editing workflows."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from lxml import etree

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}


def section_sort_key(part_name: str) -> tuple[int, str]:
    """Sort HWPX section part names by numeric suffix."""

    match = re.search(r"section(\d+)\.xml$", part_name)
    if match is None:
        return (0, part_name)
    return (int(match.group(1)), part_name)


def find_child(element: etree._Element | None, local_name: str) -> etree._Element | None:
    """Return the first direct child with *local_name*."""

    if element is None:
        return None
    for child in element:
        if etree.QName(child).localname == local_name:
            return child
    return None


def int_attr(element: etree._Element | None, attribute: str, *, default: int = 0) -> int:
    """Safely parse an integer attribute."""

    if element is None:
        return default
    raw_value = element.get(attribute)
    if raw_value in (None, ""):
        return default
    try:
        return int(raw_value)
    except ValueError:
        return default


def strip_linesegarray(paragraph: etree._Element) -> None:
    """Remove paragraph-local line segment caches."""

    for linesegarray in paragraph.xpath("./hp:linesegarray", namespaces=NS):
        paragraph.remove(linesegarray)


def strip_ancestor_table_host_linesegarrays_for_node(node: etree._Element) -> None:
    """Strip cached layout arrays from ancestor table host paragraphs."""

    current = node.getparent()
    while current is not None:
        if etree.QName(current).localname == "p" and current.xpath(
            "./hp:run/hp:tbl", namespaces=NS
        ):
            strip_linesegarray(current)
        current = current.getparent()


def build_preview_text(section_roots: list[etree._Element]) -> str:
    """Render Preview/PrvText.txt content from paragraph text."""

    lines: list[str] = []
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            text = "".join(paragraph.xpath("./hp:run/hp:t/text()", namespaces=NS)).strip()
            if text:
                lines.append(f"<{text}>")
    return "\n".join(lines) + ("\n" if lines else "")


def update_content_hpf_modified_date(content_hpf_bytes: bytes | None) -> bytes | None:
    """Update the Content HPF modified date when present."""

    if content_hpf_bytes is None:
        return None
    root = etree.fromstring(content_hpf_bytes)
    namespaces = {"opf": "http://www.idpf.org/2007/opf/"}
    modified_nodes = root.xpath('.//opf:meta[@name="ModifiedDate"]', namespaces=namespaces)
    if modified_nodes:
        modified_nodes[0].text = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


def sync_ref_list_item_count(container: etree._Element | None) -> None:
    """Keep `refList` container itemCnt in sync with actual child count."""

    if container is None:
        return
    if container.get("itemCnt") is not None:
        container.set("itemCnt", str(len(container)))


def refresh_table_dimensions(section_roots: list[etree._Element]) -> None:
    """Refresh table row/column counts and cell addresses."""

    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            rows = table.xpath("./hp:tr", namespaces=NS)
            table.set("rowCnt", str(len(rows)))
            max_cols = refresh_table_cell_addresses(rows)
            if max_cols > 0:
                table.set("colCnt", str(max_cols))


def refresh_table_cell_addresses(rows: list[etree._Element]) -> int:
    """Recalculate logical row/column addresses for cells."""

    max_cols = 0
    active_row_spans: dict[int, int] = {}

    for row_index, row in enumerate(rows):
        next_active_row_spans: dict[int, int] = {}
        logical_col_index = 0

        for cell in row.xpath("./hp:tc", namespaces=NS):
            while active_row_spans.get(logical_col_index, 0) > 0:
                logical_col_index += 1

            cell_addr = find_child(cell, "cellAddr")
            if cell_addr is not None:
                cell_addr.set("rowAddr", str(row_index))
                cell_addr.set("colAddr", str(logical_col_index))

            cell_span = find_child(cell, "cellSpan")
            col_span = max(int_attr(cell_span, "colSpan", default=1), 1)
            row_span = max(int_attr(cell_span, "rowSpan", default=1), 1)
            max_cols = max(max_cols, logical_col_index + col_span)

            if row_span > 1:
                for col_offset in range(col_span):
                    next_active_row_spans[logical_col_index + col_offset] = max(
                        next_active_row_spans.get(logical_col_index + col_offset, 0),
                        row_span - 1,
                    )

            logical_col_index += col_span

        for col_index, remaining_rows in active_row_spans.items():
            if remaining_rows <= 1:
                continue
            next_active_row_spans[col_index] = max(
                next_active_row_spans.get(col_index, 0),
                remaining_rows - 1,
            )
            max_cols = max(max_cols, col_index + 1)

        active_row_spans = next_active_row_spans

    if active_row_spans:
        max_cols = max(max_cols, max(active_row_spans) + 1)
    return max_cols
