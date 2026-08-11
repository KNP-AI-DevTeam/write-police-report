"""Normalize inline repeat markers into standalone template paragraphs."""

from __future__ import annotations

import re
from copy import deepcopy

from lxml import etree

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
INLINE_REPEAT_MARKER_PATTERN = re.compile(r"\{\{\s*(?:#|/)\s*.+?\s*\}\}")


def normalize_inline_repeat_markers(section_root: etree._Element) -> etree._Element:
    """Split inline repeat markers into standalone paragraphs in-place."""

    _normalize_paragraph_container(section_root)
    return section_root


def _normalize_paragraph_container(container: etree._Element) -> None:
    index = 0
    while index < len(container):
        paragraph = container[index]
        if etree.QName(paragraph).localname != "p":
            index += 1
            continue

        replacements = _split_inline_repeat_marker_paragraph(paragraph)
        if replacements is None:
            _normalize_embedded_content(paragraph)
            index += 1
            continue

        container.remove(paragraph)
        for offset, replacement in enumerate(replacements):
            container.insert(index + offset, replacement)
            _normalize_embedded_content(replacement)
        index += len(replacements)


def _normalize_embedded_content(paragraph: etree._Element) -> None:
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                for sub_list in child.xpath(".//hp:tc/hp:subList", namespaces=NS):
                    _normalize_paragraph_container(sub_list)
                continue
            if local_name != "ctrl":
                continue
            for sub_list in child.xpath(".//hp:header/hp:subList | .//hp:footer/hp:subList", namespaces=NS):
                _normalize_paragraph_container(sub_list)


def _split_inline_repeat_marker_paragraph(paragraph: etree._Element) -> list[etree._Element] | None:
    if not _is_text_only_paragraph(paragraph):
        return None

    full_text = _direct_paragraph_text(paragraph)
    marker_matches = list(INLINE_REPEAT_MARKER_PATTERN.finditer(full_text))
    if not marker_matches:
        return None
    if len(marker_matches) == 1 and full_text.strip() == marker_matches[0].group(0).strip():
        return None

    segments: list[tuple[int, int]] = []
    cursor = 0
    for match in marker_matches:
        if match.start() > cursor:
            text_segment = full_text[cursor : match.start()]
            if text_segment.strip():
                segments.append((cursor, match.start()))
        segments.append((match.start(), match.end()))
        cursor = match.end()
    if cursor < len(full_text):
        trailing_segment = full_text[cursor:]
        if trailing_segment.strip():
            segments.append((cursor, len(full_text)))

    if len(segments) <= 1:
        return None

    return [_clone_paragraph_with_text_range(paragraph, start, end) for start, end in segments]


def _is_text_only_paragraph(paragraph: etree._Element) -> bool:
    runs = paragraph.xpath("./hp:run", namespaces=NS)
    if not runs:
        return False
    for run in runs:
        for child in run:
            if etree.QName(child).localname != "t":
                return False
    return True


def _direct_paragraph_text(paragraph: etree._Element) -> str:
    fragments: list[str] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            fragments.append("".join(child.itertext()))
    return "".join(fragments)


def _clone_paragraph_with_text_range(
    paragraph: etree._Element,
    start_offset: int,
    end_offset: int,
) -> etree._Element:
    cloned = deepcopy(paragraph)
    for child in list(cloned):
        cloned.remove(child)

    original_runs = paragraph.xpath("./hp:run", namespaces=NS)
    cursor = 0
    appended = False
    for run in original_runs:
        run_text = ""
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            run_text += "".join(child.itertext())
        if not run_text:
            continue

        run_start = cursor
        run_end = cursor + len(run_text)
        cursor = run_end

        overlap_start = max(start_offset, run_start)
        overlap_end = min(end_offset, run_end)
        if overlap_start >= overlap_end:
            continue

        run_clone = deepcopy(run)
        for child in list(run_clone):
            run_clone.remove(child)
        text_element = etree.Element(f"{{{PARA_NS}}}t")
        text_element.text = run_text[overlap_start - run_start : overlap_end - run_start]
        run_clone.append(text_element)
        cloned.append(run_clone)
        appended = True

    if appended:
        return cloned

    run = deepcopy(original_runs[0]) if original_runs else etree.Element(f"{{{PARA_NS}}}run")
    for child in list(run):
        run.remove(child)
    text_element = etree.Element(f"{{{PARA_NS}}}t")
    text_element.text = _direct_paragraph_text(paragraph)[start_offset:end_offset]
    run.append(text_element)
    cloned.append(run)
    return cloned
