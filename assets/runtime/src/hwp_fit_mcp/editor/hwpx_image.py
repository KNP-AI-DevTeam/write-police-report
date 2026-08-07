"""Helpers for embedding inline images into HWPX table-cell paragraphs."""

from __future__ import annotations

import re
from collections.abc import MutableMapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from lxml import etree
from PIL import Image

from hwp_fit_mcp.editor.xml_utils import PARA_NS, find_child, int_attr
from hwp_fit_mcp.errors import DocumentReadError

CORE_NS = "http://www.hancom.co.kr/hwpml/2011/core"
OPF_NS = "http://www.idpf.org/2007/opf/"
NS = {"hp": PARA_NS, "opf": OPF_NS}
IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
HWPUNIT_PER_PIXEL_AT_96_DPI = 75.0


@dataclass(frozen=True)
class RegisteredEmbeddedImage:
    """Manifest and placement data for one newly embedded image asset."""

    binary_item_id: str
    part_name: str
    media_type: str
    image_width_px: int
    image_height_px: int
    intrinsic_width_hwpunit: int
    intrinsic_height_hwpunit: int
    fitted_width_hwpunit: int
    fitted_height_hwpunit: int


def compute_contained_image_size_hwpunit(
    *,
    image_width_px: int,
    image_height_px: int,
    usable_width_hwpunit: int,
    usable_height_hwpunit: int,
) -> tuple[int, int]:
    """Return a shrink-only contain-fit size in HWPUNIT."""

    intrinsic_width_hwpunit = max(
        int(round(float(image_width_px) * HWPUNIT_PER_PIXEL_AT_96_DPI)),
        1,
    )
    intrinsic_height_hwpunit = max(
        int(round(float(image_height_px) * HWPUNIT_PER_PIXEL_AT_96_DPI)),
        1,
    )
    usable_width_hwpunit = max(int(usable_width_hwpunit), 1)
    usable_height_hwpunit = max(int(usable_height_hwpunit), 1)

    if (
        intrinsic_width_hwpunit <= usable_width_hwpunit
        and intrinsic_height_hwpunit <= usable_height_hwpunit
    ):
        return intrinsic_width_hwpunit, intrinsic_height_hwpunit

    scale = min(
        usable_width_hwpunit / intrinsic_width_hwpunit,
        usable_height_hwpunit / intrinsic_height_hwpunit,
    )
    return (
        max(int(round(intrinsic_width_hwpunit * scale)), 1),
        max(int(round(intrinsic_height_hwpunit * scale)), 1),
    )


def register_embedded_image_part(
    *,
    image_path: str | Path,
    archive_entries: MutableMapping[str, bytes],
    content_hpf_bytes: bytes | None,
) -> tuple[dict[str, int | str], bytes]:
    """Append one image payload to BinData and content.hpf manifest."""

    resolved_path = Path(image_path).expanduser().resolve()
    suffix = resolved_path.suffix.lower()
    media_type = IMAGE_MEDIA_TYPES.get(suffix)
    if media_type is None:
        raise ValueError(f"Unsupported image suffix for HWPX embedding: {resolved_path.suffix}")
    if content_hpf_bytes is None:
        raise DocumentReadError("HWPX content.hpf is required to register embedded images.")

    image_bytes = resolved_path.read_bytes()
    with Image.open(BytesIO(image_bytes)) as image:
        image_width_px, image_height_px = image.size

    binary_item_id = _next_binary_item_id(
        archive_entries=archive_entries,
        content_hpf_bytes=content_hpf_bytes,
    )
    part_name = f"BinData/{binary_item_id}{suffix}"
    archive_entries[part_name] = image_bytes

    updated_content_hpf_bytes = _append_manifest_item(
        content_hpf_bytes=content_hpf_bytes,
        binary_item_id=binary_item_id,
        part_name=part_name,
        media_type=media_type,
    )
    return (
        {
            "binary_item_id": binary_item_id,
            "part_name": part_name,
            "media_type": media_type,
            "image_width_px": image_width_px,
            "image_height_px": image_height_px,
        },
        updated_content_hpf_bytes,
    )


def insert_inline_image_in_table_cell_paragraph(
    *,
    paragraph: etree._Element,
    table_cell: etree._Element,
    image_path: str | Path,
    archive_entries: MutableMapping[str, bytes],
    content_hpf_bytes: bytes | None,
    id_allocator: dict[str, int],
) -> tuple[RegisteredEmbeddedImage, bytes]:
    """Embed *image_path* and replace *paragraph* contents with one inline pic run."""

    registered_item, updated_content_hpf_bytes = register_embedded_image_part(
        image_path=image_path,
        archive_entries=archive_entries,
        content_hpf_bytes=content_hpf_bytes,
    )

    usable_width_hwpunit, usable_height_hwpunit = _cell_usable_size_hwpunit(table_cell)
    fitted_width_hwpunit, fitted_height_hwpunit = compute_contained_image_size_hwpunit(
        image_width_px=int(registered_item["image_width_px"]),
        image_height_px=int(registered_item["image_height_px"]),
        usable_width_hwpunit=usable_width_hwpunit,
        usable_height_hwpunit=usable_height_hwpunit,
    )
    intrinsic_width_hwpunit = max(
        int(round(int(registered_item["image_width_px"]) * HWPUNIT_PER_PIXEL_AT_96_DPI)),
        1,
    )
    intrinsic_height_hwpunit = max(
        int(round(int(registered_item["image_height_px"]) * HWPUNIT_PER_PIXEL_AT_96_DPI)),
        1,
    )
    _replace_paragraph_content_with_picture_run(
        paragraph=paragraph,
        binary_item_id=str(registered_item["binary_item_id"]),
        image_width_px=int(registered_item["image_width_px"]),
        image_height_px=int(registered_item["image_height_px"]),
        intrinsic_width_hwpunit=intrinsic_width_hwpunit,
        intrinsic_height_hwpunit=intrinsic_height_hwpunit,
        fitted_width_hwpunit=fitted_width_hwpunit,
        fitted_height_hwpunit=fitted_height_hwpunit,
        id_allocator=id_allocator,
    )
    _ensure_cell_vertical_center(table_cell)

    return (
        RegisteredEmbeddedImage(
            binary_item_id=str(registered_item["binary_item_id"]),
            part_name=str(registered_item["part_name"]),
            media_type=str(registered_item["media_type"]),
            image_width_px=int(registered_item["image_width_px"]),
            image_height_px=int(registered_item["image_height_px"]),
            intrinsic_width_hwpunit=intrinsic_width_hwpunit,
            intrinsic_height_hwpunit=intrinsic_height_hwpunit,
            fitted_width_hwpunit=fitted_width_hwpunit,
            fitted_height_hwpunit=fitted_height_hwpunit,
        ),
        updated_content_hpf_bytes,
    )


def _cell_usable_size_hwpunit(table_cell: etree._Element) -> tuple[int, int]:
    cell_size = find_child(table_cell, "cellSz")
    if cell_size is None:
        raise DocumentReadError("Target table cell is missing hp:cellSz for image fitting.")
    cell_margin = find_child(table_cell, "cellMargin")
    usable_width_hwpunit = int_attr(cell_size, "width", default=0) - int_attr(
        cell_margin,
        "left",
        default=0,
    ) - int_attr(cell_margin, "right", default=0)
    usable_height_hwpunit = int_attr(cell_size, "height", default=0) - int_attr(
        cell_margin,
        "top",
        default=0,
    ) - int_attr(cell_margin, "bottom", default=0)
    return max(usable_width_hwpunit, 1), max(usable_height_hwpunit, 1)


def _replace_paragraph_content_with_picture_run(
    *,
    paragraph: etree._Element,
    binary_item_id: str,
    image_width_px: int,
    image_height_px: int,
    intrinsic_width_hwpunit: int,
    intrinsic_height_hwpunit: int,
    fitted_width_hwpunit: int,
    fitted_height_hwpunit: int,
    id_allocator: dict[str, int],
) -> None:
    source_run = paragraph.xpath("./hp:run[1]", namespaces=NS)
    char_pr_id_ref = source_run[0].get("charPrIDRef") if source_run else None

    for child in list(paragraph):
        paragraph.remove(child)

    run = etree.Element(f"{{{PARA_NS}}}run")
    if char_pr_id_ref:
        run.set("charPrIDRef", char_pr_id_ref)
    run.append(
        _build_picture_element(
            binary_item_id=binary_item_id,
            image_width_px=image_width_px,
            image_height_px=image_height_px,
            intrinsic_width_hwpunit=intrinsic_width_hwpunit,
            intrinsic_height_hwpunit=intrinsic_height_hwpunit,
            fitted_width_hwpunit=fitted_width_hwpunit,
            fitted_height_hwpunit=fitted_height_hwpunit,
            id_allocator=id_allocator,
        )
    )
    run.append(etree.Element(f"{{{PARA_NS}}}t"))
    paragraph.append(run)


def _build_picture_element(
    *,
    binary_item_id: str,
    image_width_px: int,
    image_height_px: int,
    intrinsic_width_hwpunit: int,
    intrinsic_height_hwpunit: int,
    fitted_width_hwpunit: int,
    fitted_height_hwpunit: int,
    id_allocator: dict[str, int],
) -> etree._Element:
    picture_id = str(id_allocator["next"])
    id_allocator["next"] += 1
    instance_id = str(id_allocator["next"])
    id_allocator["next"] += 1
    z_order = str(id_allocator["next_z_order"])
    id_allocator["next_z_order"] += 1

    picture = etree.Element(f"{{{PARA_NS}}}pic")
    picture.set("id", picture_id)
    picture.set("zOrder", z_order)
    picture.set("numberingType", "PICTURE")
    picture.set("textWrap", "TOP_AND_BOTTOM")
    picture.set("textFlow", "BOTH_SIDES")
    picture.set("lock", "0")
    picture.set("dropcapstyle", "None")
    picture.set("href", "")
    picture.set("groupLevel", "0")
    picture.set("instid", instance_id)
    picture.set("reverse", "0")

    picture.append(_picture_size_element("offset", width=0, height=0))
    picture.append(
        _picture_size_element(
            "orgSz",
            width=intrinsic_width_hwpunit,
            height=intrinsic_height_hwpunit,
        )
    )
    picture.append(
        _picture_size_element(
            "curSz",
            width=fitted_width_hwpunit,
            height=fitted_height_hwpunit,
        )
    )

    flip = etree.Element(f"{{{PARA_NS}}}flip")
    flip.set("horizontal", "0")
    flip.set("vertical", "0")
    picture.append(flip)

    rotation = etree.Element(f"{{{PARA_NS}}}rotationInfo")
    rotation.set("angle", "0")
    rotation.set("centerX", str(max(fitted_width_hwpunit // 2, 0)))
    rotation.set("centerY", str(max(fitted_height_hwpunit // 2, 0)))
    rotation.set("rotateimage", "0")
    picture.append(rotation)

    rendering = etree.Element(f"{{{PARA_NS}}}renderingInfo")
    rendering.append(_matrix_element("transMatrix", e1="1", e2="0", e3="0", e4="0", e5="1", e6="0"))
    rendering.append(
        _matrix_element(
            "scaMatrix",
            e1=_format_scale(fitted_width_hwpunit / intrinsic_width_hwpunit),
            e2="0",
            e3="0",
            e4="0",
            e5=_format_scale(fitted_height_hwpunit / intrinsic_height_hwpunit),
            e6="0",
        )
    )
    rendering.append(_matrix_element("rotMatrix", e1="1", e2="0", e3="0", e4="0", e5="1", e6="0"))
    picture.append(rendering)

    image = etree.Element(f"{{{CORE_NS}}}img")
    image.set("binaryItemIDRef", binary_item_id)
    image.set("bright", "0")
    image.set("contrast", "0")
    image.set("effect", "REAL_PIC")
    image.set("alpha", "0")
    picture.append(image)

    image_rect = etree.Element(f"{{{PARA_NS}}}imgRect")
    image_rect.append(_point_element("pt0", x=0, y=0))
    image_rect.append(_point_element("pt1", x=intrinsic_width_hwpunit, y=0))
    image_rect.append(_point_element("pt2", x=intrinsic_width_hwpunit, y=intrinsic_height_hwpunit))
    image_rect.append(_point_element("pt3", x=0, y=intrinsic_height_hwpunit))
    picture.append(image_rect)

    image_clip = etree.Element(f"{{{PARA_NS}}}imgClip")
    image_clip.set("left", "0")
    image_clip.set("right", str(image_width_px))
    image_clip.set("top", "0")
    image_clip.set("bottom", str(image_height_px))
    picture.append(image_clip)

    in_margin = etree.Element(f"{{{PARA_NS}}}inMargin")
    for side in ("left", "right", "top", "bottom"):
        in_margin.set(side, "0")
    picture.append(in_margin)

    image_dim = etree.Element(f"{{{PARA_NS}}}imgDim")
    image_dim.set("dimwidth", str(image_width_px))
    image_dim.set("dimheight", str(image_height_px))
    picture.append(image_dim)

    picture.append(etree.Element(f"{{{PARA_NS}}}effects"))

    size = etree.Element(f"{{{PARA_NS}}}sz")
    size.set("width", str(fitted_width_hwpunit))
    size.set("widthRelTo", "ABSOLUTE")
    size.set("height", str(fitted_height_hwpunit))
    size.set("heightRelTo", "ABSOLUTE")
    size.set("protect", "0")
    picture.append(size)

    position = etree.Element(f"{{{PARA_NS}}}pos")
    position.set("treatAsChar", "1")
    position.set("affectLSpacing", "0")
    position.set("flowWithText", "1")
    position.set("allowOverlap", "0")
    position.set("holdAnchorAndSO", "0")
    position.set("vertRelTo", "PARA")
    position.set("horzRelTo", "PARA")
    position.set("vertAlign", "TOP")
    position.set("horzAlign", "LEFT")
    position.set("vertOffset", "0")
    position.set("horzOffset", "0")
    picture.append(position)

    out_margin = etree.Element(f"{{{PARA_NS}}}outMargin")
    for side in ("left", "right", "top", "bottom"):
        out_margin.set(side, "0")
    picture.append(out_margin)
    return picture


def _picture_size_element(local_name: str, *, width: int, height: int) -> etree._Element:
    element = etree.Element(f"{{{PARA_NS}}}{local_name}")
    if local_name == "offset":
        element.set("x", str(width))
        element.set("y", str(height))
        return element
    element.set("width", str(width))
    element.set("height", str(height))
    return element


def _matrix_element(local_name: str, **attributes: str) -> etree._Element:
    element = etree.Element(f"{{{CORE_NS}}}{local_name}")
    for key, value in attributes.items():
        element.set(key, value)
    return element


def _point_element(local_name: str, *, x: int, y: int) -> etree._Element:
    element = etree.Element(f"{{{CORE_NS}}}{local_name}")
    element.set("x", str(x))
    element.set("y", str(y))
    return element


def _ensure_cell_vertical_center(table_cell: etree._Element) -> None:
    sub_list = find_child(table_cell, "subList")
    if sub_list is None:
        return
    if not sub_list.get("vertAlign"):
        sub_list.set("vertAlign", "CENTER")


def _format_scale(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _next_binary_item_id(
    *,
    archive_entries: MutableMapping[str, bytes],
    content_hpf_bytes: bytes,
) -> str:
    max_index = 0
    pattern = re.compile(r"image(?P<index>\d+)$")

    for filename in archive_entries:
        if not filename.startswith("BinData/"):
            continue
        stem = Path(filename).stem
        match = pattern.match(stem)
        if match is not None:
            max_index = max(max_index, int(match.group("index")))

    root = etree.fromstring(content_hpf_bytes)
    for item in root.xpath('.//*[local-name()="manifest"]/*[local-name()="item"]'):
        item_id = item.get("id", "")
        match = pattern.match(item_id)
        if match is not None:
            max_index = max(max_index, int(match.group("index")))

    return f"image{max_index + 1}"


def _append_manifest_item(
    *,
    content_hpf_bytes: bytes,
    binary_item_id: str,
    part_name: str,
    media_type: str,
) -> bytes:
    root = etree.fromstring(content_hpf_bytes)
    manifest_nodes = root.xpath('.//*[local-name()="manifest"]')
    if not manifest_nodes:
        raise DocumentReadError("HWPX content.hpf is missing an opf:manifest section.")
    manifest = manifest_nodes[0]
    item_namespace = etree.QName(manifest).namespace or OPF_NS
    item = etree.Element(f"{{{item_namespace}}}item")
    item.set("id", binary_item_id)
    item.set("href", part_name)
    item.set("media-type", media_type)
    item.set("isEmbeded", "1")
    manifest.append(item)
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)
