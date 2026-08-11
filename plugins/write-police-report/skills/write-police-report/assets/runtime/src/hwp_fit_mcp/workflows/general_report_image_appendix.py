"""General-report image appendix payload and HWPX materialization."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import MutableMapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from lxml import etree

from hwp_fit_mcp.editor.hwpx_image import (
    RegisteredEmbeddedImage,
    insert_inline_image_in_table_cell_paragraph,
)
from hwp_fit_mcp.editor.xml_utils import (
    PARA_NS,
    build_preview_text,
    section_sort_key,
    strip_ancestor_table_host_linesegarrays_for_node,
    strip_linesegarray,
    update_content_hpf_modified_date,
)
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.layout import mm_to_hwpunit

HP_NS = {"hp": PARA_NS}
IMAGE_APPENDIX_ASSET_KEY = "_image_appendix_assets"
IMAGE_APPENDIX_ASSET_ALIASES = (
    IMAGE_APPENDIX_ASSET_KEY,
    "image_appendix_assets",
    "이미지붙임목록",
)
IMAGE_APPENDIX_GENERATED_KEY = "_image_appendix_generated"
IMAGE_APPENDIX_TABLE_ID_PREFIX = "hwp-pretext-image-appendix-"
IMAGE_APPENDIX_TOKEN_PREFIX = "__HWP_PRETEXT_IMAGE_APPENDIX_"
DEFAULT_IMAGE_APPENDIX_TITLE = "이미지 자료"
DEFAULT_IMAGE_APPENDIX_HEADLINE = "이미지 자료"
DEFAULT_IMAGE_APPENDIX_ROW_HEIGHT_HWPUNIT = mm_to_hwpunit(58.0)
SUPPORTED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


@dataclass(frozen=True)
class GeneralReportImageAppendixAsset:
    """One local image to place in a general-report appendix table."""

    token: str
    image_path: Path
    title: str
    caption: str
    row_height_hwpunit: int = DEFAULT_IMAGE_APPENDIX_ROW_HEIGHT_HWPUNIT


@dataclass(frozen=True)
class MaterializedImageAppendix:
    """Result for one image embedded into the HWPX package."""

    token: str
    title: str
    part_name: str
    binary_item_id: str
    fitted_width_hwpunit: int
    fitted_height_hwpunit: int


@dataclass(frozen=True)
class GeneralReportImageAppendixPostprocessResult:
    """Summary of image appendix postprocessing."""

    applied_count: int
    materialized_images: tuple[MaterializedImageAppendix, ...] = ()
    warnings: tuple[str, ...] = ()


def prepare_general_report_image_appendix_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a payload with image appendix tables lowered into the last appendix.

    The canonical input is `_image_appendix_assets`, but `image_appendix_assets`
    and `이미지붙임목록` are also accepted at the API boundary. When an existing
    `붙임목록` is present, generated image descriptions are appended to the last
    appendix item.
    """

    assets = general_report_image_appendix_assets_from_payload(payload)
    if not assets:
        return payload
    updated = deepcopy(payload)
    updated[IMAGE_APPENDIX_ASSET_KEY] = [_asset_to_payload(asset) for asset in assets]
    _remove_generated_image_appendix_entries(updated)
    _append_image_assets_to_last_appendix(updated, assets)
    return updated


def general_report_image_appendix_assets_from_payload(
    payload: dict[str, Any],
) -> list[GeneralReportImageAppendixAsset]:
    """Parse image appendix asset declarations from a report payload."""

    raw_assets = _raw_image_appendix_assets(payload)
    if not raw_assets:
        return []
    assets: list[GeneralReportImageAppendixAsset] = []
    for index, raw_asset in enumerate(raw_assets, start=1):
        if not isinstance(raw_asset, dict):
            raise ValueError("이미지 붙임 항목은 객체 형태여야 해요.")
        image_path = _asset_image_path(raw_asset)
        title = _asset_text(
            raw_asset,
            keys=("title", "제목", "filename", "파일명"),
            default=f"이미지 {index}",
        )
        caption = _asset_text(
            raw_asset,
            keys=("caption", "description", "설명", "one_line_summary", "요약"),
            default=f"{title} 이미지 자료",
        )
        token = _asset_token(raw_asset, index=index)
        row_height_hwpunit = _asset_row_height_hwpunit(raw_asset)
        assets.append(
            GeneralReportImageAppendixAsset(
                token=token,
                image_path=image_path,
                title=title,
                caption=caption,
                row_height_hwpunit=row_height_hwpunit,
            )
        )
    return assets


def postprocess_general_report_image_appendix_hwpx(
    hwpx_path: str | Path,
    *,
    payload: dict[str, Any],
) -> GeneralReportImageAppendixPostprocessResult:
    """Embed image appendix assets into generated HWPX table cells."""

    assets = general_report_image_appendix_assets_from_payload(payload)
    if not assets:
        return GeneralReportImageAppendixPostprocessResult(applied_count=0)

    resolved_hwpx_path = Path(hwpx_path).expanduser().resolve()
    entries = _read_zip_entries(resolved_hwpx_path)
    section_names = sorted(
        [
            name
            for name in entries
            if name.startswith("Contents/section") and name.endswith(".xml")
        ],
        key=section_sort_key,
    )
    if not section_names:
        raise DocumentReadError(f"HWPX section XML을 찾지 못했어요: {resolved_hwpx_path}")
    section_roots = {name: etree.fromstring(entries[name]) for name in section_names}
    id_allocator = _picture_id_allocator(list(section_roots.values()))
    content_hpf_bytes = entries.get("Contents/content.hpf")
    materialized: list[MaterializedImageAppendix] = []

    for asset in assets:
        target = _find_token_paragraph(section_roots, asset.token)
        if target is None:
            raise DocumentReadError(
                f"이미지 붙임 위치를 찾지 못했어요. 토큰: {asset.token}"
            )
        _section_name, paragraph, table_cell = target
        _set_cell_row_height(table_cell, asset.row_height_hwpunit)
        strip_linesegarray(paragraph)
        strip_ancestor_table_host_linesegarrays_for_node(paragraph)
        registered, content_hpf_bytes = insert_inline_image_in_table_cell_paragraph(
            paragraph=paragraph,
            table_cell=table_cell,
            image_path=asset.image_path,
            archive_entries=entries,
            content_hpf_bytes=content_hpf_bytes,
            id_allocator=id_allocator,
        )
        materialized.append(_materialized_image(asset, registered))

    if content_hpf_bytes is not None:
        entries["Contents/content.hpf"] = (
            update_content_hpf_modified_date(content_hpf_bytes) or content_hpf_bytes
        )
    for section_name, root in section_roots.items():
        entries[section_name] = _serialize_xml(root)
    entries["Preview/PrvText.txt"] = build_preview_text(
        list(section_roots.values())
    ).encode("utf-8")

    temp_path = resolved_hwpx_path.with_name(
        f".{resolved_hwpx_path.name}.image-appendix-{uuid.uuid4().hex[:10]}"
    )
    try:
        _write_zip_entries(temp_path, entries)
        temp_path.replace(resolved_hwpx_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    return GeneralReportImageAppendixPostprocessResult(
        applied_count=len(materialized),
        materialized_images=tuple(materialized),
    )


def _raw_image_appendix_assets(payload: dict[str, Any]) -> list[Any]:
    empty_assets: list[Any] = []
    for key in IMAGE_APPENDIX_ASSET_ALIASES:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ValueError("이미지 붙임 목록은 배열이어야 해요.")
        if value:
            return value
        empty_assets = value
    return empty_assets


def _asset_image_path(raw_asset: dict[str, Any]) -> Path:
    raw_path = raw_asset.get("path") or raw_asset.get("image_path") or raw_asset.get("이미지경로")
    image_path = Path(str(raw_path or "")).expanduser().resolve()
    if image_path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
        raise ValueError("이미지 붙임 파일은 PNG 또는 JPEG만 지원해요.")
    if not image_path.exists():
        raise ValueError(f"이미지 붙임 파일을 찾지 못했어요: {image_path}")
    if not image_path.is_file():
        raise ValueError(f"이미지 붙임 경로가 파일이 아니에요: {image_path}")
    return image_path


def _asset_text(
    raw_asset: dict[str, Any],
    *,
    keys: tuple[str, ...],
    default: str,
) -> str:
    for key in keys:
        value = str(raw_asset.get(key) or "").strip()
        if value:
            return value
    return default


def _asset_token(raw_asset: dict[str, Any], *, index: int) -> str:
    raw_token = str(raw_asset.get("token") or "").strip()
    if raw_token:
        return raw_token
    stable_source = str(
        raw_asset.get("asset_id")
        or raw_asset.get("attachment_id")
        or raw_asset.get("path")
        or raw_asset.get("image_path")
        or index
    )
    digest = hashlib.sha1(stable_source.encode("utf-8")).hexdigest()[:10]
    suffix = re.sub(r"[^A-Za-z0-9_]+", "_", Path(stable_source).name).strip("_")[:32]
    if not suffix:
        suffix = f"{index:02d}"
    return f"{IMAGE_APPENDIX_TOKEN_PREFIX}{index:02d}_{suffix}_{digest}__"


def _asset_row_height_hwpunit(raw_asset: dict[str, Any]) -> int:
    raw_value = raw_asset.get("row_height_hwpunit")
    if raw_value is None:
        return DEFAULT_IMAGE_APPENDIX_ROW_HEIGHT_HWPUNIT
    try:
        return max(int(raw_value), 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("row_height_hwpunit은 정수 HWPUNIT 값이어야 해요.") from exc


def _asset_to_payload(asset: GeneralReportImageAppendixAsset) -> dict[str, Any]:
    return {
        "path": str(asset.image_path),
        "title": asset.title,
        "caption": asset.caption,
        "token": asset.token,
        "row_height_hwpunit": asset.row_height_hwpunit,
    }


def _remove_generated_image_appendix_entries(payload: dict[str, Any]) -> None:
    appendices = payload.get("붙임목록")
    if not isinstance(appendices, list):
        return
    for appendix in appendices:
        if not isinstance(appendix, dict):
            continue
        headlines = appendix.get("헤드라인목록")
        if not isinstance(headlines, list):
            continue
        kept_headlines: list[Any] = []
        for headline in headlines:
            if not isinstance(headline, dict):
                kept_headlines.append(headline)
                continue
            upper_items = headline.get("상위항목목록")
            if isinstance(upper_items, list):
                headline["상위항목목록"] = [
                    item
                    for item in upper_items
                    if not _is_generated_image_upper_item(item)
                ]
            if headline.get(IMAGE_APPENDIX_GENERATED_KEY) and not headline.get(
                "상위항목목록"
            ):
                continue
            kept_headlines.append(headline)
        appendix["헤드라인목록"] = kept_headlines


def _is_generated_image_upper_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get(IMAGE_APPENDIX_GENERATED_KEY):
        return True
    for table in item.get("tables") or []:
        if isinstance(table, dict) and str(table.get("table_id") or "").startswith(
            IMAGE_APPENDIX_TABLE_ID_PREFIX
        ):
            return True
    return False


def _append_image_assets_to_last_appendix(
    payload: dict[str, Any],
    assets: list[GeneralReportImageAppendixAsset],
) -> None:
    appendices = payload.get("붙임목록")
    if appendices is None:
        appendices = []
        payload["붙임목록"] = appendices
    if not isinstance(appendices, list):
        raise ValueError("이미지 붙임을 추가하려면 붙임목록이 배열이어야 해요.")
    if not appendices:
        appendices.append({"붙임명": DEFAULT_IMAGE_APPENDIX_TITLE, "헤드라인목록": []})
    target_appendix = appendices[-1]
    if not isinstance(target_appendix, dict):
        raise ValueError("이미지 붙임을 추가할 마지막 붙임이 객체 형태여야 해요.")
    headlines = target_appendix.setdefault("헤드라인목록", [])
    if not isinstance(headlines, list):
        raise ValueError("이미지 붙임을 추가하려면 마지막 붙임의 헤드라인목록이 배열이어야 해요.")
    headlines.append(
        {
            "헤드라인": DEFAULT_IMAGE_APPENDIX_HEADLINE,
            IMAGE_APPENDIX_GENERATED_KEY: True,
            "상위항목목록": [_upper_item_for_asset(asset) for asset in assets],
        }
    )


def _upper_item_for_asset(asset: GeneralReportImageAppendixAsset) -> dict[str, Any]:
    return {
        "상위항목": f"({asset.title}) {asset.caption}",
        IMAGE_APPENDIX_GENERATED_KEY: True,
        "tables": [
            {
                "table_id": f"{IMAGE_APPENDIX_TABLE_ID_PREFIX}{_table_id_suffix(asset.token)}",
                "rows": [
                    ["이미지", "설명"],
                    [asset.token, asset.caption],
                ],
                "cell_aligns": [
                    ["center", "center"],
                    ["center", "left"],
                ],
                "header_row_count": 1,
                "header_col_count": 0,
                "width_policy": "equal_split",
                "style_transform": "none",
                "treat_as_char": True,
            }
        ],
    }


def _table_id_suffix(token: str) -> str:
    suffix = re.sub(r"[^A-Za-z0-9_-]+", "-", token).strip("-")
    return suffix.lower()[:64] or "image"


def _read_zip_entries(path: Path) -> dict[str, bytes]:
    with ZipFile(path) as archive:
        return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def _write_zip_entries(path: Path, entries: MutableMapping[str, bytes]) -> None:
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        mimetype = entries.get("mimetype")
        if mimetype is not None:
            archive.writestr("mimetype", mimetype, compress_type=ZIP_STORED)
        for name, data in entries.items():
            if name == "mimetype":
                continue
            archive.writestr(name, data)


def _find_token_paragraph(
    section_roots: dict[str, etree._Element],
    token: str,
) -> tuple[str, etree._Element, etree._Element] | None:
    for section_name, root in section_roots.items():
        for paragraph in root.xpath(".//hp:p", namespaces=HP_NS):
            if _paragraph_text(paragraph) != token:
                continue
            table_cell = _ancestor_by_local_name(paragraph, "tc")
            if table_cell is None:
                raise DocumentReadError(
                    f"이미지 붙임 토큰이 표 셀 안에 있지 않아요. 토큰: {token}"
                )
            return section_name, paragraph, table_cell
    return None


def _paragraph_text(paragraph: etree._Element) -> str:
    return "".join(paragraph.xpath(".//hp:t/text()", namespaces=HP_NS)).strip()


def _ancestor_by_local_name(node: etree._Element, local_name: str) -> etree._Element | None:
    current = node.getparent()
    while current is not None:
        if etree.QName(current).localname == local_name:
            return current
        current = current.getparent()
    return None


def _set_cell_row_height(table_cell: etree._Element, row_height_hwpunit: int) -> None:
    row = _ancestor_by_local_name(table_cell, "tr")
    table = _ancestor_by_local_name(table_cell, "tbl")
    if row is None:
        return
    resolved_height = max(int(row_height_hwpunit), 1)
    for cell_size in row.xpath("./hp:tc/hp:cellSz", namespaces=HP_NS):
        cell_size.set("height", str(resolved_height))
    if table is None:
        return
    table_size = table.find("hp:sz", namespaces=HP_NS)
    if table_size is not None:
        table_size.set("height", str(_table_total_height(table)))


def _table_total_height(table: etree._Element) -> int:
    total = 0
    for row in table.xpath("./hp:tr", namespaces=HP_NS):
        heights = [
            int(value)
            for value in row.xpath("./hp:tc/hp:cellSz/@height", namespaces=HP_NS)
            if str(value).isdigit()
        ]
        total += max(heights, default=0)
    return max(total, 1)


def _picture_id_allocator(section_roots: list[etree._Element]) -> dict[str, int]:
    ids: list[int] = []
    z_orders: list[int] = []
    for root in section_roots:
        ids.extend(
            int(value)
            for value in root.xpath(".//*[@id]/@id")
            if str(value).isdigit() and int(value) < 2_000_000_000
        )
        z_orders.extend(
            int(value)
            for value in root.xpath(".//*[@zOrder]/@zOrder")
            if str(value).isdigit()
        )
    return {
        "next": max(ids, default=0) + 1,
        "next_z_order": max(z_orders, default=0) + 1,
    }


def _materialized_image(
    asset: GeneralReportImageAppendixAsset,
    registered: RegisteredEmbeddedImage,
) -> MaterializedImageAppendix:
    return MaterializedImageAppendix(
        token=asset.token,
        title=asset.title,
        part_name=registered.part_name,
        binary_item_id=registered.binary_item_id,
        fitted_width_hwpunit=registered.fitted_width_hwpunit,
        fitted_height_hwpunit=registered.fitted_height_hwpunit,
    )


def _serialize_xml(root: etree._Element) -> bytes:
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)
