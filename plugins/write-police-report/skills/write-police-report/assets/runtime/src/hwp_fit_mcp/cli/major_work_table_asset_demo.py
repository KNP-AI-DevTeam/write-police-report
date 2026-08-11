"""Assemble a smoke-test HWPX document from major-work table matrix assets."""

from __future__ import annotations

import argparse
import copy
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from lxml import etree

from hwp_fit_mcp.cli.major_work_table_assets import (
    CATALOG_FILENAME,
    DEFAULT_ASSET_ROOT,
    HP_NS,
)
from hwp_fit_mcp.template_engine import assemble_template
from hwp_fit_mcp.template_engine.major_work_table_matrix import (
    _sync_major_work_body_table_row_heights_after_asset_replacement,
)

HH_NS = "http://www.hancom.co.kr/hwpml/2011/head"
NS = {"hp": HP_NS, "hh": HH_NS}
DEFAULT_TEMPLATE_PATH = Path("templates/주요업무/template_raw.hwpx")
DEFAULT_OUTPUT_PATH = Path("output/major_work_table_asset_demo.hwpx")
PRIVATE_USE_SYMBOL_TRANSLATION = str.maketrans(
    {
        "\U000f02fc": "▵",
        "\U000f02fb": "▸",
        "\U000f0806": "•",
        "\uf09e": "•",
    }
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--template-path", default=str(DEFAULT_TEMPLATE_PATH))
    parser.add_argument("--asset-root", default=str(DEFAULT_ASSET_ROOT))
    parser.add_argument("--output-path", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument(
        "--payload-path",
        default="",
        help="Optional major-work payload JSON. When set, assemble generated work items instead of the raw asset gallery.",
    )
    parser.add_argument(
        "--display-profile",
        choices=("clean_report", "raw"),
        default="clean_report",
        help="Use raw asset styles or clean report display styles.",
    )
    parser.add_argument(
        "--full-template",
        action="store_true",
        help="Assemble the full major-work template first, then replace the inner dotted work table with table assets.",
    )


def run_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "payload_path", ""):
        if getattr(args, "full_template", False):
            return assemble_major_work_payload_in_full_template_with_table_assets(
                payload=json.loads(Path(args.payload_path).expanduser().read_text(encoding="utf-8")),
                template_path=Path(args.template_path).expanduser(),
                asset_root=Path(args.asset_root).expanduser(),
                output_path=Path(args.output_path).expanduser(),
                display_profile=args.display_profile,
            )
        return assemble_major_work_payload_with_table_assets(
            payload=json.loads(Path(args.payload_path).expanduser().read_text(encoding="utf-8")),
            template_path=Path(args.template_path).expanduser(),
            asset_root=Path(args.asset_root).expanduser(),
            output_path=Path(args.output_path).expanduser(),
            display_profile=args.display_profile,
        )
    return assemble_major_work_table_asset_demo(
        template_path=Path(args.template_path).expanduser(),
        asset_root=Path(args.asset_root).expanduser(),
        output_path=Path(args.output_path).expanduser(),
        display_profile=args.display_profile,
    )


def assemble_major_work_payload_in_full_template_with_table_assets(
    *,
    payload: dict[str, Any],
    template_path: Path,
    asset_root: Path,
    output_path: Path,
    display_profile: str = "clean_report",
) -> dict[str, Any]:
    """Assemble full 주요업무 template, then replace each inner work table with an asset table."""

    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")
    catalog_path = asset_root / CATALOG_FILENAME
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog_items = {item["asset_id"]: item for item in catalog["items"]}

    base_output_path = output_path.with_name(f"{output_path.stem}.base{output_path.suffix}")
    artifact = assemble_template(template_path.parent, payload, output_path=base_output_path)

    with ZipFile(base_output_path) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        zip_infos = {info.filename: info for info in archive.infolist()}
        header_root = etree.fromstring(entries["Contents/header.xml"])
        section_root = etree.fromstring(entries["Contents/section0.xml"])

    existing_ids = _header_id_state(header_root)
    table_id = _max_existing_table_id(section_root) + 1
    inner_tables = section_root.xpath(".//hp:tbl[ancestor::hp:tbl]", namespaces=NS)
    work_items = _iter_payload_work_items(payload)
    assembled_items: list[dict[str, Any]] = []
    table_cursor = 0

    for work in work_items:
        asset_id = _asset_id_for_work(work)
        if not asset_id or asset_id not in catalog_items:
            if table_cursor < len(inner_tables):
                table_cursor += 1
            continue
        if table_cursor >= len(inner_tables):
            assembled_items.append(
                {
                    "title": str(work.get("업무명") or ""),
                    "asset_id": asset_id,
                    "table_type": "",
                    "row_count": 0,
                    "status": "missing_inner_table",
                }
            )
            continue
        manifest_path = asset_root / catalog_items[asset_id]["manifest_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        table = etree.fromstring((manifest_path.parent / manifest["files"]["table_xml"]).read_bytes())
        container_table = None
        if not _asset_should_be_embedded_inside_work_table(manifest):
            container_table = _asset_container_table(manifest_path.parent, manifest)
        header_assets = etree.fromstring((manifest_path.parent / manifest["files"]["header_assets_xml"]).read_bytes())
        mapping = _merge_header_assets(header_root, header_assets, existing_ids, display_profile=display_profile)
        _apply_id_mapping(table, mapping)
        if container_table is not None:
            _apply_id_mapping(container_table, mapping)
        if display_profile == "clean_report":
            _normalize_report_table_display(table)
            if container_table is not None:
                _normalize_report_table_display(container_table)
        if container_table is not None:
            container_table.set("id", str(table_id))
            table_id += 1
        table.set("id", str(table_id))
        table_id += 1
        _populate_asset_table(table, asset_id=asset_id, work=work)
        if asset_id == "workstream_status_2col":
            _normalize_workstream_left_paragraph_properties(table=table, header_root=header_root)

        target_table = inner_tables[table_cursor]
        table_cursor += 1
        parent = target_table.getparent()
        if parent is None:
            continue
        if container_table is not None:
            _replace_nested_asset_table(container_table, table)
            parent.replace(target_table, container_table)
            status = "replaced_with_container_table"
        elif _asset_should_be_embedded_inside_work_table(manifest):
            _replace_container_cell_content_with_table(target_table, table)
            status = "embedded_in_inner_table"
        else:
            parent.replace(target_table, table)
            status = "replaced_inner_table"
        assembled_items.append(
            {
                "title": str(work.get("업무명") or ""),
                "asset_id": asset_id,
                "table_type": manifest["table_type"],
                "row_count": len(table.xpath("./hp:tr", namespaces=NS)),
                "remapped_id_counts": {key: len(value) for key, value in mapping.items()},
                "status": status,
            }
        )

    _sync_major_work_body_table_row_heights_after_asset_replacement(
        section_root=section_root,
        header_root=header_root,
    )
    _write_hwpx_entries(
        entries=entries,
        zip_infos=zip_infos,
        header_root=header_root,
        section_root=section_root,
        output_path=output_path,
    )
    return {
        "output_path": str(output_path),
        "base_output_path": str(base_output_path),
        "template_path": str(template_path),
        "asset_root": str(asset_root),
        "display_profile": display_profile,
        "rendered_repeat_counts": artifact.rendered_repeat_counts,
        "warnings": artifact.warnings,
        "inner_table_count": len(inner_tables),
        "assembled_count": len(assembled_items),
        "items": assembled_items,
        "preview_text": _preview_text(section_root)[:1600],
    }


def assemble_major_work_payload_with_table_assets(
    *,
    payload: dict[str, Any],
    template_path: Path,
    asset_root: Path,
    output_path: Path,
    display_profile: str = "clean_report",
) -> dict[str, Any]:
    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")
    catalog_path = asset_root / CATALOG_FILENAME
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog_items = {item["asset_id"]: item for item in catalog["items"]}

    with ZipFile(template_path) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        zip_infos = {info.filename: info for info in archive.infolist()}
        header_root = etree.fromstring(entries["Contents/header.xml"])
        section_root = etree.fromstring(entries["Contents/section0.xml"])

    _keep_first_section_paragraph_only(section_root)
    _append_payload_title(section_root, payload)
    existing_ids = _header_id_state(header_root)
    table_id = _max_existing_table_id(section_root) + 1
    assembled_items: list[dict[str, Any]] = []

    for work in _iter_payload_work_items(payload):
        title = str(work.get("업무명") or "").strip()
        date_text = str(work.get("일자") or "").strip()
        heading = f"▸ {title}" + (f" ({date_text})" if date_text else "")
        _append_text_paragraph(section_root, heading, para_pr_id_ref="2", char_pr_id_ref="2")

        asset_id = _asset_id_for_work(work)
        if asset_id and asset_id in catalog_items:
            manifest_path = asset_root / catalog_items[asset_id]["manifest_path"]
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            table = etree.fromstring((manifest_path.parent / manifest["files"]["table_xml"]).read_bytes())
            header_assets = etree.fromstring((manifest_path.parent / manifest["files"]["header_assets_xml"]).read_bytes())
            mapping = _merge_header_assets(header_root, header_assets, existing_ids, display_profile=display_profile)
            _apply_id_mapping(table, mapping)
            if display_profile == "clean_report":
                _normalize_report_table_display(table)
            table.set("id", str(table_id))
            table_id += 1
            _populate_asset_table(table, asset_id=asset_id, work=work)
            if asset_id == "workstream_status_2col":
                _normalize_workstream_left_paragraph_properties(table=table, header_root=header_root)
            _append_table_paragraph(section_root, table)
            assembled_items.append(
                {
                    "title": title,
                    "asset_id": asset_id,
                    "table_type": manifest["table_type"],
                    "row_count": len(table.xpath("./hp:tr", namespaces=NS)),
                    "remapped_id_counts": {key: len(value) for key, value in mapping.items()},
                }
            )
        else:
            for line in work.get("본문줄목록") or []:
                if not isinstance(line, dict):
                    continue
                bullet = str(line.get("bullet") or "").strip()
                text = str(line.get("text") or "").strip()
                if text:
                    _append_text_paragraph(
                        section_root,
                        f"{bullet} {text}".strip(),
                        para_pr_id_ref="2",
                        char_pr_id_ref="2",
                    )
            assembled_items.append({"title": title, "asset_id": "", "table_type": "paragraphs", "row_count": 0})
        _append_blank_paragraph(section_root)

    _write_hwpx_entries(
        entries=entries,
        zip_infos=zip_infos,
        header_root=header_root,
        section_root=section_root,
        output_path=output_path,
    )
    return {
        "output_path": str(output_path),
        "template_path": str(template_path),
        "asset_root": str(asset_root),
        "display_profile": display_profile,
        "assembled_count": len(assembled_items),
        "items": assembled_items,
        "preview_text": _preview_text(section_root)[:1600],
    }


def assemble_major_work_table_asset_demo(
    *,
    template_path: Path,
    asset_root: Path,
    output_path: Path,
    display_profile: str = "clean_report",
) -> dict[str, Any]:
    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")
    catalog_path = asset_root / CATALOG_FILENAME
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))

    with ZipFile(template_path) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        zip_infos = {info.filename: info for info in archive.infolist()}
        header_root = etree.fromstring(entries["Contents/header.xml"])
        section_root = etree.fromstring(entries["Contents/section0.xml"])

    _keep_first_section_paragraph_only(section_root)
    _append_demo_title(section_root)
    existing_ids = _header_id_state(header_root)
    table_id = _max_existing_table_id(section_root) + 1

    assembled_items: list[dict[str, Any]] = []
    for item in catalog["items"]:
        manifest_path = asset_root / item["manifest_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        table = etree.fromstring((manifest_path.parent / manifest["files"]["table_xml"]).read_bytes())
        header_assets = etree.fromstring((manifest_path.parent / manifest["files"]["header_assets_xml"]).read_bytes())
        mapping = _merge_header_assets(header_root, header_assets, existing_ids, display_profile=display_profile)
        _apply_id_mapping(table, mapping)
        if display_profile == "clean_report":
            _normalize_report_table_display(table)
        table.set("id", str(table_id))
        table_id += 1

        _append_text_paragraph(section_root, f"▸ {manifest['description']}", para_pr_id_ref="2", char_pr_id_ref="2")
        _append_table_paragraph(section_root, table)
        _append_blank_paragraph(section_root)
        assembled_items.append(
            {
                "asset_id": item["asset_id"],
                "table_type": item["table_type"],
                "row_count": manifest["geometry"]["row_count"],
                "col_counts": manifest["geometry"]["col_counts"],
                "source_nesting_depth": manifest["source_nesting_depth"],
                "remapped_id_counts": {key: len(value) for key, value in mapping.items()},
            }
        )

    _write_hwpx_entries(
        entries=entries,
        zip_infos=zip_infos,
        header_root=header_root,
        section_root=section_root,
        output_path=output_path,
    )

    return {
        "output_path": str(output_path),
        "template_path": str(template_path),
        "asset_root": str(asset_root),
        "display_profile": display_profile,
        "assembled_count": len(assembled_items),
        "items": assembled_items,
        "preview_text": _preview_text(section_root)[:1200],
    }


def _keep_first_section_paragraph_only(section_root: etree._Element) -> None:
    paragraphs = section_root.xpath("./hp:p", namespaces=NS)
    if not paragraphs:
        return
    first_paragraph = paragraphs[0]
    sec_pr = first_paragraph.find(".//hp:secPr", namespaces=NS)
    if sec_pr is not None:
        for child in list(first_paragraph):
            first_paragraph.remove(child)
        run = etree.SubElement(first_paragraph, f"{{{HP_NS}}}run", charPrIDRef="2")
        run.append(copy.deepcopy(sec_pr))
    else:
        for child in list(first_paragraph):
            first_paragraph.remove(child)
    for paragraph in paragraphs[1:]:
        section_root.remove(paragraph)


def _append_demo_title(section_root: etree._Element) -> None:
    today = datetime.now().strftime("%Y. %m. %d.")
    _append_text_paragraph(section_root, "주요업무 표 자산 조립 검증", para_pr_id_ref="2", char_pr_id_ref="2")
    _append_text_paragraph(section_root, f"생성일: {today}", para_pr_id_ref="2", char_pr_id_ref="2")
    _append_blank_paragraph(section_root)


def _append_payload_title(section_root: etree._Element, payload: dict[str, Any]) -> None:
    title = "주요업무 LLM 생성 및 표 자산 조립 검증"
    mm = str(payload.get("MM") or "").strip()
    weeknum = str(payload.get("weeknum") or "").strip()
    duration = str(payload.get("duration") or "").strip()
    if mm or weeknum or duration:
        title = f"{mm}월 {weeknum} 주요 추진 업무"
        if duration:
            title += f"({duration})"
    _append_text_paragraph(section_root, title, para_pr_id_ref="2", char_pr_id_ref="2")
    basis_date = str(payload.get("기준일자") or "").strip()
    if basis_date:
        _append_text_paragraph(section_root, basis_date, para_pr_id_ref="2", char_pr_id_ref="2")
    _append_blank_paragraph(section_root)


def _append_text_paragraph(
    section_root: etree._Element,
    text: str,
    *,
    para_pr_id_ref: str,
    char_pr_id_ref: str,
) -> etree._Element:
    paragraph = _paragraph(para_pr_id_ref=para_pr_id_ref, char_pr_id_ref=char_pr_id_ref)
    paragraph.find("hp:run/hp:t", namespaces=NS).text = text
    section_root.append(paragraph)
    return paragraph


def _append_blank_paragraph(section_root: etree._Element) -> None:
    _append_text_paragraph(section_root, "", para_pr_id_ref="2", char_pr_id_ref="2")


def _append_table_paragraph(section_root: etree._Element, table: etree._Element) -> etree._Element:
    paragraph = _paragraph(para_pr_id_ref="2", char_pr_id_ref="2")
    run = paragraph.find("hp:run", namespaces=NS)
    text_node = paragraph.find("hp:run/hp:t", namespaces=NS)
    run.remove(text_node)
    run.append(table)
    section_root.append(paragraph)
    return paragraph


def _paragraph(*, para_pr_id_ref: str, char_pr_id_ref: str) -> etree._Element:
    paragraph = etree.Element(
        f"{{{HP_NS}}}p",
        id="0",
        paraPrIDRef=para_pr_id_ref,
        styleIDRef="0",
        pageBreak="0",
        columnBreak="0",
        merged="0",
    )
    run = etree.SubElement(paragraph, f"{{{HP_NS}}}run", charPrIDRef=char_pr_id_ref)
    etree.SubElement(run, f"{{{HP_NS}}}t")
    return paragraph


def _header_id_state(header_root: etree._Element) -> dict[str, int]:
    state: dict[str, int] = {}
    for local_name in ("paraPr", "charPr", "borderFill", "style"):
        ids = [
            int(element.get("id"))
            for element in header_root.iter()
            if etree.QName(element).localname == local_name and str(element.get("id", "")).isdigit()
        ]
        state[local_name] = max(ids, default=-1) + 1
    return state


def _merge_header_assets(
    header_root: etree._Element,
    header_assets: etree._Element,
    id_state: dict[str, int],
    *,
    display_profile: str,
) -> dict[str, dict[str, str]]:
    groups = {
        "paraPr": ("paragraphProperties", "paraPrIDRef", "paraProperties"),
        "charPr": ("characterProperties", "charPrIDRef", "charProperties"),
        "borderFill": ("borderFills", "borderFillIDRef", "borderFills"),
        "style": ("styles", "styleIDRef", "styles"),
    }
    mapping: dict[str, dict[str, str]] = {ref_key: {} for _, ref_key, _ in groups.values()}
    pending: list[tuple[str, etree._Element, etree._Element]] = []
    for local_name, (asset_group_name, ref_key, header_group_name) in groups.items():
        header_group = _single(header_root, f".//hh:{header_group_name}")
        for element in header_assets.xpath(f"./{asset_group_name}/*"):
            old_id = element.get("id")
            if old_id is None:
                continue
            new_id = str(id_state[local_name])
            id_state[local_name] += 1
            mapping[ref_key][old_id] = new_id
            pending.append((header_group_name, header_group, copy.deepcopy(element)))

    for _, _, element in pending:
        _apply_id_mapping(element, mapping)
        if display_profile == "clean_report":
            _normalize_report_display_style(element)
        local_name = etree.QName(element).localname
        original_id = element.get("id")
        ref_key = {
            "paraPr": "paraPrIDRef",
            "charPr": "charPrIDRef",
            "borderFill": "borderFillIDRef",
            "style": "styleIDRef",
        }.get(local_name)
        if ref_key and original_id in mapping[ref_key].values():
            pass
    for header_group_name, header_group, element in pending:
        header_group.append(element)
        header_group.set("itemCnt", str(len(header_group)))
    return mapping


def _normalize_report_display_style(element: etree._Element) -> None:
    local_name = etree.QName(element).localname
    if local_name == "paraPr":
        for child in list(element):
            if etree.QName(child).localname == "border":
                element.remove(child)
        return
    if local_name != "charPr":
        return
    # HWPX charPr borderFillIDRef draws a box around the text run in Hancom.
    # Keep font/size/spacing, but use the template's normal no-text-border style.
    element.set("borderFillIDRef", "3")


def _normalize_report_table_display(table: etree._Element) -> None:
    for node in table.iter():
        if etree.QName(node).localname == "tbl":
            node.set("noAdjust", "0")


def _asset_should_be_embedded_inside_work_table(manifest: dict[str, Any]) -> bool:
    return int(manifest.get("source_nesting_depth") or 0) >= 2


def _asset_container_table(asset_dir: Path, manifest: dict[str, Any]) -> etree._Element | None:
    container_name = (manifest.get("files") or {}).get("container_table_xml")
    if not container_name:
        return None
    return etree.fromstring((asset_dir / str(container_name)).read_bytes())


def _replace_nested_asset_table(container_table: etree._Element, table: etree._Element) -> None:
    nested_tables = container_table.xpath(".//hp:tbl", namespaces=NS)
    if not nested_tables:
        _embed_table_inside_container_table(container_table, table)
        return
    target = nested_tables[0]
    parent = target.getparent()
    if parent is None:
        return
    parent.replace(target, table)


def _embed_table_inside_container_table(container_table: etree._Element, table: etree._Element) -> None:
    cells = container_table.xpath("./hp:tr[1]/hp:tc[1]", namespaces=NS)
    if not cells:
        return
    cell = cells[0]
    sub_list = cell.find("hp:subList", namespaces=NS)
    if sub_list is None:
        sub_list = etree.SubElement(cell, f"{{{HP_NS}}}subList")
    for paragraph in list(sub_list.xpath("./hp:p", namespaces=NS)):
        text = "".join(paragraph.xpath(".//hp:t/text()", namespaces=NS)).strip()
        has_table = bool(paragraph.xpath(".//hp:tbl", namespaces=NS))
        if not text and not has_table:
            sub_list.remove(paragraph)
    sub_list.append(_paragraph_with_table(table))


def _replace_container_cell_content_with_table(container_table: etree._Element, table: etree._Element) -> None:
    cells = container_table.xpath("./hp:tr[1]/hp:tc[1]", namespaces=NS)
    if not cells:
        return
    cell = cells[0]
    sub_list = cell.find("hp:subList", namespaces=NS)
    if sub_list is None:
        sub_list = etree.SubElement(cell, f"{{{HP_NS}}}subList")
    for paragraph in list(sub_list.xpath("./hp:p", namespaces=NS)):
        sub_list.remove(paragraph)
    sub_list.append(_paragraph_with_table(table))


def _iter_payload_work_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for department in payload.get("과목록") or []:
        if not isinstance(department, dict):
            continue
        for team in department.get("계목록") or []:
            if not isinstance(team, dict):
                continue
            for work in team.get("업무목록") or []:
                if isinstance(work, dict):
                    result.append(work)
    return result


def _asset_id_for_work(work: dict[str, Any]) -> str:
    structure = work.get("본문구조") if isinstance(work.get("본문구조"), dict) else {}
    explicit_asset_id = str(
        structure.get("table_asset_id")
        or structure.get("table_matrix_asset_id")
        or work.get("표자산ID")
        or ""
    ).strip()
    if explicit_asset_id:
        return explicit_asset_id
    groups = structure.get("groups") if isinstance(structure.get("groups"), list) else []
    if str(structure.get("primary_layout") or "") in {"grouped_items", "table_matrix"} and len(groups) >= 2:
        return "workstream_status_2col"
    return ""


def _populate_asset_table(table: etree._Element, *, asset_id: str, work: dict[str, Any]) -> None:
    if asset_id == "workstream_status_2col":
        rows = _workstream_rows_from_work(work)
        _set_table_row_count(table, len(rows))
        for row, (heading, details) in zip(table.xpath("./hp:tr", namespaces=NS), rows, strict=False):
            cells = row.xpath("./hp:tc", namespaces=NS)
            if len(cells) < 2:
                continue
            _set_cell_single_paragraph_lines(cells[0], _workstream_heading_lines(heading))
            _set_cell_paragraph_texts(cells[1], details)
    elif asset_id == "people_roster_3col":
        rows = _matrix_rows_from_lines(work, headers=("소속", "성명", "약력"))
        _set_table_row_count(table, len(rows))
        for row_index, (row, values) in enumerate(zip(table.xpath("./hp:tr", namespaces=NS), rows, strict=False)):
            for col_index, (cell, value) in enumerate(zip(row.xpath("./hp:tc", namespaces=NS), values, strict=False)):
                _set_cell_paragraph_texts(
                    cell,
                    _matrix_cell_texts(
                        asset_id=asset_id,
                        col_index=col_index,
                        value=value,
                        is_header=row_index == 0,
                    ),
                )
    elif asset_id == "category_content_count_3col":
        rows = _matrix_rows_from_lines(work, headers=("분야", "내용", "인원"))
        _set_table_row_count(table, len(rows))
        for row_index, (row, values) in enumerate(zip(table.xpath("./hp:tr", namespaces=NS), rows, strict=False)):
            for col_index, (cell, value) in enumerate(zip(row.xpath("./hp:tc", namespaces=NS), values, strict=False)):
                _set_cell_paragraph_texts(
                    cell,
                    _matrix_cell_texts(
                        asset_id=asset_id,
                        col_index=col_index,
                        value=value,
                        is_header=row_index == 0,
                    ),
                )


def _workstream_rows_from_work(work: dict[str, Any]) -> list[tuple[str, list[str]]]:
    structure = work.get("본문구조") if isinstance(work.get("본문구조"), dict) else {}
    groups = structure.get("groups") if isinstance(structure.get("groups"), list) else []
    rows: list[tuple[str, list[str]]] = []
    if groups:
        line_groups = _line_groups_by_heading(work)
        for group in groups:
            if not isinstance(group, dict):
                continue
            heading = str(group.get("heading") or "").strip()
            if not heading:
                continue
            details = line_groups.get(heading) or [
                _line_text(item)
                for item in group.get("items") or []
                if isinstance(item, dict) and _line_text(item)
            ]
            rows.append((heading, details or ["▵ 세부 추진내용 확인"]))
    if rows:
        return rows
    lines = [
        _line_text(line)
        for line in work.get("본문줄목록") or []
        if isinstance(line, dict) and _line_text(line)
    ]
    return [(str(work.get("업무명") or "업무"), lines or ["▵ 세부 추진내용 확인"])]


def _line_groups_by_heading(work: dict[str, Any]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    current = ""
    for line in work.get("본문줄목록") or []:
        if not isinstance(line, dict):
            continue
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        if str(line.get("style_hint") or "") == "subhead" or not str(line.get("bullet") or ""):
            current = text
            grouped.setdefault(current, [])
            continue
        if current:
            grouped.setdefault(current, []).append(_line_text(line))
    return grouped


def _single_paragraph_text(value: str) -> str:
    return re.sub(r"\s+", " ", normalize_private_use_symbols(str(value or ""))).strip()


def _workstream_heading_lines(heading: str) -> list[str]:
    text = _single_paragraph_text(heading)
    if len(text.replace(" ", "")) <= 6:
        return [text]
    parts = [part for part in text.split(" ") if part]
    if len(parts) <= 1:
        midpoint = (len(text) + 1) // 2
        return [text[:midpoint], text[midpoint:]]
    midpoint = len(text) / 2
    best_index = 1
    best_distance = float("inf")
    cursor = 0
    for index in range(1, len(parts)):
        cursor += len(parts[index - 1]) + (1 if index > 1 else 0)
        distance = abs(cursor - midpoint)
        if distance < best_distance:
            best_index = index
            best_distance = distance
    return [" ".join(parts[:best_index]), " ".join(parts[best_index:])]


def _set_cell_single_paragraph_lines(cell: etree._Element, lines: list[str]) -> None:
    clean_lines = [line for line in lines if line.strip()] or [""]
    _set_cell_paragraph_texts(cell, [" ".join(clean_lines)])
    text_nodes = cell.xpath("./hp:subList/hp:p[1]/hp:run/hp:t", namespaces=NS)
    if not text_nodes:
        return
    _set_text_node_with_line_breaks(text_nodes[0], clean_lines)


def _normalize_workstream_left_paragraph_properties(
    *,
    table: etree._Element,
    header_root: etree._Element,
) -> None:
    para_pr_ids = {
        str(value)
        for value in table.xpath("./hp:tr/hp:tc[1]/hp:subList/hp:p/@paraPrIDRef", namespaces=NS)
        if str(value)
    }
    for para_pr_id in para_pr_ids:
        matches = header_root.xpath(f'.//hh:paraPr[@id="{para_pr_id}"]', namespaces=NS)
        for para_pr in matches:
            for margin in para_pr.xpath(".//*[local-name()='margin']"):
                for child in margin:
                    if etree.QName(child).localname == "intent":
                        child.set("value", "0")


def _line_text(line: dict[str, Any]) -> str:
    bullet = str(line.get("bullet") or "").strip()
    text = str(line.get("text") or "").strip()
    return f"{bullet} {text}".strip()


def _matrix_rows_from_lines(work: dict[str, Any], *, headers: tuple[str, str, str]) -> list[tuple[str, str, str]]:
    rows = [headers]
    values: list[str] = [
        normalize_private_use_symbols(str(line.get("text") or "")).strip()
        for line in work.get("본문줄목록") or []
        if isinstance(line, dict) and str(line.get("text") or "").strip()
    ]
    header_index = _header_index(values, headers)
    if header_index >= 0:
        values = values[header_index + len(headers):]
    for index in range(0, len(values), 3):
        chunk = values[index:index + 3]
        if len(chunk) == 3:
            rows.append((chunk[0], chunk[1], chunk[2]))
    return rows if len(rows) > 1 else [headers, ("확인 필요", str(work.get("업무명") or ""), "")]


def _header_index(values: list[str], headers: tuple[str, str, str]) -> int:
    for index in range(0, max(0, len(values) - len(headers) + 1)):
        if tuple(values[index:index + len(headers)]) == headers:
            return index
    return -1


def _matrix_cell_texts(*, asset_id: str, col_index: int, value: str, is_header: bool) -> list[str]:
    value = normalize_private_use_symbols(value)
    if is_header:
        return [value]
    if asset_id == "people_roster_3col" and col_index == 2:
        parts = [
            part.strip(" ,▸")
            for part in re.split(r"\s*(?:,|▸)\s*", value)
            if part.strip(" ,▸")
        ]
        return parts or [value]
    return [value]


def normalize_private_use_symbols(text: str) -> str:
    return text.translate(PRIVATE_USE_SYMBOL_TRANSLATION)


def _set_table_row_count(table: etree._Element, row_count: int) -> None:
    rows = table.xpath("./hp:tr", namespaces=NS)
    if not rows:
        return
    source_rows = [copy.deepcopy(row) for row in rows]
    source_first_row = copy.deepcopy(source_rows[0])
    source_first_body_row = copy.deepcopy(source_rows[1] if len(source_rows) >= 2 else source_rows[0])
    source_body_row = copy.deepcopy(source_rows[-2] if len(source_rows) >= 4 else source_first_body_row)
    source_last_row = copy.deepcopy(source_rows[-1])
    if row_count <= 0:
        row_count = 1

    for row in rows:
        table.remove(row)
    if row_count == 1:
        rows = [copy.deepcopy(source_first_row)]
    elif row_count == 2:
        rows = [copy.deepcopy(source_first_row), copy.deepcopy(source_last_row)]
    else:
        rows = [copy.deepcopy(source_first_row), copy.deepcopy(source_first_body_row)]
        rows.extend(copy.deepcopy(source_body_row) for _ in range(row_count - 3))
        rows.append(copy.deepcopy(source_last_row))
    for row in rows:
        table.append(row)
    table.set("rowCnt", str(row_count))
    for row_index, row in enumerate(rows):
        for cell in row.xpath("./hp:tc", namespaces=NS):
            addr = cell.find("hp:cellAddr", namespaces=NS)
            if addr is not None:
                addr.set("rowAddr", str(row_index))


def _set_cell_paragraph_texts(cell: etree._Element, texts: list[str]) -> None:
    paragraphs = cell.xpath("./hp:subList/hp:p", namespaces=NS)
    if not paragraphs:
        return
    clean_texts = [text for text in texts if text.strip()] or [""]
    sub_list = cell.find("hp:subList", namespaces=NS)
    while len(paragraphs) < len(clean_texts):
        new_para = copy.deepcopy(paragraphs[-1])
        sub_list.append(new_para)
        paragraphs.append(new_para)
    while len(paragraphs) > len(clean_texts):
        sub_list.remove(paragraphs.pop())
    for paragraph, text in zip(paragraphs, clean_texts, strict=False):
        _set_paragraph_text(paragraph, text)


def _set_paragraph_text(paragraph: etree._Element, text: str) -> None:
    runs = paragraph.xpath("./hp:run", namespaces=NS)
    if not runs:
        run = etree.SubElement(paragraph, f"{{{HP_NS}}}run", charPrIDRef="2")
        etree.SubElement(run, f"{{{HP_NS}}}t")
        runs = [run]
    first_text = runs[0].find("hp:t", namespaces=NS)
    if first_text is None:
        first_text = etree.SubElement(runs[0], f"{{{HP_NS}}}t")
    first_text.text = text
    for run in runs[1:]:
        paragraph.remove(run)


def _set_text_node_with_line_breaks(text_node: etree._Element, lines: list[str]) -> None:
    for child in list(text_node):
        text_node.remove(child)
    text_node.text = lines[0] if lines else ""
    for line in lines[1:]:
        line_break = etree.Element(f"{{{HP_NS}}}lineBreak")
        line_break.tail = line
        text_node.append(line_break)


def _paragraph_with_table(table: etree._Element) -> etree._Element:
    paragraph = _paragraph(para_pr_id_ref="2", char_pr_id_ref="2")
    run = paragraph.find("hp:run", namespaces=NS)
    text_node = paragraph.find("hp:run/hp:t", namespaces=NS)
    if run is not None and text_node is not None:
        run.remove(text_node)
        run.append(table)
    return paragraph


def _apply_id_mapping(element: etree._Element, mapping: dict[str, dict[str, str]]) -> None:
    element_local_name = etree.QName(element).localname
    id_key_by_local = {
        "paraPr": "paraPrIDRef",
        "charPr": "charPrIDRef",
        "borderFill": "borderFillIDRef",
        "style": "styleIDRef",
    }
    if element_local_name in id_key_by_local:
        ref_key = id_key_by_local[element_local_name]
        old_id = element.get("id")
        if old_id in mapping.get(ref_key, {}):
            element.set("id", mapping[ref_key][old_id])
    for node in element.iter():
        for attr_name, attr_value in list(node.attrib.items()):
            if attr_name in mapping and attr_value in mapping[attr_name]:
                node.set(attr_name, mapping[attr_name][attr_value])


def _single(root: etree._Element, xpath: str) -> etree._Element:
    matches = root.xpath(xpath, namespaces=NS)
    if len(matches) != 1:
        raise ValueError(f"expected one match for {xpath}, found {len(matches)}")
    return matches[0]


def _max_existing_table_id(section_root: etree._Element) -> int:
    ids = [
        int(table.get("id"))
        for table in section_root.xpath(".//hp:tbl", namespaces=NS)
        if str(table.get("id", "")).isdigit()
    ]
    return max(ids, default=0)


def _preview_text(section_root: etree._Element) -> str:
    lines: list[str] = []
    for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
        text = " ".join(value.strip() for value in paragraph.xpath(".//hp:t/text()", namespaces=NS) if value.strip())
        if text:
            lines.append(text)
    return "\n".join(lines)


def _write_hwpx_entries(
    *,
    entries: dict[str, bytes],
    zip_infos: dict[str, ZipInfo],
    header_root: etree._Element,
    section_root: etree._Element,
    output_path: Path,
) -> None:
    entries["Contents/header.xml"] = etree.tostring(
        header_root,
        encoding="UTF-8",
        xml_declaration=True,
        standalone=True,
    )
    entries["Contents/section0.xml"] = etree.tostring(
        section_root,
        encoding="UTF-8",
        xml_declaration=True,
        standalone=True,
    )
    entries["Preview/PrvText.txt"] = _preview_text(section_root).encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output_path, "w", ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            source_info = zip_infos.get(name)
            if source_info is None:
                archive.writestr(name, data)
                continue
            info = ZipInfo(filename=name, date_time=source_info.date_time)
            info.compress_type = source_info.compress_type
            info.comment = source_info.comment
            info.extra = source_info.extra
            info.internal_attr = source_info.internal_attr
            info.external_attr = source_info.external_attr
            archive.writestr(info, data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="major-work-table-asset-demo")
    add_arguments(parser)
    args = parser.parse_args(argv)
    result = run_from_args(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
