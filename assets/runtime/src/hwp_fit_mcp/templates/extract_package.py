"""Placeholder-first template catalog extraction for reusable HWPX templates."""

from __future__ import annotations

import json
import re
import shutil
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from lxml import etree

from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.templates.inline_repeat_normalizer import normalize_inline_repeat_markers
from hwp_fit_mcp.templates.models import (
    ContainerType,
    PageNumberPosition,
    PaginationDirectiveAction,
    PlaceholderOccurrence,
    ResolvedPlaceholderStyle,
    TableCellContext,
    TemplateCatalog,
    TemplateContentSchema,
    TemplateFieldSchema,
    TemplateFieldStyleProfile,
    TemplateHeaderPolicy,
    TemplateManifest,
    TemplatePageLayout,
    TemplatePageNumberPolicy,
    TemplatePaginationDirective,
    TemplateRepeatBlockSchema,
    TemplateStyleProfile,
    TemplateValidationReport,
)
from hwp_fit_mcp.templates.validate_template import validate_hwpx_template_integrity

SCHEMA_VERSION = "hwpx_template_catalog.v5"
PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*(?P<body>.+?)\s*\}\}")
BLOCK_CONTROL_PATTERN = re.compile(r"^\s*\{\{\s*(?P<kind>[#/])\s*(?P<name>.+?)\s*\}\}\s*$")
PAGINATION_DIRECTIVE_PATTERN = re.compile(r"^\s*\{\{\s*!\s*(?P<name>.+?)\s*\}\}\s*$")
GENERATED_FILE_NAMES = {
    "content_schema.json",
    "manifest.json",
    "style_profile.json",
    "template.json",
}
DEFAULT_TABLE_STYLE_SOURCE_FILENAME = "default_table_style.hwpx"
FONT_ROLE_ORDER = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")
BULLET_PREFIX_PATTERN = re.compile(r"(?P<bullet>(?:>\s*|[◦∙•※▸□○●■▶▷→\-–—]\s*))$")
HEADING_PREFIX_PATTERN = re.compile(r"^\s*□\s*(?P<heading>.+?)\s*$")
REPEAT_FIELD_PATTERN = re.compile(
    r"^(?P<root>[^.\[]+)\[\](?:\.(?P<field>.+))?$",
)


@dataclass(slots=True)
class StyleCatalog:
    """Resolved style snapshots indexed by HWPX ids."""

    char_pr: dict[str, dict[str, Any]]
    para_pr: dict[str, dict[str, Any]]
    border_fill: dict[str, dict[str, Any]]
    font_faces_by_lang: dict[str, dict[str, str]]


@dataclass(slots=True)
class ParsedFieldRef:
    """Parsed placeholder contract derived from the template token."""

    raw_label: str
    field_label: str
    field_key_base: str
    repeatable: bool = False
    repeat_root_label: str | None = None
    repeat_root_key: str | None = None
    shared_key: str | None = None


@dataclass(slots=True)
class FieldAccumulator:
    """Mutable grouping state while building schema/style outputs."""

    key: str
    label: str
    description: str | None
    examples: list[str]
    scope_path: str | None
    block_id: str | None
    repeatable: bool
    occurrences: list[PlaceholderOccurrence]


@dataclass(slots=True)
class ParagraphContext:
    """One paragraph template node within the source HWPX."""

    section_index: int
    paragraph_index: int
    paragraph_id: str | None
    scope_path: str
    container_type: ContainerType
    heading_context: str | None
    table_context: TableCellContext | None
    full_text: str
    repeat_root_keys: tuple[str, ...]
    contains_table_host: bool = False
    control_kind: str | None = None
    control_block_label: str | None = None
    control_block_key: str | None = None
    pagination_directive_action: PaginationDirectiveAction | None = None


def extract_template_package_from_hwpx(
    source: Path | str,
    template_dir: Path | str,
    *,
    overwrite: bool = False,
    validation_report: TemplateValidationReport | None = None,
) -> TemplateCatalog:
    """Extract a placeholder-centered template catalog from a source HWPX file."""

    source_path = Path(source).expanduser().resolve()
    template_path = Path(template_dir).expanduser().resolve()
    target_raw_path = template_path / "template_raw.hwpx"

    if not source_path.exists():
        raise FileNotFoundError(f"Source HWPX not found: {source_path}")

    source_bytes = source_path.read_bytes()
    _prepare_template_dir(template_path, source_path=source_path, overwrite=overwrite)

    if source_path != target_raw_path:
        target_raw_path.write_bytes(source_bytes)
    default_table_style_source = _copy_default_table_style_source(
        source_path=source_path,
        template_path=template_path,
    )
    catalog = extract_template_catalog_from_hwpx(
        source_path,
        template_dir=template_path,
        validation_report=validation_report,
        default_table_style_source=default_table_style_source,
    )

    _write_json(template_path / "manifest.json", catalog.manifest.model_dump(mode="json"))
    _write_json(
        template_path / "content_schema.json",
        catalog.content_schema.model_dump(mode="json"),
    )
    _write_json(
        template_path / "style_profile.json",
        catalog.style_profile.model_dump(mode="json"),
    )
    return catalog


def extract_template_catalog_from_hwpx(
    source: Path | str,
    *,
    template_dir: Path | str | None = None,
    validation_report: TemplateValidationReport | None = None,
    default_table_style_source: str | None = None,
) -> TemplateCatalog:
    """Build an in-memory template catalog directly from a source HWPX file."""

    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source HWPX not found: {source_path}")

    validation_report = validation_report or validate_hwpx_template_integrity(source_path)
    if not validation_report.is_valid:
        summary = "; ".join(
            f"{issue.code}: {issue.message}" for issue in validation_report.issues if issue.severity == "error"
        )
        raise DocumentReadError(f"Template integrity validation failed for {source_path}: {summary}")
    generated_at = _deterministic_generated_at(source_path)
    source_manifest = _read_source_template_manifest(source_path)
    identity_template_path = Path(template_dir).expanduser().resolve() if template_dir is not None else source_path.parent

    with ZipFile(source_path) as archive:
        header_root = _read_xml_part(archive, "Contents/header.xml")
        section_names = sorted(
            (
                name
                for name in archive.namelist()
                if name.startswith("Contents/section") and name.endswith(".xml")
            ),
            key=_section_sort_key,
        )
        if not section_names:
            raise DocumentReadError(f"No section XML parts found in {source_path}")

        section_roots = [normalize_inline_repeat_markers(_read_xml_part(archive, name)) for name in section_names]
        style_catalog = _build_style_catalog(header_root)

    template_id, template_name = _resolve_template_identity(
        source_path=source_path,
        template_path=identity_template_path,
        source_manifest=source_manifest,
    )
    if not template_id:
        template_id = "template"

    occurrences, paragraph_contexts = _extract_placeholder_occurrences(section_roots, style_catalog)
    repeat_blocks = _build_repeat_blocks(paragraph_contexts, occurrences)
    pagination_directives = _build_pagination_directives(paragraph_contexts)
    scalar_fields = _group_scalar_occurrences(occurrences)
    style_fields = _group_style_fields(occurrences)
    header_policy = _infer_header_policy(section_roots)
    page_number_policy = _infer_page_number_policy(section_roots)
    page_layouts = _extract_page_layouts(section_roots)

    content_schema = TemplateContentSchema(
        template_id=template_id,
        template_name=template_name,
        source_hwpx_path=str(source_path),
        description=f"{template_name} placeholder schema",
        header_policy=header_policy,
        page_number_policy=page_number_policy,
        fields=[
            TemplateFieldSchema(
                key=field.key,
                label=field.label,
                description=field.description,
                type="string",
                required=True,
                examples=field.examples,
                occurrence_count=len(field.occurrences),
            )
            for field in scalar_fields.values()
        ],
        repeat_blocks=repeat_blocks,
        pagination_directives=pagination_directives,
    )
    style_profile = TemplateStyleProfile(
        template_id=template_id,
        template_name=template_name,
        source_hwpx_path=str(source_path),
        page_layout=page_layouts[0] if page_layouts else None,
        section_page_layouts=page_layouts,
        fields=[_build_field_style_profile(field) for field in style_fields.values()],
    )
    manifest = TemplateManifest(
        template_id=template_id,
        template_name=template_name,
        schema_version=SCHEMA_VERSION,
        source_filename=source_path.name,
        source_hwpx_path=str(source_path),
        generated_at=generated_at,
        field_count=len(content_schema.fields)
        + sum(len(block.item_schema) for block in content_schema.repeat_blocks),
        occurrence_count=len(occurrences),
        default_table_style_source=default_table_style_source,
    )
    catalog = TemplateCatalog(
        source_hwpx_path=str(source_path),
        manifest=manifest,
        content_schema=content_schema,
        style_profile=style_profile,
    )
    return catalog


def _validate_hwpx_package(source_path: Path) -> None:
    """Validate that the source is a readable HWPX ZIP package."""

    try:
        with ZipFile(source_path) as archive:
            broken_member = archive.testzip()
    except BadZipFile as exc:
        raise DocumentReadError(
            f"Source file is not a valid HWPX ZIP package: {source_path}"
        ) from exc
    if broken_member:
        raise DocumentReadError(
            f"HWPX package contains a corrupted member `{broken_member}`: {source_path}"
        )


def _prepare_template_dir(template_dir: Path, *, source_path: Path, overwrite: bool) -> None:
    template_dir.mkdir(parents=True, exist_ok=True)
    preserved_names = {source_path.name, DEFAULT_TABLE_STYLE_SOURCE_FILENAME}

    if overwrite:
        for child in list(template_dir.iterdir()):
            if child.name in GENERATED_FILE_NAMES and child.is_file():
                child.unlink()
            elif child.name == "assets" and child.is_dir():
                shutil.rmtree(child)
        return

    has_unexpected_files = any(child.name not in preserved_names for child in template_dir.iterdir())
    if has_unexpected_files:
        raise FileExistsError(f"Template directory already exists and is not empty: {template_dir}")


def _copy_default_table_style_source(*, source_path: Path, template_path: Path) -> str | None:
    source_style_path = source_path.parent / DEFAULT_TABLE_STYLE_SOURCE_FILENAME
    if not source_style_path.exists() or not source_style_path.is_file():
        return None

    target_style_path = template_path / DEFAULT_TABLE_STYLE_SOURCE_FILENAME
    if source_style_path.resolve() != target_style_path.resolve():
        shutil.copy2(source_style_path, target_style_path)
    return DEFAULT_TABLE_STYLE_SOURCE_FILENAME


def _resolve_template_identity(
    *,
    source_path: Path,
    template_path: Path,
    source_manifest: dict[str, Any] | None,
) -> tuple[str, str]:
    template_name = (
        str(source_manifest.get("template_name") or "").strip()
        if source_manifest is not None
        else ""
    )
    template_id = (
        str(source_manifest.get("template_id") or "").strip()
        if source_manifest is not None
        else ""
    )
    if template_name and template_id:
        return template_id, template_name

    fallback_name = template_path.name or source_path.stem
    fallback_id = _normalize_identifier(fallback_name) or _normalize_identifier(source_path.stem)
    return fallback_id, fallback_name


def _read_source_template_manifest(source_path: Path) -> dict[str, Any] | None:
    manifest_path = source_path.parent / "manifest.json"
    if source_path.name != "template_raw.hwpx" or not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _read_xml_part(archive: ZipFile, part_name: str) -> etree._Element:
    try:
        payload = archive.read(part_name)
    except KeyError as exc:
        raise DocumentReadError(f"Missing HWPX part: {part_name}") from exc
    return etree.fromstring(payload)


def _section_sort_key(part_name: str) -> tuple[int, str]:
    match = re.search(r"section(\d+)\.xml$", part_name)
    if match is None:
        return (0, part_name)
    return (int(match.group(1)), part_name)


def _build_style_catalog(header_root: etree._Element) -> StyleCatalog:
    char_pr: dict[str, dict[str, Any]] = {}
    para_pr: dict[str, dict[str, Any]] = {}
    border_fill: dict[str, dict[str, Any]] = {}
    font_faces_by_lang: dict[str, dict[str, str]] = {}

    for element in header_root.iter():
        local_name = etree.QName(element).localname
        element_id = element.get("id")
        if local_name == "fontface":
            font_faces_by_lang[element.get("lang", "").lower()] = {
                child.get("id", ""): child.get("face", "")
                for child in element
                if etree.QName(child).localname == "font" and child.get("id")
            }
            continue
        if not element_id:
            continue
        serialized = _serialize_element(element)
        if local_name == "charPr":
            char_pr[element_id] = serialized
        elif local_name == "paraPr":
            para_pr[element_id] = serialized
        elif local_name == "borderFill":
            border_fill[element_id] = serialized

    return StyleCatalog(
        char_pr=char_pr,
        para_pr=para_pr,
        border_fill=border_fill,
        font_faces_by_lang=font_faces_by_lang,
    )


def _extract_page_layouts(section_roots: list[etree._Element]) -> list[TemplatePageLayout]:
    page_layouts: list[TemplatePageLayout] = []
    for section_index, section_root in enumerate(section_roots):
        for section_property_index, section_properties in enumerate(
            section_root.xpath(".//hp:secPr", namespaces=NS)
        ):
            page_properties = section_properties.xpath("./hp:pagePr", namespaces=NS)
            if not page_properties:
                continue
            page_property = page_properties[0]
            margin = _find_child(page_property, "margin")
            margin_hwpunit = {
                "left": _int_attr(margin, "left"),
                "right": _int_attr(margin, "right"),
                "top": _int_attr(margin, "top"),
                "bottom": _int_attr(margin, "bottom"),
                "header": _int_attr(margin, "header"),
                "footer": _int_attr(margin, "footer"),
                "gutter": _int_attr(margin, "gutter"),
            }
            paper_width_hwpunit = _int_attr(page_property, "width")
            paper_height_hwpunit = _int_attr(page_property, "height")
            body_width_hwpunit = max(
                paper_width_hwpunit
                - margin_hwpunit["left"]
                - margin_hwpunit["right"]
                - margin_hwpunit["gutter"],
                0,
            )
            body_height_hwpunit = max(
                paper_height_hwpunit
                - margin_hwpunit["top"]
                - margin_hwpunit["bottom"]
                - margin_hwpunit["header"]
                - margin_hwpunit["footer"],
                0,
            )
            page_layouts.append(
                TemplatePageLayout(
                    section_index=section_index,
                    section_property_index=section_property_index,
                    paper_width_hwpunit=paper_width_hwpunit,
                    paper_height_hwpunit=paper_height_hwpunit,
                    landscape=page_property.get("landscape"),
                    gutter_type=page_property.get("gutterType"),
                    margin_hwpunit=margin_hwpunit,
                    body_width_hwpunit=body_width_hwpunit,
                    body_height_hwpunit=body_height_hwpunit,
                )
            )
    return page_layouts


def _extract_placeholder_occurrences(
    section_roots: list[etree._Element],
    style_catalog: StyleCatalog,
) -> tuple[list[PlaceholderOccurrence], list[ParagraphContext]]:
    occurrences: list[PlaceholderOccurrence] = []
    paragraph_contexts: list[ParagraphContext] = []

    for section_index, section_root in enumerate(section_roots):
        table_counter = [0]
        heading_context: str | None = None
        for paragraph_index, paragraph in enumerate(section_root.xpath("./hp:p", namespaces=NS)):
            scope_path = _body_scope_path(section_index, paragraph_index)
            paragraph_occurrences, full_text = _extract_placeholders_from_paragraph(
                paragraph=paragraph,
                section_index=section_index,
                paragraph_index=paragraph_index,
                table_context=None,
                heading_context=heading_context,
                style_catalog=style_catalog,
                scope_path_override=scope_path,
            )
            occurrences.extend(paragraph_occurrences)
            control_kind, control_block_label, control_block_key = _parse_block_control_marker(full_text)
            pagination_directive_action = _parse_pagination_directive(full_text)
            paragraph_contexts.append(
                ParagraphContext(
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_id=paragraph.get("id"),
                    scope_path=scope_path,
                    container_type="body_paragraph",
                    heading_context=heading_context,
                    table_context=None,
                    full_text=full_text,
                    repeat_root_keys=tuple(
                        sorted(
                            {
                                occurrence.repeat_root_key
                                for occurrence in paragraph_occurrences
                                if occurrence.repeat_root_key
                            }
                        )
                    ),
                    contains_table_host=bool(paragraph.xpath("./hp:run/hp:tbl", namespaces=NS)),
                    control_kind=control_kind,
                    control_block_label=control_block_label,
                    control_block_key=control_block_key,
                    pagination_directive_action=pagination_directive_action,
                )
            )

            embedded_occurrences, embedded_contexts = _extract_embedded_content_from_paragraph(
                paragraph=paragraph,
                section_index=section_index,
                parent_scope_path=scope_path,
                heading_context=heading_context,
                style_catalog=style_catalog,
                table_counter=table_counter,
            )
            occurrences.extend(embedded_occurrences)
            paragraph_contexts.extend(embedded_contexts)

            next_heading = _extract_heading_context(full_text)
            if next_heading is not None:
                heading_context = next_heading

    return occurrences, paragraph_contexts


def _extract_embedded_content_from_paragraph(
    *,
    paragraph: etree._Element,
    section_index: int,
    parent_scope_path: str,
    heading_context: str | None,
    style_catalog: StyleCatalog,
    table_counter: list[int],
) -> tuple[list[PlaceholderOccurrence], list[ParagraphContext]]:
    occurrences: list[PlaceholderOccurrence] = []
    paragraph_contexts: list[ParagraphContext] = []
    header_counter = 0

    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                table_counter[0] += 1
                table_occurrences, table_contexts = _extract_placeholders_from_table(
                    table_element=child,
                    host_paragraph=paragraph,
                    section_index=section_index,
                    table_index=table_counter[0],
                    heading_context=heading_context,
                    style_catalog=style_catalog,
                    parent_scope_path=parent_scope_path,
                    table_counter=table_counter,
                )
                occurrences.extend(table_occurrences)
                paragraph_contexts.extend(table_contexts)
                continue
            if local_name != "ctrl":
                continue

            for control_name in ("header", "footer"):
                for control_index, control in enumerate(
                    child.xpath(f"./hp:{control_name}", namespaces=NS),
                    start=header_counter,
                ):
                    sub_list = _find_child(control, "subList")
                    if sub_list is None:
                        continue
                    for embedded_paragraph_index, embedded_paragraph in enumerate(
                        sub_list.xpath("./hp:p", namespaces=NS),
                    ):
                        scope_path = (
                            f"section_{section_index:03d}/{control_name}_{control_index:03d}/"
                            f"paragraph_{embedded_paragraph_index:04d}"
                        )
                        paragraph_occurrences, full_text = _extract_placeholders_from_paragraph(
                            paragraph=embedded_paragraph,
                            section_index=section_index,
                            paragraph_index=embedded_paragraph_index,
                            table_context=None,
                            heading_context=heading_context,
                            style_catalog=style_catalog,
                            scope_path_override=scope_path,
                        )
                        occurrences.extend(paragraph_occurrences)
                        control_kind, control_block_label, control_block_key = _parse_block_control_marker(full_text)
                        pagination_directive_action = _parse_pagination_directive(full_text)
                        paragraph_contexts.append(
                            ParagraphContext(
                                section_index=section_index,
                                paragraph_index=embedded_paragraph_index,
                                paragraph_id=embedded_paragraph.get("id"),
                                scope_path=scope_path,
                                container_type="body_paragraph",
                                heading_context=heading_context,
                                table_context=None,
                                full_text=full_text,
                                repeat_root_keys=tuple(
                                    sorted(
                                        {
                                            occurrence.repeat_root_key
                                            for occurrence in paragraph_occurrences
                                            if occurrence.repeat_root_key
                                        }
                                    )
                                ),
                                contains_table_host=bool(
                                    embedded_paragraph.xpath("./hp:run/hp:tbl", namespaces=NS)
                                ),
                                control_kind=control_kind,
                                control_block_label=control_block_label,
                                control_block_key=control_block_key,
                                pagination_directive_action=pagination_directive_action,
                            )
                        )
                        nested_occurrences, nested_contexts = _extract_embedded_content_from_paragraph(
                            paragraph=embedded_paragraph,
                            section_index=section_index,
                            parent_scope_path=scope_path,
                            heading_context=heading_context,
                            style_catalog=style_catalog,
                            table_counter=table_counter,
                        )
                        occurrences.extend(nested_occurrences)
                        paragraph_contexts.extend(nested_contexts)
                header_counter += len(child.xpath(f"./hp:{control_name}", namespaces=NS))

    return occurrences, paragraph_contexts


def _table_position_context(
    *,
    table_element: etree._Element,
    host_paragraph: etree._Element | None,
    style_catalog: StyleCatalog,
) -> dict[str, Any]:
    position = _find_child(table_element, "pos")
    table_size = _find_child(table_element, "sz")
    table_margin = _find_child(table_element, "inMargin")
    host_para_pr_id_ref = host_paragraph.get("paraPrIDRef") if host_paragraph is not None else None
    host_para_align = _para_align_from_style_catalog(style_catalog, host_para_pr_id_ref)
    horz_align = _normalize_horizontal_align(position.get("horzAlign") if position is not None else None)
    treat_as_char = position.get("treatAsChar") == "1" if position is not None else False
    effective_align = horz_align if horz_align in {"center", "right"} else host_para_align

    return {
        "table_width_hwpunit": _int_attr(table_size, "width"),
        "table_height_hwpunit": _int_attr(table_size, "height"),
        "table_border_fill_id_ref": table_element.get("borderFillIDRef"),
        "table_cell_spacing_hwpunit": _int_attr(table_element, "cellSpacing"),
        "table_margin_hwpunit": _edge_attrs_hwpunit(table_margin),
        "treat_as_char": treat_as_char,
        "affect_lspacing": position.get("affectLSpacing") == "1" if position is not None else None,
        "flow_with_text": position.get("flowWithText") == "1" if position is not None else None,
        "allow_overlap": position.get("allowOverlap") == "1" if position is not None else None,
        "hold_anchor_and_so": position.get("holdAnchorAndSO") == "1" if position is not None else None,
        "vert_rel_to": position.get("vertRelTo") if position is not None else None,
        "horz_rel_to": position.get("horzRelTo") if position is not None else None,
        "vert_align": str(position.get("vertAlign") or "TOP").lower() if position is not None else None,
        "horz_align": horz_align if position is not None else None,
        "effective_align": effective_align if treat_as_char else horz_align,
        "vert_offset_hwpunit": _int_attr(position, "vertOffset") if position is not None else None,
        "horz_offset_hwpunit": _int_attr(position, "horzOffset") if position is not None else None,
        "text_wrap": table_element.get("textWrap"),
        "text_flow": table_element.get("textFlow"),
        "host_para_pr_id_ref": host_para_pr_id_ref,
        "host_para_align": host_para_align,
    }


def _para_align_from_style_catalog(style_catalog: StyleCatalog, para_pr_id_ref: str | None) -> str:
    para_pr = style_catalog.para_pr.get(str(para_pr_id_ref or ""))
    align_node = _child_snapshot(para_pr or {}, "align")
    attrs = align_node.get("attrs", {}) if align_node else {}
    return _normalize_horizontal_align(attrs.get("horizontal"))


def _normalize_horizontal_align(value: Any) -> str:
    normalized = str(value or "LEFT").lower()
    if normalized in {"center", "right"}:
        return normalized
    return "left"


def _normalize_vertical_align(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if normalized in {"top", "center", "bottom"}:
        return normalized
    return None


def _edge_attrs_hwpunit(element: etree._Element | None) -> dict[str, int]:
    if element is None:
        return {}
    return {
        edge: _int_attr(element, edge)
        for edge in ("left", "right", "top", "bottom")
        if element.get(edge) not in (None, "")
    }


def _bool_attr(element: etree._Element | None, name: str) -> bool | None:
    if element is None:
        return None
    raw_value = element.get(name)
    if raw_value in (None, ""):
        return None
    return raw_value == "1" or raw_value.lower() == "true"


def _extract_placeholders_from_table(
    *,
    table_element: etree._Element,
    host_paragraph: etree._Element | None,
    section_index: int,
    table_index: int,
    heading_context: str | None,
    style_catalog: StyleCatalog,
    parent_scope_path: str | None = None,
    table_counter: list[int] | None = None,
) -> tuple[list[PlaceholderOccurrence], list[ParagraphContext]]:
    occurrences: list[PlaceholderOccurrence] = []
    paragraph_contexts: list[ParagraphContext] = []
    table_id = table_element.get("id") or f"table_{table_index:03d}"
    table_position_context = _table_position_context(
        table_element=table_element,
        host_paragraph=host_paragraph,
        style_catalog=style_catalog,
    )

    for row_index, row in enumerate(table_element.xpath("./hp:tr", namespaces=NS)):
        for cell_index, cell in enumerate(row.xpath("./hp:tc", namespaces=NS)):
            cell_addr = _find_child(cell, "cellAddr")
            cell_span = _find_child(cell, "cellSpan")
            cell_size = _find_child(cell, "cellSz")
            cell_margin = _find_child(cell, "cellMargin")
            sub_list = _find_child(cell, "subList")
            table_context = TableCellContext(
                table_id=table_id,
                table_index=table_index,
                row=_int_attr(cell_addr, "rowAddr", default=row_index),
                col=_int_attr(cell_addr, "colAddr", default=cell_index),
                row_span=_int_attr(cell_span, "rowSpan", default=1),
                col_span=_int_attr(cell_span, "colSpan", default=1),
                name=cell.get("name"),
                cell_border_fill_id_ref=cell.get("borderFillIDRef"),
                cell_has_margin=_bool_attr(cell, "hasMargin"),
                cell_margin_hwpunit=_edge_attrs_hwpunit(cell_margin),
                cell_text_direction=sub_list.get("textDirection") if sub_list is not None else None,
                cell_line_wrap=sub_list.get("lineWrap") if sub_list is not None else None,
                cell_vertical_align=_normalize_vertical_align(
                    sub_list.get("vertAlign") if sub_list is not None else None
                ),
                width_hwpunit=_int_attr(cell_size, "width"),
                height_hwpunit=_int_attr(cell_size, "height"),
                **table_position_context,
            )
            if sub_list is None:
                continue

            for nested_paragraph_index, paragraph in enumerate(
                sub_list.xpath("./hp:p", namespaces=NS),
            ):
                paragraph_occurrences, full_text = _extract_placeholders_from_paragraph(
                    paragraph=paragraph,
                    section_index=section_index,
                    paragraph_index=nested_paragraph_index,
                    table_context=table_context,
                    heading_context=heading_context,
                    style_catalog=style_catalog,
                    scope_path_override=_table_scope_path(
                        section_index,
                        table_context,
                        nested_paragraph_index,
                        parent_scope_path=parent_scope_path,
                    ),
                )
                occurrences.extend(paragraph_occurrences)
                control_kind, control_block_label, control_block_key = _parse_block_control_marker(full_text)
                pagination_directive_action = _parse_pagination_directive(full_text)
                paragraph_contexts.append(
                    ParagraphContext(
                        section_index=section_index,
                        paragraph_index=nested_paragraph_index,
                        paragraph_id=paragraph.get("id"),
                        scope_path=_table_scope_path(
                            section_index,
                            table_context,
                            nested_paragraph_index,
                            parent_scope_path=parent_scope_path,
                        ),
                        container_type="table_cell",
                        heading_context=heading_context,
                        table_context=table_context,
                        full_text=full_text,
                        repeat_root_keys=tuple(
                            sorted(
                                {
                                    occurrence.repeat_root_key
                                    for occurrence in paragraph_occurrences
                                    if occurrence.repeat_root_key
                                }
                            )
                        ),
                        contains_table_host=bool(paragraph.xpath("./hp:run/hp:tbl", namespaces=NS)),
                        control_kind=control_kind,
                        control_block_label=control_block_label,
                        control_block_key=control_block_key,
                        pagination_directive_action=pagination_directive_action,
                    )
                )
                if table_counter is not None:
                    nested_occurrences, nested_contexts = _extract_embedded_content_from_paragraph(
                        paragraph=paragraph,
                        section_index=section_index,
                        parent_scope_path=_table_scope_path(
                            section_index,
                            table_context,
                            nested_paragraph_index,
                            parent_scope_path=parent_scope_path,
                        ),
                        heading_context=heading_context,
                        style_catalog=style_catalog,
                        table_counter=table_counter,
                    )
                    occurrences.extend(nested_occurrences)
                    paragraph_contexts.extend(nested_contexts)

    return occurrences, paragraph_contexts


def _extract_placeholders_from_paragraph(
    *,
    paragraph: etree._Element,
    section_index: int,
    paragraph_index: int,
    table_context: TableCellContext | None,
    heading_context: str | None,
    style_catalog: StyleCatalog,
    scope_path_override: str | None = None,
) -> tuple[list[PlaceholderOccurrence], str]:
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    style_id_ref = paragraph.get("styleIDRef")
    occurrences: list[PlaceholderOccurrence] = []

    text_fragments = _collect_paragraph_text_fragments(paragraph)
    full_text = "".join(fragment["text"] for fragment in text_fragments)
    scope_path = scope_path_override or (
        _table_scope_path(section_index, table_context, paragraph_index)
        if table_context is not None
        else _body_scope_path(section_index, paragraph_index)
    )
    control_kind, _, _ = _parse_block_control_marker(full_text)
    if control_kind is not None:
        return occurrences, full_text
    if _parse_pagination_directive(full_text) is not None:
        return occurrences, full_text

    for fragment in text_fragments:
        text = fragment["text"]
        if not text or not text.strip():
            continue

        char_pr_id_ref = fragment["char_pr_id_ref"]
        for match_index, match in enumerate(PLACEHOLDER_PATTERN.finditer(text)):
            raw_token = match.group(0)
            raw_label, description = _parse_placeholder_body(match.group("body"))
            if not raw_label:
                continue
            field_ref = _parse_field_reference(raw_label)
            prefix_text, suffix_text = _extract_occurrence_context(
                full_text=full_text,
                absolute_start=fragment["start_offset"] + match.start(),
                absolute_end=fragment["start_offset"] + match.end(),
            )
            paragraph_role, bullet_kind, bullet_text = _classify_paragraph_context(prefix_text)
            occurrence_id = _build_occurrence_id(
                scope_path=scope_path,
                offset=fragment["start_offset"] + match.start(),
                match_index=match_index,
            )
            occurrences.append(
                PlaceholderOccurrence(
                    occurrence_id=occurrence_id,
                    raw_token=raw_token,
                    raw_label=field_ref.raw_label,
                    field_name=field_ref.field_label,
                    description=description,
                    normalized_field_key=field_ref.field_key_base,
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_id=paragraph.get("id"),
                    scope_path=scope_path,
                    container_type="table_cell" if table_context is not None else "body_paragraph",
                    prefix_text=prefix_text,
                    suffix_text=suffix_text,
                    paragraph_role=paragraph_role,
                    bullet_kind=bullet_kind,
                    bullet_text=bullet_text,
                    heading_context=heading_context,
                    repeatable=field_ref.repeatable,
                    repeat_root_label=field_ref.repeat_root_label,
                    repeat_root_key=field_ref.repeat_root_key,
                    repeat_block_id=None,
                    shared_key=field_ref.shared_key,
                    clone_source_paragraph_id=paragraph.get("id"),
                    table_context=table_context,
                    char_pr_id_ref=char_pr_id_ref,
                    para_pr_id_ref=para_pr_id_ref,
                    style_id_ref=style_id_ref,
                    resolved_style=_resolve_placeholder_style(
                        char_pr_id_ref=char_pr_id_ref,
                        para_pr_id_ref=para_pr_id_ref,
                        style_id_ref=style_id_ref,
                        style_catalog=style_catalog,
                    ),
                )
            )

    return occurrences, full_text


def _parse_placeholder_body(body: str) -> tuple[str | None, str | None]:
    normalized_body = " ".join(body.split())
    if not normalized_body:
        return None, None
    if ":" in normalized_body:
        label_part, description_part = normalized_body.split(":", 1)
        label = " ".join(label_part.split())
        description = " ".join(description_part.split()) or None
    else:
        label = normalized_body
        description = None
    if not label:
        return None, None
    return label, description


def _parse_block_control_marker(full_text: str) -> tuple[str | None, str | None, str | None]:
    match = BLOCK_CONTROL_PATTERN.match(full_text.strip())
    if match is None:
        return None, None, None
    block_label = " ".join(match.group("name").split())
    if not block_label:
        return None, None, None
    kind = "start" if match.group("kind") == "#" else "end"
    return kind, block_label, _normalize_identifier(block_label) or "block"


def _parse_pagination_directive(full_text: str) -> PaginationDirectiveAction | None:
    match = PAGINATION_DIRECTIVE_PATTERN.match(full_text.strip())
    if match is None:
        return None
    directive_name = " ".join(match.group("name").split()).lower()
    if directive_name == "page_break_before":
        return "page_break_before"
    return None


def _parse_field_reference(raw_label: str) -> ParsedFieldRef:
    normalized_label = " ".join(raw_label.split())
    shared_key: str | None = None
    if normalized_label.endswith("@shared"):
        normalized_label = normalized_label[: -len("@shared")].rstrip()
        shared_key = normalized_label

    repeat_match = REPEAT_FIELD_PATTERN.match(normalized_label)
    if repeat_match is not None:
        repeat_root_label = " ".join(repeat_match.group("root").split())
        raw_field_name = repeat_match.group("field")
        if raw_field_name is None:
            field_label = repeat_root_label
        else:
            field_label = " ".join(raw_field_name.split(".")[-1].split())
        return ParsedFieldRef(
            raw_label=normalized_label,
            field_label=field_label,
            field_key_base=_normalize_identifier(field_label) or "field",
            repeatable=True,
            repeat_root_label=repeat_root_label,
            repeat_root_key=_normalize_identifier(repeat_root_label) or "repeat_block",
            shared_key=_normalize_identifier(shared_key) if shared_key else None,
        )

    field_label = normalized_label.split(".")[-1]
    return ParsedFieldRef(
        raw_label=normalized_label,
        field_label=field_label,
        field_key_base=_normalize_identifier(field_label) or "field",
        repeatable=False,
        repeat_root_label=None,
        repeat_root_key=None,
        shared_key=_normalize_identifier(shared_key) if shared_key else None,
    )


def _build_repeat_blocks(
    paragraph_contexts: list[ParagraphContext],
    occurrences: list[PlaceholderOccurrence],
) -> list[TemplateRepeatBlockSchema]:
    context_by_scope = {context.scope_path: context for context in paragraph_contexts}
    occurrences_by_scope: dict[str, list[PlaceholderOccurrence]] = {}
    for occurrence in occurrences:
        occurrences_by_scope.setdefault(occurrence.scope_path, []).append(occurrence)

    grouped_contexts: dict[str, list[ParagraphContext]] = {}
    for context in sorted(
        paragraph_contexts,
        key=lambda entry: (
            entry.section_index,
            entry.container_type,
            _parent_scope_path(entry.scope_path),
            entry.paragraph_index,
            entry.scope_path,
        ),
    ):
        grouped_contexts.setdefault(_parent_scope_path(context.scope_path), []).append(context)

    block_chunks: dict[str, dict[str, Any]] = {}
    for contexts in grouped_contexts.values():
        open_blocks: dict[str, tuple[int, ParagraphContext | None]] = {}
        previous_heading: ParagraphContext | None = None
        for index, context in enumerate(contexts):
            if context.control_kind == "start" and context.control_block_key:
                open_blocks[context.control_block_key] = (index, previous_heading)
                continue
            if context.control_kind == "end" and context.control_block_key:
                opened = open_blocks.pop(context.control_block_key, None)
                if opened is None:
                    continue
                start_index, heading_context = opened
                render_contexts = contexts[start_index + 1 : index]
                body_contexts = [
                    candidate
                    for candidate in render_contexts
                    if candidate.control_kind is None
                ]
                if not body_contexts:
                    continue
                scope_root = _repeat_scope_root(body_contexts)
                expanded_body_scope_paths: list[str] = []
                seen_expanded_scope_paths: set[str] = set()
                for render_context in render_contexts:
                    descendant_contexts = [
                        candidate
                        for candidate in paragraph_contexts
                        if candidate.scope_path == render_context.scope_path
                        or candidate.scope_path.startswith(f"{render_context.scope_path}/")
                    ]
                    for descendant in descendant_contexts:
                        if descendant.scope_path in seen_expanded_scope_paths:
                            continue
                        seen_expanded_scope_paths.add(descendant.scope_path)
                        expanded_body_scope_paths.append(descendant.scope_path)
                chunk_key = _repeat_chunk_key(
                    scope_root,
                    context.control_block_key,
                    start_scope_path=contexts[start_index].scope_path,
                    end_scope_path=context.scope_path,
                )
                block_state = block_chunks.setdefault(
                    chunk_key,
                    {
                        "repeat_target": "table_cell" if body_contexts[0].container_type == "table_cell" else "body_paragraph",
                        "payload_key": context.control_block_key,
                        "label": context.control_block_label or context.control_block_key,
                        "scope_root": scope_root,
                        "paragraph_scope_paths": [],
                        "marker_scope_paths": [],
                        "heading_scope_paths": [],
                        "row_scope_paths": [],
                        "cell_scope_paths": [],
                        "row_anchor_scope_paths": [],
                        "heading_context": None,
                        "contexts": [],
                        "anchor_contexts": [],
                        "group_scope_path": _parent_scope_path(contexts[start_index].scope_path),
                        "group_start_index": start_index,
                        "group_end_index": index,
                    },
                )
                block_state["group_start_index"] = min(block_state["group_start_index"], start_index)
                block_state["group_end_index"] = max(block_state["group_end_index"], index)
                block_state["marker_scope_paths"].extend(
                    scope_path
                    for scope_path in (contexts[start_index].scope_path, context.scope_path)
                    if scope_path not in block_state["marker_scope_paths"]
                )
                if heading_context is not None and heading_context.scope_path not in block_state["heading_scope_paths"]:
                    block_state["heading_scope_paths"].append(heading_context.scope_path)
                    block_state["heading_context"] = heading_context.heading_context or heading_context.full_text.strip()
                for scope_path in expanded_body_scope_paths:
                    if scope_path not in block_state["paragraph_scope_paths"]:
                        block_state["paragraph_scope_paths"].append(scope_path)
                        if scope_path in context_by_scope:
                            block_state["contexts"].append(context_by_scope[scope_path])
                for body_context in body_contexts:
                    if body_context.container_type == "table_cell":
                        cell_scope_path = _parent_scope_path(body_context.scope_path)
                        if cell_scope_path not in block_state["cell_scope_paths"]:
                            block_state["cell_scope_paths"].append(cell_scope_path)
                    if body_context.scope_path not in {
                        candidate.scope_path for candidate in block_state["anchor_contexts"]
                    }:
                        block_state["anchor_contexts"].append(body_context)
                continue
            if context.control_kind is None and _extract_heading_context(context.full_text):
                previous_heading = context

    row_grouped_contexts: dict[str, list[ParagraphContext]] = {}
    for context in paragraph_contexts:
        if context.container_type != "table_cell" or context.table_context is None:
            continue
        row_grouped_contexts.setdefault(_table_row_scope_path(context.scope_path, context.table_context), []).append(
            context
        )

    for row_scope_path, contexts in row_grouped_contexts.items():
        sorted_contexts = sorted(
            contexts,
            key=lambda entry: (
                entry.section_index,
                entry.table_context.table_index if entry.table_context else 0,
                entry.table_context.row if entry.table_context else 0,
                entry.table_context.col if entry.table_context else 0,
                entry.paragraph_index,
                entry.scope_path,
            ),
        )
        open_blocks: dict[str, int] = {}
        for index, context in enumerate(sorted_contexts):
            if context.control_kind == "start" and context.control_block_key:
                open_blocks[context.control_block_key] = index
                continue
            if context.control_kind != "end" or not context.control_block_key:
                continue
            opened_index = open_blocks.pop(context.control_block_key, None)
            if opened_index is None:
                continue
            start_context = sorted_contexts[opened_index]
            if _parent_scope_path(start_context.scope_path) == _parent_scope_path(context.scope_path):
                continue
            render_contexts = sorted_contexts[opened_index + 1 : index]
            body_contexts = [
                candidate
                for candidate in render_contexts
                if candidate.control_kind is None
            ]
            if not body_contexts:
                continue
            scope_root = _repeat_scope_root(body_contexts)
            chunk_key = _repeat_chunk_key(
                scope_root,
                context.control_block_key,
                start_scope_path=start_context.scope_path,
                end_scope_path=context.scope_path,
            )
            block_state = block_chunks.setdefault(
                chunk_key,
                {
                    "repeat_target": "table_row",
                    "payload_key": context.control_block_key,
                    "label": context.control_block_label or context.control_block_key,
                    "scope_root": scope_root,
                    "paragraph_scope_paths": [],
                    "marker_scope_paths": [],
                    "heading_scope_paths": [],
                    "row_scope_paths": [row_scope_path],
                    "cell_scope_paths": [],
                    "row_anchor_scope_paths": [],
                    "heading_context": start_context.heading_context,
                    "contexts": [],
                    "anchor_contexts": [],
                    "group_scope_path": row_scope_path,
                    "group_start_index": opened_index,
                    "group_end_index": index,
                },
            )
            block_state["group_start_index"] = min(block_state["group_start_index"], opened_index)
            block_state["group_end_index"] = max(block_state["group_end_index"], index)
            if row_scope_path not in block_state["row_scope_paths"]:
                block_state["row_scope_paths"].append(row_scope_path)
            block_state["marker_scope_paths"].extend(
                scope_path
                for scope_path in (start_context.scope_path, context.scope_path)
                if scope_path not in block_state["marker_scope_paths"]
            )
            for render_context in render_contexts:
                cell_scope_path = _parent_scope_path(render_context.scope_path)
                if cell_scope_path not in block_state["cell_scope_paths"]:
                    block_state["cell_scope_paths"].append(cell_scope_path)
                if render_context.control_kind is None and render_context.scope_path not in {
                    candidate.scope_path for candidate in block_state["anchor_contexts"]
                }:
                    block_state["anchor_contexts"].append(render_context)
                if render_context.scope_path not in block_state["paragraph_scope_paths"]:
                    block_state["paragraph_scope_paths"].append(render_context.scope_path)
                    if render_context.scope_path in context_by_scope:
                        block_state["contexts"].append(context_by_scope[render_context.scope_path])
            for anchor_scope_path in (start_context.scope_path, context.scope_path):
                if anchor_scope_path not in block_state["row_anchor_scope_paths"]:
                    block_state["row_anchor_scope_paths"].append(anchor_scope_path)

    child_chunk_keys_by_parent: dict[str, list[str]] = {}
    for chunk_key, state in block_chunks.items():
        parent_chunk_key = _find_parent_repeat_chunk_key(state, block_chunks, current_chunk_key=chunk_key)
        state["parent_chunk_key"] = parent_chunk_key
        if parent_chunk_key is not None:
            child_chunk_keys_by_parent.setdefault(parent_chunk_key, []).append(chunk_key)

    resolved_block_ids: dict[str, str] = {}
    used_block_ids: set[str] = set()
    for chunk_key in block_chunks:
        _resolve_repeat_chunk_block_id(
            chunk_key,
            block_chunks=block_chunks,
            resolved_block_ids=resolved_block_ids,
            used_block_ids=used_block_ids,
        )

    repeat_blocks: list[TemplateRepeatBlockSchema] = []
    for chunk_key, state in block_chunks.items():
        block_id = resolved_block_ids[chunk_key]
        current_group = [
            context_by_scope[scope_path]
            for scope_path in state["paragraph_scope_paths"]
            if scope_path in context_by_scope
        ]
        anchor_group = state["anchor_contexts"] or current_group
        if not current_group:
            continue
        child_scope_paths = {
            scope_path
            for child_chunk_key in child_chunk_keys_by_parent.get(chunk_key, [])
            for scope_path in block_chunks[child_chunk_key]["paragraph_scope_paths"]
        }
        group_occurrences = [
            occurrence
            for context in current_group
            for occurrence in occurrences_by_scope.get(context.scope_path, [])
            if not _scope_path_within_any(occurrence.scope_path, child_scope_paths)
        ]
        if not group_occurrences and not child_chunk_keys_by_parent.get(chunk_key):
            continue

        item_field_groups: OrderedDict[str, FieldAccumulator] = OrderedDict()
        for occurrence in group_occurrences:
            occurrence.repeatable = True
            occurrence.repeat_root_label = state["label"]
            occurrence.repeat_root_key = block_id
            occurrence.repeat_block_id = block_id
            occurrence.normalized_field_key = occurrence.normalized_field_key or (
                _normalize_identifier(occurrence.field_name) or "field"
            )
            accumulator = item_field_groups.get(occurrence.normalized_field_key)
            if accumulator is None:
                accumulator = FieldAccumulator(
                    key=occurrence.normalized_field_key,
                    label=occurrence.field_name,
                    description=occurrence.description,
                    examples=[],
                    scope_path=_repeat_scope_root(current_group),
                    block_id=block_id,
                    repeatable=True,
                    occurrences=[],
                )
                item_field_groups[occurrence.normalized_field_key] = accumulator
            if accumulator.description is None and occurrence.description is not None:
                accumulator.description = occurrence.description
            if occurrence.description and occurrence.description not in accumulator.examples:
                accumulator.examples.append(occurrence.description)
            accumulator.occurrences.append(occurrence)

        repeat_blocks.append(
            TemplateRepeatBlockSchema(
                block_id=block_id,
                label=state["label"],
                parent_block_id=resolved_block_ids.get(state["parent_chunk_key"]),
                scope_path=f"{_repeat_scope_root(current_group)}/{block_id}",
                item_schema=[
                    TemplateFieldSchema(
                        key=field.key,
                        label=field.label,
                        description=field.description,
                        type="string",
                        required=True,
                        examples=field.examples,
                        occurrence_count=len(field.occurrences),
                    )
                    for field in item_field_groups.values()
                ],
                anchor_occurrence_ids=[occurrence.occurrence_id for occurrence in group_occurrences],
                render_policy={
                    "empty_repeat_body": "remove_block",
                    "empty_heading": "remove_heading",
                    "multiline_mode": "preserve",
                    "repeat_mode": "clone_xml_chunk" if state["repeat_target"] != "table_row" else "clone_table_row",
                },
                start_section_index=min(context.section_index for context in anchor_group),
                start_paragraph_index=min(context.paragraph_index for context in anchor_group),
                end_paragraph_index=max(context.paragraph_index for context in anchor_group),
                repeat_target=state["repeat_target"],
                container_type=anchor_group[0].container_type,
                table_context=anchor_group[0].table_context,
                heading_context=state["heading_context"],
                clone_source_paragraph_ids=[
                    context.paragraph_id or f"paragraph_{context.paragraph_index:04d}"
                    for context in current_group
                ],
                paragraph_scope_paths=state["paragraph_scope_paths"],
                marker_scope_paths=state["marker_scope_paths"],
                heading_scope_paths=state["heading_scope_paths"],
                row_scope_paths=state["row_scope_paths"],
                cell_scope_paths=state["cell_scope_paths"],
                row_anchor_scope_paths=state["row_anchor_scope_paths"],
            )
        )
    return sorted(repeat_blocks, key=lambda block: (block.start_section_index, block.start_paragraph_index, block.block_id))


def _build_pagination_directives(
    paragraph_contexts: list[ParagraphContext],
) -> list[TemplatePaginationDirective]:
    directives: list[TemplatePaginationDirective] = []
    directives_by_target_scope: dict[str, str] = {}
    grouped_contexts: dict[str, list[ParagraphContext]] = {}
    for context in sorted(
        paragraph_contexts,
        key=lambda entry: (
            entry.section_index,
            entry.container_type,
            _parent_scope_path(entry.scope_path),
            entry.paragraph_index,
            entry.scope_path,
        ),
    ):
        grouped_contexts.setdefault(_parent_scope_path(context.scope_path), []).append(context)

    for contexts in grouped_contexts.values():
        for index, context in enumerate(contexts):
            if context.pagination_directive_action != "page_break_before":
                continue
            if context.control_kind is not None:
                raise DocumentReadError(
                    "Pagination directive paragraphs cannot be combined with repeat control markers: "
                    f"{context.scope_path}"
                )
            if _context_is_within_repeat_block(contexts, index=index):
                continue

            target_context = _next_renderable_pagination_target(contexts, start_index=index + 1)
            if target_context is None:
                raise DocumentReadError(
                    "Pagination directive must be followed by a concrete target paragraph in the same section/cell: "
                    f"{context.scope_path}"
                )
            if target_context.control_kind == "start" and target_context.control_block_key:
                repeat_target_context = _next_renderable_repeat_block_target(
                    contexts,
                    start_index=index + 2,
                    block_key=target_context.control_block_key,
                )
                if (
                    repeat_target_context is not None
                    and repeat_target_context.container_type == "body_paragraph"
                    and repeat_target_context.contains_table_host
                ):
                    directive_id = _build_occurrence_id(
                        scope_path=context.scope_path,
                        offset=0,
                        match_index=len(directives),
                    )
                    directives.append(
                        TemplatePaginationDirective(
                            directive_id=directive_id,
                            scope_path=context.scope_path,
                            action="page_break_before",
                            target_kind="table_host_paragraph",
                            repeat_block_id=target_context.control_block_key,
                        )
                    )
                    continue
            if target_context.control_kind is not None:
                raise DocumentReadError(
                    "Pagination directives before repeat control markers are unsupported in v1: "
                    f"{context.scope_path}"
                )
            if target_context.repeat_root_keys:
                continue
            if target_context.scope_path in directives_by_target_scope:
                raise DocumentReadError(
                    "Multiple pagination directives cannot target the same paragraph: "
                    f"{target_context.scope_path}"
                )

            target_kind = (
                "table_host_paragraph"
                if target_context.container_type == "body_paragraph" and target_context.contains_table_host
                else "paragraph"
            )
            directive_id = _build_occurrence_id(
                scope_path=context.scope_path,
                offset=0,
                match_index=len(directives),
            )
            directives.append(
                TemplatePaginationDirective(
                    directive_id=directive_id,
                    scope_path=context.scope_path,
                    action="page_break_before",
                    target_kind=target_kind,
                )
            )
            directives_by_target_scope[target_context.scope_path] = directive_id

    return directives


def _next_renderable_repeat_block_target(
    contexts: list[ParagraphContext],
    *,
    start_index: int,
    block_key: str,
) -> ParagraphContext | None:
    if start_index >= len(contexts):
        return None

    same_block_depth = 0
    for candidate in contexts[start_index:]:
        if candidate.pagination_directive_action is not None:
            raise DocumentReadError(
                "Back-to-back pagination directives are unsupported without a concrete target paragraph."
            )
        if candidate.control_kind == "start":
            if candidate.control_block_key == block_key:
                same_block_depth += 1
            continue
        if candidate.control_kind == "end":
            if candidate.control_block_key == block_key:
                if same_block_depth == 0:
                    return None
                same_block_depth -= 1
            continue
        return candidate
    return None


def _context_is_within_repeat_block(
    contexts: list[ParagraphContext],
    *,
    index: int,
) -> bool:
    open_block_keys: list[str] = []
    for candidate in contexts[:index]:
        if candidate.control_kind == "start" and candidate.control_block_key:
            open_block_keys.append(candidate.control_block_key)
            continue
        if candidate.control_kind != "end" or not candidate.control_block_key:
            continue
        for reverse_index in range(len(open_block_keys) - 1, -1, -1):
            if open_block_keys[reverse_index] != candidate.control_block_key:
                continue
            del open_block_keys[reverse_index]
            break
    return bool(open_block_keys)


def _infer_header_policy(section_roots: list[etree._Element]) -> TemplateHeaderPolicy | None:
    headers = [
        header
        for section_root in section_roots
        for header in section_root.xpath(".//hp:header", namespaces=NS)
    ]
    apply_page_types = [header.get("applyPageType") for header in headers]
    if not apply_page_types:
        return None
    if all(apply_page_type == "ODD" for apply_page_type in apply_page_types):
        return TemplateHeaderPolicy(first_page_only=True)
    if any(_header_has_metadata_table(header) for header in headers):
        return TemplateHeaderPolicy(first_page_only=True)
    return None


def _header_has_metadata_table(header: etree._Element) -> bool:
    for table_element in header.xpath(".//hp:tbl", namespaces=NS):
        table_text = "".join(table_element.xpath(".//hp:t/text()", namespaces=NS))
        if "부서명" in table_text and "작성일자" in table_text:
            return True
    return False


def _infer_page_number_policy(section_roots: list[etree._Element]) -> TemplatePageNumberPolicy | None:
    page_num_nodes = [
        page_num
        for section_root in section_roots
        for page_num in section_root.xpath(".//hp:pageNum", namespaces=NS)
    ]
    if not page_num_nodes:
        return None
    position = _page_number_position_from_hwpx(page_num_nodes[0].get("pos"))
    if position is None:
        return None
    return TemplatePageNumberPolicy(
        min_total_pages=1,
        display_on="all_pages",
        position=position,
    )


def _page_number_position_from_hwpx(raw_position: str | None) -> PageNumberPosition | None:
    if raw_position == "BOTTOM_CENTER":
        return "bottom_center"
    return None


def _next_renderable_pagination_target(
    contexts: list[ParagraphContext],
    *,
    start_index: int,
) -> ParagraphContext | None:
    if start_index >= len(contexts):
        return None
    candidate = contexts[start_index]
    if candidate.control_kind is not None:
        return candidate
    if candidate.pagination_directive_action is not None:
        raise DocumentReadError(
            "Back-to-back pagination directives are unsupported without a concrete target paragraph."
        )
    return candidate


def _repeat_chunk_key(
    scope_root: str,
    block_key: str,
    *,
    start_scope_path: str,
    end_scope_path: str,
) -> str:
    return f"{scope_root}::{block_key}::{start_scope_path}::{end_scope_path}"


def _find_parent_repeat_chunk_key(
    state: dict[str, Any],
    block_chunks: dict[str, dict[str, Any]],
    *,
    current_chunk_key: str,
) -> str | None:
    child_scope_root = state["scope_root"]
    parent_chunk_key: str | None = None
    parent_match_length = -1
    parent_span_length: int | None = None
    current_paragraph_count = len(state["paragraph_scope_paths"])
    child_group_scope_path = state.get("group_scope_path")
    child_group_start_index = state.get("group_start_index")
    child_group_end_index = state.get("group_end_index")
    for candidate_chunk_key, candidate_state in block_chunks.items():
        if candidate_chunk_key == current_chunk_key:
            continue
        candidate_scope_paths = (
            candidate_state["paragraph_scope_paths"]
            + candidate_state["marker_scope_paths"]
            + candidate_state.get("cell_scope_paths", [])
            + candidate_state.get("row_scope_paths", [])
        )
        for candidate_scope_path in candidate_scope_paths:
            same_scope_match = child_scope_root == candidate_scope_path
            descendant_match = child_scope_root.startswith(f"{candidate_scope_path}/")
            if not same_scope_match and not descendant_match:
                continue
            if (
                same_scope_match
                and candidate_state.get("repeat_target") != "table_row"
                and len(candidate_state["paragraph_scope_paths"]) <= current_paragraph_count
            ):
                continue
            if len(candidate_scope_path) > parent_match_length:
                parent_chunk_key = candidate_chunk_key
                parent_match_length = len(candidate_scope_path)
                parent_span_length = None

        if (
            child_group_scope_path is None
            or child_group_start_index is None
            or child_group_end_index is None
            or candidate_state.get("group_scope_path") != child_group_scope_path
        ):
            continue

        candidate_start_index = candidate_state.get("group_start_index")
        candidate_end_index = candidate_state.get("group_end_index")
        if candidate_start_index is None or candidate_end_index is None:
            continue
        if not (
            candidate_start_index <= child_group_start_index
            and child_group_end_index <= candidate_end_index
        ):
            continue
        if (
            candidate_start_index == child_group_start_index
            and candidate_end_index == child_group_end_index
        ):
            continue

        candidate_span = candidate_end_index - candidate_start_index
        if parent_match_length >= 0:
            continue
        if parent_span_length is None or candidate_span < parent_span_length:
            parent_chunk_key = candidate_chunk_key
            parent_span_length = candidate_span
    return parent_chunk_key


def _resolve_repeat_chunk_block_id(
    chunk_key: str,
    *,
    block_chunks: dict[str, dict[str, Any]],
    resolved_block_ids: dict[str, str],
    used_block_ids: set[str],
) -> str:
    existing = resolved_block_ids.get(chunk_key)
    if existing is not None:
        return existing

    state = block_chunks[chunk_key]
    parent_chunk_key = state.get("parent_chunk_key")
    payload_key = state["payload_key"]
    if parent_chunk_key is None:
        candidate = payload_key
    else:
        parent_block_id = _resolve_repeat_chunk_block_id(
            parent_chunk_key,
            block_chunks=block_chunks,
            resolved_block_ids=resolved_block_ids,
            used_block_ids=used_block_ids,
        )
        candidate = f"{parent_block_id}__{payload_key}"

    unique_candidate = candidate
    suffix = 2
    while unique_candidate in used_block_ids:
        unique_candidate = f"{candidate}_{suffix}"
        suffix += 1
    resolved_block_ids[chunk_key] = unique_candidate
    used_block_ids.add(unique_candidate)
    return unique_candidate


def _scope_path_within_any(scope_path: str, parent_scope_paths: set[str]) -> bool:
    return any(scope_path == parent or scope_path.startswith(f"{parent}/") for parent in parent_scope_paths)


def _group_scalar_occurrences(
    occurrences: list[PlaceholderOccurrence],
) -> OrderedDict[str, FieldAccumulator]:
    scalar_occurrences = [occurrence for occurrence in occurrences if not occurrence.repeatable]
    base_key_counts: dict[str, int] = {}
    for occurrence in scalar_occurrences:
        base_key_counts[occurrence.normalized_field_key] = base_key_counts.get(
            occurrence.normalized_field_key,
            0,
        ) + 1

    grouped: OrderedDict[str, FieldAccumulator] = OrderedDict()
    for occurrence in scalar_occurrences:
        if occurrence.shared_key:
            key = occurrence.shared_key
        elif base_key_counts[occurrence.normalized_field_key] == 1:
            key = occurrence.normalized_field_key
        else:
            key = f"{_scope_identifier(occurrence.scope_path)}__{occurrence.normalized_field_key}"
        occurrence.normalized_field_key = key

        accumulator = grouped.get(key)
        if accumulator is None:
            accumulator = FieldAccumulator(
                key=key,
                label=occurrence.field_name,
                description=occurrence.description,
                examples=[],
                scope_path=occurrence.scope_path,
                block_id=None,
                repeatable=False,
                occurrences=[],
            )
            grouped[key] = accumulator
        if accumulator.description is None and occurrence.description is not None:
            accumulator.description = occurrence.description
        if occurrence.description and occurrence.description not in accumulator.examples:
            accumulator.examples.append(occurrence.description)
        accumulator.occurrences.append(occurrence)

    return grouped


def _group_style_fields(
    occurrences: list[PlaceholderOccurrence],
) -> OrderedDict[str, FieldAccumulator]:
    grouped: OrderedDict[str, FieldAccumulator] = OrderedDict()
    for occurrence in occurrences:
        if occurrence.repeatable:
            if occurrence.repeat_block_id is None:
                continue
            key = f"{occurrence.repeat_block_id}.{occurrence.normalized_field_key}"
            label = occurrence.field_name
            scope_path = _parent_scope_path(occurrence.scope_path)
            block_id = occurrence.repeat_block_id
        else:
            key = occurrence.normalized_field_key
            label = occurrence.field_name
            scope_path = occurrence.scope_path
            block_id = None

        accumulator = grouped.get(key)
        if accumulator is None:
            accumulator = FieldAccumulator(
                key=occurrence.normalized_field_key,
                label=label,
                description=occurrence.description,
                examples=[],
                scope_path=scope_path,
                block_id=block_id,
                repeatable=occurrence.repeatable,
                occurrences=[],
            )
            grouped[key] = accumulator
        if accumulator.description is None and occurrence.description is not None:
            accumulator.description = occurrence.description
        if occurrence.description and occurrence.description not in accumulator.examples:
            accumulator.examples.append(occurrence.description)
        accumulator.occurrences.append(occurrence)

    return grouped


def _build_field_style_profile(field: FieldAccumulator) -> TemplateFieldStyleProfile:
    char_pr_id_refs = _unique_values(
        occurrence.char_pr_id_ref for occurrence in field.occurrences if occurrence.char_pr_id_ref
    )
    para_pr_id_refs = _unique_values(
        occurrence.para_pr_id_ref for occurrence in field.occurrences if occurrence.para_pr_id_ref
    )
    style_id_refs = _unique_values(
        occurrence.style_id_ref for occurrence in field.occurrences if occurrence.style_id_ref
    )
    font_faces = _unique_values(
        face
        for occurrence in field.occurrences
        for face in occurrence.resolved_style.font_faces
        if face
    )
    font_size_pt = _unique_values(
        occurrence.resolved_style.font_size_pt
        for occurrence in field.occurrences
        if occurrence.resolved_style.font_size_pt is not None
    )
    spacing = _unique_values(
        occurrence.resolved_style.spacing
        for occurrence in field.occurrences
        if occurrence.resolved_style.spacing is not None
    )
    ratio = _unique_values(
        occurrence.resolved_style.ratio
        for occurrence in field.occurrences
        if occurrence.resolved_style.ratio is not None
    )
    rel_sz = _unique_values(
        occurrence.resolved_style.rel_sz
        for occurrence in field.occurrences
        if occurrence.resolved_style.rel_sz is not None
    )
    text_color = _unique_values(
        occurrence.resolved_style.text_color
        for occurrence in field.occurrences
        if occurrence.resolved_style.text_color
    )
    alignment = _unique_values(
        occurrence.resolved_style.alignment
        for occurrence in field.occurrences
        if occurrence.resolved_style.alignment
    )
    line_spacing_type = _unique_values(
        occurrence.resolved_style.line_spacing_type
        for occurrence in field.occurrences
        if occurrence.resolved_style.line_spacing_type
    )
    line_spacing_value = _unique_values(
        occurrence.resolved_style.line_spacing_value
        for occurrence in field.occurrences
        if occurrence.resolved_style.line_spacing_value is not None
    )
    margin_left_hwpunit = _unique_values(
        occurrence.resolved_style.margin_left_hwpunit
        for occurrence in field.occurrences
        if occurrence.resolved_style.margin_left_hwpunit is not None
    )
    margin_right_hwpunit = _unique_values(
        occurrence.resolved_style.margin_right_hwpunit
        for occurrence in field.occurrences
        if occurrence.resolved_style.margin_right_hwpunit is not None
    )
    indentation_hwpunit = _unique_values(
        occurrence.resolved_style.indentation_hwpunit
        for occurrence in field.occurrences
        if occurrence.resolved_style.indentation_hwpunit is not None
    )
    spacing_before_hwpunit = _unique_values(
        occurrence.resolved_style.spacing_before_hwpunit
        for occurrence in field.occurrences
        if occurrence.resolved_style.spacing_before_hwpunit is not None
    )
    spacing_after_hwpunit = _unique_values(
        occurrence.resolved_style.spacing_after_hwpunit
        for occurrence in field.occurrences
        if occurrence.resolved_style.spacing_after_hwpunit is not None
    )
    border_fill_id_ref = _unique_values(
        occurrence.resolved_style.border_fill_id_ref
        for occurrence in field.occurrences
        if occurrence.resolved_style.border_fill_id_ref
    )
    style_summary = {
        "font_faces": font_faces,
        "font_size_pt": font_size_pt,
        "spacing": spacing,
        "ratio": ratio,
        "rel_sz": rel_sz,
        "text_color": text_color,
        "alignment": alignment,
        "line_spacing_type": line_spacing_type,
        "line_spacing_value": line_spacing_value,
        "margin_left_hwpunit": margin_left_hwpunit,
        "margin_right_hwpunit": margin_right_hwpunit,
        "indentation_hwpunit": indentation_hwpunit,
        "spacing_before_hwpunit": spacing_before_hwpunit,
        "spacing_after_hwpunit": spacing_after_hwpunit,
        "border_fill_id_ref": border_fill_id_ref,
        "container_types": _unique_values(occ.container_type for occ in field.occurrences),
        "paragraph_roles": _unique_values(
            occ.paragraph_role for occ in field.occurrences if occ.paragraph_role
        ),
        "bullet_texts": _unique_values(occ.bullet_text for occ in field.occurrences if occ.bullet_text),
        "heading_contexts": _unique_values(
            occ.heading_context for occ in field.occurrences if occ.heading_context
        ),
    }
    return TemplateFieldStyleProfile(
        key=field.key,
        label=field.label,
        scope_path=field.scope_path,
        block_id=field.block_id,
        repeatable=field.repeatable,
        occurrence_count=len(field.occurrences),
        char_pr_id_refs=char_pr_id_refs,
        para_pr_id_refs=para_pr_id_refs,
        style_id_refs=style_id_refs,
        font_faces=font_faces,
        font_size_pt=font_size_pt,
        spacing=spacing,
        ratio=ratio,
        rel_sz=rel_sz,
        bold=any(occ.resolved_style.bold for occ in field.occurrences),
        italic=any(occ.resolved_style.italic for occ in field.occurrences),
        text_color=text_color,
        alignment=alignment,
        line_spacing_type=line_spacing_type,
        line_spacing_value=line_spacing_value,
        margin_left_hwpunit=margin_left_hwpunit,
        margin_right_hwpunit=margin_right_hwpunit,
        indentation_hwpunit=indentation_hwpunit,
        spacing_before_hwpunit=spacing_before_hwpunit,
        spacing_after_hwpunit=spacing_after_hwpunit,
        border_fill_id_ref=border_fill_id_ref,
        style_summary=style_summary,
        occurrences=field.occurrences,
    )


def _build_occurrence_id(*, scope_path: str, offset: int, match_index: int) -> str:
    return f"{_scope_identifier(scope_path)}__{offset:04d}_{match_index:02d}"


def _body_scope_path(section_index: int, paragraph_index: int) -> str:
    return f"section_{section_index:03d}/paragraph_{paragraph_index:04d}"


def _table_scope_path(
    section_index: int,
    table_context: TableCellContext,
    paragraph_index: int,
    *,
    parent_scope_path: str | None = None,
) -> str:
    prefix = parent_scope_path or f"section_{section_index:03d}"
    return (
        f"{prefix}/table_{table_context.table_index:03d}/"
        f"r{table_context.row:02d}c{table_context.col:02d}/paragraph_{paragraph_index:04d}"
    )


def _table_row_scope_path(scope_path: str, table_context: TableCellContext) -> str:
    cell_scope_path = _parent_scope_path(scope_path)
    row_prefix, _, _ = cell_scope_path.rpartition("/")
    return f"{row_prefix}/row_{table_context.row:02d}"


def _scope_identifier(scope_path: str) -> str:
    return _normalize_identifier(scope_path.replace("/", "__")) or "scope"


def _parent_scope_path(scope_path: str) -> str:
    parent, _, _ = scope_path.rpartition("/")
    return parent or scope_path


def _build_repeat_block_id(
    context: ParagraphContext,
    repeat_root_key: str,
    used_block_ids: set[str],
) -> str:
    candidate = repeat_root_key
    suffix = 1
    while candidate in used_block_ids:
        suffix += 1
        candidate = f"{repeat_root_key}_{suffix}"
    return candidate


def _repeat_block_label(context: ParagraphContext, occurrence: PlaceholderOccurrence) -> str:
    if context.heading_context:
        return context.heading_context
    if occurrence.repeat_root_label:
        return occurrence.repeat_root_label
    return occurrence.field_name


def _repeat_scope_root(contexts: list[ParagraphContext]) -> str:
    if not contexts:
        return ""
    parent_paths = {_parent_scope_path(context.scope_path) for context in contexts}
    if len(parent_paths) == 1:
        return next(iter(parent_paths))
    return f"section_{min(context.section_index for context in contexts):03d}"


def _scope_sort_parent(scope_path: str) -> str:
    return _parent_scope_path(scope_path)


def _extract_heading_context(full_text: str) -> str | None:
    match = HEADING_PREFIX_PATTERN.match(full_text.strip())
    if match is None:
        return None
    return " ".join(match.group("heading").split())


def _resolve_placeholder_style(
    *,
    char_pr_id_ref: str | None,
    para_pr_id_ref: str | None,
    style_id_ref: str | None,
    style_catalog: StyleCatalog,
) -> ResolvedPlaceholderStyle:
    char_snapshot = style_catalog.char_pr.get(char_pr_id_ref) if char_pr_id_ref else None
    para_snapshot = style_catalog.para_pr.get(para_pr_id_ref) if para_pr_id_ref else None
    para_layout = _resolve_paragraph_layout(para_snapshot)
    font_ref = _child_snapshot(char_snapshot, "fontRef") if char_snapshot is not None else None
    font_faces = _resolve_font_faces(font_ref, style_catalog.font_faces_by_lang) if font_ref else []
    font_face = font_faces[0] if font_faces else None

    return ResolvedPlaceholderStyle(
        font_faces=font_faces,
        font_face=font_face,
        font_size_pt=_height_to_pt(char_snapshot.get("attrs", {}).get("height")) if char_snapshot else None,
        spacing=_style_map_value(_child_snapshot(char_snapshot, "spacing")) if char_snapshot else None,
        ratio=_style_map_value(_child_snapshot(char_snapshot, "ratio")) if char_snapshot else None,
        rel_sz=_style_map_value(_child_snapshot(char_snapshot, "relSz")) if char_snapshot else None,
        bold=_child_snapshot(char_snapshot, "bold") is not None if char_snapshot else False,
        italic=_child_snapshot(char_snapshot, "italic") is not None if char_snapshot else False,
        text_color=char_snapshot.get("attrs", {}).get("textColor") if char_snapshot else None,
        alignment=para_layout.get("alignment"),
        line_spacing_type=para_layout.get("line_spacing_type"),
        line_spacing_value=para_layout.get("line_spacing_value"),
        margin_left_hwpunit=para_layout.get("margin_left_hwpunit"),
        margin_right_hwpunit=para_layout.get("margin_right_hwpunit"),
        indentation_hwpunit=para_layout.get("indentation_hwpunit"),
        spacing_before_hwpunit=para_layout.get("spacing_before_hwpunit"),
        spacing_after_hwpunit=para_layout.get("spacing_after_hwpunit"),
        border_fill_id_ref=char_snapshot.get("attrs", {}).get("borderFillIDRef") if char_snapshot else None,
        char_pr_id_ref=char_pr_id_ref,
        para_pr_id_ref=para_pr_id_ref,
        style_id_ref=style_id_ref,
    )


def _resolve_paragraph_layout(para_snapshot: dict[str, Any] | None) -> dict[str, Any]:
    if para_snapshot is None:
        return {}

    align_node = _child_snapshot(para_snapshot, "align")
    branch = _preferred_para_property_branch(para_snapshot)
    margin_node = _child_snapshot(branch, "margin") if branch is not None else _child_snapshot(para_snapshot, "margin")
    line_spacing_node = (
        _child_snapshot(branch, "lineSpacing") if branch is not None else _child_snapshot(para_snapshot, "lineSpacing")
    )
    line_spacing_attrs = line_spacing_node.get("attrs", {}) if line_spacing_node else {}

    return {
        "alignment": _normalize_para_alignment((align_node or {}).get("attrs", {}).get("horizontal")),
        "line_spacing_type": _normalize_line_spacing_type(line_spacing_attrs.get("type")),
        "line_spacing_value": _int_text(line_spacing_attrs.get("value")),
        "margin_left_hwpunit": _unit_child_value(margin_node, "left"),
        "margin_right_hwpunit": _unit_child_value(margin_node, "right"),
        "indentation_hwpunit": _unit_child_value(margin_node, "intent"),
        "spacing_before_hwpunit": _unit_child_value(margin_node, "prev"),
        "spacing_after_hwpunit": _unit_child_value(margin_node, "next"),
    }


def _preferred_para_property_branch(para_snapshot: dict[str, Any]) -> dict[str, Any] | None:
    switch_node = _child_snapshot(para_snapshot, "switch")
    if switch_node is None:
        return None
    for child in switch_node.get("children", []):
        if child.get("tag") == "case":
            return child
    for child in switch_node.get("children", []):
        if child.get("tag") == "default":
            return child
    return None


def _unit_child_value(parent_snapshot: dict[str, Any] | None, child_tag: str) -> int | None:
    child = _child_snapshot(parent_snapshot, child_tag) if parent_snapshot is not None else None
    if child is None:
        return None
    return _int_text(child.get("attrs", {}).get("value"))


def _int_text(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_para_alignment(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if normalized in {"justify", "left", "right", "center", "distribute", "split"}:
        return normalized
    return None


def _normalize_line_spacing_type(value: Any) -> str | None:
    normalized = str(value or "").replace("_", "").replace("-", "").strip().lower()
    if normalized == "percent":
        return "Percent"
    if normalized == "fixed":
        return "Fixed"
    if normalized == "spaceonly":
        return "SpaceOnly"
    if normalized == "minimum":
        return "Minimum"
    return None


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


def _normalize_identifier(value: str) -> str:
    normalized = re.sub(r"[^\w]+", "_", value.strip(), flags=re.UNICODE)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized.lower()


def _collect_paragraph_text_fragments(paragraph: etree._Element) -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    cursor = 0
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        char_pr_id_ref = run.get("charPrIDRef")
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            text = "".join(child.itertext())
            if not text:
                continue
            fragments.append(
                {
                    "text": text,
                    "char_pr_id_ref": char_pr_id_ref,
                    "start_offset": cursor,
                }
            )
            cursor += len(text)
    return fragments


def _extract_occurrence_context(
    *,
    full_text: str,
    absolute_start: int,
    absolute_end: int,
) -> tuple[str, str]:
    return full_text[:absolute_start], full_text[absolute_end:]


def _classify_paragraph_context(prefix_text: str) -> tuple[str | None, str | None, str | None]:
    if not prefix_text.strip():
        return None, None, None
    bullet_match = BULLET_PREFIX_PATTERN.search(prefix_text)
    if bullet_match is None:
        return None, None, None
    bullet_text = bullet_match.group("bullet")
    return "bullet_item", "literal_prefix", bullet_text


def _height_to_pt(raw_height: str | None) -> float | None:
    if raw_height in (None, ""):
        return None
    try:
        return round(int(raw_height) / 100.0, 2)
    except ValueError:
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


def _child_snapshot(snapshot: dict[str, Any], tag: str) -> dict[str, Any] | None:
    for child in snapshot.get("children", []):
        if child.get("tag") == tag:
            return child
    return None


def _serialize_element(element: etree._Element) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tag": etree.QName(element).localname,
        "attrs": _sorted_attrs(element),
    }
    text = " ".join(part.strip() for part in element.itertext() if part.strip())
    if text:
        payload["text"] = text
    children = [_serialize_element(child) for child in element]
    if children:
        payload["children"] = children
    return payload


def _sorted_attrs(element: etree._Element | None) -> dict[str, str]:
    if element is None:
        return {}
    return dict(sorted(element.attrib.items()))


def _find_child(element: etree._Element | None, local_name: str) -> etree._Element | None:
    if element is None:
        return None
    for child in element:
        if etree.QName(child).localname == local_name:
            return child
    return None


def _int_attr(element: etree._Element | None, name: str, *, default: int = 0) -> int:
    if element is None:
        return default
    raw_value = element.get(name)
    if raw_value in (None, ""):
        return default
    try:
        return int(raw_value)
    except ValueError:
        return default


def _unique_values(values: Any) -> list[Any]:
    seen: list[Any] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


def _deterministic_generated_at(source_path: Path) -> str:
    modified_at = datetime.fromtimestamp(source_path.stat().st_mtime, tz=UTC)
    return modified_at.isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
