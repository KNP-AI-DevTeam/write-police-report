"""Shared HWPX XML text-node helpers."""

from __future__ import annotations

from lxml import etree

FIXED_WIDTH_SPACE = "\u2007"
NO_BREAK_SPACE = "\u00a0"


def text_node_content(text_node: etree._Element) -> str:
    """Return visible text represented by an HWPX text node."""

    parts: list[str] = []
    if text_node.text:
        parts.append(text_node.text)
    for child in text_node:
        local_name = etree.QName(child).localname
        if local_name == "lineBreak":
            parts.append("\n")
        elif local_name == "tab":
            parts.append("\t")
        elif local_name == "nbSpace":
            parts.append(NO_BREAK_SPACE)
        elif local_name == "fwSpace":
            parts.append(FIXED_WIDTH_SPACE)
        elif child.text:
            parts.append(child.text)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


__all__ = ["FIXED_WIDTH_SPACE", "NO_BREAK_SPACE", "text_node_content"]
