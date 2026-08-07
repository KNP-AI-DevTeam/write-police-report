"""Shared XML helpers for HWPX template assembly."""

from __future__ import annotations

from lxml import etree

from hwp_fit_mcp import hwpx_xml_text

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
FIXED_WIDTH_SPACE = hwpx_xml_text.FIXED_WIDTH_SPACE
NO_BREAK_SPACE = hwpx_xml_text.NO_BREAK_SPACE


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


def _strip_linesegarray(paragraph: etree._Element) -> None:
    for linesegarray in paragraph.xpath("./hp:linesegarray", namespaces=NS):
        paragraph.remove(linesegarray)


def _strip_ancestor_table_host_linesegarrays_for_node(node: etree._Element) -> None:
    current = node.getparent()
    while current is not None:
        if etree.QName(current).localname == "p" and current.xpath(
            "./hp:run/hp:ctrl/hp:header | ./hp:run/hp:ctrl/hp:footer",
            namespaces=NS,
        ):
            # Header/footer controls own their fixed layout subtree. Editing a
            # descendant cell does not invalidate the body paragraph anchor.
            pass
        elif etree.QName(current).localname == "p" and current.xpath(
            "./hp:run/hp:tbl",
            namespaces=NS,
        ):
            _strip_linesegarray(current)
        current = current.getparent()


def _find_child(element: etree._Element | None, local_name: str) -> etree._Element | None:
    if element is None:
        return None
    for child in element:
        if etree.QName(child).localname == local_name:
            return child
    return None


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


def _text_node_content(text_node: etree._Element) -> str:
    return hwpx_xml_text.text_node_content(text_node)
