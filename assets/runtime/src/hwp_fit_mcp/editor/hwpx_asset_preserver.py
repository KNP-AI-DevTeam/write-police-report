"""Preserve fixed template media when a lossy editor export is promoted."""

from __future__ import annotations

import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any
from zipfile import ZipFile, ZipInfo

from lxml import etree

MEDIA_CONTROL_LOCAL_NAMES = frozenset(
    {
        "arc",
        "chart",
        "container",
        "curve",
        "ellipse",
        "line",
        "ole",
        "pic",
        "polygon",
        "rect",
    }
)


def restore_missing_template_media(
    *,
    active_hwpx_path: Path,
    candidate_hwpx_path: Path,
    template_hwpx_path: Path,
) -> int:
    """Restore template-owned media controls without replacing edited text or styles."""

    if not template_hwpx_path.exists():
        return 0

    with (
        ZipFile(active_hwpx_path) as active_archive,
        ZipFile(candidate_hwpx_path) as candidate_archive,
        ZipFile(template_hwpx_path) as template_archive,
    ):
        active_sections = _section_xml_by_name(active_archive)
        candidate_sections = _section_xml_by_name(candidate_archive)
        template_sections = _section_xml_by_name(template_archive)
        candidate_items = [
            (item, candidate_archive.read(item.filename))
            for item in candidate_archive.infolist()
        ]
        candidate_names = {item.filename for item, _data in candidate_items}

        restored_count = 0
        required_binary_ids: set[str] = set()
        modified_sections: dict[str, bytes] = {}
        for section_name, template_root in template_sections.items():
            active_root = active_sections.get(section_name)
            candidate_root = candidate_sections.get(section_name)
            if active_root is None or candidate_root is None:
                continue
            fixed_signatures = {
                _media_signature(element)
                for element in _iter_root_media_controls(template_root)
            }
            if not fixed_signatures:
                continue
            candidate_signatures = {
                _media_signature(element)
                for element in _iter_root_media_controls(candidate_root)
            }
            candidate_paragraphs = {
                _paragraph_locator(paragraph): paragraph
                for paragraph in _iter_elements(candidate_root, "p")
            }
            section_changed = False
            for media in _iter_root_media_controls(active_root):
                signature = _media_signature(media)
                if signature not in fixed_signatures:
                    continue
                if signature in candidate_signatures:
                    required_binary_ids.update(_binary_item_ids(media))
                    continue
                source_paragraph = _ancestor(media, "p")
                if source_paragraph is None:
                    continue
                candidate_paragraph = candidate_paragraphs.get(
                    _paragraph_locator(source_paragraph)
                )
                if candidate_paragraph is None:
                    continue
                _insert_media_control(
                    candidate_paragraph=candidate_paragraph,
                    source_media=media,
                    source_paragraph=source_paragraph,
                )
                required_binary_ids.update(_binary_item_ids(media))
                candidate_signatures.add(signature)
                restored_count += 1
                section_changed = True
            if section_changed:
                modified_sections[section_name] = etree.tostring(
                    candidate_root,
                    encoding="UTF-8",
                    xml_declaration=True,
                )

        content_hpf, binary_payloads = _restore_binary_manifest_and_payloads(
            active_archive=active_archive,
            candidate_archive=candidate_archive,
            required_binary_ids=required_binary_ids,
            candidate_names=candidate_names,
        )
        modified_items = dict(modified_sections)
        if content_hpf is not None:
            modified_items["Contents/content.hpf"] = content_hpf
        modified_items.update(
            {
                name: data
                for name, data in binary_payloads.items()
                if name in candidate_names
            }
        )
        added_items = [
            (active_archive.getinfo(name), data)
            for name, data in binary_payloads.items()
            if name not in candidate_names
        ]
        if not modified_items and not added_items:
            return 0

    _rewrite_archive(
        candidate_hwpx_path,
        candidate_items=candidate_items,
        modified_items=modified_items,
        added_items=added_items,
    )
    return restored_count


def _section_xml_by_name(archive: ZipFile) -> dict[str, etree._Element]:
    return {
        name: etree.fromstring(archive.read(name))
        for name in archive.namelist()
        if name.startswith("Contents/section") and name.endswith(".xml")
    }


def _iter_root_media_controls(root: etree._Element) -> list[etree._Element]:
    controls: list[etree._Element] = []
    for element in root.iter():
        if _local_name(element) not in MEDIA_CONTROL_LOCAL_NAMES:
            continue
        if any(
            _local_name(ancestor) in MEDIA_CONTROL_LOCAL_NAMES
            for ancestor in element.iterancestors()
        ):
            continue
        controls.append(element)
    return controls


def _media_signature(element: etree._Element) -> tuple[str, str, str]:
    return (
        _local_name(element),
        str(element.get("id") or ""),
        str(element.get("instid") or ""),
    )


def _paragraph_locator(paragraph: etree._Element) -> tuple[Any, ...]:
    cell = _ancestor(paragraph, "tc")
    if cell is not None:
        table_chain: list[tuple[int, str, str, int]] = []
        for ancestor_cell in reversed(
            [ancestor for ancestor in paragraph.iterancestors() if _local_name(ancestor) == "tc"]
        ):
            table = _ancestor(ancestor_cell, "tbl")
            address = _child(ancestor_cell, "cellAddr")
            table_chain.append(
                (
                    _table_structural_index(table) if table is not None else 0,
                    str(address.get("rowAddr") or "") if address is not None else "",
                    str(address.get("colAddr") or "") if address is not None else "",
                    _sibling_index(ancestor_cell, "tc"),
                )
            )
        return (
            "cell",
            tuple(table_chain),
            _sibling_index(paragraph, "p"),
        )

    for container_name in ("header", "footer"):
        container = _ancestor(paragraph, container_name)
        if container is not None:
            paragraphs = _iter_elements(container, "p")
            return (
                container_name,
                str(container.get("applyPageType") or ""),
                paragraphs.index(paragraph),
            )

    root = paragraph.getroottree().getroot()
    body_paragraphs = [
        element
        for element in _iter_elements(root, "p")
        if _ancestor(element, "tbl") is None
        and _ancestor(element, "header") is None
        and _ancestor(element, "footer") is None
    ]
    if paragraph in body_paragraphs:
        return ("body", body_paragraphs.index(paragraph))
    return ("document", _iter_elements(root, "p").index(paragraph))


def _table_structural_index(table: etree._Element) -> int:
    """Locate a table by document structure because rhwp exports normalize IDs to zero."""

    parent_table = _ancestor(table, "tbl")
    if parent_table is None:
        root = table.getroottree().getroot()
        peers = [
            element
            for element in _iter_elements(root, "tbl")
            if _ancestor(element, "tbl") is None
        ]
    else:
        parent_cell = _ancestor(table, "tc")
        peers = [
            element
            for element in _iter_elements(parent_cell, "tbl")
            if _ancestor(element, "tbl") is parent_table
        ] if parent_cell is not None else []
    return peers.index(table) if table in peers else 0


def _insert_media_control(
    *,
    candidate_paragraph: etree._Element,
    source_media: etree._Element,
    source_paragraph: etree._Element,
) -> None:
    source_run = source_media.getparent()
    source_runs = [
        child for child in source_paragraph if _local_name(child) == "run"
    ]
    candidate_runs = [
        child for child in candidate_paragraph if _local_name(child) == "run"
    ]
    source_run_index = source_runs.index(source_run) if source_run in source_runs else 0
    if candidate_runs:
        candidate_run = candidate_runs[min(source_run_index, len(candidate_runs) - 1)]
    else:
        namespace = etree.QName(candidate_paragraph).namespace
        candidate_run = etree.Element(
            etree.QName(namespace, "run"),
            charPrIDRef=str(source_run.get("charPrIDRef") or "0")
            if source_run is not None
            else "0",
        )
        linesegarray = _child(candidate_paragraph, "linesegarray")
        insert_at = (
            candidate_paragraph.index(linesegarray)
            if linesegarray is not None
            else len(candidate_paragraph)
        )
        candidate_paragraph.insert(insert_at, candidate_run)
    source_child_index = (
        source_run.index(source_media)
        if source_run is not None and source_media.getparent() is source_run
        else len(candidate_run)
    )
    candidate_run.insert(min(source_child_index, len(candidate_run)), deepcopy(source_media))


def _binary_item_ids(media: etree._Element) -> set[str]:
    binary_ids: set[str] = set()
    for element in media.iter():
        for attribute_name, value in element.attrib.items():
            if etree.QName(attribute_name).localname == "binaryItemIDRef" and value:
                binary_ids.add(str(value))
    return binary_ids


def _restore_binary_manifest_and_payloads(
    *,
    active_archive: ZipFile,
    candidate_archive: ZipFile,
    required_binary_ids: set[str],
    candidate_names: set[str],
) -> tuple[bytes | None, dict[str, bytes]]:
    if not required_binary_ids:
        return None, {}
    content_path = "Contents/content.hpf"
    if content_path not in active_archive.namelist() or content_path not in candidate_names:
        raise ValueError("고정 양식 그림의 패키지 정보를 찾지 못해 저장 결과를 복원하지 못했어요.")

    active_root = etree.fromstring(active_archive.read(content_path))
    candidate_root = etree.fromstring(candidate_archive.read(content_path))
    active_items = {
        str(element.get("id") or ""): element
        for element in _iter_elements(active_root, "item")
    }
    candidate_items = {
        str(element.get("id") or ""): element
        for element in _iter_elements(candidate_root, "item")
    }
    candidate_manifest = next(
        (element for element in candidate_root.iter() if _local_name(element) == "manifest"),
        None,
    )
    if candidate_manifest is None:
        raise ValueError("고정 양식 그림의 목록을 찾지 못해 저장 결과를 복원하지 못했어요.")

    changed = False
    binary_payloads: dict[str, bytes] = {}
    for binary_id in sorted(required_binary_ids):
        source_item = active_items.get(binary_id)
        if source_item is None:
            raise ValueError("고정 양식 그림 파일의 연결 정보를 찾지 못했어요.")
        candidate_item = candidate_items.get(binary_id)
        if candidate_item is None:
            candidate_manifest.append(deepcopy(source_item))
            changed = True
        elif dict(candidate_item.attrib) != dict(source_item.attrib):
            parent = candidate_item.getparent()
            if parent is None:
                raise ValueError("고정 양식 그림의 목록 구조를 확인하지 못했어요.")
            parent.replace(candidate_item, deepcopy(source_item))
            changed = True
        href = str(source_item.get("href") or "")
        if not href or href not in active_archive.namelist():
            raise ValueError("고정 양식 그림 파일을 찾지 못해 저장 결과를 복원하지 못했어요.")
        if href not in candidate_names or candidate_archive.read(href) != active_archive.read(href):
            binary_payloads[href] = active_archive.read(href)

    content_hpf = (
        etree.tostring(candidate_root, encoding="UTF-8", xml_declaration=True)
        if changed
        else None
    )
    return content_hpf, binary_payloads


def _rewrite_archive(
    path: Path,
    *,
    candidate_items: list[tuple[ZipInfo, bytes]],
    modified_items: dict[str, bytes],
    added_items: list[tuple[ZipInfo, bytes]],
) -> None:
    temp_file = tempfile.NamedTemporaryFile(
        prefix=f".{path.stem}-fixed-media-",
        suffix=path.suffix,
        dir=path.parent,
        delete=False,
    )
    temp_path = Path(temp_file.name)
    temp_file.close()
    try:
        with ZipFile(temp_path, "w") as target:
            for item, data in candidate_items:
                target.writestr(item, modified_items.get(item.filename, data))
            for item, data in added_items:
                target.writestr(item, data)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _iter_elements(root: etree._Element, local_name: str) -> list[etree._Element]:
    return [element for element in root.iter() if _local_name(element) == local_name]


def _ancestor(element: etree._Element, local_name: str) -> etree._Element | None:
    return next(
        (ancestor for ancestor in element.iterancestors() if _local_name(ancestor) == local_name),
        None,
    )


def _child(element: etree._Element, local_name: str) -> etree._Element | None:
    return next((child for child in element if _local_name(child) == local_name), None)


def _sibling_index(element: etree._Element, local_name: str) -> int:
    parent = element.getparent()
    if parent is None:
        return 0
    siblings = [child for child in parent if _local_name(child) == local_name]
    return siblings.index(element)


def _local_name(element: etree._Element) -> str:
    return etree.QName(element).localname
