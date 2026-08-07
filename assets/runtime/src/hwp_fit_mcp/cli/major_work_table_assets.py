"""Build reusable major-work table matrix assets from raw HWPX samples."""

from __future__ import annotations

import argparse
import copy
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lxml import etree

HP_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HH_NS = "http://www.hancom.co.kr/hwpml/2011/head"
NS = {"hp": HP_NS, "hh": HH_NS}

DEFAULT_RAWDATA_DIR = Path("rawdata") / "주요업무"
DEFAULT_ASSET_ROOT = Path("src/hwp_fit_mcp/assets/major_work/table_matrix/v1")
CATALOG_FILENAME = "major_work_table_matrix_catalog.v1.json"


@dataclass(frozen=True)
class TableAssetSource:
    asset_id: str
    table_type: str
    source_glob: str
    section_name: str
    table_index: int
    source_work_title: str
    description: str
    placeholder_schema: dict[str, Any]


TABLE_ASSET_SOURCES: tuple[TableAssetSource, ...] = (
    TableAssetSource(
        asset_id="workstream_status_2col",
        table_type="workstream_status_2col_matrix",
        source_glob="260413*0413-0417*-1.hwpx",
        section_name="Contents/section0.xml",
        table_index=23,
        source_work_title="현장체감형 내부 AI 서비스 PoC 개발(계속)",
        description="세부 과제 또는 트랙별 추진상황을 좌측 명칭, 우측 본문으로 정리하는 2열 표",
        placeholder_schema={
            "repeat": "rows",
            "columns": [
                {"key": "workstream_name", "role": "세부 과제명"},
                {"key": "status_lines", "role": "추진상황 본문"},
            ],
        },
    ),
    TableAssetSource(
        asset_id="category_content_count_3col",
        table_type="label_value_matrix",
        source_glob="260119*0119-0123).hwpx",
        section_name="Contents/section0.xml",
        table_index=22,
        source_work_title="2026년 경찰장비 서포터즈 모집",
        description="분야, 내용, 인원처럼 범주별 항목을 3열로 정리하는 표",
        placeholder_schema={
            "header": ["분야", "내용", "인원"],
            "repeat": "rows",
            "columns": [
                {"key": "category", "role": "분야"},
                {"key": "content", "role": "내용"},
                {"key": "count", "role": "인원 또는 수량"},
            ],
        },
    ),
    TableAssetSource(
        asset_id="people_roster_3col",
        table_type="people_roster_matrix",
        source_glob="260119*0119-0123).hwpx",
        section_name="Contents/section0.xml",
        table_index=5,
        source_work_title="현장과 소통하는, “찾아가는 AI 전문가 강연” 계획 수립",
        description="소속, 성명, 약력처럼 인물 후보 또는 참석자를 3열로 정리하는 표",
        placeholder_schema={
            "header": ["소속", "성명", "약력"],
            "repeat": "rows",
            "columns": [
                {"key": "affiliation", "role": "소속 또는 직위"},
                {"key": "name", "role": "성명"},
                {"key": "profile", "role": "약력 또는 비고"},
            ],
        },
    ),
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--rawdata-dir",
        default=str(DEFAULT_RAWDATA_DIR),
        help="Directory containing major-work raw HWPX samples.",
    )
    parser.add_argument(
        "--asset-root",
        default=str(DEFAULT_ASSET_ROOT),
        help="Output directory for table matrix assets.",
    )


def run_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return build_major_work_table_assets(
        rawdata_dir=Path(args.rawdata_dir).expanduser(),
        asset_root=Path(args.asset_root).expanduser(),
    )


def build_major_work_table_assets(*, rawdata_dir: Path, asset_root: Path) -> dict[str, Any]:
    if not rawdata_dir.exists():
        raise FileNotFoundError(f"rawdata directory not found: {rawdata_dir}")
    asset_root.mkdir(parents=True, exist_ok=True)

    items: list[dict[str, Any]] = []
    for source in TABLE_ASSET_SOURCES:
        raw_path = _resolve_single_raw_path(rawdata_dir, source.source_glob)
        asset_dir = asset_root / source.asset_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        item = _build_one_asset(source, raw_path=raw_path, asset_root=asset_root, asset_dir=asset_dir)
        items.append(item)

    catalog_path = asset_root / CATALOG_FILENAME
    catalog = {
        "schema_version": "major-work-table-matrix-catalog/v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "item_count": len(items),
        "rawdata_dir": str(rawdata_dir),
        "preservation_policy": {
            "table_xml": "raw_hp_tbl_subtree",
            "style_assets": "referenced_header_paraPr_charPr_borderFill_and_styles",
            "source_table_context": "ancestor_table_path_and_containing_cell_geometry",
            "requires_id_remap_on_assembly": True,
        },
        "items": items,
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "catalog_path": str(catalog_path),
        "asset_root": str(asset_root),
        "built_count": len(items),
        "asset_ids": [item["asset_id"] for item in items],
    }


def _build_one_asset(
    source: TableAssetSource,
    *,
    raw_path: Path,
    asset_root: Path,
    asset_dir: Path,
) -> dict[str, Any]:
    with zipfile.ZipFile(raw_path) as archive:
        section_root = etree.fromstring(archive.read(source.section_name))
        header_root = etree.fromstring(archive.read("Contents/header.xml"))

    tables = section_root.xpath(".//hp:tbl", namespaces=NS)
    if source.table_index >= len(tables):
        raise IndexError(f"table index {source.table_index} not found in {raw_path}")
    original_table = tables[source.table_index]
    table = copy.deepcopy(original_table)
    container_table = _closest_container_table(original_table)
    container_table_copy = copy.deepcopy(container_table) if container_table is not None else None
    refs = _collect_style_refs(container_table_copy if container_table_copy is not None else table)
    geometry = _table_geometry(table)
    text_preview = _table_text_preview(table)
    source_context = _source_table_context(original_table)
    source_nesting_depth = len(source_context["ancestor_tables"])
    nested_table_count = len(table.xpath(".//hp:tbl", namespaces=NS))

    table_xml_path = asset_dir / "table.xml"
    container_table_xml_path = asset_dir / "container_table.xml"
    header_assets_path = asset_dir / "header_assets.xml"
    manifest_path = asset_dir / "manifest.json"
    table_xml_path.write_text(_serialize_xml(table), encoding="utf-8")
    files = {
        "table_xml": "table.xml",
        "header_assets_xml": "header_assets.xml",
    }
    container_geometry: dict[str, Any] | None = None
    container_text_preview: list[list[str]] | None = None
    if container_table_copy is not None:
        container_table_xml_path.write_text(_serialize_xml(container_table_copy), encoding="utf-8")
        files["container_table_xml"] = "container_table.xml"
        container_geometry = _table_geometry(container_table_copy)
        container_text_preview = _table_text_preview(container_table_copy)
    header_assets_path.write_text(_serialize_xml(_header_asset_root(header_root, refs)), encoding="utf-8")

    manifest = {
        "schema_version": "major-work-table-matrix-asset/v1",
        "asset_id": source.asset_id,
        "table_type": source.table_type,
        "description": source.description,
        "source": {
            "path": str(raw_path),
            "section_name": source.section_name,
            "table_index": source.table_index,
            "work_title": source.source_work_title,
        },
        "geometry": geometry,
        "container_geometry": container_geometry,
        "source_nesting_depth": source_nesting_depth,
        "nested_table_count": nested_table_count,
        "source_table_context": source_context,
        "style_refs": refs,
        "placeholder_schema": source.placeholder_schema,
        "text_preview": text_preview,
        "container_text_preview": container_text_preview,
        "files": files,
        "assembly_notes": [
            "Preserve the hp:tbl subtree as the table template body.",
            "If container_table_xml exists, preserve that surrounding work block and replace its nested data table.",
            "When inserted into another HWPX package, remap paraPrIDRef, charPrIDRef, borderFillIDRef, and styleIDRef values before merge.",
            "Replace only text slots inside cloned cells; keep table, cell, paragraph, and run property nodes intact unless an explicit layout patch is applied.",
        ],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "asset_id": source.asset_id,
        "table_type": source.table_type,
        "description": source.description,
        "source_work_title": source.source_work_title,
        "source_path": str(raw_path),
        "source_nesting_depth": source_nesting_depth,
        "nested_table_count": nested_table_count,
        "has_container_table": container_table_copy is not None,
        "row_count": geometry["row_count"],
        "col_counts": geometry["col_counts"],
        "style_ref_counts": {key: len(value) for key, value in refs.items()},
        "manifest_path": _relative_or_absolute(manifest_path, asset_root),
    }


def _resolve_single_raw_path(rawdata_dir: Path, pattern: str) -> Path:
    matches = sorted(path for path in rawdata_dir.glob(pattern) if path.is_file())
    if len(matches) != 1:
        raise FileNotFoundError(f"expected one match for {pattern!r}, found {len(matches)}")
    return matches[0]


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


def _closest_container_table(table: etree._Element) -> etree._Element | None:
    ancestors = list(table.iterancestors(f"{{{HP_NS}}}tbl"))
    if len(ancestors) < 2:
        return None
    return ancestors[0]


def _table_geometry(table: etree._Element) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for row_index, tr in enumerate(table.xpath("./hp:tr", namespaces=NS)):
        cells: list[dict[str, Any]] = []
        for col_index, tc in enumerate(tr.xpath("./hp:tc", namespaces=NS)):
            cell_addr = tc.find("hp:cellAddr", namespaces=NS)
            cell_span = tc.find("hp:cellSpan", namespaces=NS)
            cell_sz = tc.find("hp:cellSz", namespaces=NS)
            cell_margin = tc.find("hp:cellMargin", namespaces=NS)
            text = _normalize_space(" ".join(tc.xpath(".//hp:t/text()", namespaces=NS)))
            cells.append(
                {
                    "row_index": row_index,
                    "col_index": col_index,
                    "addr": dict(cell_addr.attrib) if cell_addr is not None else {},
                    "span": dict(cell_span.attrib) if cell_span is not None else {},
                    "size_hwpunit": dict(cell_sz.attrib) if cell_sz is not None else {},
                    "margin_hwpunit": dict(cell_margin.attrib) if cell_margin is not None else {},
                    "paraPrIDRefs": sorted(
                        {value for value in tc.xpath(".//hp:p/@paraPrIDRef", namespaces=NS)},
                        key=_natural_key,
                    ),
                    "charPrIDRefs": sorted(
                        {value for value in tc.xpath(".//hp:run/@charPrIDRef", namespaces=NS)},
                        key=_natural_key,
                    ),
                    "text_preview": text[:160],
                }
            )
        rows.append({"row_index": row_index, "cell_count": len(cells), "cells": cells})
    return {
        "row_count": len(rows),
        "col_counts": [row["cell_count"] for row in rows],
        "rows": rows,
        "table_attr": dict(table.attrib),
    }


def _table_text_preview(table: etree._Element) -> list[list[str]]:
    preview: list[list[str]] = []
    for tr in table.xpath("./hp:tr", namespaces=NS):
        preview.append(
            [
                _normalize_space(" ".join(tc.xpath(".//hp:t/text()", namespaces=NS)))[:120]
                for tc in tr.xpath("./hp:tc", namespaces=NS)
            ]
        )
    return preview


def _source_table_context(table: etree._Element) -> dict[str, Any]:
    ancestors = list(table.iterancestors(f"{{{HP_NS}}}tbl"))
    ancestors.reverse()
    path: list[dict[str, Any]] = []
    current = table
    for ancestor in reversed(ancestors):
        containing_cell = current.getparent()
        while containing_cell is not None and etree.QName(containing_cell).localname != "tc":
            containing_cell = containing_cell.getparent()
        cell_info: dict[str, Any] = {}
        if containing_cell is not None:
            cell_addr = containing_cell.find("hp:cellAddr", namespaces=NS)
            cell_span = containing_cell.find("hp:cellSpan", namespaces=NS)
            cell_sz = containing_cell.find("hp:cellSz", namespaces=NS)
            cell_info = {
                "addr": dict(cell_addr.attrib) if cell_addr is not None else {},
                "span": dict(cell_span.attrib) if cell_span is not None else {},
                "size_hwpunit": dict(cell_sz.attrib) if cell_sz is not None else {},
            }
        path.append(
            {
                "ancestor_level_from_outer": len(ancestors) - len(path),
                "ancestor_table_attr": dict(ancestor.attrib),
                "ancestor_geometry": _table_geometry(ancestor),
                "containing_cell": cell_info,
            }
        )
        current = ancestor
    path.reverse()
    return {
        "ancestor_tables": path,
        "asset_table_attr": dict(table.attrib),
    }


def _header_asset_root(header_root: etree._Element, refs: dict[str, list[str]]) -> etree._Element:
    root = etree.Element(
        "majorWorkTableHeaderAssets",
        schemaVersion="major-work-table-header-assets/v1",
        nsmap=header_root.nsmap,
    )
    groups = [
        ("paraPr", "paraPrIDRef", "paragraphProperties"),
        ("charPr", "charPrIDRef", "characterProperties"),
        ("borderFill", "borderFillIDRef", "borderFills"),
        ("style", "styleIDRef", "styles"),
    ]
    for local_name, ref_key, group_name in groups:
        group = etree.SubElement(root, group_name)
        for element in _header_elements_by_id(header_root, local_name, refs.get(ref_key, [])):
            group.append(copy.deepcopy(element))
    return root


def _header_elements_by_id(header_root: etree._Element, local_name: str, ids: list[str]) -> list[etree._Element]:
    wanted = set(ids)
    if not wanted:
        return []
    matches: list[etree._Element] = []
    for element in header_root.iter():
        if etree.QName(element).localname != local_name:
            continue
        if element.get("id") in wanted:
            matches.append(element)
    return matches


def _serialize_xml(element: etree._Element) -> str:
    return etree.tostring(element, encoding="unicode", pretty_print=True)


def _relative_or_absolute(path: Path, base: Path) -> str:
    return str(path.relative_to(base)) if path.is_relative_to(base) else str(path)


def _normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _natural_key(value: str) -> tuple[int, str]:
    return (int(value), value) if value.isdigit() else (10**9, value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="major-work-table-assets")
    add_arguments(parser)
    args = parser.parse_args(argv)
    result = run_from_args(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
