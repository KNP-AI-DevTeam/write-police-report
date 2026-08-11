"""Shared HWPX style asset helpers for template assembly."""

from __future__ import annotations

from typing import Any

from lxml import etree

from hwp_fit_mcp.domain import StyleProfile
from hwp_fit_mcp.template_engine.xml_utils import _text_node_content
from hwp_fit_mcp.templates.models import ResolvedPlaceholderStyle

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
FONT_ROLE_ORDER = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")


def _build_style_catalog(header_root: etree._Element) -> dict[str, Any]:
    char_pr: dict[str, dict[str, Any]] = {}
    para_pr: dict[str, dict[str, Any]] = {}
    font_faces_by_lang: dict[str, dict[str, str]] = {}
    max_char_pr_id = 0
    max_para_pr_id = 0
    for element in header_root.iter():
        local_name = etree.QName(element).localname
        if local_name == "fontface":
            font_faces_by_lang[element.get("lang", "").lower()] = {
                child.get("id", ""): child.get("face", "")
                for child in element
                if etree.QName(child).localname == "font" and child.get("id")
            }
            continue
        if local_name == "charPr" and element.get("id"):
            char_pr_id = element.get("id")
            char_pr[char_pr_id] = _serialize_element(element)
            try:
                max_char_pr_id = max(max_char_pr_id, int(char_pr_id))
            except ValueError:
                continue
        if local_name == "paraPr" and element.get("id"):
            para_pr_id = element.get("id")
            para_pr[para_pr_id] = _serialize_element(element)
            try:
                max_para_pr_id = max(max_para_pr_id, int(para_pr_id))
            except ValueError:
                continue
    return {
        "char_pr": char_pr,
        "para_pr": para_pr,
        "font_faces_by_lang": font_faces_by_lang,
        "next_char_pr_id": max_char_pr_id + 1,
        "next_para_pr_id": max_para_pr_id + 1,
    }


def _refresh_style_catalog_in_place(*, style_catalog: dict[str, Any], header_root: etree._Element) -> None:
    refreshed = _build_style_catalog(header_root)
    style_catalog.clear()
    style_catalog.update(refreshed)


def _resolve_char_style(
    *,
    char_pr_id_ref: str | None,
    style_catalog: dict[str, Any],
) -> ResolvedPlaceholderStyle | None:
    if not char_pr_id_ref or char_pr_id_ref not in style_catalog["char_pr"]:
        return None

    char_snapshot = style_catalog["char_pr"][char_pr_id_ref]
    font_faces = _resolve_font_faces(
        _child_snapshot(char_snapshot, "fontRef"),
        style_catalog["font_faces_by_lang"],
    )
    return ResolvedPlaceholderStyle(
        font_faces=font_faces,
        font_face=font_faces[0] if font_faces else None,
        font_size_pt=_height_to_pt(char_snapshot.get("attrs", {}).get("height")),
        spacing=_style_map_value(_child_snapshot(char_snapshot, "spacing")),
        ratio=_style_map_value(_child_snapshot(char_snapshot, "ratio")),
    )


def _resolved_style_to_style_profile(resolved_style: ResolvedPlaceholderStyle) -> StyleProfile:
    return StyleProfile(
        font=resolved_style.font_face or "맑은 고딕",
        size_pt=resolved_style.font_size_pt or 11.0,
        spacing=resolved_style.spacing or 0,
        ratio=resolved_style.ratio or 100,
    )


def _style_profile_from_char_pr_id(
    *,
    style_catalog: dict[str, Any],
    char_pr_id_ref: str | None,
    fallback_style_profile: StyleProfile,
) -> StyleProfile:
    resolved_style = _resolve_char_style(char_pr_id_ref=char_pr_id_ref, style_catalog=style_catalog)
    if resolved_style is None:
        return fallback_style_profile
    return _resolved_style_to_style_profile(resolved_style)


def _resolve_font_faces(
    font_ref_snapshot: dict[str, Any] | None,
    font_faces_by_lang: dict[str, dict[str, str]],
) -> list[str]:
    if font_ref_snapshot is None:
        return []
    attrs = font_ref_snapshot.get("attrs", {})
    ordered_faces: list[str] = []
    for role in FONT_ROLE_ORDER:
        font_id = attrs.get(role)
        if not font_id:
            continue
        for language_map in font_faces_by_lang.values():
            face = language_map.get(font_id)
            if face and face not in ordered_faces:
                ordered_faces.append(face)
                break
    return ordered_faces


def _collect_paragraph_fragments(paragraph: etree._Element) -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        char_pr_id_ref = run.get("charPrIDRef")
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            text = _text_node_content(child)
            fragments.append({"text": text, "char_pr_id_ref": char_pr_id_ref})
    return fragments

def _serialize_element(element: etree._Element) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tag": etree.QName(element).localname,
        "attrs": dict(sorted(element.attrib.items())),
    }
    children = [_serialize_element(child) for child in element]
    if children:
        payload["children"] = children
    return payload


def _child_snapshot(snapshot: dict[str, Any], tag: str) -> dict[str, Any] | None:
    for child in snapshot.get("children", []):
        if child.get("tag") == tag:
            return child
    return None


def _style_map_value(snapshot: dict[str, Any] | None) -> int | None:
    if snapshot is None:
        return None
    attrs = snapshot.get("attrs", {})
    for role in FONT_ROLE_ORDER:
        raw_value = attrs.get(role)
        if raw_value not in (None, ""):
            try:
                return int(raw_value)
            except ValueError:
                return None
    return None


def _height_to_pt(raw_height: str | None) -> float | None:
    if raw_height in (None, ""):
        return None
    try:
        return round(int(raw_height) / 100.0, 2)
    except ValueError:
        return None
