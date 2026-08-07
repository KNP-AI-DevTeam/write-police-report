"""Dynamic table fragment rendering and HWPX header asset merging."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from lxml import etree

from hwp_fit_mcp.editor import (
    TableSpec,
    parse_markdown_table,
    render_table_host_paragraph_from_spec,
)
from hwp_fit_mcp.template_engine.xml_utils import _find_child, _strip_linesegarray

HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
FONT_ROLE_ORDER = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")
FONT_ROLE_TO_LANG = {
    "hangul": "HANGUL",
    "latin": "LATIN",
    "hanja": "HANJA",
    "japanese": "JAPANESE",
    "other": "OTHER",
    "symbol": "SYMBOL",
    "user": "USER",
}


def _normalize_dynamic_table_payload(
    *,
    table_payload: str | TableSpec,
    table_id: str,
    width_policy: Literal["measured_text_width", "equal_split"],
    treat_as_char: bool,
) -> TableSpec:
    if isinstance(table_payload, str):
        return parse_markdown_table(
            table_payload,
            table_id=table_id,
            width_policy=width_policy,
            treat_as_char=treat_as_char,
        )
    return table_payload.model_copy(
        update={
            "table_id": table_id,
            "width_policy": width_policy,
            "treat_as_char": treat_as_char,
        }
    )


def _render_dynamic_table_payload(
    *,
    table_style_source: Path | None,
    table_payload: str | TableSpec,
    table_id: str,
    target_header_root: etree._Element,
    width_policy: Literal["measured_text_width", "equal_split"],
    treat_as_char: bool,
    table_width_hwpunit: int | None = None,
    table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = None,
) -> etree._Element:
    table_spec = _normalize_dynamic_table_payload(
        table_payload=table_payload,
        table_id=table_id,
        width_policy=width_policy,
        treat_as_char=treat_as_char,
    )
    return render_merged_table_host_paragraph_from_spec(
        table_style_source=table_style_source,
        table_spec=table_spec,
        target_header_root=target_header_root,
        table_width_hwpunit=table_width_hwpunit,
        table_horz_align=table_horz_align,
    )


def render_merged_table_host_paragraph_from_spec(
    *,
    table_style_source: Path | None,
    table_spec: Any,
    target_header_root: etree._Element,
    table_width_hwpunit: int | None = None,
    table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = None,
) -> etree._Element:
    """Render one table fragment and merge required header assets into the target doc."""

    source_header_root, source_host_paragraph = render_table_host_paragraph_from_spec(
        table_style_source,
        table_spec,
        table_width_hwpunit=table_width_hwpunit,
        table_horz_align=table_horz_align,
    )
    return _merge_table_fragment_assets(
        target_header_root=target_header_root,
        source_header_root=source_header_root,
        source_host_paragraph=source_host_paragraph,
    )


def render_merged_table_host_paragraph_from_markdown(
    *,
    table_style_source: Path | None,
    markdown: str,
    table_id: str,
    target_header_root: etree._Element,
    table_width_hwpunit: int | None = None,
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width",
    treat_as_char: bool = True,
) -> etree._Element:
    """Parse markdown into a table fragment and merge it into the target header context."""

    return _render_dynamic_table_payload(
        table_style_source=table_style_source,
        table_payload=markdown,
        table_id=table_id,
        target_header_root=target_header_root,
        width_policy=width_policy,
        treat_as_char=treat_as_char,
        table_width_hwpunit=table_width_hwpunit,
    )


def _merge_table_fragment_assets(
    *,
    target_header_root: etree._Element,
    source_header_root: etree._Element,
    source_host_paragraph: etree._Element,
) -> etree._Element:
    required_border_fill_ids, required_char_pr_ids, required_para_pr_ids = _collect_fragment_style_ids(
        source_host_paragraph
    )
    source_char_prs = {
        char_pr_id: _find_header_item_by_id(source_header_root, "charPr", char_pr_id)
        for char_pr_id in required_char_pr_ids
    }
    source_para_prs = {
        para_pr_id: _find_header_item_by_id(source_header_root, "paraPr", para_pr_id)
        for para_pr_id in required_para_pr_ids
    }

    required_tab_pr_ids = {
        para_pr.get("tabPrIDRef")
        for para_pr in source_para_prs.values()
        if para_pr is not None and para_pr.get("tabPrIDRef")
    }
    for char_pr in source_char_prs.values():
        if char_pr is None:
            continue
        border_fill_id_ref = char_pr.get("borderFillIDRef")
        if border_fill_id_ref:
            required_border_fill_ids.add(border_fill_id_ref)

    border_fill_id_map = _merge_header_items_by_id(
        target_header_root=target_header_root,
        source_header_root=source_header_root,
        local_name="borderFill",
        container_local_name="borderFills",
        required_ids=required_border_fill_ids,
        remap_element=None,
    )
    font_id_maps = _merge_fragment_font_faces(
        target_header_root=target_header_root,
        source_char_prs=source_char_prs,
    )
    char_pr_id_map = _merge_header_items_by_id(
        target_header_root=target_header_root,
        source_header_root=source_header_root,
        local_name="charPr",
        container_local_name="charProperties",
        required_ids=required_char_pr_ids,
        remap_element=lambda element: _remap_char_pr_dependencies(
            element,
            font_id_maps=font_id_maps,
            border_fill_id_map=border_fill_id_map,
        ),
    )
    tab_pr_id_map = _merge_header_items_by_id(
        target_header_root=target_header_root,
        source_header_root=source_header_root,
        local_name="tabPr",
        container_local_name="tabProperties",
        required_ids=required_tab_pr_ids,
        remap_element=None,
    )
    para_pr_id_map = _merge_header_items_by_id(
        target_header_root=target_header_root,
        source_header_root=source_header_root,
        local_name="paraPr",
        container_local_name="paraProperties",
        required_ids=required_para_pr_ids,
        remap_element=lambda element: _remap_para_pr_dependencies(
            element,
            tab_pr_id_map=tab_pr_id_map,
            border_fill_id_map=border_fill_id_map,
        ),
    )

    remapped_host_paragraph = deepcopy(source_host_paragraph)
    _remap_fragment_refs(
        remapped_host_paragraph,
        char_pr_id_map=char_pr_id_map,
        para_pr_id_map=para_pr_id_map,
        border_fill_id_map=border_fill_id_map,
    )
    _strip_table_host_section_controls(remapped_host_paragraph)
    return remapped_host_paragraph


def _strip_table_host_section_controls(paragraph: etree._Element) -> None:
    """Remove imported section/column controls that can force page or section breaks."""

    removed_controls = False
    for section_properties in paragraph.xpath(".//hp:secPr", namespaces=NS):
        parent = section_properties.getparent()
        if parent is None:
            continue
        parent.remove(section_properties)
        removed_controls = True
    for column_properties in paragraph.xpath(".//hp:colPr", namespaces=NS):
        parent = column_properties.getparent()
        if parent is None:
            continue
        parent.remove(column_properties)
        removed_controls = True
    if not removed_controls:
        return
    _prune_empty_table_host_controls(paragraph)
    _strip_linesegarray(paragraph)


def _prune_empty_table_host_controls(root: etree._Element) -> None:
    for element in list(reversed(list(root.iter()))):
        if element is root:
            continue
        local_name = etree.QName(element).localname
        if local_name not in {"ctrl", "run"}:
            continue
        has_children = len(element) > 0
        has_text = bool((element.text or "").strip())
        if has_children or has_text:
            continue
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)


def _collect_fragment_style_ids(
    node: etree._Element,
) -> tuple[set[str], set[str], set[str]]:
    border_fill_ids: set[str] = set()
    char_pr_ids: set[str] = set()
    para_pr_ids: set[str] = set()
    for element in node.iter():
        border_fill_id_ref = element.get("borderFillIDRef")
        if border_fill_id_ref:
            border_fill_ids.add(border_fill_id_ref)
        char_pr_id_ref = element.get("charPrIDRef")
        if char_pr_id_ref:
            char_pr_ids.add(char_pr_id_ref)
        para_pr_id_ref = element.get("paraPrIDRef")
        if para_pr_id_ref:
            para_pr_ids.add(para_pr_id_ref)
    return border_fill_ids, char_pr_ids, para_pr_ids


def _merge_fragment_font_faces(
    *,
    target_header_root: etree._Element,
    source_char_prs: dict[str, etree._Element | None],
) -> dict[str, dict[str, str]]:
    font_id_maps = {role: {} for role in FONT_ROLE_ORDER}
    for role in FONT_ROLE_ORDER:
        source_fontface = _find_fontface_element(target_header_root=target_header_root, lang=FONT_ROLE_TO_LANG[role])
        if source_fontface is None:
            source_fontface = etree.Element(f"{{{HEAD_NS}}}fontface", lang=FONT_ROLE_TO_LANG[role], fontCnt="0")
            target_header_root.append(source_fontface)
        target_fontface = source_fontface
        existing_by_key = {
            _canonical_font_key(font): font.get("id", "")
            for font in target_fontface
            if etree.QName(font).localname == "font" and font.get("id") is not None
        }
        for char_pr in source_char_prs.values():
            if char_pr is None:
                continue
            font_ref = _find_child(char_pr, "fontRef")
            if font_ref is None:
                continue
            source_font_id = font_ref.get(role)
            if not source_font_id or source_font_id in font_id_maps[role]:
                continue
            source_font = _find_fontface_font(source_header_root=char_pr.getroottree().getroot(), lang=FONT_ROLE_TO_LANG[role], font_id=source_font_id)
            if source_font is None:
                continue
            font_key = _canonical_font_key(source_font)
            target_font_id = existing_by_key.get(font_key)
            if target_font_id is None:
                target_font_clone = deepcopy(source_font)
                target_font_clone.set("id", _next_header_item_id(target_fontface, "font"))
                target_fontface.append(target_font_clone)
                _sync_fontface_count(target_fontface)
                target_font_id = target_font_clone.get("id", source_font_id)
                existing_by_key[font_key] = target_font_id
            font_id_maps[role][source_font_id] = target_font_id
    return font_id_maps


def _merge_header_items_by_id(
    *,
    target_header_root: etree._Element,
    source_header_root: etree._Element,
    local_name: str,
    container_local_name: str,
    required_ids: set[str],
    remap_element: Any,
) -> dict[str, str]:
    if not required_ids:
        return {}
    target_container = _resolve_header_item_parent(
        header_root=target_header_root,
        local_name=local_name,
        container_local_name=container_local_name,
    )
    existing_by_key = {
        _canonical_element_key(element): element.get("id", "")
        for element in _iter_header_items(target_header_root, local_name)
        if element.get("id") is not None
    }
    id_map: dict[str, str] = {}
    for source_id in sorted(required_ids, key=str):
        source_element = _find_header_item_by_id(source_header_root, local_name, source_id)
        if source_element is None:
            continue
        remapped_element = deepcopy(source_element)
        if remap_element is not None:
            remap_element(remapped_element)
        element_key = _canonical_element_key(remapped_element)
        target_id = existing_by_key.get(element_key)
        if target_id is None:
            target_id = _next_header_item_id(target_container, local_name)
            remapped_element.set("id", target_id)
            target_container.append(remapped_element)
            _sync_item_count_if_present(target_container)
            existing_by_key[element_key] = target_id
        id_map[source_id] = target_id
    return id_map


def _remap_char_pr_dependencies(
    element: etree._Element,
    *,
    font_id_maps: dict[str, dict[str, str]],
    border_fill_id_map: dict[str, str],
) -> None:
    border_fill_id_ref = element.get("borderFillIDRef")
    if border_fill_id_ref in border_fill_id_map:
        element.set("borderFillIDRef", border_fill_id_map[border_fill_id_ref])
    font_ref = _find_child(element, "fontRef")
    if font_ref is None:
        return
    for role in FONT_ROLE_ORDER:
        font_id = font_ref.get(role)
        if font_id in font_id_maps[role]:
            font_ref.set(role, font_id_maps[role][font_id])


def _remap_para_pr_dependencies(
    element: etree._Element,
    *,
    tab_pr_id_map: dict[str, str],
    border_fill_id_map: dict[str, str],
) -> None:
    tab_pr_id_ref = element.get("tabPrIDRef")
    if tab_pr_id_ref in tab_pr_id_map:
        element.set("tabPrIDRef", tab_pr_id_map[tab_pr_id_ref])
    border_fill_id_ref = element.get("borderFillIDRef")
    if border_fill_id_ref in border_fill_id_map:
        element.set("borderFillIDRef", border_fill_id_map[border_fill_id_ref])


def _remap_fragment_refs(
    node: etree._Element,
    *,
    char_pr_id_map: dict[str, str],
    para_pr_id_map: dict[str, str],
    border_fill_id_map: dict[str, str],
) -> None:
    for element in node.iter():
        char_pr_id_ref = element.get("charPrIDRef")
        if char_pr_id_ref in char_pr_id_map:
            element.set("charPrIDRef", char_pr_id_map[char_pr_id_ref])
        para_pr_id_ref = element.get("paraPrIDRef")
        if para_pr_id_ref in para_pr_id_map:
            element.set("paraPrIDRef", para_pr_id_map[para_pr_id_ref])
        border_fill_id_ref = element.get("borderFillIDRef")
        if border_fill_id_ref in border_fill_id_map:
            element.set("borderFillIDRef", border_fill_id_map[border_fill_id_ref])


def _resolve_header_item_parent(
    *,
    header_root: etree._Element,
    local_name: str,
    container_local_name: str,
) -> etree._Element:
    container = next(
        (element for element in header_root.iter() if etree.QName(element).localname == container_local_name),
        None,
    )
    if container is not None:
        return container
    existing_items = list(_iter_header_items(header_root, local_name))
    if existing_items:
        parent = existing_items[0].getparent()
        if parent is not None:
            return parent
    return header_root


def _iter_header_items(header_root: etree._Element, local_name: str) -> list[etree._Element]:
    return [element for element in header_root.iter() if etree.QName(element).localname == local_name]


def _find_header_item_by_id(
    header_root: etree._Element,
    local_name: str,
    item_id: str,
) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != local_name:
            continue
        if element.get("id") == item_id:
            return element
    return None


def _find_fontface_element(*, target_header_root: etree._Element, lang: str) -> etree._Element | None:
    for element in target_header_root.iter():
        if etree.QName(element).localname != "fontface":
            continue
        if element.get("lang", "").upper() == lang.upper():
            return element
    return None


def _find_fontface_font(
    *,
    source_header_root: etree._Element,
    lang: str,
    font_id: str,
) -> etree._Element | None:
    fontface = _find_fontface_element(target_header_root=source_header_root, lang=lang)
    if fontface is None:
        return None
    for child in fontface:
        if etree.QName(child).localname != "font":
            continue
        if child.get("id") == font_id:
            return child
    return None


def _canonical_element_key(element: etree._Element) -> bytes:
    canonical_element = deepcopy(element)
    canonical_element.attrib.pop("id", None)
    return etree.tostring(canonical_element, encoding="utf-8")


def _canonical_font_key(element: etree._Element) -> bytes:
    canonical_font = deepcopy(element)
    canonical_font.attrib.pop("id", None)
    return etree.tostring(canonical_font, encoding="utf-8")


def _next_header_item_id(parent: etree._Element, local_name: str) -> str:
    return str(
        max(
            (
                int(element.get("id", "-1"))
                for element in parent.iter()
                if etree.QName(element).localname == local_name
            ),
            default=-1,
        )
        + 1
    )


def _sync_item_count_if_present(parent: etree._Element) -> None:
    raw_item_count = parent.get("itemCnt")
    if raw_item_count is None:
        return
    parent.set("itemCnt", str(len(parent)))


def _sync_fontface_count(fontface: etree._Element) -> None:
    fontface.set(
        "fontCnt",
        str(sum(1 for child in fontface if etree.QName(child).localname == "font")),
    )


