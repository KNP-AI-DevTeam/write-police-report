"""Materialize assistant upload edits into HWPX revisions."""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.document_ids import make_paragraph_id
from hwp_fit_mcp.editor.xml_utils import (
    build_preview_text,
    section_sort_key,
    strip_ancestor_table_host_linesegarrays_for_node,
    strip_linesegarray,
    update_content_hpf_modified_date,
)
from hwp_fit_mcp.errors import DocumentReadError

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}


def materialize_uploaded_hwpx_payload_to_hwpx(
    source: str | Path,
    *,
    before_payload: dict[str, Any],
    after_payload: dict[str, Any],
    output_path: str | Path,
) -> Path:
    """Write a new HWPX by applying payload-level paragraph changes."""

    source_path = Path(source)
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")
    output = Path(output_path)
    archive_entries, section_names, section_roots = _read_hwpx_sections(source_path)
    paragraphs = _document_paragraphs(section_roots)
    paragraph_by_id = {
        make_paragraph_id(index): paragraph for index, paragraph in enumerate(paragraphs)
    }
    before_entries = _payload_paragraph_entries(before_payload)
    after_entries = _payload_paragraph_entries(after_payload)
    before_ids = {
        paragraph_id
        for paragraph_id in (
            _entry_paragraph_id(entry, index)
            for index, entry in enumerate(before_entries)
        )
        if paragraph_id
    }
    after_existing_ids = {
        paragraph_id
        for paragraph_id in (
            _entry_paragraph_id(entry, index)
            for index, entry in enumerate(after_entries)
            if not _is_insert_entry(entry)
        )
        if paragraph_id
    }

    for paragraph_id in sorted(
        before_ids - after_existing_ids,
        key=_paragraph_id_sort_key,
        reverse=True,
    ):
        paragraph = paragraph_by_id.get(paragraph_id)
        if paragraph is not None:
            _remove_paragraph(paragraph)

    inserted_after: dict[str, etree._Element] = {}
    for index, entry in enumerate(after_entries):
        text = str(entry.get("text") or "")
        if _is_insert_entry(entry):
            _insert_paragraph_entry(
                entry,
                text=text,
                paragraph_by_id=paragraph_by_id,
                inserted_after=inserted_after,
            )
            continue
        paragraph_id = _entry_paragraph_id(entry, index)
        if not paragraph_id:
            continue
        paragraph = paragraph_by_id.get(paragraph_id)
        if paragraph is None:
            continue
        before_entry = _entry_by_paragraph_id(before_entries, paragraph_id)
        if before_entry is None or str(before_entry.get("text") or "") != text:
            _replace_paragraph_text(paragraph, text)

    _write_hwpx_sections(
        source_path=source_path,
        output_path=output,
        archive_entries=archive_entries,
        section_names=section_names,
        section_roots=section_roots,
    )
    return output


def inserted_paragraph_payload_entry(
    *,
    text: str,
    anchor_paragraph_id: str,
    position: str,
    style_source_paragraph_id: str | None = None,
) -> dict[str, Any]:
    """Return a payload entry understood by the uploaded HWPX materializer."""

    return {
        "text": text,
        "_anchor": {
            "kind": "paragraph",
            "paragraph_id": "",
            "source_index": None,
            "text_hash": "",
            "role": "body",
            "container": "body",
            "editable": True,
            "insert": {
                "anchor_paragraph_id": anchor_paragraph_id,
                "position": "before" if position == "before" else "after",
                "style_source_paragraph_id": style_source_paragraph_id or anchor_paragraph_id,
            },
        },
    }


def _read_hwpx_sections(
    source_path: Path,
) -> tuple[dict[str, bytes], list[str], list[etree._Element]]:
    try:
        with ZipFile(source_path) as archive:
            archive_entries = {
                info.filename: archive.read(info.filename) for info in archive.infolist()
            }
            section_names = sorted(
                (
                    name
                    for name in archive_entries
                    if name.startswith("Contents/section") and name.endswith(".xml")
                ),
                key=section_sort_key,
            )
            if not section_names:
                raise DocumentReadError(f"No section XML parts found in {source_path}")
            section_roots = [etree.fromstring(archive_entries[name]) for name in section_names]
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError(f"Failed to open HWPX source: {source_path}") from exc
    return archive_entries, section_names, section_roots


def _write_hwpx_sections(
    *,
    source_path: Path,
    output_path: Path,
    archive_entries: dict[str, bytes],
    section_names: list[str],
    section_roots: list[etree._Element],
) -> None:
    preview_text = build_preview_text(section_roots)
    updated_content_hpf = update_content_hpf_modified_date(
        archive_entries.get("Contents/content.hpf")
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(source_path) as archive, ZipFile(output_path, "w") as output_archive:
        for info in archive.infolist():
            if info.filename in section_names:
                section_index = section_names.index(info.filename)
                output_archive.writestr(
                    info,
                    etree.tostring(
                        section_roots[section_index],
                        encoding="UTF-8",
                        xml_declaration=True,
                        standalone=True,
                    ),
                )
                continue
            if info.filename == "Preview/PrvText.txt":
                output_archive.writestr(info, preview_text.encode("utf-8"))
                continue
            if info.filename == "Contents/content.hpf" and updated_content_hpf is not None:
                output_archive.writestr(info, updated_content_hpf)
                continue
            output_archive.writestr(info, archive.read(info.filename))


def _document_paragraphs(section_roots: list[etree._Element]) -> list[etree._Element]:
    paragraphs: list[etree._Element] = []
    for section_root in section_roots:
        paragraphs.extend(section_root.xpath(".//hp:p", namespaces=NS))
    return paragraphs


def _payload_paragraph_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    value = payload.get("paragraphs")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _entry_paragraph_id(entry: dict[str, Any], fallback_index: int) -> str:
    anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
    paragraph_id = str(anchor.get("paragraph_id") or "").strip()
    if paragraph_id:
        return paragraph_id
    if _is_insert_entry(entry):
        return ""
    return make_paragraph_id(fallback_index)


def _entry_by_paragraph_id(
    entries: list[dict[str, Any]],
    paragraph_id: str,
) -> dict[str, Any] | None:
    for index, entry in enumerate(entries):
        if _entry_paragraph_id(entry, index) == paragraph_id:
            return entry
    return None


def _is_insert_entry(entry: dict[str, Any]) -> bool:
    anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
    return isinstance(anchor.get("insert"), dict)


def _insert_paragraph_entry(
    entry: dict[str, Any],
    *,
    text: str,
    paragraph_by_id: dict[str, etree._Element],
    inserted_after: dict[str, etree._Element],
) -> None:
    anchor = entry.get("_anchor") if isinstance(entry.get("_anchor"), dict) else {}
    insert = anchor.get("insert") if isinstance(anchor.get("insert"), dict) else {}
    anchor_id = str(insert.get("anchor_paragraph_id") or "").strip()
    if not anchor_id:
        raise DocumentReadError("Inserted paragraph is missing an anchor paragraph id.")
    anchor_paragraph = paragraph_by_id.get(anchor_id)
    if anchor_paragraph is None:
        raise DocumentReadError(f"Inserted paragraph anchor was not found: {anchor_id}")
    style_source_id = str(insert.get("style_source_paragraph_id") or anchor_id).strip()
    style_source = paragraph_by_id.get(style_source_id)
    if style_source is None:
        style_source = anchor_paragraph
    new_paragraph = deepcopy(style_source)
    _replace_paragraph_text(new_paragraph, text)
    position = str(insert.get("position") or "after")
    parent = anchor_paragraph.getparent()
    if parent is None:
        raise DocumentReadError(f"Inserted paragraph anchor has no parent: {anchor_id}")
    if position == "before":
        parent.insert(parent.index(anchor_paragraph), new_paragraph)
    else:
        insertion_anchor = inserted_after.get(anchor_id) or anchor_paragraph
        insertion_parent = insertion_anchor.getparent()
        if insertion_parent is None:
            raise DocumentReadError(f"Inserted paragraph anchor has no parent: {anchor_id}")
        insertion_parent.insert(insertion_parent.index(insertion_anchor) + 1, new_paragraph)
        inserted_after[anchor_id] = new_paragraph
    strip_linesegarray(new_paragraph)
    strip_ancestor_table_host_linesegarrays_for_node(new_paragraph)


def _replace_paragraph_text(paragraph: etree._Element, replacement_text: str) -> None:
    text_nodes = paragraph.xpath(".//hp:t", namespaces=NS)
    if not text_nodes:
        run_nodes = paragraph.xpath("./hp:run", namespaces=NS)
        if run_nodes:
            text_node = etree.Element(f"{{{PARA_NS}}}t")
            text_node.text = replacement_text
            run_nodes[0].append(text_node)
        return
    text_nodes[0].text = replacement_text
    for extra_text_node in text_nodes[1:]:
        extra_text_node.text = ""
    strip_linesegarray(paragraph)
    strip_ancestor_table_host_linesegarrays_for_node(paragraph)


def _remove_paragraph(paragraph: etree._Element) -> None:
    parent = paragraph.getparent()
    if parent is None:
        return
    parent.remove(paragraph)
    strip_ancestor_table_host_linesegarrays_for_node(parent)


def _paragraph_id_sort_key(paragraph_id: str) -> int:
    match = re.search(r"(\d+)$", paragraph_id)
    return int(match.group(1)) if match else 0
