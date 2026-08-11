"""Helpers for generating reproducible dynamic-table width demo artifacts."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.editor.hwpx_table_editor import materialize_table_from_spec
from hwp_fit_mcp.editor.table_models import TableSpec
from hwp_fit_mcp.editor.xml_utils import (
    build_preview_text,
    sync_ref_list_item_count,
    update_content_hpf_modified_date,
)

_HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
_PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
_NS = {"hh": _HEAD_NS, "hp": _PARA_NS}


def generate_dynamic_table_width_demo(
    source: str | Path | None = None,
    *,
    output_path: str | Path | None = None,
) -> Path:
    """Create a single HWPX that compares measured-width and equal-split tables."""

    resolved_output_path = (
        Path(output_path)
        if output_path is not None
        else Path.cwd() / "output" / "dynamic_table_width_demo.hwpx"
    )

    demo_rows = [
        ["구분", "요약", "상세 설명", "코드/비고"],
        [
            "현안 점검",
            "짧음",
            "AI 순찰지원 서비스 시범운영 계획 점검(현장 적용성 검토 포함)",
            "OPS-2026-0415",
        ],
        [
            "멀티라인",
            "두 줄 요약\n보조 문구",
            "첫 줄은 짧음\n두 번째 줄은 현장 실증 결과와 후속 과제를 함께 설명합니다",
            "A-2",
        ],
        [
            "영문/숫자",
            "API Gateway",
            "AUTH-SERVICE-PRODUCTION-2026",
            "OK",
        ],
    ]
    specs = [
        TableSpec(
            table_id="measured_text_width_demo",
            rows=demo_rows,
            header_row_count=1,
            width_policy="measured_text_width",
        ),
        TableSpec(
            table_id="equal_split_demo",
            rows=demo_rows,
            header_row_count=1,
            width_policy="equal_split",
        ),
    ]

    with TemporaryDirectory() as temp_dir:
        artifact_paths = []
        for spec in specs:
            artifact_paths.append(
                materialize_table_from_spec(
                    source,
                    spec,
                    output_path=Path(temp_dir) / f"{spec.table_id}.hwpx",
                )
            )
        return _merge_table_artifacts(
            artifact_paths=artifact_paths,
            output_path=resolved_output_path,
        )


def _merge_table_artifacts(
    *,
    artifact_paths: list[Path],
    output_path: Path,
) -> Path:
    if not artifact_paths:
        raise ValueError("artifact_paths must contain at least one HWPX artifact.")

    with ZipFile(artifact_paths[0]) as archive:
        archive_entries = {
            info.filename: archive.read(info.filename) for info in archive.infolist()
        }

    base_header = etree.fromstring(archive_entries["Contents/header.xml"])
    base_section = etree.fromstring(archive_entries["Contents/section0.xml"])
    base_border_fills = base_header.xpath(".//hh:borderFills", namespaces=_NS)[0]
    border_fill_key_to_id = {
        _canonical_border_fill_key(border_fill): border_fill.get("id", "")
        for border_fill in base_header.xpath(".//hh:borderFill", namespaces=_NS)
    }

    for artifact_path in artifact_paths[1:]:
        with ZipFile(artifact_path) as archive:
            header_root = etree.fromstring(archive.read("Contents/header.xml"))
            section_root = etree.fromstring(archive.read("Contents/section0.xml"))

        border_fill_id_map: dict[str, str] = {}
        for border_fill in header_root.xpath(".//hh:borderFill", namespaces=_NS):
            source_id = border_fill.get("id", "")
            canonical_key = _canonical_border_fill_key(border_fill)
            existing_id = border_fill_key_to_id.get(canonical_key)
            if existing_id is None:
                cloned_border_fill = deepcopy(border_fill)
                cloned_border_fill.set("id", _next_border_fill_id(base_header))
                base_border_fills.append(cloned_border_fill)
                sync_ref_list_item_count(base_border_fills)
                existing_id = cloned_border_fill.get("id", "")
                border_fill_key_to_id[canonical_key] = existing_id
            border_fill_id_map[source_id] = existing_id

        for paragraph in _top_level_table_host_paragraphs(section_root):
            paragraph_clone = deepcopy(paragraph)
            _remap_border_fill_refs(paragraph_clone, border_fill_id_map=border_fill_id_map)
            base_section.append(paragraph_clone)

    preview_text = build_preview_text([base_section])
    updated_content_hpf = update_content_hpf_modified_date(
        archive_entries.get("Contents/content.hpf")
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(artifact_paths[0]) as source_archive, ZipFile(output_path, "w") as output_archive:
        for info in source_archive.infolist():
            if info.filename == "Contents/header.xml":
                output_archive.writestr(
                    info,
                    etree.tostring(
                        base_header, encoding="UTF-8", xml_declaration=True, standalone=True
                    ),
                )
                continue
            if info.filename == "Contents/section0.xml":
                output_archive.writestr(
                    info,
                    etree.tostring(
                        base_section, encoding="UTF-8", xml_declaration=True, standalone=True
                    ),
                )
                continue
            if info.filename == "Preview/PrvText.txt":
                output_archive.writestr(info, preview_text.encode("utf-8"))
                continue
            if info.filename == "Contents/content.hpf" and updated_content_hpf is not None:
                output_archive.writestr(info, updated_content_hpf)
                continue
            output_archive.writestr(info, source_archive.read(info.filename))

    return output_path


def _canonical_border_fill_key(border_fill: etree._Element) -> bytes:
    cloned_border_fill = deepcopy(border_fill)
    cloned_border_fill.attrib.pop("id", None)
    return etree.tostring(cloned_border_fill, encoding="utf-8")


def _top_level_table_host_paragraphs(section_root: etree._Element) -> list[etree._Element]:
    host_paragraphs: list[etree._Element] = []
    for table in section_root.xpath(".//hp:tbl[not(ancestor::hp:tbl)]", namespaces=_NS):
        current = table.getparent()
        while current is not None and etree.QName(current).localname != "p":
            current = current.getparent()
        if current is not None:
            host_paragraphs.append(current)
    return host_paragraphs


def _remap_border_fill_refs(node: etree._Element, *, border_fill_id_map: dict[str, str]) -> None:
    for element in node.iter():
        border_fill_id_ref = element.get("borderFillIDRef")
        if border_fill_id_ref is None:
            continue
        remapped_border_fill_id_ref = border_fill_id_map.get(border_fill_id_ref)
        if remapped_border_fill_id_ref is not None:
            element.set("borderFillIDRef", remapped_border_fill_id_ref)


def _next_border_fill_id(header_root: etree._Element) -> str:
    return str(
        max(
            (
                int(border_fill.get("id", "-1"))
                for border_fill in header_root.xpath(".//hh:borderFill", namespaces=_NS)
            ),
            default=-1,
        )
        + 1
    )
