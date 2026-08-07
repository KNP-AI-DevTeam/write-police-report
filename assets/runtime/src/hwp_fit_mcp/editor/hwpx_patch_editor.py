"""Materialize document patches into patched HWPX artifacts."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.document_ids import make_paragraph_id
from hwp_fit_mcp.domain import DocumentPatch
from hwp_fit_mcp.editor.xml_utils import (
    build_preview_text,
    find_child,
    section_sort_key,
    strip_ancestor_table_host_linesegarrays_for_node,
    strip_linesegarray,
    sync_ref_list_item_count,
    update_content_hpf_modified_date,
)
from hwp_fit_mcp.errors import DocumentReadError

HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
FONT_ROLE_ORDER = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")


def materialize_patch_to_hwpx(
    source: str | Path,
    patch: DocumentPatch,
    *,
    output_path: str | Path | None = None,
) -> Path:
    """Write a patched HWPX artifact for *patch* and return the output path."""

    source_path = Path(source)
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")
    if source_path.suffix.lower() != ".hwpx":
        raise DocumentReadError(f"Patch materialization requires an HWPX source: {source_path}")

    resolved_output_path = _resolve_output_path(
        source_path=source_path,
        patch=patch,
        output_path=output_path,
    )

    try:
        with ZipFile(source_path) as archive:
            archive_entries = {
                info.filename: archive.read(info.filename) for info in archive.infolist()
            }
            header_root = etree.fromstring(archive_entries["Contents/header.xml"])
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
        raise DocumentReadError(
            f"Failed to open HWPX source for patch application: {source_path}"
        ) from exc

    paragraph = _find_paragraph_by_id(section_roots, patch.target.paragraph_id)
    if paragraph is None:
        raise DocumentReadError(
            f"Paragraph `{patch.target.paragraph_id}` was not found in `{source_path.stem}`."
        )

    style_id_map: dict[str, str] = {}
    for operation in patch.operations:
        if operation.op == "replace_text":
            _replace_paragraph_text(paragraph, str(operation.to_value or ""))
        elif operation.op == "set_spacing":
            style_id_map = _apply_spacing_to_paragraph_runs(
                header_root=header_root,
                paragraph=paragraph,
                spacing=int(operation.to_value),
                existing_style_id_map=style_id_map,
            )
        elif operation.op == "set_ratio":
            style_id_map = _apply_ratio_to_paragraph_runs(
                header_root=header_root,
                paragraph=paragraph,
                ratio=int(operation.to_value),
                existing_style_id_map=style_id_map,
            )

    strip_linesegarray(paragraph)
    strip_ancestor_table_host_linesegarrays_for_node(paragraph)
    preview_text = build_preview_text(section_roots)
    updated_content_hpf = update_content_hpf_modified_date(
        archive_entries.get("Contents/content.hpf"),
    )

    resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(source_path) as archive, ZipFile(resolved_output_path, "w") as output_archive:
        for info in archive.infolist():
            if info.filename == "Contents/header.xml":
                output_archive.writestr(
                    info,
                    etree.tostring(
                        header_root, encoding="UTF-8", xml_declaration=True, standalone=True
                    ),
                )
                continue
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

    return resolved_output_path


def _resolve_output_path(
    *,
    source_path: Path,
    patch: DocumentPatch,
    output_path: str | Path | None,
) -> Path:
    if output_path is not None:
        return Path(output_path)
    return source_path.parent / "output" / f"{source_path.stem}_{patch.patch_id}.hwpx"


def _find_paragraph_by_id(
    section_roots: list[etree._Element],
    paragraph_id: str,
) -> etree._Element | None:
    source_index = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            if make_paragraph_id(source_index) == paragraph_id:
                return paragraph
            source_index += 1
    return None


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


def _apply_spacing_to_paragraph_runs(
    *,
    header_root: etree._Element,
    paragraph: etree._Element,
    spacing: int,
    existing_style_id_map: dict[str, str],
) -> dict[str, str]:
    char_pr_parent = _find_char_pr_parent(header_root)
    if char_pr_parent is None:
        raise DocumentReadError("HWPX header does not contain a charPr parent list.")

    next_char_pr_id = _next_char_pr_id(header_root)
    style_id_map = dict(existing_style_id_map)
    paragraph_runs = paragraph.xpath("./hp:run", namespaces=NS)
    fallback_char_pr_id_ref = next(
        (run.get("charPrIDRef") for run in paragraph_runs if run.get("charPrIDRef")),
        None,
    )

    for run in paragraph_runs:
        if not run.xpath(".//hp:t", namespaces=NS):
            continue
        source_style_id = run.get("charPrIDRef") or fallback_char_pr_id_ref
        if not source_style_id:
            continue
        derived_style_id = style_id_map.get(source_style_id)
        if derived_style_id is None:
            source_char_pr = _find_char_pr_element(header_root, source_style_id)
            if source_char_pr is None:
                continue
            derived_char_pr = deepcopy(source_char_pr)
            derived_style_id = str(next_char_pr_id)
            next_char_pr_id += 1
            derived_char_pr.set("id", derived_style_id)
            spacing_node = find_child(derived_char_pr, "spacing")
            if spacing_node is None:
                spacing_node = etree.Element(f"{{{HEAD_NS}}}spacing")
                derived_char_pr.append(spacing_node)
            for role in FONT_ROLE_ORDER:
                spacing_node.set(role, str(spacing))
            char_pr_parent.append(derived_char_pr)
            sync_ref_list_item_count(char_pr_parent)
            style_id_map[source_style_id] = derived_style_id
        run.set("charPrIDRef", derived_style_id)

    return style_id_map


def _apply_ratio_to_paragraph_runs(
    *,
    header_root: etree._Element,
    paragraph: etree._Element,
    ratio: int,
    existing_style_id_map: dict[str, str],
) -> dict[str, str]:
    char_pr_parent = _find_char_pr_parent(header_root)
    if char_pr_parent is None:
        raise DocumentReadError("HWPX header does not contain a charPr parent list.")

    next_char_pr_id = _next_char_pr_id(header_root)
    style_id_map = dict(existing_style_id_map)
    paragraph_runs = paragraph.xpath("./hp:run", namespaces=NS)
    fallback_char_pr_id_ref = next(
        (run.get("charPrIDRef") for run in paragraph_runs if run.get("charPrIDRef")),
        None,
    )

    for run in paragraph_runs:
        if not run.xpath(".//hp:t", namespaces=NS):
            continue
        source_style_id = run.get("charPrIDRef") or fallback_char_pr_id_ref
        if not source_style_id:
            continue
        derived_style_id = style_id_map.get(source_style_id)
        if derived_style_id is None:
            source_char_pr = _find_char_pr_element(header_root, source_style_id)
            if source_char_pr is None:
                continue
            derived_char_pr = deepcopy(source_char_pr)
            derived_style_id = str(next_char_pr_id)
            next_char_pr_id += 1
            derived_char_pr.set("id", derived_style_id)
            ratio_node = find_child(derived_char_pr, "ratio")
            if ratio_node is None:
                ratio_node = etree.Element(f"{{{HEAD_NS}}}ratio")
                derived_char_pr.append(ratio_node)
            for role in FONT_ROLE_ORDER:
                ratio_node.set(role, str(ratio))
            char_pr_parent.append(derived_char_pr)
            sync_ref_list_item_count(char_pr_parent)
            style_id_map[source_style_id] = derived_style_id
        run.set("charPrIDRef", derived_style_id)

    return style_id_map


def _find_char_pr_parent(header_root: etree._Element) -> etree._Element | None:
    char_pr = next(
        (element for element in header_root.iter() if etree.QName(element).localname == "charPr"),
        None,
    )
    return char_pr.getparent() if char_pr is not None else None


def _find_char_pr_element(
    header_root: etree._Element, char_pr_id_ref: str
) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != "charPr":
            continue
        if element.get("id") == char_pr_id_ref:
            return element
    return None


def _next_char_pr_id(header_root: etree._Element) -> int:
    max_char_pr_id = -1
    for element in header_root.iter():
        if etree.QName(element).localname != "charPr":
            continue
        try:
            max_char_pr_id = max(max_char_pr_id, int(element.get("id", "-1")))
        except ValueError:
            continue
    return max_char_pr_id + 1
