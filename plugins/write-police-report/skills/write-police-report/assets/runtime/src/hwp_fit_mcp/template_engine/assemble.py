"""Template Engine assembly path for turning payloads into HWPX outputs."""

from __future__ import annotations

import json
import math
import re
import tempfile
import time
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from xml.sax.saxutils import escape as xml_escape
from zipfile import ZipFile

from lxml import etree
from pydantic import ValidationError

from hwp_fit_mcp.document_ids import make_paragraph_id
from hwp_fit_mcp.domain import (
    DocumentIR,
    PageLayout,
    ParagraphIR,
    ParagraphLayout,
    StyleProfile,
    TextRun,
)
from hwp_fit_mcp.domain.models import DEFAULT_CONTAINER_WIDTH_HWPUNIT
from hwp_fit_mcp.editor import (
    TableSpec,
    estimate_table_content_width_hwpunit,
)
from hwp_fit_mcp.editor.hwpx_image import insert_inline_image_in_table_cell_paragraph
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.layout import (
    calculate_line_width_metrics,
    decode_hwpunit_urc,
    make_hwpunit_urc,
    pt_to_hwpunit,
)
from hwp_fit_mcp.layout.hanging_indent_predictor import predict_bullet_hanging_indent_hwpunit
from hwp_fit_mcp.layout_backends.registry import get_layout_backend
from hwp_fit_mcp.rhwp_layer import (
    RhwpRenderContext,
    RhwpSidecarError,
    clear_render_context,
    get_or_create_render_context,
)
from hwp_fit_mcp.template_engine.date_normalizer import (
    normalize_dates_in_text,
    normalize_press_release_dates_in_text,
)
from hwp_fit_mcp.template_engine.features.general_report import (
    normalize_general_report_payload_for_catalog,
)
from hwp_fit_mcp.template_engine.features.major_work import (
    normalize_major_work_item_label_replacements,
)
from hwp_fit_mcp.template_engine.features.press_release import (
    is_press_release_body_dynamic_table_block,
    is_press_release_datetime_field,
)
from hwp_fit_mcp.template_engine.markdown_blocks import (
    MarkdownTableBlock,
    TextBlock,
    parse_mixed_markdown_blocks,
    split_text_block_into_paragraphs,
)
from hwp_fit_mcp.template_engine.models import (
    AssembledDocumentArtifact,
    AssemblyBlock,
    AssemblyOccurrence,
    ImageFieldValue,
    PaginationDirectiveSpec,
    RepeatBlockSpec,
    ScopedFieldRef,
    TemplateAssemblyPlan,
    TemplateRenderOptions,
)
from hwp_fit_mcp.template_engine.render_config import (
    ResolvedTemplateRenderPolicy,
    TemplateRenderingConfig,
    resolve_template_render_policy,
)
from hwp_fit_mcp.template_engine.style_assets import (
    _build_style_catalog,
    _child_snapshot,
    _collect_paragraph_fragments,
    _refresh_style_catalog_in_place,
    _resolve_char_style,
    _resolved_style_to_style_profile,
    _serialize_element,
    _style_map_value,
    _style_profile_from_char_pr_id,
)
from hwp_fit_mcp.template_engine.table_assets import (
    _normalize_dynamic_table_payload,
    _render_dynamic_table_payload,
)
from hwp_fit_mcp.template_engine.xml_utils import (
    FIXED_WIDTH_SPACE,
    _find_ancestor_by_local_name,
    _find_child,
    _int_attr,
    _strip_ancestor_table_host_linesegarrays_for_node,
    _strip_linesegarray,
)
from hwp_fit_mcp.templates import load_template_catalog, load_template_raw_catalog
from hwp_fit_mcp.templates.identity import (
    ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
    GENERAL_REPORT_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    is_template_id,
)
from hwp_fit_mcp.templates.inline_repeat_normalizer import normalize_inline_repeat_markers
from hwp_fit_mcp.templates.models import (
    PlaceholderOccurrence,
    ResolvedPlaceholderStyle,
    TableCellContext,
    TemplateCatalog,
    TemplateFieldStyleProfile,
)

HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
CORE_NS = "http://www.hancom.co.kr/hwpml/2011/core"
HEAD = {"hh": HEAD_NS}
NS = {"hp": PARA_NS}
HEADER_DATE_SPACE = FIXED_WIDTH_SPACE
PRESS_RELEASE_META_HEADER_FONT_FACE = "함초롬돋움"
PRESS_RELEASE_META_HEADER_LABELS = {"보도시점", "온라인방송"}
PRESS_RELEASE_META_HEADER_VALUE_CELL_NAMES = {"보도일시", "배포일시"}
PRESS_RELEASE_META_HEADER_CELL_COUNT = 4
TABLE_ROLE_ATTR = "data-hwp-pretext-table-role"
FIXED_TABLE_LOCKED_VALUE = "1"
FIXED_TITLE_TABLE_ROLE = "title_table"
FIXED_HEADER_TABLE_ROLE = "header_table"
FIXED_HEADER_META_TABLE_ROLE = "header_meta_table"
PRESS_RELEASE_CONTACT_META_CELL_VALUE_KEYS = {
    "책임자대외직명": ("책임자대외직명", "책임자직급"),
    "책임자명": ("책임자명",),
    "책임자전화번호": ("책임자전화번호", "책임자연락처", "연락처"),
    "담당자대외직명": ("담당자대외직명", "담당자직급"),
    "담당자명": ("담당자명",),
    "담당자전화번호": ("담당자전화번호", "담당자연락처", "연락처"),
}
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*(?P<body>.+?)\s*\}\}")
BLOCK_CONTROL_PATTERN = re.compile(r"^\s*\{\{\s*(?P<kind>[#/])\s*(?P<name>.+?)\s*\}\}\s*$")
PAGINATION_DIRECTIVE_PATTERN = re.compile(r"^\s*\{\{\s*!\s*(?P<name>.+?)\s*\}\}\s*$")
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
TemplateAssemblyMode = Literal["legacy_profile", "template_raw"]
LEADING_BULLET_ANCHOR_PATTERN = re.compile(r"^(?P<anchor>\s*(?:>|[◦∙•※▸□○●■▶▷→\-–—])\s*)")
LEADING_FIELD_BULLET_WITHOUT_LABEL_SPACE_PATTERN = re.compile(r"^(\s*[◦∙•])(?=[0-9A-Za-z가-힣])")
LEADING_FIELD_BULLET_ANCHOR_TEXT_PATTERN = re.compile(r"^(?P<anchor>\s*[◦∙•]\s+)(?=[0-9A-Za-z가-힣])")
LEADING_FOOTNOTE_ANCHOR_PATTERN = re.compile(r"^(?P<anchor>\s*(?:\*+|\d+\))\s+)")
LEADING_SPACING_PROTECTED_LABEL_PATTERN = re.compile(r"^(?:\([^()\n]*\)|\[[^\[\]\n]*\])\s*")
OFFICIAL_DOCUMENT_MARGIN_DEFAULTS_HWPUNIT = {
    "left": 5669,
    "right": 5669,
    "top": 2834,
    "bottom": 2834,
    "header": 2834,
    "footer": 2834,
    "gutter": 0,
}


class DocumentPageCountProvider(Protocol):
    """Callable contract for reading the rendered page count of an assembled HWPX."""

    def __call__(self, document_path: Path) -> int | None: ...


@dataclass(slots=True)
class _ParagraphAdjustmentContext:
    """Template-context metadata carried into paragraph post-processing."""

    paragraph: etree._Element
    occurrences: list[AssemblyOccurrence]
    replacements_by_token: dict[str, str]
    prefer_bullet_anchor_prefix: bool = False
    fixed_title_candidate: bool = False


def _is_template_list_block_item_occurrence(occurrence: AssemblyOccurrence) -> bool:
    return (
        occurrence.field_key == "리스트항목"
        and occurrence.container_type == "table_cell"
        and occurrence.table_context is not None
        and occurrence.prefix_text.strip() == "▸"
    )


def _register_paragraph_adjustment_context(
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    *,
    paragraph: etree._Element,
    occurrences: list[AssemblyOccurrence],
    replacements_by_token: dict[str, Any],
    fixed_title_candidate: bool = False,
) -> None:
    adjustment_occurrences = [
        occurrence
        for occurrence in occurrences
        if not _is_template_list_block_item_occurrence(occurrence)
    ]
    if not adjustment_occurrences:
        return
    context = paragraph_adjustment_contexts.get(id(paragraph))
    if context is None:
        context = _ParagraphAdjustmentContext(
            paragraph=paragraph,
            occurrences=[],
            replacements_by_token={},
            prefer_bullet_anchor_prefix=_prefers_bullet_anchor_hanging_indent(paragraph),
            fixed_title_candidate=fixed_title_candidate,
        )
        paragraph_adjustment_contexts[id(paragraph)] = context
    context.prefer_bullet_anchor_prefix = (
        context.prefer_bullet_anchor_prefix
        or _prefers_bullet_anchor_hanging_indent(paragraph)
    )
    context.fixed_title_candidate = context.fixed_title_candidate or fixed_title_candidate
    seen_occurrence_ids = {occurrence.occurrence_id for occurrence in context.occurrences}
    for occurrence in adjustment_occurrences:
        if occurrence.occurrence_id not in seen_occurrence_ids:
            context.occurrences.append(occurrence)
            seen_occurrence_ids.add(occurrence.occurrence_id)
        if occurrence.raw_token in replacements_by_token:
            context.replacements_by_token[occurrence.raw_token] = str(
                replacements_by_token[occurrence.raw_token]
            )


@dataclass(slots=True)
class _PendingMixedBlockReplacement:
    paragraph: etree._Element
    occurrence: AssemblyOccurrence
    value: str | TableSpec
    mixed_blocks: list[TextBlock | MarkdownTableBlock | "_DynamicTableSpecBlock"]


@dataclass(slots=True)
class _DynamicTableSpecBlock:
    table_spec: TableSpec


@dataclass(slots=True)
class _RhwpSpacingAdjustmentTarget:
    section_index: int
    paragraph_index: int
    occurrence_index: int
    protected_prefix_len: int
    current_spacing: int
    target_line_delta: int
    label: str
    text: str
    style_profile: StyleProfile
    runs: list[TextRun]
    paragraph_layout: ParagraphLayout
    container_width_hwpunit: int


@dataclass(slots=True)
class _RhwpSpacingSearchResult:
    status: str
    spacing: int | None = None
    boundary_spacing: int | None = None
    safety_margin: int = 0
    current_line_count: int | None = None
    resulting_line_count: int | None = None
    min_probe_line_count: int | None = None
    candidate_count: int = 0
    elapsed_ms: float = 0.0


@dataclass(slots=True)
class _RhwpSpacingPreparedSearch:
    target: _RhwpSpacingAdjustmentTarget
    current_line_count: int
    desired_line_count: int
    cache_key: str


def assemble_template(
    template_dir: Path | str,
    payload: dict[str, Any] | str | Path,
    output_path: Path | str | None = None,
    render_options: TemplateRenderOptions | None = None,
    render_config: TemplateRenderingConfig | Path | str | None = None,
    page_count_provider: DocumentPageCountProvider | None = None,
    assembly_mode: TemplateAssemblyMode = "legacy_profile",
) -> AssembledDocumentArtifact:
    """Assemble a structured payload into a new HWPX document."""

    template_path = Path(template_dir).expanduser().resolve()
    catalog = _load_catalog_for_assembly(template_path, assembly_mode=assembly_mode)
    plan = _build_assembly_plan(catalog)
    fixed_layout_scalar_only = (
        catalog.manifest.postprocess.get("assembly_policy") == "fixed_layout_scalar_only"
    )
    if fixed_layout_scalar_only and (plan.repeat_blocks or plan.pagination_directives):
        raise ValueError(
            "fixed_layout_scalar_only templates may only contain scalar fields"
        )
    payload_data = _load_payload(payload)
    payload_data = normalize_general_report_payload_for_catalog(payload_data, catalog)
    resolved_render_policy = resolve_template_render_policy(
        template_dir_name=template_path.name,
        template_id=catalog.manifest.template_id,
        render_config=render_config,
        render_options=render_options,
    )
    warnings: list[str] = []
    table_style_source = _resolve_template_table_style_source(
        template_path=template_path,
        catalog=catalog,
        warnings=warnings,
    )

    template_raw_path = template_path / "template_raw.hwpx"
    if not template_raw_path.exists():
        raise FileNotFoundError(f"Template source HWPX not found: {template_raw_path}")

    resolved_output_path = _resolve_output_path(
        template_path=template_path,
        template_id=catalog.manifest.template_id,
        output_path=output_path,
    )
    if fixed_layout_scalar_only:
        return _assemble_fixed_layout_scalar_template(
            catalog=catalog,
            plan=plan,
            payload_data=payload_data,
            template_path=template_path,
            template_raw_path=template_raw_path,
            resolved_output_path=resolved_output_path,
        )

    with ZipFile(template_raw_path) as archive:
        header_root = _read_xml_part(archive, "Contents/header.xml")
        archive_entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        section_names = sorted(
            (
                name
                for name in archive_entries
                if name.startswith("Contents/section") and name.endswith(".xml")
            ),
            key=_section_sort_key,
        )
        if not section_names:
            raise DocumentReadError(f"No section XML parts found in {template_raw_path}")
        section_roots = [normalize_inline_repeat_markers(_read_xml_bytes(archive_entries[name])) for name in section_names]
        style_catalog = _build_style_catalog(header_root)
    id_allocator = _build_id_allocator(section_roots)
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None] = {}
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None] = {}
    centered_para_style_cache: dict[tuple[str | None, str], str | None] = {}
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None] = {}
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext] = {}
    pending_mixed_block_replacements: list[_PendingMixedBlockReplacement] = []
    content_hpf_bytes = archive_entries.get("Contents/content.hpf") or _build_minimal_content_hpf(
        section_names
    )

    child_blocks_by_parent = _group_child_blocks_by_parent(plan.repeat_blocks)
    repeat_pagination_directives_by_block = _group_pagination_directives_by_repeat_block(
        plan.pagination_directives
    )

    assembled_scalar_count = 0
    for field in plan.scalar_fields:
        raw_value = _lookup_scalar_value(payload_data, field)
        if raw_value is None:
            warnings.append(f"'{field.key}'에 넣을 내용을 찾지 못해 해당 자리는 비워 두었습니다.")
            continue
        value = _normalize_scalar_value(
            raw_value,
            field_key=field.key,
            template_id=plan.template_id,
        )
        assembled_scalar_count += 1
        if isinstance(value, ImageFieldValue):
            for occurrence in field.occurrences:
                paragraph = _find_paragraph_for_occurrence(section_roots, occurrence)
                content_hpf_bytes = _replace_token_in_paragraph_with_image(
                    paragraph=paragraph,
                    occurrence=occurrence,
                    image_value=value,
                    archive_entries=archive_entries,
                    content_hpf_bytes=content_hpf_bytes,
                    header_root=header_root,
                    style_catalog=style_catalog,
                    centered_para_style_cache=centered_para_style_cache,
                    id_allocator=id_allocator,
                    warnings=warnings,
                )
            continue
        if isinstance(value, TableSpec):
            for occurrence in field.occurrences:
                paragraph = _find_paragraph_for_occurrence(section_roots, occurrence)
                mixed_blocks = _mixed_blocks_for_value(
                    paragraph,
                    occurrence,
                    value,
                    warnings=warnings,
                )
                if mixed_blocks is None:
                    continue
                pending_mixed_block_replacements.append(
                    _PendingMixedBlockReplacement(
                        paragraph=paragraph,
                        occurrence=occurrence,
                        value=value,
                        mixed_blocks=mixed_blocks,
                    )
                )
            continue
        for occurrence in field.occurrences:
            paragraph = _find_paragraph_for_occurrence(section_roots, occurrence)
            replacement_value = _format_header_date_value_for_rendering(
                value,
                occurrence=occurrence,
            )
            mixed_blocks = _mixed_blocks_for_value(
                paragraph,
                occurrence,
                replacement_value,
                warnings=warnings,
            )
            if mixed_blocks is not None:
                pending_mixed_block_replacements.append(
                    _PendingMixedBlockReplacement(
                        paragraph=paragraph,
                        occurrence=occurrence,
                        value=replacement_value,
                        mixed_blocks=mixed_blocks,
                    )
                )
                continue
            _replace_token_in_paragraph(
                paragraph,
                occurrence.raw_token,
                replacement_value,
                occurrence=occurrence,
                prefix_text=occurrence.prefix_text,
                parenthetical_shrink_enabled=_should_apply_parenthetical_shrink_for_occurrence(occurrence),
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                render_options=resolved_render_policy,
            )
            _register_paragraph_adjustment_context(
                paragraph_adjustment_contexts,
                paragraph=paragraph,
                occurrences=[occurrence],
                replacements_by_token={occurrence.raw_token: value},
                fixed_title_candidate=True,
            )

    rendered_repeat_counts: dict[str, int] = {}
    top_level_blocks = [block for block in plan.repeat_blocks if block.spec.parent_block_id is None]
    for block in sorted(
        top_level_blocks,
        key=lambda entry: (
            entry.spec.start_section_index,
            entry.spec.container_type,
            _table_sort_key(entry.spec.table_context),
            entry.spec.start_paragraph_index,
        ),
        reverse=True,
    ):
        items = _normalize_repeat_items(payload_data, block, warnings)
        rendered_repeat_counts[block.spec.block_id] = len(items)
        _render_repeat_block(
            section_roots,
            block,
            items,
            warnings,
            child_blocks_by_parent=child_blocks_by_parent,
            repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
            rendered_repeat_counts=rendered_repeat_counts,
            id_allocator=id_allocator,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            derived_para_style_cache=derived_para_style_cache,
            centered_para_style_cache=centered_para_style_cache,
            page_break_para_style_cache=page_break_para_style_cache,
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            render_options=resolved_render_policy,
            table_style_source=table_style_source,
            template_id=plan.template_id,
        )

    removed_residual_markers = _remove_residual_repeat_control_markers(
        section_roots,
        plan.repeat_blocks,
    )
    if removed_residual_markers:
        warnings.append(
            f"문서 조립 후 남아 있던 반복 표시 {removed_residual_markers}개를 정리했어요."
        )

    for pending_replacement in sorted(
        pending_mixed_block_replacements,
        key=lambda entry: (
            entry.occurrence.section_index,
            entry.occurrence.paragraph_index,
        ),
        reverse=True,
    ):
        if _replace_token_with_mixed_blocks(
            section_roots=section_roots,
            paragraph=pending_replacement.paragraph,
            occurrence=pending_replacement.occurrence,
            value=pending_replacement.value,
            mixed_blocks=pending_replacement.mixed_blocks,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            render_options=resolved_render_policy,
            table_style_source=table_style_source,
            id_allocator=id_allocator,
        ):
            style_catalog = _build_style_catalog(header_root)

    _apply_footnote_prefix_markers_to_document(
        section_roots=section_roots,
        payload_data=payload_data,
        marker_style=resolved_render_policy.footnote.marker_style,
    )

    layout_backend_name = (render_options or TemplateRenderOptions()).layout_backend
    auto_header_hiding_enabled = False
    if resolved_render_policy.footnote.inline_marker_superscript:
        _apply_inline_footnote_marker_superscript_to_document(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
        )
    if resolved_render_policy.hanging_indent.enabled and layout_backend_name != "rhwp_layer":
        _apply_hanging_indent_adjustments(
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
            include_bullet_prefixes=resolved_render_policy.hanging_indent.include_bullets,
            include_footnote_prefixes=resolved_render_policy.hanging_indent.include_footnotes,
        )
    if resolved_render_policy.spacing.enabled:
        _apply_spacing_line_reduction(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            candidate_paragraph_ids=set(paragraph_adjustment_contexts),
            min_spacing=resolved_render_policy.spacing.min_spacing,
            spacing_step=resolved_render_policy.spacing.step,
            target_line_delta=resolved_render_policy.spacing.target_line_delta,
            layout_backend_name=(render_options or TemplateRenderOptions()).layout_backend,
            warnings=warnings,
        )
    if resolved_render_policy.hanging_indent.enabled:
        _apply_field_bullet_anchor_hanging_indent_to_table_cells(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
        )
    _apply_pagination_directives(
        section_roots=section_roots,
        pagination_directives=[
            directive
            for directive in plan.pagination_directives
            if directive.repeat_block_id is None
        ],
        header_root=header_root,
        style_catalog=style_catalog,
        page_break_para_style_cache=page_break_para_style_cache,
    )
    _remove_static_duplicate_header_controls(
        section_roots=section_roots,
        plan=plan,
        payload_data=payload_data,
    )
    _apply_official_document_page_margin_defaults(section_roots)
    _apply_header_policy(
        section_roots=section_roots,
        header_root=header_root,
        plan=plan,
        include_header_table=(
            render_options.include_header_table
            if render_options is not None
            else True
        ),
        use_estimated_header_hiding=auto_header_hiding_enabled,
    )
    _apply_template_table_effective_alignment(section_roots=section_roots, plan=plan)
    _remove_page_number_controls(section_roots)
    if is_template_id(catalog.manifest.template_id, PRESS_RELEASE_TEMPLATE_ID):
        _apply_press_release_contact_meta_table_values(
            section_roots=section_roots,
            payload_data=payload_data,
        )
        _apply_press_release_meta_header_font(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
        )
        _apply_press_release_meta_header_table_widths(section_roots)
    _lock_fixed_template_tables(
        section_roots=section_roots,
        paragraph_adjustment_contexts=paragraph_adjustment_contexts,
        template_id=plan.template_id,
    )

    _expand_table_cells_for_rendered_paragraph_content(
        section_roots=section_roots,
        style_catalog=style_catalog,
    )
    _refresh_table_dimensions(section_roots)
    _freeze_explicit_nested_tables(section_roots)
    if resolved_render_policy.hanging_indent.enabled:
        _apply_field_bullet_anchor_hanging_indent_to_table_cells(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
        )
    updated_content_hpf = _update_content_hpf_modified_date(content_hpf_bytes)

    _write_assembled_hwpx(
        template_raw_path=template_raw_path,
        resolved_output_path=resolved_output_path,
        section_names=section_names,
        section_roots=section_roots,
        header_root=header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
    )

    rhwp_render_context: RhwpRenderContext | None = None
    rhwp_diagnostics: dict[str, Any] = {}
    if (
        is_template_id(catalog.manifest.template_id, PRESS_RELEASE_TEMPLATE_ID)
        and layout_backend_name == "rhwp_layer"
    ):
        rhwp_render_context = get_or_create_render_context(resolved_output_path)
        title_fit_changed, rhwp_render_context = _apply_press_release_title_autofit(
            source_path=resolved_output_path,
            render_context=rhwp_render_context,
            template_raw_path=template_raw_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            min_spacing=resolved_render_policy.spacing.min_spacing,
            spacing_step=resolved_render_policy.spacing.step,
            warnings=warnings,
        )
        rhwp_diagnostics.update(rhwp_render_context.diagnostics if rhwp_render_context else {})
        if title_fit_changed:
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    if (
        _uses_appendix_title_autofit(catalog.manifest.template_id)
        and layout_backend_name == "rhwp_layer"
    ):
        if rhwp_render_context is None:
            rhwp_render_context = get_or_create_render_context(resolved_output_path)
        appendix_title_fit_changed = _apply_appendix_title_autofit(
            source_path=resolved_output_path,
            render_context=rhwp_render_context,
            template_raw_path=template_raw_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            min_spacing=resolved_render_policy.spacing.min_spacing,
            spacing_step=resolved_render_policy.spacing.step,
            warnings=warnings,
        )
        rhwp_diagnostics.update(rhwp_render_context.diagnostics)
        if appendix_title_fit_changed:
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    if (
        plan.header_policy is not None
        and plan.header_policy.first_page_only
        and auto_header_hiding_enabled
        and layout_backend_name == "rhwp_layer"
        and (
            render_options.include_header_table
            if render_options is not None
            else True
        )
        and _has_header_controls(section_roots)
    ):
        rhwp_render_context = get_or_create_render_context(resolved_output_path)
        if _apply_rhwp_first_page_only_header_hiding(
            section_roots=section_roots,
            render_context=rhwp_render_context,
        ):
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    if resolved_render_policy.hanging_indent.enabled and layout_backend_name == "rhwp_layer":
        rhwp_render_context = get_or_create_render_context(resolved_output_path)
        rhwp_hanging_changed = _apply_rhwp_hanging_indent_adjustments(
            render_context=rhwp_render_context,
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            include_bullet_prefixes=resolved_render_policy.hanging_indent.include_bullets,
            include_footnote_prefixes=resolved_render_policy.hanging_indent.include_footnotes,
            warnings=warnings,
        )
        if rhwp_hanging_changed:
            rhwp_diagnostics.update(rhwp_render_context.diagnostics)
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None
            rhwp_render_context = get_or_create_render_context(resolved_output_path)
            rhwp_hanging_refined = _apply_rhwp_hanging_indent_adjustments(
                render_context=rhwp_render_context,
                section_roots=section_roots,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_para_style_cache=derived_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                include_bullet_prefixes=resolved_render_policy.hanging_indent.include_bullets,
                include_footnote_prefixes=resolved_render_policy.hanging_indent.include_footnotes,
                warnings=warnings,
            )
            if rhwp_hanging_refined:
                rhwp_diagnostics.update(rhwp_render_context.diagnostics)
                _write_assembled_hwpx(
                    template_raw_path=template_raw_path,
                    resolved_output_path=resolved_output_path,
                    section_names=section_names,
                    section_roots=section_roots,
                    header_root=header_root,
                    archive_entries=archive_entries,
                    updated_content_hpf=updated_content_hpf,
                )
                clear_render_context(resolved_output_path)
                rhwp_render_context = None

    if (
        resolved_render_policy.spacing.enabled
        and layout_backend_name == "rhwp_layer"
    ):
        if rhwp_render_context is None:
            rhwp_render_context = get_or_create_render_context(resolved_output_path)
        rhwp_spacing_changed = _apply_rhwp_spacing_line_reduction(
            source_path=resolved_output_path,
            render_context=rhwp_render_context,
            template_raw_path=template_raw_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            candidate_paragraph_ids=set(paragraph_adjustment_contexts),
            min_spacing=resolved_render_policy.spacing.min_spacing,
            spacing_step=resolved_render_policy.spacing.step,
            target_line_delta=resolved_render_policy.spacing.target_line_delta,
            warnings=warnings,
        )
        rhwp_diagnostics.update(rhwp_render_context.diagnostics)
        if rhwp_spacing_changed:
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    if plan.page_number_policy is not None and page_count_provider is not None:
        try:
            total_pages = page_count_provider(resolved_output_path)
        except Exception as exc:
            warnings.append(f"쪽수를 확인하지 못해 쪽번호는 숨겨 두었습니다. {exc}")
        else:
            if total_pages is None:
                warnings.append("쪽수를 확인하지 못해 쪽번호는 숨겨 두었습니다.")
            elif total_pages >= plan.page_number_policy.min_total_pages:
                _apply_page_number_policy(
                    section_roots=section_roots,
                    plan=plan,
                )
                _write_assembled_hwpx(
                    template_raw_path=template_raw_path,
                    resolved_output_path=resolved_output_path,
                    section_names=section_names,
                    section_roots=section_roots,
                    header_root=header_root,
                    archive_entries=archive_entries,
                    updated_content_hpf=updated_content_hpf,
                )

    if (
        plan.header_policy is not None
        and plan.header_policy.first_page_only
        and (render_options.include_header_table if render_options is not None else True)
        and (
            layout_backend_name == "rhwp_layer"
            or (render_options or TemplateRenderOptions()).render_layer_backend == "rhwp_layer"
        )
        and _has_header_controls(section_roots)
    ):
        if rhwp_render_context is None:
            rhwp_render_context = get_or_create_render_context(resolved_output_path)
        if _apply_rhwp_blank_header_overrides_after_first_page(
            section_roots=section_roots,
            render_context=rhwp_render_context,
        ):
            rhwp_diagnostics.update(rhwp_render_context.diagnostics)
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    if (
        resolved_render_policy.hanging_indent.enabled
        and _apply_field_bullet_anchor_hanging_indent_to_table_cells(
            section_roots=section_roots,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
        )
    ):
        _write_assembled_hwpx(
            template_raw_path=template_raw_path,
            resolved_output_path=resolved_output_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
        )
        clear_render_context(resolved_output_path)
        rhwp_render_context = None

    if _expand_table_cells_for_rendered_paragraph_content(
        section_roots=section_roots,
        style_catalog=style_catalog,
    ):
        _write_assembled_hwpx(
            template_raw_path=template_raw_path,
            resolved_output_path=resolved_output_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
        )
        clear_render_context(resolved_output_path)
        rhwp_render_context = None

    if (
        (
            layout_backend_name == "rhwp_layer"
            or (render_options or TemplateRenderOptions()).render_layer_backend == "rhwp_layer"
        )
        and _section_roots_have_body_tables(section_roots)
    ):
        if rhwp_render_context is None:
            rhwp_render_context = get_or_create_render_context(resolved_output_path)
        if _expand_table_cells_for_rhwp_rendered_content(
            section_roots=section_roots,
            render_context=rhwp_render_context,
        ):
            _write_assembled_hwpx(
                template_raw_path=template_raw_path,
                resolved_output_path=resolved_output_path,
                section_names=section_names,
                section_roots=section_roots,
                header_root=header_root,
                archive_entries=archive_entries,
                updated_content_hpf=updated_content_hpf,
            )
            clear_render_context(resolved_output_path)
            rhwp_render_context = None

    document_ir = _build_document_ir(
        document_id=resolved_output_path.stem,
        source_path=resolved_output_path,
        section_roots=section_roots,
        style_catalog=style_catalog,
        warnings=warnings,
    )
    return AssembledDocumentArtifact(
        template_id=catalog.manifest.template_id,
        template_name=catalog.manifest.template_name,
        template_dir=str(template_path),
        output_hwpx_path=str(resolved_output_path),
        assembled_field_count=assembled_scalar_count + sum(rendered_repeat_counts.values()),
        rendered_repeat_counts=rendered_repeat_counts,
        warnings=warnings,
        document_ir=document_ir,
        assembly_plan=plan,
        diagnostics={"rhwp": rhwp_diagnostics} if rhwp_diagnostics else {},
    )


def _assemble_fixed_layout_scalar_template(
    *,
    catalog: TemplateCatalog,
    plan: TemplateAssemblyPlan,
    payload_data: dict[str, Any],
    template_path: Path,
    template_raw_path: Path,
    resolved_output_path: Path,
) -> AssembledDocumentArtifact:
    with ZipFile(template_raw_path) as archive:
        section_names = sorted(
            (
                name
                for name in archive.namelist()
                if name.startswith("Contents/section") and name.endswith(".xml")
            ),
            key=_section_sort_key,
        )
        if not section_names:
            raise DocumentReadError(f"No section XML parts found in {template_raw_path}")
        section_payloads = {name: archive.read(name) for name in section_names}

        for field in plan.scalar_fields:
            raw_value = _lookup_scalar_value(payload_data, field)
            if raw_value is None:
                raise ValueError(
                    f"fixed_layout_scalar_only field is required: {field.key}"
                )
            if not isinstance(raw_value, str):
                raise ValueError(
                    "fixed_layout_scalar_only templates only accept string scalar values"
                )
            escaped_value = xml_escape(raw_value).encode("utf-8")
            for occurrence in field.occurrences:
                section_name = section_names[occurrence.section_index]
                section_payload = section_payloads[section_name]
                matched_token = next(
                    (
                        escaped_candidate
                        for candidate in _replacement_token_candidates(
                            occurrence.raw_token,
                            occurrence=occurrence,
                        )
                        if (
                            escaped_candidate := xml_escape(candidate).encode("utf-8")
                        )
                        in section_payload
                    ),
                    None,
                )
                if matched_token is None:
                    raise DocumentReadError(
                        f"Fixed-layout placeholder not found: {field.key}"
                    )
                section_payloads[section_name] = section_payload.replace(
                    matched_token,
                    escaped_value,
                    1,
                )

        section_roots = [
            _read_xml_bytes(section_payloads[name])
            for name in section_names
        ]
        preview_text = _build_preview_text(section_roots)
        resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(resolved_output_path, "w") as output_archive:
            for info in archive.infolist():
                if info.filename in section_payloads:
                    output_archive.writestr(info, section_payloads[info.filename])
                elif info.filename == "Preview/PrvText.txt":
                    output_archive.writestr(info, preview_text.encode("utf-8"))
                else:
                    output_archive.writestr(info, archive.read(info.filename))

        header_root = _read_xml_part(archive, "Contents/header.xml")
        style_catalog = _build_style_catalog(header_root)

    document_ir = _build_document_ir(
        document_id=resolved_output_path.stem,
        source_path=resolved_output_path,
        section_roots=section_roots,
        style_catalog=style_catalog,
        warnings=[],
    )
    return AssembledDocumentArtifact(
        template_id=catalog.manifest.template_id,
        template_name=catalog.manifest.template_name,
        template_dir=str(template_path),
        output_hwpx_path=str(resolved_output_path),
        assembled_field_count=len(plan.scalar_fields),
        rendered_repeat_counts={},
        warnings=[],
        document_ir=document_ir,
        assembly_plan=plan,
        diagnostics={"assembly_policy": "fixed_layout_scalar_only"},
    )


def _load_catalog_for_assembly(
    template_path: Path,
    *,
    assembly_mode: TemplateAssemblyMode,
) -> TemplateCatalog:
    if assembly_mode == "legacy_profile":
        return load_template_catalog(template_path)
    if assembly_mode == "template_raw":
        return load_template_raw_catalog(template_path)
    raise ValueError(f"Unsupported template assembly mode: {assembly_mode}")


def _write_assembled_hwpx(
    *,
    template_raw_path: Path,
    resolved_output_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
) -> None:
    preview_text = _build_preview_text(section_roots)
    resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(template_raw_path) as archive, ZipFile(resolved_output_path, "w") as output_archive:
        original_names = {info.filename for info in archive.infolist()}
        for info in archive.infolist():
            if info.filename in section_names:
                section_index = section_names.index(info.filename)
                payload_bytes = _serialize_hwpx_xml_root(section_roots[section_index])
                output_archive.writestr(info, payload_bytes)
                continue
            if info.filename == "Contents/header.xml":
                output_archive.writestr(
                    info,
                    _serialize_hwpx_xml_root(header_root),
                )
                continue
            if info.filename == "Preview/PrvText.txt":
                output_archive.writestr(info, preview_text.encode("utf-8"))
                continue
            if info.filename == "Contents/content.hpf" and updated_content_hpf is not None:
                output_archive.writestr(info, updated_content_hpf)
                continue
            output_archive.writestr(info, archive.read(info.filename))
        for filename, payload_bytes in archive_entries.items():
            if filename in original_names:
                continue
            output_archive.writestr(filename, payload_bytes)
        if "Contents/content.hpf" not in original_names and updated_content_hpf is not None:
            output_archive.writestr("Contents/content.hpf", updated_content_hpf)


def _serialize_hwpx_xml_root(root: etree._Element) -> bytes:
    writable_root = deepcopy(root)
    _materialize_fixed_width_spaces(writable_root)
    return etree.tostring(
        writable_root,
        encoding="UTF-8",
        xml_declaration=True,
        standalone=True,
    )


def _materialize_fixed_width_spaces(root: etree._Element) -> None:
    for text_element in root.xpath(".//hp:t", namespaces=NS):
        if HEADER_DATE_SPACE in "".join(text_element.itertext()):
            _materialize_fixed_width_spaces_in_text_element(text_element)


def _materialize_fixed_width_spaces_in_text_element(text_element: etree._Element) -> None:
    original_parts: list[str | etree._Element] = []
    if text_element.text:
        original_parts.append(text_element.text)
    for child in list(text_element):
        child_copy = deepcopy(child)
        child_copy.tail = None
        original_parts.append(child_copy)
        if child.tail:
            original_parts.append(child.tail)
    if not any(isinstance(part, str) and HEADER_DATE_SPACE in part for part in original_parts):
        return

    for child in list(text_element):
        text_element.remove(child)
    text_element.text = None

    previous_child: etree._Element | None = None

    def append_text(text: str) -> None:
        nonlocal previous_child
        if not text:
            return
        if previous_child is None:
            text_element.text = (text_element.text or "") + text
        else:
            previous_child.tail = (previous_child.tail or "") + text

    for part in original_parts:
        if isinstance(part, str):
            segments = part.split(HEADER_DATE_SPACE)
            for index, segment in enumerate(segments):
                append_text(segment)
                if index == len(segments) - 1:
                    continue
                fixed_space = etree.Element(f"{{{PARA_NS}}}fwSpace")
                text_element.append(fixed_space)
                previous_child = fixed_space
            continue
        text_element.append(part)
        previous_child = part


def _apply_header_policy(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    plan: TemplateAssemblyPlan,
    include_header_table: bool = True,
    use_estimated_header_hiding: bool = True,
) -> None:
    if plan.header_policy is None:
        return
    if not include_header_table:
        _remove_header_controls_from_sections(section_roots)
        return
    if not _has_header_controls(section_roots):
        return
    header_table_align = _header_table_alignment_override(plan)
    if header_table_align is not None:
        _align_header_tables(section_roots, horz_align=header_table_align)
    if plan.header_policy.first_page_only and use_estimated_header_hiding:
        _hide_headers_after_explicit_page_breaks(
            section_roots=section_roots,
            header_root=header_root,
        )
        if use_estimated_header_hiding:
            _hide_headers_after_estimated_page_starts(
                section_roots=section_roots,
                header_root=header_root,
                style_catalog=_build_style_catalog(header_root),
            )


def _apply_rhwp_first_page_only_header_hiding(
    *,
    section_roots: list[etree._Element],
    render_context: RhwpRenderContext,
) -> bool:
    page_start_paragraphs = _rhwp_body_page_start_paragraphs(
        section_roots=section_roots,
        render_context=render_context,
        start_page_index=_first_header_suppression_page_index(section_roots),
    )
    changed = _clear_header_hiding_controls(section_roots)
    for section_index, paragraph_index in page_start_paragraphs:
        if section_index < 0 or section_index >= len(section_roots):
            continue
        paragraphs = section_roots[section_index].xpath("./hp:p", namespaces=NS)
        if paragraph_index < 0 or paragraph_index >= len(paragraphs):
            continue
        _ensure_page_hiding_control(
            _page_hiding_anchor_for_page_start(paragraphs, paragraph_index),
            hide_header=True,
        )
        changed = True
    return changed


def _apply_rhwp_blank_header_overrides_after_first_page(
    *,
    section_roots: list[etree._Element],
    render_context: RhwpRenderContext,
) -> bool:
    page_start_paragraphs = _rhwp_body_page_start_paragraphs(
        section_roots=section_roots,
        render_context=render_context,
        start_page_index=_first_header_suppression_page_index(section_roots),
    )
    changed = _clear_blank_header_override_controls(section_roots)
    source_header = _first_nonblank_header_control(section_roots)
    if source_header is None:
        return changed

    next_header_id = _next_section_header_id(section_roots)
    applied_anchors: set[tuple[int, int]] = set()
    for section_index, paragraph_index in page_start_paragraphs:
        if section_index < 0 or section_index >= len(section_roots):
            continue
        paragraphs = section_roots[section_index].xpath("./hp:p", namespaces=NS)
        if paragraph_index < 0 or paragraph_index >= len(paragraphs):
            continue
        anchor = _blank_header_override_anchor_for_page_start(paragraphs, paragraph_index)
        if anchor is None:
            continue
        anchor_index = paragraphs.index(anchor)
        anchor_key = (section_index, anchor_index)
        if anchor_key in applied_anchors:
            continue
        applied_anchors.add(anchor_key)
        _insert_blank_header_override(
            anchor,
            source_header=source_header,
            header_id=next_header_id,
        )
        next_header_id += 1
        changed = True

    if changed:
        render_context.diagnostics["blank_header_override_count"] = len(applied_anchors)
        render_context.diagnostics["header_hiding_strategy"] = "blank_header_override_after_first_page"
    return changed


def _blank_header_override_anchor_for_page_start(
    paragraphs: list[etree._Element],
    paragraph_index: int,
) -> etree._Element | None:
    page_start = paragraphs[paragraph_index]
    object_anchor = _page_hiding_anchor_for_page_start(paragraphs, paragraph_index)
    if object_anchor is not page_start:
        return object_anchor
    for candidate in paragraphs[paragraph_index + 1 :]:
        if _is_visible_top_level_content_paragraph(candidate):
            return candidate
    return None


def _clear_blank_header_override_controls(section_roots: list[etree._Element]) -> bool:
    changed = False
    for section_root in section_roots:
        for control in list(section_root.xpath(".//hp:run/hp:ctrl[hp:header]", namespaces=NS)):
            headers = control.xpath("./hp:header", namespaces=NS)
            if not headers or not _is_blank_header_override(headers[0]):
                continue
            run = control.getparent()
            if run is not None:
                run.remove(control)
                if len(run) == 0 and not run.attrib:
                    paragraph = run.getparent()
                    if paragraph is not None:
                        paragraph.remove(run)
            changed = True
    return changed


def _is_blank_header_override(header: etree._Element) -> bool:
    if header.get("applyPageType") != "BOTH":
        return False
    if header.xpath(".//hp:tbl | .//hp:pic", namespaces=NS):
        return False
    return not "".join(header.xpath(".//hp:t/text()", namespaces=NS)).strip()


def _first_nonblank_header_control(section_roots: list[etree._Element]) -> etree._Element | None:
    for section_root in section_roots:
        for header in section_root.xpath(".//hp:run/hp:ctrl/hp:header", namespaces=NS):
            if _is_blank_header_override(header):
                continue
            return header
    return None


def _next_section_header_id(section_roots: list[etree._Element]) -> int:
    max_id = 0
    for section_root in section_roots:
        for raw_id in section_root.xpath(".//hp:header/@id", namespaces=NS):
            try:
                max_id = max(max_id, int(raw_id))
            except (TypeError, ValueError):
                continue
    return max_id + 1


def _first_header_suppression_page_index(section_roots: list[etree._Element]) -> int:
    """Return the zero-based page index where first-page header suppression begins."""

    header = _first_nonblank_header_control(section_roots)
    apply_page_type = (header.get("applyPageType") if header is not None else "") or "BOTH"
    if apply_page_type.upper() == "ODD":
        return 2
    return 1


def _insert_blank_header_override(
    paragraph: etree._Element,
    *,
    source_header: etree._Element,
    header_id: int,
) -> None:
    run = etree.Element(f"{{{PARA_NS}}}run")
    ctrl = etree.SubElement(run, f"{{{PARA_NS}}}ctrl")
    ctrl.append(_blank_header_like(source_header, header_id=header_id))
    paragraph.insert(0, run)


def _blank_header_like(source_header: etree._Element, *, header_id: int) -> etree._Element:
    blank_header = deepcopy(source_header)
    blank_header.set("id", str(header_id))
    blank_header.set("applyPageType", "BOTH")
    sub_list = _find_child(blank_header, "subList")
    source_sub_list = _find_child(source_header, "subList")
    if sub_list is None:
        sub_list = etree.SubElement(blank_header, f"{{{PARA_NS}}}subList")
    for child in list(sub_list):
        sub_list.remove(child)
    source_paragraph = (
        next(iter(source_sub_list.xpath("./hp:p", namespaces=NS)), None)
        if source_sub_list is not None
        else None
    )
    if source_paragraph is not None:
        paragraph_attrs = dict(source_paragraph.attrib)
    else:
        paragraph_attrs = {
            "id": "0",
            "paraPrIDRef": "0",
            "styleIDRef": "0",
            "pageBreak": "0",
            "columnBreak": "0",
            "merged": "0",
        }
    paragraph_attrs["pageBreak"] = "0"
    paragraph_attrs["columnBreak"] = "0"
    sub_list.append(etree.Element(f"{{{PARA_NS}}}p", attrib=paragraph_attrs))
    return blank_header


def _rhwp_body_page_start_paragraphs(
    *,
    section_roots: list[etree._Element],
    render_context: RhwpRenderContext,
    start_page_index: int = 1,
) -> list[tuple[int, int]]:
    starts: list[tuple[int, int]] = []
    for page in render_context.render.pages[max(1, start_page_index) :]:
        candidates: list[tuple[int, int, float, float]] = []
        for line in page.line_overlays:
            if line.section_index is None or line.paragraph_index is None:
                continue
            resolved_paragraph_index = _resolve_rhwp_line_paragraph_index(
                section_roots=section_roots,
                section_index=int(line.section_index),
                paragraph_index=int(line.paragraph_index),
                text=line.text,
            )
            if resolved_paragraph_index is None:
                continue
            y = _bbox_y(line.bbox)
            if y < 70.0:
                continue
            candidates.append(
                (
                    int(line.section_index),
                    resolved_paragraph_index,
                    y,
                    _bbox_x(line.bbox),
                )
            )
        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[2], item[3], item[0], item[1]))
        first = candidates[0]
        starts.append((first[0], first[1]))
    return starts


def _resolve_rhwp_line_paragraph_index(
    *,
    section_roots: list[etree._Element],
    section_index: int,
    paragraph_index: int,
    text: str,
) -> int | None:
    if section_index < 0 or section_index >= len(section_roots):
        return None
    paragraphs = section_roots[section_index].xpath("./hp:p", namespaces=NS)
    if paragraph_index > 0 and paragraph_index < len(paragraphs):
        return paragraph_index
    normalized_text = text.strip()
    if not normalized_text:
        return None
    for index, paragraph in enumerate(paragraphs):
        if index == 0:
            continue
        paragraph_text = _get_paragraph_descendant_text(paragraph).strip()
        if paragraph_text and normalized_text in paragraph_text:
            return index
    return paragraph_index if 0 < paragraph_index < len(paragraphs) else None


def _get_paragraph_descendant_text(paragraph: etree._Element) -> str:
    return "".join(paragraph.xpath(".//hp:t/text()", namespaces=NS))


def _bbox_y(bbox: Mapping[str, Any]) -> float:
    try:
        return float(bbox.get("y", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _bbox_x(bbox: Mapping[str, Any]) -> float:
    try:
        return float(bbox.get("x", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _clear_header_hiding_controls(section_roots: list[etree._Element]) -> bool:
    changed = False
    for section_root in section_roots:
        for page_hiding in list(section_root.xpath(".//hp:pageHiding[@hideHeader='1']", namespaces=NS)):
            page_hiding.set("hideHeader", "0")
            changed = True
            if _page_hiding_has_visible_flags(page_hiding):
                continue
            ctrl = page_hiding.getparent()
            run = ctrl.getparent() if ctrl is not None else None
            if ctrl is not None:
                ctrl.remove(page_hiding)
            if ctrl is not None and len(ctrl) == 0 and run is not None:
                run.remove(ctrl)
            if run is not None and len(run) == 0 and not run.attrib:
                parent = run.getparent()
                if parent is not None:
                    parent.remove(run)
    return changed


def _page_hiding_has_visible_flags(page_hiding: etree._Element) -> bool:
    return any(
        page_hiding.get(attr) == "1"
        for attr in (
            "hideHeader",
            "hideFooter",
            "hideMasterPage",
            "hideBorder",
            "hideFill",
            "hidePageNum",
        )
    )


def _has_header_controls(section_roots: list[etree._Element]) -> bool:
    return any(section_root.xpath(".//hp:header", namespaces=NS) for section_root in section_roots)


def _align_header_tables(section_roots: list[etree._Element], *, horz_align: str) -> None:
    for section_root in section_roots:
        for table_element in section_root.xpath(".//hp:ctrl/hp:header//hp:tbl", namespaces=NS):
            position = _find_child(table_element, "pos")
            if position is None:
                continue
            position.set("horzAlign", horz_align)
            position.set("horzRelTo", "PARA")
            position.set("horzOffset", "0")


def _header_table_alignment_override(plan: TemplateAssemblyPlan) -> str | None:
    # 주요업무 헤더는 원본 템플릿에서 기준일자를 우측 배치한다.
    if is_template_id(plan.template_id, MAJOR_WORK_TEMPLATE_ID):
        return "RIGHT"
    return "CENTER"


def _iter_template_table_alignment_contexts(
    plan: TemplateAssemblyPlan,
) -> Iterator[tuple[int, TableCellContext]]:
    for field in plan.scalar_fields:
        for occurrence in field.occurrences:
            if occurrence.table_context is not None:
                yield occurrence.section_index, occurrence.table_context
    for block in plan.repeat_blocks:
        if block.spec.table_context is not None:
            yield block.spec.start_section_index, block.spec.table_context


def _template_effective_horz_align(table_context: TableCellContext) -> str | None:
    effective_align = (table_context.effective_align or "").lower()
    if effective_align == "center":
        return "CENTER"
    if effective_align == "right":
        return "RIGHT"
    return None


def _apply_template_table_effective_alignment(
    *,
    section_roots: list[etree._Element],
    plan: TemplateAssemblyPlan,
) -> None:
    aligned_tables: set[tuple[int, int]] = set()
    for section_index, table_context in _iter_template_table_alignment_contexts(plan):
        horz_align = _template_effective_horz_align(table_context)
        if horz_align is None:
            continue
        table_key = (section_index, table_context.table_index)
        if table_key in aligned_tables:
            continue
        table_element = _find_table_element_by_id(
            section_roots[section_index],
            table_context.table_id,
        )
        if table_element is None:
            try:
                table_element = _find_table_element(
                    section_roots[section_index],
                    table_context.table_index,
                )
            except DocumentReadError:
                continue
        position = _find_child(table_element, "pos")
        if position is None:
            continue
        position.set("horzAlign", horz_align)
        position.set("horzOffset", "0")
        aligned_tables.add(table_key)


def _apply_press_release_meta_header_font(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> None:
    for section_root in section_roots:
        for table_cell in section_root.xpath(".//hp:tc", namespaces=NS):
            if not _is_press_release_meta_header_cell(table_cell):
                continue
            for paragraph in table_cell.xpath("./hp:subList/hp:p", namespaces=NS):
                if _apply_font_face_override_to_paragraph(
                    paragraph=paragraph,
                    font_face=PRESS_RELEASE_META_HEADER_FONT_FACE,
                    header_root=header_root,
                    style_catalog=style_catalog,
                    derived_style_cache=derived_style_cache,
                ):
                    _strip_linesegarray(paragraph)
                    _strip_ancestor_table_host_linesegarrays_for_node(paragraph)


def _is_press_release_meta_header_cell(table_cell: etree._Element) -> bool:
    cell_name = str(table_cell.get("name") or "")
    if cell_name in PRESS_RELEASE_META_HEADER_VALUE_CELL_NAMES:
        return True
    cell_text = "".join(table_cell.xpath(".//hp:t/text()", namespaces=NS))
    normalized_text = re.sub(r"[^0-9A-Za-z가-힣]", "", cell_text)
    return normalized_text in PRESS_RELEASE_META_HEADER_LABELS


def _apply_press_release_meta_header_table_widths(section_roots: list[etree._Element]) -> bool:
    changed = False
    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            if not _is_press_release_meta_header_table(table):
                continue
            if table.get("noAdjust") != "1":
                table.set("noAdjust", "1")
                changed = True
            cells = table.xpath("./hp:tr[1]/hp:tc", namespaces=NS)
            column_widths_hwpunit = _press_release_meta_header_column_widths(cells)
            table_size = _find_child(table, "sz")
            if table_size is not None and column_widths_hwpunit:
                target_table_width_hwpunit = sum(column_widths_hwpunit)
                if table_size.get("width") != str(target_table_width_hwpunit):
                    table_size.set("width", str(target_table_width_hwpunit))
                    changed = True
    return changed


def _press_release_meta_header_column_widths(cells: list[etree._Element]) -> list[int]:
    widths: list[int] = []
    for cell in cells:
        cell_size = _find_child(cell, "cellSz")
        width_hwpunit = _int_attr(cell_size, "width", default=0)
        if width_hwpunit <= 0:
            return []
        widths.append(width_hwpunit)
    return widths


def _apply_press_release_contact_meta_table_values(
    *,
    section_roots: list[etree._Element],
    payload_data: dict[str, Any],
) -> bool:
    changed = False
    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            if not _is_press_release_fixed_meta_table(table):
                continue
            for cell in table.xpath("./hp:tr/hp:tc", namespaces=NS):
                value = _press_release_contact_meta_cell_value(
                    cell.get("name") or "",
                    payload_data,
                )
                if value is None:
                    continue
                paragraph = next(iter(cell.xpath("./hp:subList/hp:p", namespaces=NS)), None)
                if paragraph is None:
                    continue
                if _overwrite_or_create_paragraph_text(paragraph, value):
                    changed = True
    return changed


def _press_release_contact_meta_cell_value(
    cell_name: str,
    payload_data: dict[str, Any],
) -> str | None:
    normalized_cell_name = _normalize_identifier(cell_name)
    payload_keys: tuple[str, ...] = ()
    for template_cell_name, candidate_payload_keys in PRESS_RELEASE_CONTACT_META_CELL_VALUE_KEYS.items():
        if _normalize_identifier(template_cell_name) == normalized_cell_name:
            payload_keys = candidate_payload_keys
            break
    for payload_key in payload_keys:
        raw_value = _lookup_payload_value(payload_data, payload_key, payload_key)
        if raw_value is None or isinstance(raw_value, ImageFieldValue | TableSpec):
            continue
        text = str(raw_value).strip()
        if text:
            return text
    return None


def _overwrite_or_create_paragraph_text(
    paragraph: etree._Element,
    replacement_text: str,
) -> bool:
    if _overwrite_paragraph_text(paragraph, replacement_text):
        return True
    run = next(
        iter(paragraph.xpath("./hp:run[not(hp:tbl) and not(hp:ctrl)]", namespaces=NS)),
        None,
    )
    if run is None:
        run = etree.Element(f"{{{PARA_NS}}}run")
        linesegarray = _find_child(paragraph, "linesegarray")
        if linesegarray is not None:
            paragraph.insert(paragraph.index(linesegarray), run)
        else:
            paragraph.append(run)
    text_node = etree.Element(f"{{{PARA_NS}}}t")
    text_node.text = replacement_text
    run.insert(0, text_node)
    _strip_linesegarray(paragraph)
    _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
    return True


def _is_press_release_meta_header_table(table: etree._Element) -> bool:
    rows = table.xpath("./hp:tr", namespaces=NS)
    if not rows:
        return False
    cells = rows[0].xpath("./hp:tc", namespaces=NS)
    if len(cells) != PRESS_RELEASE_META_HEADER_CELL_COUNT:
        return False
    first_label = _normalized_table_cell_text(cells[0])
    second_label = _normalized_table_cell_text(cells[2])
    if first_label != "보도시점" or second_label != "온라인방송":
        return False
    first_value_name = str(cells[1].get("name") or "")
    second_value_name = str(cells[3].get("name") or "")
    if first_value_name or second_value_name:
        return first_value_name == "보도일시" and second_value_name == "배포일시"
    return True


def _normalized_table_cell_text(table_cell: etree._Element) -> str:
    cell_text = "".join(table_cell.xpath("./hp:subList/hp:p/hp:run/hp:t/text()", namespaces=NS))
    return re.sub(r"[^0-9A-Za-z가-힣]", "", cell_text)


def _apply_font_face_override_to_paragraph(
    *,
    paragraph: etree._Element,
    font_face: str,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> bool:
    font_ids_by_role = _ensure_font_face_ids_by_role(
        header_root=header_root,
        style_catalog=style_catalog,
        font_face=font_face,
    )
    if not font_ids_by_role:
        return False

    changed = False
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        if not run.xpath("./hp:t", namespaces=NS):
            continue
        base_char_pr_id_ref = run.get("charPrIDRef")
        resolved_char_pr_id_ref = _resolve_char_pr_id_with_font_face_override(
            base_char_pr_id_ref=base_char_pr_id_ref,
            font_face=font_face,
            font_ids_by_role=font_ids_by_role,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
        )
        if resolved_char_pr_id_ref is None or resolved_char_pr_id_ref == base_char_pr_id_ref:
            continue
        run.set("charPrIDRef", resolved_char_pr_id_ref)
        changed = True
    return changed


def _ensure_font_face_ids_by_role(
    *,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    font_face: str,
) -> dict[str, str]:
    return {
        role: _ensure_font_face_id(
            header_root=header_root,
            style_catalog=style_catalog,
            language=FONT_ROLE_TO_LANG[role],
            font_face=font_face,
        )
        for role in FONT_ROLE_ORDER
    }


def _ensure_font_face_id(
    *,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    language: str,
    font_face: str,
) -> str:
    language_key = language.lower()
    language_map = style_catalog.setdefault("font_faces_by_lang", {}).setdefault(language_key, {})
    for font_id, face in language_map.items():
        if face == font_face:
            return font_id

    fontface = _find_fontface_element(header_root, language)
    if fontface is None:
        fontfaces = _find_child(header_root, "fontfaces")
        if fontfaces is None:
            fontfaces = etree.Element(f"{{{HEAD_NS}}}fontfaces")
            header_root.insert(0, fontfaces)
        fontface = etree.Element(f"{{{HEAD_NS}}}fontface")
        fontface.set("lang", language)
        fontface.set("fontCnt", "0")
        fontfaces.append(fontface)

    existing_ids = [
        _safe_int(font.get("id"), default=-1)
        for font in fontface
        if etree.QName(font).localname == "font"
    ]
    font_id = str(max(existing_ids, default=-1) + 1)
    font = etree.Element(f"{{{HEAD_NS}}}font")
    font.set("id", font_id)
    font.set("face", font_face)
    font.set("type", "TTF")
    font.set("isEmbedded", "0")
    fontface.append(font)
    fontface.set("fontCnt", str(len([child for child in fontface if etree.QName(child).localname == "font"])))
    language_map[font_id] = font_face
    return font_id


def _find_fontface_element(header_root: etree._Element, language: str) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != "fontface":
            continue
        if element.get("lang", "").lower() == language.lower():
            return element
    return None


def _resolve_char_pr_id_with_font_face_override(
    *,
    base_char_pr_id_ref: str | None,
    font_face: str,
    font_ids_by_role: dict[str, str],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> str | None:
    base_snapshot = style_catalog["char_pr"].get(base_char_pr_id_ref) if base_char_pr_id_ref else None
    base_font_ref = _child_snapshot(base_snapshot, "fontRef") if base_snapshot else None
    if base_font_ref is not None and all(
        base_font_ref.get("attrs", {}).get(role) == font_ids_by_role[role]
        for role in FONT_ROLE_ORDER
    ):
        return base_char_pr_id_ref

    cache_key = ("font_face", base_char_pr_id_ref, font_face)
    if cache_key in derived_style_cache:
        return derived_style_cache[cache_key]
    if base_char_pr_id_ref is None:
        derived_style_cache[cache_key] = None
        return None

    base_char_pr = _find_char_pr_element(header_root, base_char_pr_id_ref)
    if base_char_pr is None:
        derived_style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref

    derived_char_pr = deepcopy(base_char_pr)
    derived_char_pr_id = str(style_catalog["next_char_pr_id"])
    style_catalog["next_char_pr_id"] += 1
    derived_char_pr.set("id", derived_char_pr_id)

    font_ref = _find_child(derived_char_pr, "fontRef")
    if font_ref is None:
        font_ref = etree.Element(f"{{{HEAD_NS}}}fontRef")
        _insert_char_pr_child_in_order(derived_char_pr, font_ref)
    for role in FONT_ROLE_ORDER:
        font_ref.set(role, font_ids_by_role[role])

    parent = base_char_pr.getparent()
    if parent is None:
        derived_style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref
    parent.append(derived_char_pr)
    _increment_item_count(parent)
    style_catalog["char_pr"][derived_char_pr_id] = _serialize_element(derived_char_pr)
    derived_style_cache[cache_key] = derived_char_pr_id
    return derived_char_pr_id


def _find_table_element_by_id(section_root: etree._Element, table_id: str) -> etree._Element | None:
    matches = section_root.xpath(".//hp:tbl[@id=$table_id]", namespaces=NS, table_id=table_id)
    return matches[0] if matches else None


def _hide_headers_after_explicit_page_breaks(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
) -> None:
    for section_root in section_roots:
        paragraphs = section_root.xpath("./hp:p", namespaces=NS)
        for index, paragraph in enumerate(paragraphs):
            if not _paragraph_has_page_break_before(
                paragraph=paragraph,
                header_root=header_root,
            ):
                continue
            _ensure_page_hiding_control(
                _page_hiding_anchor_for_page_start(paragraphs, index),
                hide_header=True,
            )


def _hide_headers_after_estimated_page_starts(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> None:
    """Place page-hiding controls on locally predicted later-page starts.

    This keeps the table in HWPX header controls while covering pages that are
    created by natural flow rather than explicit page-break directives.
    """

    for section_root in section_roots:
        page_layout = _page_layout_from_section(section_root)
        usable_height_hwpunit = _usable_page_height_for_header_hiding_hwpunit(page_layout)
        if usable_height_hwpunit <= 0:
            continue
        container_width_hwpunit = _section_container_width_hwpunit(page_layout)
        current_height_hwpunit = 0
        hide_header_from_here = False
        for paragraph in section_root.xpath("./hp:p", namespaces=NS):
            if _paragraph_has_page_break_before(paragraph=paragraph, header_root=header_root):
                current_height_hwpunit = 0
                hide_header_from_here = True
            estimated_height_hwpunit = _estimate_header_hiding_paragraph_height_hwpunit(
                paragraph=paragraph,
                style_catalog=style_catalog,
                container_width_hwpunit=container_width_hwpunit,
            )
            if (
                not hide_header_from_here
                and
                current_height_hwpunit > 0
                and estimated_height_hwpunit > 0
                and current_height_hwpunit + estimated_height_hwpunit > usable_height_hwpunit
            ):
                current_height_hwpunit = 0
                hide_header_from_here = True
            if hide_header_from_here and estimated_height_hwpunit > 0:
                _ensure_page_hiding_control(paragraph, hide_header=True)
            current_height_hwpunit += estimated_height_hwpunit


def _usable_page_height_for_header_hiding_hwpunit(page_layout: PageLayout | None) -> int:
    if page_layout is None:
        return 0
    return max(
        int(page_layout.paper_height_hwpunit)
        - int(page_layout.top_margin_hwpunit)
        - int(page_layout.bottom_margin_hwpunit)
        - int(page_layout.header_length_hwpunit)
        - int(page_layout.footer_length_hwpunit),
        0,
    )


def _estimate_header_hiding_paragraph_height_hwpunit(
    *,
    paragraph: etree._Element,
    style_catalog: dict[str, Any],
    container_width_hwpunit: int,
) -> int:
    table_height_hwpunit = _top_level_table_height_hwpunit(paragraph)
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    margin_top_hwpunit, margin_bottom_hwpunit, line_spacing_type, line_spacing_value = (
        _header_hiding_para_metrics(style_catalog=style_catalog, para_pr_id_ref=para_pr_id_ref)
    )
    if table_height_hwpunit > 0:
        return table_height_hwpunit + margin_top_hwpunit + margin_bottom_hwpunit
    text = _get_direct_paragraph_text(paragraph)
    if not text.strip():
        return 0
    style_profile = _header_hiding_style_profile(
        paragraph=paragraph,
        style_catalog=style_catalog,
    )
    paragraph_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=para_pr_id_ref,
    )
    prediction = get_layout_backend("heuristic").measure_paragraph(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=_paragraph_container_width_hwpunit(
            paragraph=paragraph,
            fallback_container_width_hwpunit=container_width_hwpunit,
        ),
        paragraph_layout=paragraph_layout,
    )
    line_height_hwpunit = _line_height_for_header_hiding_hwpunit(
        font_size_pt=style_profile.size_pt,
        line_spacing_type=line_spacing_type,
        line_spacing_value=line_spacing_value,
    )
    return (
        prediction.predicted_line_count * line_height_hwpunit
        + margin_top_hwpunit
        + margin_bottom_hwpunit
    )


def _top_level_table_height_hwpunit(paragraph: etree._Element) -> int:
    heights: list[int] = []
    for table_size in paragraph.xpath("./hp:run/hp:tbl/hp:sz", namespaces=NS):
        heights.append(_int_attr(table_size, "height"))
    return sum(height for height in heights if height > 0)


def _header_hiding_para_metrics(
    *,
    style_catalog: dict[str, Any],
    para_pr_id_ref: str | None,
) -> tuple[int, int, str, int]:
    snapshot = style_catalog.get("para_pr", {}).get(para_pr_id_ref or "")
    if snapshot is None:
        return 0, 0, "PERCENT", 160
    branch_name, margin_snapshot = _paragraph_margin_branch_snapshot(snapshot)
    line_spacing_snapshot = _child_snapshot(snapshot, "lineSpacing")
    return (
        _margin_value(margin_snapshot, "prev", branch_name=branch_name),
        _margin_value(margin_snapshot, "next", branch_name=branch_name),
        (line_spacing_snapshot or {}).get("attrs", {}).get("type", "PERCENT"),
        _safe_int((line_spacing_snapshot or {}).get("attrs", {}).get("value"), default=160),
    )


def _header_hiding_style_profile(
    *,
    paragraph: etree._Element,
    style_catalog: dict[str, Any],
) -> StyleProfile:
    fallback = StyleProfile()
    styles: list[StyleProfile] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        styles.append(
            _style_profile_from_char_pr_id(
                style_catalog=style_catalog,
                char_pr_id_ref=run.get("charPrIDRef"),
                fallback_style_profile=fallback,
            )
        )
    if not styles:
        return fallback
    return max(styles, key=lambda style: style.size_pt)


def _line_height_for_header_hiding_hwpunit(
    *,
    font_size_pt: float,
    line_spacing_type: str,
    line_spacing_value: int,
) -> int:
    if line_spacing_type == "PERCENT":
        return pt_to_hwpunit(font_size_pt * line_spacing_value / 100.0)
    if line_spacing_type == "FIXED":
        return max(line_spacing_value, pt_to_hwpunit(font_size_pt))
    return pt_to_hwpunit(font_size_pt * 1.6)


def _safe_int(value: object, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _paragraph_has_page_break_before(
    *,
    paragraph: etree._Element,
    header_root: etree._Element,
) -> bool:
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    if para_pr_id_ref is None:
        return False
    para_pr = _find_para_pr_element(header_root, para_pr_id_ref)
    if para_pr is None:
        return False
    return _para_pr_page_break_before(para_pr)


def _ensure_page_hiding_control(paragraph: etree._Element, *, hide_header: bool) -> None:
    target_parent = _page_hiding_parent(paragraph)
    for page_hiding in target_parent.xpath("./hp:run/hp:ctrl/hp:pageHiding", namespaces=NS):
        page_hiding.set("hideHeader", "1" if hide_header else "0")
        page_hiding.set("hideFooter", page_hiding.get("hideFooter", "0"))
        page_hiding.set("hideMasterPage", page_hiding.get("hideMasterPage", "0"))
        page_hiding.set("hideBorder", page_hiding.get("hideBorder", "0"))
        page_hiding.set("hideFill", page_hiding.get("hideFill", "0"))
        page_hiding.set("hidePageNum", page_hiding.get("hidePageNum", "0"))
        return

    run = _first_content_run(target_parent)
    if run is None:
        run = etree.Element(f"{{{PARA_NS}}}run")
        char_pr_id_ref = _first_run_char_pr_id_ref(target_parent)
        if char_pr_id_ref is not None:
            run.set("charPrIDRef", char_pr_id_ref)
        target_parent.insert(0, run)
    ctrl = etree.Element(f"{{{PARA_NS}}}ctrl")
    page_hiding = etree.SubElement(ctrl, f"{{{PARA_NS}}}pageHiding")
    page_hiding.set("hideHeader", "1" if hide_header else "0")
    page_hiding.set("hideFooter", "0")
    page_hiding.set("hideMasterPage", "0")
    page_hiding.set("hideBorder", "0")
    page_hiding.set("hideFill", "0")
    page_hiding.set("hidePageNum", "0")
    run.append(ctrl)


def _first_content_run(paragraph: etree._Element) -> etree._Element | None:
    return next(iter(paragraph.xpath("./hp:run[hp:t or hp:tbl or hp:pic]", namespaces=NS)), None)


def _page_hiding_parent(paragraph: etree._Element) -> etree._Element:
    return paragraph


def _page_hiding_anchor_for_page_start(
    paragraphs: list[etree._Element],
    paragraph_index: int,
) -> etree._Element:
    paragraph = paragraphs[paragraph_index]
    if not _is_object_only_table_host_paragraph(paragraph):
        return paragraph
    for candidate in paragraphs[paragraph_index + 1 :]:
        if _is_visible_top_level_content_paragraph(candidate):
            return candidate
    return paragraph


def _is_visible_top_level_content_paragraph(paragraph: etree._Element) -> bool:
    if paragraph.xpath("./hp:run/hp:tbl | ./hp:run/hp:pic", namespaces=NS):
        return True
    return bool(_get_direct_paragraph_text(paragraph).strip())


def _remove_header_controls_from_sections(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        for section_paragraph in section_root.xpath("./hp:p[.//hp:secPr]", namespaces=NS):
            _remove_header_controls(section_paragraph)


def _materialize_headers_as_first_page_content(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        _materialize_section_header_as_first_page_content(section_root)


def _materialize_section_header_as_first_page_content(section_root: etree._Element) -> None:
    section_paragraph = next(
        (
            paragraph
            for paragraph in section_root.xpath("./hp:p", namespaces=NS)
            if paragraph.xpath(".//hp:secPr", namespaces=NS)
        ),
        None,
    )
    if section_paragraph is None:
        return

    header = next(iter(section_paragraph.xpath(".//hp:ctrl/hp:header", namespaces=NS)), None)
    if header is None:
        return

    sub_list = _find_child(header, "subList")
    if sub_list is None:
        _remove_header_controls(section_paragraph)
        return

    header_paragraphs = [deepcopy(paragraph) for paragraph in sub_list.xpath("./hp:p", namespaces=NS)]
    if not header_paragraphs:
        _remove_header_controls(section_paragraph)
        return

    section_setup_runs = [
        deepcopy(run) for run in section_paragraph.xpath("./hp:run[hp:secPr]", namespaces=NS)
    ]
    body_paragraph = deepcopy(section_paragraph)
    _remove_section_setup_and_header_controls(body_paragraph)

    first_header_paragraph = header_paragraphs[0]
    for run in reversed(section_setup_runs):
        first_header_paragraph.insert(0, run)

    insert_index = section_root.index(section_paragraph)
    section_root.remove(section_paragraph)
    section_root.insert(insert_index, first_header_paragraph)
    insert_index += 1

    for paragraph in header_paragraphs[1:]:
        section_root.insert(insert_index, paragraph)
        insert_index += 1

    if _paragraph_has_visible_content(body_paragraph):
        section_root.insert(insert_index, body_paragraph)


def _remove_section_setup_and_header_controls(paragraph: etree._Element) -> None:
    for run in list(paragraph.xpath("./hp:run", namespaces=NS)):
        if run.find("hp:secPr", namespaces=NS) is not None:
            paragraph.remove(run)
            continue
        for ctrl in list(run.xpath("./hp:ctrl[hp:header]", namespaces=NS)):
            run.remove(ctrl)
        if len(run) == 0 and not (run.text or "").strip():
            paragraph.remove(run)


def _remove_header_controls(paragraph: etree._Element) -> None:
    for run in list(paragraph.xpath("./hp:run", namespaces=NS)):
        for ctrl in list(run.xpath("./hp:ctrl[hp:header]", namespaces=NS)):
            run.remove(ctrl)
        if len(run) == 0 and not (run.text or "").strip():
            paragraph.remove(run)


def _remove_static_duplicate_header_controls(
    *,
    section_roots: list[etree._Element],
    plan: TemplateAssemblyPlan,
    payload_data: Mapping[str, Any],
) -> None:
    header_values = _header_footer_scalar_values(plan=plan, payload_data=payload_data)
    if not header_values:
        return
    for section_root in section_roots:
        controls = section_root.xpath(".//hp:run/hp:ctrl[hp:header or hp:footer]", namespaces=NS)
        if len(controls) < 2:
            continue
        value_bound_controls = [
            control
            for control in controls
            if _control_contains_any_value(control, header_values)
        ]
        if not value_bound_controls:
            continue
        for control in controls:
            if control in value_bound_controls:
                continue
            parent = control.getparent()
            if parent is not None:
                parent.remove(control)


def _header_footer_scalar_values(
    *,
    plan: TemplateAssemblyPlan,
    payload_data: Mapping[str, Any],
) -> set[str]:
    values: set[str] = set()
    for field in plan.scalar_fields:
        if not any(
            "/header_" in occurrence.scope_path or "/footer_" in occurrence.scope_path
            for occurrence in field.occurrences
        ):
            continue
        raw_value = _lookup_scalar_value(payload_data, field)
        if raw_value is None or isinstance(raw_value, ImageFieldValue | TableSpec):
            continue
        normalized = _normalize_for_duplicate_header_match(str(raw_value))
        if normalized:
            values.add(normalized)
        normalized_date = _normalize_for_duplicate_header_match(
            _normalize_dates_for_field(
                str(raw_value),
                field_key=field.key,
                template_id=plan.template_id,
            )
        )
        if normalized_date:
            values.add(normalized_date)
    return values


def _control_contains_any_value(control: etree._Element, values: set[str]) -> bool:
    control_text = _normalize_for_duplicate_header_match("".join(control.itertext()))
    return any(value and value in control_text for value in values)


def _normalize_for_duplicate_header_match(value: str) -> str:
    return re.sub(r"\s+", "", value.strip())


def _paragraph_has_visible_content(paragraph: etree._Element) -> bool:
    if paragraph.xpath(".//hp:t[normalize-space()]", namespaces=NS):
        return True
    if paragraph.xpath(".//hp:tbl | .//hp:pic", namespaces=NS):
        return True
    return False


def _apply_official_document_page_margin_defaults(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        for section_properties in section_root.xpath(".//hp:secPr", namespaces=NS):
            page_properties = _find_child(section_properties, "pagePr")
            if page_properties is None:
                continue
            margin = _find_child(page_properties, "margin")
            if margin is None:
                margin = etree.Element(f"{{{PARA_NS}}}margin")
                page_properties.append(margin)
            for key, value in OFFICIAL_DOCUMENT_MARGIN_DEFAULTS_HWPUNIT.items():
                if margin.get(key) in (None, ""):
                    margin.set(key, str(value))


def _remove_page_number_controls(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        for ctrl in section_root.xpath(".//hp:ctrl", namespaces=NS):
            removed = False
            for page_num in ctrl.xpath("./hp:pageNum", namespaces=NS):
                ctrl.remove(page_num)
                removed = True
            if removed and len(ctrl) == 0:
                parent = ctrl.getparent()
                if parent is not None:
                    parent.remove(ctrl)
                    if etree.QName(parent).localname == "run" and len(parent) == 0:
                        grandparent = parent.getparent()
                        if grandparent is not None:
                            grandparent.remove(parent)


def _apply_page_number_policy(*, section_roots: list[etree._Element], plan: TemplateAssemblyPlan) -> None:
    if plan.page_number_policy is None:
        return
    _remove_page_number_controls(section_roots)
    for section_root in section_roots:
        _inject_page_number_control(
            section_root=section_root,
            position=plan.page_number_policy.position,
        )


def _inject_page_number_control(*, section_root: etree._Element, position: str) -> None:
    paragraphs = section_root.xpath("./hp:p", namespaces=NS)
    if not paragraphs:
        return
    first_paragraph = paragraphs[0]
    run = etree.Element(f"{{{PARA_NS}}}run")
    char_pr_id_ref = _first_run_char_pr_id_ref(first_paragraph)
    if char_pr_id_ref is not None:
        run.set("charPrIDRef", char_pr_id_ref)
    ctrl = etree.SubElement(run, f"{{{PARA_NS}}}ctrl")
    page_num = etree.SubElement(ctrl, f"{{{PARA_NS}}}pageNum")
    page_num.set("pos", _page_num_position_to_hwpx(position))
    page_num.set("formatType", "DIGIT")
    page_num.set("sideChar", "-")
    insert_index = _page_num_run_insert_index(first_paragraph)
    first_paragraph.insert(insert_index, run)


def _first_run_char_pr_id_ref(paragraph: etree._Element) -> str | None:
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        char_pr_id_ref = run.get("charPrIDRef")
        if char_pr_id_ref:
            return char_pr_id_ref
    return None


def _page_num_run_insert_index(paragraph: etree._Element) -> int:
    children = list(paragraph)
    for index, child in enumerate(children):
        if etree.QName(child).localname != "run":
            continue
        if child.xpath("./hp:ctrl/hp:header", namespaces=NS):
            return index
    return len(children)


def _page_num_position_to_hwpx(position: str) -> str:
    if position == "bottom_center":
        return "BOTTOM_CENTER"
    raise ValueError(f"Unsupported page number position: {position}")


def _build_assembly_plan(catalog: TemplateCatalog) -> TemplateAssemblyPlan:
    scalar_fields: list[ScopedFieldRef] = []
    for field in catalog.style_profile.fields:
        if field.repeatable:
            continue
        scalar_fields.append(_style_field_to_scoped_field(field))

    repeat_blocks: list[AssemblyBlock] = []
    style_fields_by_block: dict[str, list[TemplateFieldStyleProfile]] = {}
    for field in catalog.style_profile.fields:
        if not field.repeatable or not field.block_id:
            continue
        style_fields_by_block.setdefault(field.block_id, []).append(field)

    for block in catalog.content_schema.repeat_blocks:
        repeat_blocks.append(
            AssemblyBlock(
                spec=RepeatBlockSpec(
                    block_id=block.block_id,
                    label=block.label,
                    parent_block_id=block.parent_block_id,
                    scope_path=block.scope_path,
                    start_section_index=block.start_section_index,
                    start_paragraph_index=block.start_paragraph_index,
                    end_paragraph_index=block.end_paragraph_index,
                    repeat_target=block.repeat_target,
                    container_type=block.container_type,
                    table_context=block.table_context,
                    heading_context=block.heading_context,
                    clone_source_paragraph_ids=block.clone_source_paragraph_ids,
                    paragraph_scope_paths=block.paragraph_scope_paths,
                    marker_scope_paths=block.marker_scope_paths,
                    heading_scope_paths=block.heading_scope_paths,
                    row_scope_paths=block.row_scope_paths,
                    cell_scope_paths=block.cell_scope_paths,
                    row_anchor_scope_paths=block.row_anchor_scope_paths,
                    render_policy=block.render_policy,
                ),
                item_fields=[
                    _style_field_to_scoped_field(field)
                    for field in style_fields_by_block.get(block.block_id, [])
                ],
            )
        )

    return TemplateAssemblyPlan(
        template_id=catalog.manifest.template_id,
        template_name=catalog.manifest.template_name,
        header_policy=catalog.content_schema.header_policy,
        page_number_policy=catalog.content_schema.page_number_policy,
        scalar_fields=scalar_fields,
        repeat_blocks=repeat_blocks,
        pagination_directives=[
            PaginationDirectiveSpec(
                directive_id=directive.directive_id,
                scope_path=directive.scope_path,
                action=directive.action,
                target_kind=directive.target_kind,
                repeat_block_id=directive.repeat_block_id,
            )
            for directive in catalog.content_schema.pagination_directives
        ],
    )


def _style_field_to_scoped_field(field: TemplateFieldStyleProfile) -> ScopedFieldRef:
    return ScopedFieldRef(
        key=field.key,
        label=field.label,
        scope_path=field.scope_path,
        block_id=field.block_id,
        repeatable=field.repeatable,
        occurrences=[_to_assembly_occurrence(occurrence, field.key, field.label) for occurrence in field.occurrences],
    )


def _group_child_blocks_by_parent(blocks: list[AssemblyBlock]) -> dict[str, list[AssemblyBlock]]:
    grouped: dict[str, list[AssemblyBlock]] = {}
    for block in blocks:
        if block.spec.parent_block_id is None:
            continue
        grouped.setdefault(block.spec.parent_block_id, []).append(block)
    for children in grouped.values():
        children.sort(
            key=lambda block: (
                block.spec.start_section_index,
                block.spec.container_type,
                _table_sort_key(block.spec.table_context),
                block.spec.start_paragraph_index,
            )
        )
    return grouped


def _group_pagination_directives_by_repeat_block(
    directives: list[PaginationDirectiveSpec],
) -> dict[str, list[PaginationDirectiveSpec]]:
    grouped: dict[str, list[PaginationDirectiveSpec]] = {}
    for directive in directives:
        if not directive.repeat_block_id:
            continue
        grouped.setdefault(directive.repeat_block_id, []).append(directive)
    for entries in grouped.values():
        entries.sort(key=lambda entry: entry.scope_path)
    return grouped


def _to_assembly_occurrence(
    occurrence: PlaceholderOccurrence,
    field_key: str,
    field_label: str,
) -> AssemblyOccurrence:
    return AssemblyOccurrence(
        occurrence_id=occurrence.occurrence_id,
        raw_token=occurrence.raw_token,
        field_key=field_key,
        field_label=field_label,
        section_index=occurrence.section_index,
        paragraph_index=occurrence.paragraph_index,
        paragraph_id=occurrence.paragraph_id,
        scope_path=occurrence.scope_path,
        container_type=occurrence.container_type,
        table_context=occurrence.table_context,
        prefix_text=occurrence.prefix_text,
        suffix_text=occurrence.suffix_text,
        paragraph_role=occurrence.paragraph_role,
        bullet_kind=occurrence.bullet_kind,
        bullet_text=occurrence.bullet_text,
    )


def _load_payload(payload: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    payload_path = Path(payload).expanduser().resolve()
    return json.loads(payload_path.read_text(encoding="utf-8"))


def _resolve_template_table_style_source(
    *,
    template_path: Path,
    catalog: TemplateCatalog,
    warnings: list[str],
) -> Path | None:
    configured_source = catalog.manifest.default_table_style_source
    if not configured_source:
        return None

    candidate_path = (template_path / configured_source).expanduser().resolve()
    if candidate_path.exists() and candidate_path.suffix.lower() == ".hwpx":
        return candidate_path

    warnings.append(
        "템플릿의 기본 표 스타일 파일을 찾지 못했어요. "
        f"기본 표 스타일로 대신 적용했습니다: {configured_source}"
    )
    return None


def _resolve_output_path(
    *,
    template_path: Path,
    template_id: str,
    output_path: Path | str | None,
) -> Path:
    if output_path is not None:
        return Path(output_path).expanduser().resolve()
    timestamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    return template_path / "output" / f"{template_id}_assembled_{timestamp}.hwpx"


def _build_id_allocator(section_roots: list[etree._Element]) -> dict[str, int]:
    max_id = 0
    max_z_order = 0
    for section_root in section_roots:
        for element in section_root.iter():
            value = element.get("id")
            if value is None:
                pass
            else:
                try:
                    max_id = max(max_id, int(value))
                except ValueError:
                    pass
            z_order = element.get("zOrder")
            if z_order is None:
                continue
            try:
                max_z_order = max(max_z_order, int(z_order))
            except ValueError:
                continue
    return {"next": max_id + 1, "next_z_order": max_z_order + 1}


def _reassign_clone_ids(element: etree._Element, id_allocator: dict[str, int]) -> None:
    for subtree in element.iter():
        if etree.QName(subtree).localname != "tbl":
            continue
        if subtree.get("id") is None:
            pass
        else:
            subtree.set("id", str(id_allocator["next"]))
            id_allocator["next"] += 1
        if subtree.get("zOrder") is not None:
            subtree.set("zOrder", str(id_allocator["next_z_order"]))
            id_allocator["next_z_order"] += 1


def _refresh_table_dimensions(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            rows = table.xpath("./hp:tr", namespaces=NS)
            table.set("rowCnt", str(len(rows)))
            max_cols = _refresh_table_cell_addresses(rows)
            if max_cols > 0:
                table.set("colCnt", str(max_cols))


def _expand_table_cells_for_rendered_paragraph_content(
    *,
    section_roots: list[etree._Element],
    style_catalog: dict[str, Any],
) -> bool:
    changed = False
    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            if _should_preserve_fixed_table_heights(table):
                continue
            table_changed = False
            for row in table.xpath("./hp:tr", namespaces=NS):
                cells = row.xpath("./hp:tc", namespaces=NS)
                row_height_hwpunit = 0
                for cell in cells:
                    cell_size = _find_child(cell, "cellSz")
                    if cell_size is None:
                        continue
                    current_height_hwpunit = _int_attr(cell_size, "height") or 0
                    content_height_hwpunit = _table_cell_content_flow_height_hwpunit(
                        table_cell=cell,
                        style_catalog=style_catalog,
                    )
                    row_height_hwpunit = max(
                        row_height_hwpunit,
                        current_height_hwpunit,
                        content_height_hwpunit,
                    )
                if row_height_hwpunit <= 0:
                    continue
                for cell in cells:
                    cell_size = _find_child(cell, "cellSz")
                    if cell_size is None:
                        continue
                    if (_int_attr(cell_size, "height") or 0) == row_height_hwpunit:
                        continue
                    cell_size.set("height", str(row_height_hwpunit))
                    table_changed = True
            if table_changed:
                _sync_table_height_from_direct_rows(table)
                changed = True
    return changed


def _expand_table_cells_for_rhwp_rendered_content(
    *,
    section_roots: list[etree._Element],
    render_context: RhwpRenderContext,
) -> bool:
    xml_tables = [
        table
        for section_root in section_roots
        for table in section_root.xpath(".//hp:tbl[not(ancestor::hp:tbl)]", namespaces=NS)
        if not _is_header_table(table)
    ]
    rendered_tables = [
        table_node
        for page in render_context.render.pages
        for table_node in _rhwp_rendered_table_nodes(page.render_layer.get("root"))
    ]
    if not xml_tables or len(xml_tables) != len(rendered_tables):
        return False

    changed = False
    for table, table_node in zip(xml_tables, rendered_tables, strict=True):
        if _should_preserve_fixed_table_heights(table):
            continue
        cells_by_addr = _table_cells_by_address(table)
        target_heights_by_row: dict[int, int] = {}
        for cell_node in _rhwp_direct_table_cell_nodes(table_node):
            group_kind = _rhwp_group_kind(cell_node)
            if int(group_kind.get("rowSpan") or 1) != 1:
                continue
            row = _safe_layer_int(group_kind.get("row"))
            col = _safe_layer_int(group_kind.get("col"))
            if row is None or col is None:
                continue
            xml_cell = cells_by_addr.get((row, col))
            if xml_cell is None:
                continue
            text_height_px = _rhwp_node_text_height_px(cell_node)
            if text_height_px <= 0:
                continue
            padding_top, padding_bottom = _table_cell_vertical_padding_hwpunit(xml_cell)
            required_height_hwpunit = (
                _rhwp_px_to_hwpunit_ceil(text_height_px) + padding_top + padding_bottom
            )
            target_heights_by_row[row] = max(
                target_heights_by_row.get(row, 0),
                required_height_hwpunit,
            )

        table_changed = False
        for row_index, row in enumerate(table.xpath("./hp:tr", namespaces=NS)):
            target_height_hwpunit = target_heights_by_row.get(row_index, 0)
            if target_height_hwpunit <= 0:
                continue
            cells = row.xpath("./hp:tc", namespaces=NS)
            current_row_height = max(
                (
                    _int_attr(cell_size, "height")
                    for cell_size in row.xpath("./hp:tc/hp:cellSz", namespaces=NS)
                ),
                default=0,
            )
            if target_height_hwpunit <= current_row_height:
                continue
            for cell in cells:
                if _cell_row_span(cell) != 1:
                    continue
                cell_size = _find_child(cell, "cellSz")
                if cell_size is None:
                    continue
                cell_size.set("height", str(target_height_hwpunit))
                table_changed = True
        if table_changed:
            _sync_table_height_from_direct_rows(table)
            changed = True
    return changed


def _section_roots_have_body_tables(section_roots: list[etree._Element]) -> bool:
    return any(
        section_root.xpath(".//hp:tbl[not(ancestor::hp:header)]", namespaces=NS)
        for section_root in section_roots
    )


def _is_header_table(table: etree._Element) -> bool:
    return bool(table.xpath("ancestor::hp:header", namespaces=NS))


def _lock_fixed_template_tables(
    *,
    section_roots: list[etree._Element],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    template_id: str | None,
) -> bool:
    changed = False

    def lock_table(table: etree._Element, role: str) -> None:
        nonlocal changed
        if table.get("lock") != FIXED_TABLE_LOCKED_VALUE:
            table.set("lock", FIXED_TABLE_LOCKED_VALUE)
            changed = True
        if table.get(TABLE_ROLE_ATTR) != role:
            table.set(TABLE_ROLE_ATTR, role)
            changed = True

    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            role = ""
            if _is_header_table(table):
                role = FIXED_HEADER_TABLE_ROLE
            elif _is_press_release_meta_header_table(table) or _is_press_release_fixed_meta_table(table):
                role = FIXED_HEADER_META_TABLE_ROLE
            if role:
                lock_table(table, role)

    for context in paragraph_adjustment_contexts.values():
        if not _is_fixed_title_table_context(context, template_id=template_id):
            continue
        table = _ancestor_by_local_name(context.paragraph, "tbl")
        if table is not None:
            lock_table(table, FIXED_TITLE_TABLE_ROLE)
    return changed


def _is_fixed_title_table_context(
    context: _ParagraphAdjustmentContext,
    *,
    template_id: str | None,
) -> bool:
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return any(occurrence.field_key == "제목" for occurrence in context.occurrences)
    if is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return any(occurrence.field_key == "보고서_제목" for occurrence in context.occurrences)
    if not context.fixed_title_candidate:
        return False
    if not any(_is_title_like_scalar_occurrence(occurrence) for occurrence in context.occurrences):
        return False
    table = _ancestor_by_local_name(context.paragraph, "tbl")
    if table is None or _is_header_table(table):
        return False
    if _ancestor_table_count(context.paragraph) != 1:
        return False
    return _has_single_direct_table_cell(table)


def _is_title_like_scalar_occurrence(occurrence: AssemblyOccurrence) -> bool:
    if occurrence.container_type != "table_cell" or occurrence.table_context is None:
        return False
    normalized_parts = {
        _normalize_identifier(occurrence.field_key),
        _normalize_identifier(occurrence.field_label),
    }
    return any(
        part == "title" or "title" in part.split("_") or "제목" in part
        for part in normalized_parts
    )


def _has_single_direct_table_cell(table: etree._Element) -> bool:
    rows = table.xpath("./hp:tr", namespaces=NS)
    if len(rows) != 1:
        return False
    return len(rows[0].xpath("./hp:tc", namespaces=NS)) == 1


def _should_preserve_fixed_table_heights(table: etree._Element) -> bool:
    return _is_header_table(table) or _is_press_release_fixed_meta_table(table)


def _is_press_release_fixed_meta_table(table: etree._Element) -> bool:
    texts = {
        _normalize_identifier(_table_cell_direct_text(cell))
        for cell in table.xpath("./hp:tr/hp:tc", namespaces=NS)
    }
    row_count = len(table.xpath("./hp:tr", namespaces=NS))
    max_direct_cell_count = max(
        (
            len(row.xpath("./hp:tc", namespaces=NS))
            for row in table.xpath("./hp:tr", namespaces=NS)
        ),
        default=0,
    )
    return (
        row_count == 2
        and max_direct_cell_count == 6
        and {"담당_부서", "책임자", "담당자"}.issubset(texts)
    )


def _table_cells_by_address(table: etree._Element) -> dict[tuple[int, int], etree._Element]:
    cells_by_addr: dict[tuple[int, int], etree._Element] = {}
    for fallback_row, row in enumerate(table.xpath("./hp:tr", namespaces=NS)):
        for fallback_col, cell in enumerate(row.xpath("./hp:tc", namespaces=NS)):
            cell_addr = _find_child(cell, "cellAddr")
            row_addr = (
                _int_attr(cell_addr, "rowAddr", default=fallback_row)
                if cell_addr is not None
                else fallback_row
            )
            col_addr = (
                _int_attr(cell_addr, "colAddr", default=fallback_col)
                if cell_addr is not None
                else fallback_col
            )
            cells_by_addr[(row_addr, col_addr)] = cell
    return cells_by_addr


def _cell_row_span(cell: etree._Element) -> int:
    cell_span = _find_child(cell, "cellSpan")
    if cell_span is None:
        return 1
    return max(_int_attr(cell_span, "rowSpan", default=1), 1)


def _rhwp_rendered_table_nodes(node: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(node, dict):
        return
    group_kind = _rhwp_group_kind(node)
    if group_kind.get("kind") == "table":
        yield node
        return
    child = node.get("child")
    if isinstance(child, dict):
        yield from _rhwp_rendered_table_nodes(child)
    for child_node in node.get("children") or []:
        if isinstance(child_node, dict):
            yield from _rhwp_rendered_table_nodes(child_node)


def _rhwp_direct_table_cell_nodes(table_node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for child_node in _rhwp_child_nodes(table_node):
        if not isinstance(child_node, dict):
            continue
        group_kind = _rhwp_group_kind(child_node)
        if group_kind.get("kind") == "tableCell":
            yield child_node
            continue
        if group_kind.get("kind") == "table":
            continue
        yield from _rhwp_direct_table_cell_nodes(child_node)


def _rhwp_child_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    child = node.get("child")
    if isinstance(child, dict):
        yield child
    for child_node in node.get("children") or []:
        if isinstance(child_node, dict):
            yield child_node


def _rhwp_group_kind(node: dict[str, Any]) -> dict[str, Any]:
    group_kind = node.get("groupKind") or node.get("group_kind") or {}
    return group_kind if isinstance(group_kind, dict) else {}


def _rhwp_node_text_height_px(node: dict[str, Any]) -> float:
    text_bounds = []
    for child_node in _rhwp_walk_node(node):
        for op in child_node.get("ops") or []:
            if not isinstance(op, dict) or op.get("type") != "textRun":
                continue
            if not str(op.get("text") or "").strip():
                continue
            bbox = op.get("bbox") or {}
            if not isinstance(bbox, dict):
                continue
            y = _safe_layer_float(bbox.get("y"))
            height = _safe_layer_float(bbox.get("height"))
            if y is None or height is None or height <= 0:
                continue
            text_bounds.append((y, y + height))
    if not text_bounds:
        return 0.0
    return max(bottom for _, bottom in text_bounds) - min(top for top, _ in text_bounds)


def _rhwp_walk_node(node: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(node, dict):
        return
    yield node
    child = node.get("child")
    if isinstance(child, dict):
        yield from _rhwp_walk_node(child)
    for child_node in node.get("children") or []:
        if isinstance(child_node, dict):
            yield from _rhwp_walk_node(child_node)


def _safe_layer_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_layer_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rhwp_px_to_hwpunit_ceil(value: float) -> int:
    return max(0, int(math.ceil(value * 75.0)))


def _sync_major_work_department_row_height(
    *,
    row_clone: etree._Element,
    block: AssemblyBlock,
    item: dict[str, Any],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> None:
    if block.spec.block_id != "과목록" or not isinstance(item.get("계목록"), list):
        return
    cells = row_clone.xpath("./hp:tc", namespaces=NS)
    if len(cells) < 2:
        return
    for cell in cells[1:]:
        _apply_major_work_first_paragraph_spacing_as_cell_padding(
            table_cell=cell,
            header_root=header_root,
            style_catalog=style_catalog,
        )
    content_heights = [
        _table_cell_content_flow_height_hwpunit(table_cell=cell, style_catalog=style_catalog)
        for cell in cells[1:]
    ]
    target_height_hwpunit = max((height for height in content_heights if height > 0), default=0)
    if target_height_hwpunit <= 0:
        return
    for cell in cells:
        cell_size = _find_child(cell, "cellSz")
        if cell_size is not None:
            cell_size.set("height", str(target_height_hwpunit))
    table = _find_ancestor_by_local_name(row_clone, "tbl")
    if table is not None:
        _set_table_height_from_direct_rows(table)


def _normalize_major_work_work_box_borders(table: etree._Element) -> None:
    work_box_tables = _major_work_work_box_tables(table)
    if not work_box_tables:
        return
    standard_border_fill_id = _work_box_border_fill_id(work_box_tables)
    if not standard_border_fill_id:
        return
    for work_box in work_box_tables:
        for cell in work_box.xpath("./hp:tr/hp:tc", namespaces=NS):
            cell.set("borderFillIDRef", standard_border_fill_id)


def _major_work_work_box_tables(table: etree._Element) -> list[etree._Element]:
    return [
        nested_table
        for nested_table in table.xpath(
            "./hp:tr[position() > 1]/hp:tc[position() > 1]/hp:subList/hp:p/hp:run/hp:tbl",
            namespaces=NS,
        )
        if _is_single_cell_table(nested_table)
    ]


def _work_box_border_fill_id(work_box_tables: list[etree._Element]) -> str:
    for work_box in work_box_tables:
        border_id = str(
            work_box.xpath("string(./hp:tr[1]/hp:tc[1]/@borderFillIDRef)", namespaces=NS)
            or ""
        ).strip()
        if border_id:
            return border_id
    return ""


def _is_single_cell_table(table: etree._Element) -> bool:
    rows = table.xpath("./hp:tr", namespaces=NS)
    return len(rows) == 1 and len(rows[0].xpath("./hp:tc", namespaces=NS)) == 1


def _apply_major_work_first_paragraph_spacing_as_cell_padding(
    *,
    table_cell: etree._Element,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> None:
    first_paragraph = _first_visible_cell_paragraph(table_cell)
    if first_paragraph is None:
        return
    para_pr_id_ref = first_paragraph.get("paraPrIDRef")
    spacing_before_hwpunit = _paragraph_spacing_before_hwpunit(
        style_catalog=style_catalog,
        para_pr_id_ref=para_pr_id_ref,
    )
    if spacing_before_hwpunit <= 0:
        spacing_before_hwpunit = 0
    cell_margin = _find_child(table_cell, "cellMargin")
    if cell_margin is None:
        cell_margin = etree.Element(f"{{{PARA_NS}}}cellMargin")
        cell_size = _find_child(table_cell, "cellSz")
        insert_index = table_cell.index(cell_size) + 1 if cell_size is not None else 0
        table_cell.insert(insert_index, cell_margin)
    current_top = _int_attr(cell_margin, "top")
    cell_margin.set("top", str(max(current_top, spacing_before_hwpunit)))
    bottom_clearance_hwpunit = _major_work_body_cell_bottom_clearance_hwpunit(
        paragraph=first_paragraph,
        style_catalog=style_catalog,
    )
    current_bottom = _int_attr(cell_margin, "bottom")
    cell_margin.set("bottom", str(max(current_bottom, bottom_clearance_hwpunit)))


def _major_work_body_cell_bottom_clearance_hwpunit(
    *,
    paragraph: etree._Element,
    style_catalog: dict[str, Any],
) -> int:
    _, _, line_spacing_type, line_spacing_value = _header_hiding_para_metrics(
        style_catalog=style_catalog,
        para_pr_id_ref=paragraph.get("paraPrIDRef"),
    )
    style_profile = _header_hiding_style_profile(
        paragraph=paragraph,
        style_catalog=style_catalog,
    )
    line_height_hwpunit = _line_height_for_header_hiding_hwpunit(
        font_size_pt=style_profile.size_pt,
        line_spacing_type=line_spacing_type,
        line_spacing_value=line_spacing_value,
    )
    return max(pt_to_hwpunit(4.0), min(pt_to_hwpunit(7.0), line_height_hwpunit // 4))


def _first_visible_cell_paragraph(table_cell: etree._Element) -> etree._Element | None:
    sub_list = _find_child(table_cell, "subList")
    if sub_list is None:
        return None
    for paragraph in sub_list.xpath("./hp:p", namespaces=NS):
        if _get_direct_paragraph_text(paragraph).strip() or _top_level_table_height_hwpunit(paragraph) > 0:
            return paragraph
    return None


def _paragraph_spacing_before_hwpunit(
    *,
    style_catalog: dict[str, Any],
    para_pr_id_ref: str | None,
) -> int:
    snapshot = style_catalog.get("para_pr", {}).get(para_pr_id_ref or "")
    if snapshot is None:
        return 0
    branch_name, margin_snapshot = _paragraph_margin_branch_snapshot(snapshot)
    return _margin_value(margin_snapshot, "prev", branch_name=branch_name)


def _table_cell_content_flow_height_hwpunit(
    *,
    table_cell: etree._Element,
    style_catalog: dict[str, Any],
) -> int:
    cell_size = _find_child(table_cell, "cellSz")
    sub_list = _find_child(table_cell, "subList")
    if cell_size is None or sub_list is None:
        return 0
    width_hwpunit = max(_int_attr(cell_size, "width"), 1)
    padding_left_hwpunit, padding_right_hwpunit = _table_cell_horizontal_padding_hwpunit(table_cell)
    content_width_hwpunit = max(1, width_hwpunit - padding_left_hwpunit - padding_right_hwpunit)
    padding_top_hwpunit, padding_bottom_hwpunit = _table_cell_vertical_padding_hwpunit(table_cell)
    content_height_hwpunit = 0
    first_visible_seen = False
    for paragraph in sub_list.xpath("./hp:p", namespaces=NS):
        if not (
            _get_direct_paragraph_text(paragraph).strip()
            or _top_level_table_height_hwpunit(paragraph) > 0
        ):
            continue
        paragraph_height_hwpunit = _estimate_table_cell_paragraph_height_hwpunit(
            paragraph=paragraph,
            style_catalog=style_catalog,
            content_width_hwpunit=content_width_hwpunit,
        )
        if not first_visible_seen and padding_top_hwpunit > 0:
            spacing_before_hwpunit = _paragraph_spacing_before_hwpunit(
                style_catalog=style_catalog,
                para_pr_id_ref=paragraph.get("paraPrIDRef"),
            )
            paragraph_height_hwpunit = max(
                0,
                paragraph_height_hwpunit - min(padding_top_hwpunit, spacing_before_hwpunit),
            )
        content_height_hwpunit += paragraph_height_hwpunit
        first_visible_seen = True
    if content_height_hwpunit <= 0:
        return 0
    return content_height_hwpunit + padding_top_hwpunit + padding_bottom_hwpunit


def _estimate_table_cell_paragraph_height_hwpunit(
    *,
    paragraph: etree._Element,
    style_catalog: dict[str, Any],
    content_width_hwpunit: int,
) -> int:
    table_height_hwpunit = _top_level_table_height_hwpunit(paragraph)
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    margin_top_hwpunit, margin_bottom_hwpunit, line_spacing_type, line_spacing_value = (
        _header_hiding_para_metrics(style_catalog=style_catalog, para_pr_id_ref=para_pr_id_ref)
    )
    if table_height_hwpunit > 0:
        return table_height_hwpunit + margin_top_hwpunit + margin_bottom_hwpunit
    text = _get_direct_paragraph_text(paragraph)
    if not text.strip():
        return 0
    style_profile = _header_hiding_style_profile(
        paragraph=paragraph,
        style_catalog=style_catalog,
    )
    paragraph_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=para_pr_id_ref,
    )
    prediction = get_layout_backend("heuristic").measure_paragraph(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=content_width_hwpunit,
        paragraph_layout=paragraph_layout,
    )
    line_height_hwpunit = _line_height_for_header_hiding_hwpunit(
        font_size_pt=style_profile.size_pt,
        line_spacing_type=line_spacing_type,
        line_spacing_value=line_spacing_value,
    )
    return (
        prediction.predicted_line_count * line_height_hwpunit
        + margin_top_hwpunit
        + margin_bottom_hwpunit
    )


def _table_cell_horizontal_padding_hwpunit(table_cell: etree._Element) -> tuple[int, int]:
    cell_margin = _find_child(table_cell, "cellMargin")
    if cell_margin is None:
        return 0, 0
    return max(_int_attr(cell_margin, "left"), 0), max(_int_attr(cell_margin, "right"), 0)


def _table_cell_vertical_padding_hwpunit(table_cell: etree._Element) -> tuple[int, int]:
    cell_margin = _find_child(table_cell, "cellMargin")
    if cell_margin is None:
        return 0, 0
    return max(_int_attr(cell_margin, "top"), 0), max(_int_attr(cell_margin, "bottom"), 0)


def _set_table_height_from_direct_rows(table: etree._Element) -> None:
    table_size = _find_child(table, "sz")
    if table_size is None:
        return
    row_heights: list[int] = []
    for row in table.xpath("./hp:tr", namespaces=NS):
        row_heights.append(
            max(
                (
                    _int_attr(cell_size, "height")
                    for cell_size in row.xpath("./hp:tc/hp:cellSz", namespaces=NS)
                ),
                default=0,
            )
        )
    total_height_hwpunit = sum(height for height in row_heights if height > 0)
    if total_height_hwpunit > 0:
        table_size.set("height", str(total_height_hwpunit))


def _sync_table_height_from_direct_rows(table: etree._Element) -> None:
    table_size = _find_child(table, "sz")
    if table_size is None:
        return
    row_heights: list[int] = []
    for row in table.xpath("./hp:tr", namespaces=NS):
        row_height = max(
            (
                _int_attr(cell_size, "height")
                for cell_size in row.xpath("./hp:tc/hp:cellSz", namespaces=NS)
            ),
            default=0,
        )
        row_heights.append(row_height)
    min_height_hwpunit = sum(row_heights)
    if min_height_hwpunit <= _int_attr(table_size, "height"):
        return
    table_size.set("height", str(min_height_hwpunit))


def _refresh_table_cell_addresses(rows: list[etree._Element]) -> int:
    max_cols = 0
    active_row_spans: dict[int, int] = {}

    for row_index, row in enumerate(rows):
        next_active_row_spans: dict[int, int] = {}
        logical_col_index = 0

        for cell in row.xpath("./hp:tc", namespaces=NS):
            while active_row_spans.get(logical_col_index, 0) > 0:
                logical_col_index += 1

            cell_addr = _find_child(cell, "cellAddr")
            if cell_addr is not None:
                cell_addr.set("rowAddr", str(row_index))
                cell_addr.set("colAddr", str(logical_col_index))

            cell_span = _find_child(cell, "cellSpan")
            col_span = max(_int_attr(cell_span, "colSpan", default=1), 1)
            row_span = max(_int_attr(cell_span, "rowSpan", default=1), 1)
            max_cols = max(max_cols, logical_col_index + col_span)

            if row_span > 1:
                for col_offset in range(col_span):
                    next_active_row_spans[logical_col_index + col_offset] = max(
                        next_active_row_spans.get(logical_col_index + col_offset, 0),
                        row_span - 1,
                    )

            logical_col_index += col_span

        for col_index, remaining_rows in active_row_spans.items():
            if remaining_rows <= 1:
                continue
            next_active_row_spans[col_index] = max(
                next_active_row_spans.get(col_index, 0),
                remaining_rows - 1,
            )
            max_cols = max(max_cols, col_index + 1)

        active_row_spans = next_active_row_spans

    if active_row_spans:
        max_cols = max(max_cols, max(active_row_spans) + 1)
    return max_cols


def _freeze_explicit_nested_tables(section_roots: list[etree._Element]) -> None:
    for section_root in section_roots:
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            if not _table_has_explicit_widths(table):
                continue
            if not _table_is_nested_or_contains_nested_tables(table):
                continue
            table.set("noAdjust", "1")


def _table_has_explicit_widths(table: etree._Element) -> bool:
    if not table.xpath("./hp:sz/@width", namespaces=NS):
        return False
    direct_cells = table.xpath("./hp:tr/hp:tc", namespaces=NS)
    if not direct_cells:
        return False
    return all(cell.xpath("./hp:cellSz/@width", namespaces=NS) for cell in direct_cells)


def _table_is_nested_or_contains_nested_tables(table: etree._Element) -> bool:
    if table.xpath("ancestor::hp:tbl", namespaces=NS):
        return True
    return bool(table.xpath(".//hp:tbl", namespaces=NS))


def _normalize_repeat_items(
    payload: dict[str, Any],
    block: AssemblyBlock,
    warnings: list[str],
) -> list[dict[str, Any]]:
    raw_items = _lookup_payload_value(payload, block.spec.block_id, block.spec.label)
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        warnings.append(
            f"'{block.spec.block_id}' 항목은 목록 형태여야 해요. "
            f"현재 값은 {type(raw_items).__name__} 형태라 넣지 않았습니다."
        )
        return []

    normalized_items: list[dict[str, Any]] = []
    single_item_key = block.item_fields[0].key if len(block.item_fields) == 1 else None
    for item in raw_items:
        if isinstance(item, dict):
            normalized_items.append(item)
            continue
        if single_item_key is not None:
            normalized_items.append({single_item_key: item})
            continue
        warnings.append(
            f"'{block.spec.block_id}'의 반복 항목은 필드 묶음이어야 해요. "
            f"{type(item).__name__} 형태의 항목은 넣지 않았습니다."
        )
    return normalized_items


def _normalize_repeat_items_from_item(
    item: dict[str, Any],
    block: AssemblyBlock,
    warnings: list[str],
) -> list[dict[str, Any]]:
    raw_items = _lookup_payload_value(item, block.spec.label, block.spec.label)
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        warnings.append(
            f"'{block.spec.block_id}' 하위 항목은 목록 형태여야 해요. "
            f"현재 값은 {type(raw_items).__name__} 형태라 넣지 않았습니다."
        )
        return []

    normalized_items: list[dict[str, Any]] = []
    single_item_key = block.item_fields[0].key if len(block.item_fields) == 1 else None
    for child_item in raw_items:
        if isinstance(child_item, dict):
            normalized_items.append(child_item)
            continue
        if single_item_key is not None:
            normalized_items.append({single_item_key: child_item})
            continue
        warnings.append(
            f"'{block.spec.block_id}'의 반복 항목은 필드 묶음이어야 해요. "
            f"{type(child_item).__name__} 형태의 항목은 넣지 않았습니다."
        )
    return normalized_items


def _lookup_scalar_value(payload: dict[str, Any], field: ScopedFieldRef) -> Any | None:
    return _lookup_payload_value(payload, field.key, field.label)


def _normalize_scalar_value(
    raw_value: Any,
    *,
    field_key: str,
    template_id: str | None = None,
) -> str | ImageFieldValue | TableSpec:
    if isinstance(raw_value, TableSpec):
        return _normalize_table_spec(raw_value, field_key=field_key)
    if isinstance(raw_value, dict):
        table_like_keys = {"table_id", "rows", "header_row_count", "width_policy", "treat_as_char"}
        if "path" in raw_value and not table_like_keys.intersection(raw_value):
            try:
                return ImageFieldValue.model_validate(raw_value)
            except ValidationError as exc:
                raise ValueError(f"Invalid image payload for '{field_key}'.") from exc
        if table_like_keys.intersection(raw_value):
            return _normalize_table_spec(raw_value, field_key=field_key)
        try:
            return ImageFieldValue.model_validate(raw_value)
        except ValidationError as exc:
            raise ValueError(
                f"Unsupported object payload for '{field_key}'. Expected an image or TableSpec-compatible object."
            ) from exc
    return _normalize_dates_for_field(str(raw_value), field_key=field_key, template_id=template_id)


def _format_header_date_value_for_rendering(
    value: str | ImageFieldValue | TableSpec,
    *,
    occurrence: AssemblyOccurrence,
) -> str | ImageFieldValue | TableSpec:
    if not isinstance(value, str):
        return value
    if not _is_header_date_occurrence(occurrence):
        return value
    return value.replace(" ", HEADER_DATE_SPACE)


def _is_header_date_occurrence(occurrence: AssemblyOccurrence) -> bool:
    if "/header_" not in occurrence.scope_path and "/footer_" not in occurrence.scope_path:
        return False
    date_like_tokens = ("작성일자", "기준일자", "날짜", "일자", "시점", "date")
    normalized_keys = f"{occurrence.field_key} {occurrence.field_label}".lower()
    return any(token.lower() in normalized_keys for token in date_like_tokens)


def _normalize_table_spec(raw_value: Any, *, field_key: str) -> TableSpec:
    try:
        table_spec = raw_value if isinstance(raw_value, TableSpec) else TableSpec.model_validate(raw_value)
    except ValidationError as exc:
        raise ValueError(f"Invalid dynamic table payload for '{field_key}'.") from exc
    return table_spec.model_copy(
        update={
            "rows": [
                [_normalize_dates_for_field(str(cell_value), field_key=field_key) for cell_value in row]
                for row in table_spec.rows
            ],
            "cell_aligns": table_spec.cell_aligns,
        }
    )


def _normalize_dates_for_field(
    value: str,
    *,
    field_key: str | None = None,
    template_id: str | None = None,
) -> str:
    if _is_press_release_body_text_field(
        field_key=field_key,
        template_id=template_id,
        block=None,
    ):
        return value
    if is_press_release_datetime_field(field_key, normalize_identifier=_normalize_identifier):
        return normalize_press_release_dates_in_text(value)
    return normalize_dates_in_text(value)


def _is_press_release_body_text_field(
    *,
    field_key: str | None,
    template_id: str | None,
    block: AssemblyBlock | None,
) -> bool:
    if not is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return False
    normalized_key = _normalize_identifier(str(field_key or ""))
    if normalized_key == _normalize_identifier("본문"):
        return True
    return (
        block is not None
        and is_press_release_body_dynamic_table_block(block)
        and normalized_key == _normalize_identifier("내용")
    )


def _lookup_payload_value(payload: dict[str, Any], key: str, label: str | None = None) -> Any:
    candidate_keys = [key]
    if label and label not in candidate_keys:
        candidate_keys.append(label)
    normalized_to_original = {_normalize_identifier(str(candidate)): candidate for candidate in payload}
    for candidate in candidate_keys:
        if candidate in payload:
            return payload[candidate]
        normalized = _normalize_identifier(candidate)
        original = normalized_to_original.get(normalized)
        if original is not None:
            return payload[original]
    return None


def _parse_block_control_marker(full_text: str) -> tuple[str | None, str | None, str | None]:
    match = BLOCK_CONTROL_PATTERN.match(full_text.strip())
    if match is None:
        return None, None, None
    block_label = " ".join(match.group("name").split())
    if not block_label:
        return None, None, None
    kind = "start" if match.group("kind") == "#" else "end"
    return kind, block_label, _normalize_identifier(block_label) or "block"


def _parse_pagination_directive(full_text: str) -> str | None:
    match = PAGINATION_DIRECTIVE_PATTERN.match(full_text.strip())
    if match is None:
        return None
    directive_name = " ".join(match.group("name").split()).lower()
    if directive_name == "page_break_before":
        return "page_break_before"
    return None


def _render_repeat_block(
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    items: list[dict[str, Any]],
    warnings: list[str],
    *,
    child_blocks_by_parent: dict[str, list[AssemblyBlock]],
    repeat_pagination_directives_by_block: dict[str, list[PaginationDirectiveSpec]],
    rendered_repeat_counts: dict[str, int],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    derived_para_style_cache: dict[tuple[str | None, int, int, int], str | None],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    template_id: str | None,
) -> None:
    if block.spec.repeat_target == "table_row":
        _render_table_row_repeat_block(
            section_roots,
            block,
            items,
            warnings,
            child_blocks_by_parent=child_blocks_by_parent,
            repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
            rendered_repeat_counts=rendered_repeat_counts,
            id_allocator=id_allocator,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
            derived_para_style_cache=derived_para_style_cache,
            centered_para_style_cache=centered_para_style_cache,
            page_break_para_style_cache=page_break_para_style_cache,
            paragraph_adjustment_contexts=paragraph_adjustment_contexts,
            render_options=render_options,
            table_style_source=table_style_source,
            template_id=template_id,
        )
        return

    retained_scope_paths = _collapse_scope_paths(block.spec.paragraph_scope_paths)
    regions = _locate_block_regions(section_roots, block, retained_scope_paths=retained_scope_paths)
    _remove_scope_paths(section_roots, block.spec.marker_scope_paths)
    if not items:
        for paragraph_parent, template_paragraphs in regions:
            for _, paragraph in reversed(template_paragraphs):
                if paragraph.getparent() is paragraph_parent:
                    paragraph_parent.remove(paragraph)
        _remove_scope_paths(
            section_roots,
            _empty_repeat_heading_scope_paths(block),
        )
        return
    if not regions:
        return

    source_occurrences_by_scope = _group_occurrences_by_source_scope(block.item_fields, retained_scope_paths)
    insert_offsets: list[int] = []
    region_container_widths_hwpunit: list[int] = []
    for paragraph_parent, template_paragraphs in regions:
        region_section_root = template_paragraphs[0][1].getroottree().getroot()
        region_container_widths_hwpunit.append(
            _resolve_repeat_markdown_table_section_width_hwpunit(
                section_root=region_section_root,
                page_width_basis=render_options.tables.repeat_markdown.width.page_width_basis,
            )
        )
        insert_offsets.append(paragraph_parent.index(template_paragraphs[0][1]))
        for paragraph in template_paragraphs:
            paragraph_parent.remove(paragraph[1])

    for item_index, item in enumerate(items, start=1):
        for region_index, (paragraph_parent, template_paragraphs) in enumerate(regions):
            insert_at = insert_offsets[region_index]
            rendered_region: list[etree._Element] = []
            for scope_path, template_paragraph in template_paragraphs:
                paragraph_occurrences = source_occurrences_by_scope.get(scope_path, [])
                clones = _render_paragraph_variants(
                    template_paragraph=template_paragraph,
                    block=block,
                    item=item,
                    occurrences=paragraph_occurrences,
                    warnings=warnings,
                    id_allocator=id_allocator,
                    header_root=header_root,
                    style_catalog=style_catalog,
                    derived_style_cache=derived_style_cache,
                    paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                    render_options=render_options,
                    template_id=template_id,
                )
                rendered_region.extend(clones)
            _render_nested_repeat_blocks(
                rendered_region,
                section_roots=section_roots,
                block=block,
                item=item,
                warnings=warnings,
                child_blocks_by_parent=child_blocks_by_parent,
                repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
                rendered_repeat_counts=rendered_repeat_counts,
                id_allocator=id_allocator,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                derived_para_style_cache=derived_para_style_cache,
                centered_para_style_cache=centered_para_style_cache,
                page_break_para_style_cache=page_break_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                render_options=render_options,
                table_style_source=table_style_source,
                template_id=template_id,
            )
            _apply_repeat_item_static_text_overrides(
                rendered_region,
                block=block,
                item=item,
                repeat_index=item_index,
                repeat_count=len(items),
            )
            _apply_inline_pagination_markers_to_paragraphs(
                rendered_region,
                header_root=header_root,
                style_catalog=style_catalog,
                page_break_para_style_cache=page_break_para_style_cache,
            )
            _append_repeat_dynamic_tables(
                rendered_region=rendered_region,
                item=item,
                block=block,
                section_container_width_hwpunit=region_container_widths_hwpunit[region_index],
                table_style_source=table_style_source,
                header_root=header_root,
                style_catalog=style_catalog,
                id_allocator=id_allocator,
                warnings=warnings,
                render_options=render_options,
                centered_para_style_cache=centered_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                anchor_paragraph=_paragraph_before_insert_target(paragraph_parent, insert_at),
            )
            _apply_repeat_bound_pagination_directives_to_paragraphs(
                rendered_region,
                pagination_directives=repeat_pagination_directives_by_block.get(block.spec.block_id, []),
                header_root=header_root,
                style_catalog=style_catalog,
                page_break_para_style_cache=page_break_para_style_cache,
            )
            for rendered_paragraph in rendered_region:
                _strip_linesegarray(rendered_paragraph)
                paragraph_parent.insert(insert_at, rendered_paragraph)
                _strip_ancestor_table_host_linesegarrays_for_node(rendered_paragraph)
                insert_at += 1
            insert_offsets[region_index] = insert_at


def _render_table_row_repeat_block(
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    items: list[dict[str, Any]],
    warnings: list[str],
    *,
    child_blocks_by_parent: dict[str, list[AssemblyBlock]],
    repeat_pagination_directives_by_block: dict[str, list[PaginationDirectiveSpec]],
    rendered_repeat_counts: dict[str, int],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    derived_para_style_cache: dict[tuple[str | None, int, int, int], str | None],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    template_id: str | None,
) -> None:
    row_entries = _locate_row_regions(section_roots, block)
    _remove_scope_paths(section_roots, block.spec.marker_scope_paths)
    if not row_entries:
        return

    for _section_root, _table_element, row_element in row_entries:
        row_parent = row_element.getparent()
        if row_parent is None:
            continue
        insert_at = row_parent.index(row_element)
        row_parent.remove(row_element)
        if not items:
            continue

        for item in items:
            row_clone = deepcopy(row_element)
            _reassign_clone_ids(row_clone, id_allocator)
            _render_row_clone(
                row_clone=row_clone,
                section_roots=section_roots,
                block=block,
                item=item,
                warnings=warnings,
                child_blocks_by_parent=child_blocks_by_parent,
                repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
                rendered_repeat_counts=rendered_repeat_counts,
                id_allocator=id_allocator,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                derived_para_style_cache=derived_para_style_cache,
                centered_para_style_cache=centered_para_style_cache,
                page_break_para_style_cache=page_break_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                render_options=render_options,
                table_style_source=table_style_source,
                template_id=template_id,
            )
            _sync_major_work_department_row_height(
                row_clone=row_clone,
                block=block,
                item=item,
                header_root=header_root,
                style_catalog=style_catalog,
            )
            row_parent.insert(insert_at, row_clone)
            if block.spec.block_id == "과목록" and isinstance(item.get("계목록"), list):
                _normalize_major_work_work_box_borders(row_parent)
                _set_table_height_from_direct_rows(row_parent)
            _strip_ancestor_table_host_linesegarrays_for_node(row_clone)
            insert_at += 1


def _apply_repeat_item_static_text_overrides(
    rendered_region: list[etree._Element],
    *,
    block: AssemblyBlock,
    item: dict[str, Any],
    repeat_index: int,
    repeat_count: int,
) -> None:
    if block.spec.block_id != "붙임목록":
        return
    label_override = str(item.get("붙임라벨", "")).strip()
    if label_override:
        appendix_label = label_override
    elif repeat_count > 1:
        appendix_label = f"붙임{repeat_index}"
    else:
        appendix_label = "붙임"

    if _replace_appendix_label_in_rendered_region(
        rendered_region,
        appendix_label=appendix_label,
    ):
        return

    appendix_name = str(item.get("붙임명", "")).strip()
    for paragraph in rendered_region:
        if _replace_appendix_label_in_rendered_paragraph(
            paragraph,
            appendix_name=appendix_name,
            appendix_label=appendix_label,
        ):
            break


def _replace_appendix_label_in_rendered_region(
    rendered_region: list[etree._Element],
    *,
    appendix_label: str,
) -> bool:
    for paragraph in rendered_region:
        table = next(iter(paragraph.xpath("./hp:run/hp:tbl", namespaces=NS)), None)
        if table is None:
            continue
        first_cell = next(iter(table.xpath("./hp:tr[1]/hp:tc[1]", namespaces=NS)), None)
        if first_cell is None:
            continue
        cell_paragraphs = first_cell.xpath(".//hp:p", namespaces=NS)
        if not cell_paragraphs:
            continue
        return _overwrite_paragraph_text(cell_paragraphs[0], appendix_label)
    return False


def _replace_appendix_label_in_rendered_paragraph(
    paragraph: etree._Element,
    *,
    appendix_name: str,
    appendix_label: str,
) -> bool:
    text_nodes = paragraph.xpath(".//hp:t", namespaces=NS)
    if appendix_name and not any(appendix_name in "".join(node.itertext()) for node in text_nodes):
        return False

    for text_node in text_nodes:
        text = "".join(text_node.itertext())
        if text.strip() != "붙임":
            continue
        if text_node.text is None:
            continue
        text_node.text = text.replace("붙임", appendix_label, 1)
        target_paragraph = next(
            (
                ancestor
                for ancestor in (text_node, *text_node.iterancestors())
                if etree.QName(ancestor).localname == "p"
            ),
            None,
        )
        if target_paragraph is not None:
            _strip_linesegarray(target_paragraph)
            _strip_ancestor_table_host_linesegarrays_for_node(target_paragraph)
        _strip_linesegarray(paragraph)
        _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
        return True
    return False


def _overwrite_paragraph_text(paragraph: etree._Element, replacement_text: str) -> bool:
    text_nodes = paragraph.xpath(".//hp:t", namespaces=NS)
    if not text_nodes:
        return False

    first_text_node = text_nodes[0]
    first_text_node.text = replacement_text
    for text_node in text_nodes[1:]:
        text_node.text = ""

    _strip_linesegarray(paragraph)
    _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
    return True


def _group_occurrences_by_source_scope(
    fields: list[ScopedFieldRef],
    retained_scope_paths: list[str],
) -> dict[str, list[AssemblyOccurrence]]:
    grouped: dict[str, list[AssemblyOccurrence]] = {}
    retained_set = set(retained_scope_paths)
    for field in fields:
        for occurrence in field.occurrences:
            target_scope_path = occurrence.scope_path
            if target_scope_path not in retained_set:
                target_scope_path = _nearest_retained_scope_path(target_scope_path, retained_scope_paths)
            grouped.setdefault(target_scope_path, []).append(occurrence)
    return grouped


def _build_repeat_replacements(
    item: dict[str, Any],
    occurrences: list[AssemblyOccurrence] | None,
    *,
    block: AssemblyBlock,
    template_id: str | None,
) -> dict[str, str]:
    replacements: dict[str, str] = {}
    if not occurrences:
        return replacements
    normalized_to_original = {_normalize_identifier(str(candidate)): candidate for candidate in item}
    for occurrence in occurrences:
        value = None
        for candidate in (occurrence.field_key, occurrence.field_label):
            if candidate in item:
                value = item[candidate]
                break
            original = normalized_to_original.get(_normalize_identifier(candidate))
            if original is not None:
                value = item[original]
                break
        if value is None:
            value = ""
        replacements[occurrence.raw_token] = _normalize_repeat_replacement_value(
            str(value),
            block=block,
            occurrence=occurrence,
            template_id=template_id,
        )
    return replacements


def _normalize_repeat_replacement_value(
    value: str,
    *,
    block: AssemblyBlock,
    occurrence: AssemblyOccurrence,
    template_id: str | None,
) -> str:
    if _is_press_release_body_text_field(
        field_key=occurrence.field_key,
        template_id=template_id,
        block=block,
    ):
        return value
    return normalize_dates_in_text(value)


def _render_paragraph_variants(
    *,
    template_paragraph: etree._Element,
    block: AssemblyBlock,
    item: dict[str, Any],
    occurrences: list[AssemblyOccurrence],
    warnings: list[str],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    template_id: str | None,
) -> list[etree._Element]:
    if not occurrences:
        clone = deepcopy(template_paragraph)
        _reassign_clone_ids(clone, id_allocator)
        return [clone]

    values_by_occurrence: dict[str, Any] = {}
    normalized_to_original = {_normalize_identifier(str(candidate)): candidate for candidate in item}
    for occurrence in occurrences:
        value = None
        for candidate in (occurrence.field_key, occurrence.field_label):
            if candidate in item:
                value = item[candidate]
                break
            original = normalized_to_original.get(_normalize_identifier(candidate))
            if original is not None:
                value = item[original]
                break
        values_by_occurrence[occurrence.occurrence_id] = value

    list_occurrences = [
        occurrence
        for occurrence in occurrences
        if isinstance(values_by_occurrence.get(occurrence.occurrence_id), list)
    ]
    if not list_occurrences:
        clone = deepcopy(template_paragraph)
        _reassign_clone_ids(clone, id_allocator)
        replacements = _build_repeat_replacements(
            item,
            occurrences,
            block=block,
            template_id=template_id,
        )
        occurrences_by_token = {occurrence.raw_token: occurrence for occurrence in occurrences}
        normalize_major_work_item_label_replacements(
            block=block,
            replacements=replacements,
            occurrences_by_token=occurrences_by_token,
        )
        if _should_omit_empty_repeat_paragraph(template_paragraph, occurrences, replacements):
            return []
        for raw_token, replacement in replacements.items():
            _replace_token_in_paragraph(
                clone,
                raw_token,
                replacement,
                occurrence=occurrences_by_token.get(raw_token),
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                render_options=render_options,
            )
        if occurrences:
            _register_paragraph_adjustment_context(
                paragraph_adjustment_contexts,
                paragraph=clone,
                occurrences=list(occurrences),
                replacements_by_token=replacements,
            )
        return [clone]

    if len(list_occurrences) > 1:
        warnings.append(
            "한 문단에 여러 개의 목록형 필드가 있어 첫 번째 목록만 사용했어요. "
            f"문단 ID: {template_paragraph.get('id', '')}"
        )
    list_occurrence = list_occurrences[0]
    list_values = values_by_occurrence.get(list_occurrence.occurrence_id) or []
    if not isinstance(list_values, list):
        list_values = [list_values]

    clones: list[etree._Element] = []
    for list_value in list_values:
        clone = deepcopy(template_paragraph)
        _reassign_clone_ids(clone, id_allocator)
        replacements = _build_repeat_replacements(
            item,
            occurrences,
            block=block,
            template_id=template_id,
        )
        replacements[list_occurrence.raw_token] = (
            ""
            if list_value is None
            else _normalize_repeat_replacement_value(
                str(list_value),
                block=block,
                occurrence=list_occurrence,
                template_id=template_id,
            )
        )
        occurrences_by_token = {occurrence.raw_token: occurrence for occurrence in occurrences}
        if _should_omit_empty_repeat_paragraph(template_paragraph, occurrences, replacements):
            continue
        for raw_token, replacement in replacements.items():
            _replace_token_in_paragraph(
                clone,
                raw_token,
                replacement,
                occurrence=occurrences_by_token.get(raw_token),
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                render_options=render_options,
            )
        if occurrences:
            _register_paragraph_adjustment_context(
                paragraph_adjustment_contexts,
                paragraph=clone,
                occurrences=list(occurrences),
                replacements_by_token=dict(replacements),
            )
        clones.append(clone)
    return clones


def _should_omit_empty_repeat_paragraph(
    template_paragraph: etree._Element,
    occurrences: list[AssemblyOccurrence],
    replacements: dict[str, str],
) -> bool:
    if not occurrences or not replacements:
        return False
    if any(str(value or "").strip() for value in replacements.values()):
        return False

    paragraph_text = _get_direct_paragraph_text(template_paragraph).strip()
    if not paragraph_text:
        return False

    token_candidates: set[str] = set()
    for occurrence in occurrences:
        for candidate in _replacement_token_candidates(occurrence.raw_token, occurrence=occurrence):
            normalized_candidate = str(candidate or "").strip()
            if normalized_candidate:
                token_candidates.add(normalized_candidate)
    return paragraph_text in token_candidates


def _render_nested_repeat_blocks(
    paragraph_clones: list[etree._Element],
    *,
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    item: dict[str, Any],
    warnings: list[str],
    child_blocks_by_parent: dict[str, list[AssemblyBlock]],
    repeat_pagination_directives_by_block: dict[str, list[PaginationDirectiveSpec]],
    rendered_repeat_counts: dict[str, int],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    derived_para_style_cache: dict[tuple[str | None, int, int, int], str | None],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    template_id: str | None,
) -> None:
    child_blocks = child_blocks_by_parent.get(block.spec.block_id, [])
    if not child_blocks:
        return

    local_paragraphs = _iter_local_fragment_paragraphs(paragraph_clones)
    grouped_contexts: dict[int, tuple[object, list[etree._Element]]] = {}
    for parent, paragraph in local_paragraphs:
        parent_key = id(parent)
        if parent_key not in grouped_contexts:
            grouped_contexts[parent_key] = (parent, [])
        grouped_contexts[parent_key][1].append(paragraph)

    for child_block in child_blocks:
        if block.spec.repeat_target == "table_row" and child_block.spec.repeat_target == "table_row":
            warnings.append(
                f"'{block.spec.block_id}' 안의 '{child_block.spec.block_id}' 표 행 반복은 아직 지원하지 않아요. "
                "해당 하위 반복은 넣지 않았습니다."
            )
            continue
        child_items = _normalize_repeat_items_from_item(item, child_block, warnings)
        rendered_repeat_counts[child_block.spec.block_id] = rendered_repeat_counts.get(
            child_block.spec.block_id,
            0,
        ) + len(child_items)
        for parent_container, paragraphs in grouped_contexts.values():
            _render_local_block_in_parent(
                parent_container=parent_container,
                paragraphs=paragraphs,
                section_roots=section_roots,
                block=child_block,
                items=child_items,
                warnings=warnings,
                child_blocks_by_parent=child_blocks_by_parent,
                repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
                rendered_repeat_counts=rendered_repeat_counts,
                id_allocator=id_allocator,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                derived_para_style_cache=derived_para_style_cache,
                centered_para_style_cache=centered_para_style_cache,
                page_break_para_style_cache=page_break_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                render_options=render_options,
                table_style_source=table_style_source,
                template_id=template_id,
            )


def _render_local_block_in_parent(
    *,
    parent_container: object,
    paragraphs: list[etree._Element],
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    items: list[dict[str, Any]],
    warnings: list[str],
    child_blocks_by_parent: dict[str, list[AssemblyBlock]],
    repeat_pagination_directives_by_block: dict[str, list[PaginationDirectiveSpec]],
    rendered_repeat_counts: dict[str, int],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    derived_para_style_cache: dict[tuple[str | None, int, int, int], str | None],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    template_id: str | None,
) -> None:
    marker_pairs = _find_local_block_marker_pairs(paragraphs, block.spec.label)
    if not marker_pairs:
        return

    retained_scope_paths = _collapse_scope_paths(block.spec.paragraph_scope_paths)
    occurrence_groups = _group_occurrences_by_source_scope(block.item_fields, retained_scope_paths)
    paragraph_scope_paths = list(occurrence_groups) or retained_scope_paths

    for start_index, end_index in reversed(marker_pairs):
        marker_start = paragraphs[start_index]
        marker_end = paragraphs[end_index]
        paragraph_parent = marker_start.getparent()
        use_detached_parent = paragraph_parent is None and isinstance(parent_container, list)
        if not use_detached_parent:
            if paragraph_parent is None or marker_end.getparent() is not paragraph_parent:
                continue

        body_paragraphs = paragraphs[start_index + 1 : end_index]
        local_template_pairs = [
            (paragraph_scope_paths[min(index, len(paragraph_scope_paths) - 1)], paragraph)
            for index, paragraph in enumerate(body_paragraphs)
        ]

        if use_detached_parent:
            if marker_end in parent_container:
                parent_container.remove(marker_end)
            if marker_start in parent_container:
                parent_container.remove(marker_start)
        else:
            paragraph_parent.remove(marker_end)
            paragraph_parent.remove(marker_start)

        if not items:
            if use_detached_parent:
                for paragraph in list(body_paragraphs):
                    if paragraph in parent_container:
                        parent_container.remove(paragraph)
            else:
                for paragraph in reversed(body_paragraphs):
                    if paragraph.getparent() is paragraph_parent:
                        paragraph_parent.remove(paragraph)
            continue

        if use_detached_parent:
            surviving_body_paragraphs = [paragraph for paragraph in body_paragraphs if paragraph in parent_container]
            insert_at = (
                parent_container.index(surviving_body_paragraphs[0])
                if surviving_body_paragraphs
                else min(start_index, len(parent_container))
            )
            for paragraph in surviving_body_paragraphs:
                parent_container.remove(paragraph)
        else:
            insert_at = paragraph_parent.index(body_paragraphs[0]) if body_paragraphs else len(paragraph_parent)
            for paragraph in reversed(body_paragraphs):
                if paragraph.getparent() is paragraph_parent:
                    paragraph_parent.remove(paragraph)

        section_root = section_roots[block.spec.start_section_index]
        section_container_width_hwpunit = _resolve_repeat_markdown_table_section_width_hwpunit(
            section_root=section_root,
            page_width_basis=render_options.tables.repeat_markdown.width.page_width_basis,
        )
        for child_item_index, child_item in enumerate(items, start=1):
            rendered_region: list[etree._Element] = []
            for scope_path, template_paragraph in local_template_pairs:
                paragraph_occurrences = occurrence_groups.get(scope_path, [])
                rendered_region.extend(
                    _render_paragraph_variants(
                        template_paragraph=template_paragraph,
                        block=block,
                        item=child_item,
                        occurrences=paragraph_occurrences,
                        warnings=warnings,
                        id_allocator=id_allocator,
                        header_root=header_root,
                        style_catalog=style_catalog,
                        derived_style_cache=derived_style_cache,
                        paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                        render_options=render_options,
                        template_id=template_id,
                    )
                )
            _render_nested_repeat_blocks(
                rendered_region,
                section_roots=section_roots,
                block=block,
                item=child_item,
                warnings=warnings,
                child_blocks_by_parent=child_blocks_by_parent,
                repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
                rendered_repeat_counts=rendered_repeat_counts,
                id_allocator=id_allocator,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                derived_para_style_cache=derived_para_style_cache,
                centered_para_style_cache=centered_para_style_cache,
                page_break_para_style_cache=page_break_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                render_options=render_options,
                table_style_source=table_style_source,
                template_id=template_id,
            )
            _apply_inline_pagination_markers_to_paragraphs(
                rendered_region,
                header_root=header_root,
                style_catalog=style_catalog,
                page_break_para_style_cache=page_break_para_style_cache,
            )
            _append_repeat_dynamic_tables(
                rendered_region=rendered_region,
                item=child_item,
                block=block,
                section_container_width_hwpunit=section_container_width_hwpunit,
                table_style_source=table_style_source,
                header_root=header_root,
                style_catalog=style_catalog,
                id_allocator=id_allocator,
                warnings=warnings,
                render_options=render_options,
                centered_para_style_cache=centered_para_style_cache,
                paragraph_adjustment_contexts=paragraph_adjustment_contexts,
                anchor_paragraph=_paragraph_before_insert_target(
                    parent_container if use_detached_parent else paragraph_parent,
                    insert_at,
                ),
            )
            _apply_repeat_bound_pagination_directives_to_paragraphs(
                rendered_region,
                pagination_directives=repeat_pagination_directives_by_block.get(block.spec.block_id, []),
                header_root=header_root,
                style_catalog=style_catalog,
                page_break_para_style_cache=page_break_para_style_cache,
            )
            for rendered_paragraph in rendered_region:
                _strip_linesegarray(rendered_paragraph)
                if use_detached_parent:
                    parent_container.insert(insert_at, rendered_paragraph)
                else:
                    paragraph_parent.insert(insert_at, rendered_paragraph)
                    _strip_ancestor_table_host_linesegarrays_for_node(rendered_paragraph)
                insert_at += 1


def _render_row_clone(
    *,
    row_clone: etree._Element,
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    item: dict[str, Any],
    warnings: list[str],
    child_blocks_by_parent: dict[str, list[AssemblyBlock]],
    repeat_pagination_directives_by_block: dict[str, list[PaginationDirectiveSpec]],
    rendered_repeat_counts: dict[str, int],
    id_allocator: dict[str, int],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    derived_para_style_cache: dict[tuple[str | None, int, int, int], str | None],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    template_id: str | None,
) -> None:
    local_paragraphs = [paragraph for _, paragraph in _iter_local_fragment_paragraphs(_iter_row_paragraphs(row_clone))]
    seen_ids: set[int] = set()
    unique_paragraphs: list[etree._Element] = []
    for paragraph in local_paragraphs:
        if id(paragraph) in seen_ids:
            continue
        seen_ids.add(id(paragraph))
        unique_paragraphs.append(paragraph)

    occurrence_groups = _group_occurrences_by_source_scope(
        block.item_fields,
        _collapse_scope_paths(block.spec.paragraph_scope_paths),
    )
    scope_paths = list(occurrence_groups) or _collapse_scope_paths(block.spec.paragraph_scope_paths)
    for index, paragraph in enumerate(unique_paragraphs):
        source_scope_path = scope_paths[min(index, len(scope_paths) - 1)] if scope_paths else ""
        paragraph_occurrences = occurrence_groups.get(source_scope_path, [])
        replacements = _build_repeat_replacements(
            item,
            paragraph_occurrences,
            block=block,
            template_id=template_id,
        )
        occurrences_by_token = {occurrence.raw_token: occurrence for occurrence in paragraph_occurrences}
        normalize_major_work_item_label_replacements(
            block=block,
            replacements=replacements,
            occurrences_by_token=occurrences_by_token,
        )
        for raw_token, replacement in replacements.items():
            _replace_token_in_paragraph(
                paragraph,
                raw_token,
                replacement,
                occurrence=occurrences_by_token.get(raw_token),
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                render_options=render_options,
            )
        if paragraph_occurrences:
            _register_paragraph_adjustment_context(
                paragraph_adjustment_contexts,
                paragraph=paragraph,
                occurrences=list(paragraph_occurrences),
                replacements_by_token=replacements,
            )

    _remove_local_block_markers(unique_paragraphs, block.spec.label)
    _render_nested_repeat_blocks(
        _iter_row_paragraphs(row_clone),
        section_roots=section_roots,
        block=block,
        item=item,
        warnings=warnings,
        child_blocks_by_parent=child_blocks_by_parent,
        repeat_pagination_directives_by_block=repeat_pagination_directives_by_block,
        rendered_repeat_counts=rendered_repeat_counts,
        id_allocator=id_allocator,
        header_root=header_root,
        style_catalog=style_catalog,
        derived_style_cache=derived_style_cache,
        derived_para_style_cache=derived_para_style_cache,
        centered_para_style_cache=centered_para_style_cache,
        page_break_para_style_cache=page_break_para_style_cache,
        paragraph_adjustment_contexts=paragraph_adjustment_contexts,
        render_options=render_options,
        table_style_source=table_style_source,
        template_id=template_id,
    )
    post_render_local_paragraphs = [paragraph for _, paragraph in _iter_local_fragment_paragraphs(_iter_row_paragraphs(row_clone))]
    seen_ids.clear()
    unique_post_render_paragraphs: list[etree._Element] = []
    for paragraph in post_render_local_paragraphs:
        if id(paragraph) in seen_ids:
            continue
        seen_ids.add(id(paragraph))
        unique_post_render_paragraphs.append(paragraph)
    _apply_inline_pagination_markers_to_paragraphs(
        unique_post_render_paragraphs,
        header_root=header_root,
        style_catalog=style_catalog,
        page_break_para_style_cache=page_break_para_style_cache,
    )
    _apply_repeat_bound_pagination_directives_to_paragraphs(
        unique_post_render_paragraphs,
        pagination_directives=repeat_pagination_directives_by_block.get(block.spec.block_id, []),
        header_root=header_root,
        style_catalog=style_catalog,
        page_break_para_style_cache=page_break_para_style_cache,
    )


def _iter_row_paragraphs(row_element: etree._Element) -> list[etree._Element]:
    return row_element.xpath(".//hp:tc/hp:subList/hp:p", namespaces=NS)


def _append_repeat_dynamic_tables(
    *,
    rendered_region: list[etree._Element],
    item: dict[str, Any],
    block: AssemblyBlock,
    section_container_width_hwpunit: int,
    table_style_source: Path | None,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    id_allocator: dict[str, int],
    warnings: list[str],
    render_options: ResolvedTemplateRenderPolicy,
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    anchor_paragraph: etree._Element | None = None,
) -> None:
    if item.get("_suppress_marker_only_paragraphs"):
        suppressed_paragraph_ids = {
            id(paragraph) for paragraph in rendered_region if _paragraph_is_marker_only(paragraph)
        }
        if suppressed_paragraph_ids:
            rendered_region[:] = [
                paragraph
                for paragraph in rendered_region
                if id(paragraph) not in suppressed_paragraph_ids
            ]
            for paragraph_id in suppressed_paragraph_ids:
                paragraph_adjustment_contexts.pop(paragraph_id, None)
    insert_at = _repeat_markdown_table_insert_index(
        rendered_region,
        insert_before_footnotes=render_options.tables.repeat_markdown.insert_before_footnotes,
    )
    for table_index, table_payload in enumerate(
        _extract_repeat_dynamic_tables(item, block_id=block.spec.block_id, warnings=warnings),
        start=1,
    ):
        try:
            table_id = f"{block.spec.block_id}_dynamic_table_{table_index}"
            table_spec = _normalize_dynamic_table_payload(
                table_payload=table_payload,
                table_id=table_id,
                width_policy=render_options.tables.repeat_markdown.column_width_policy,
                treat_as_char=render_options.tables.repeat_markdown.treat_as_char,
            )
            table_width_hwpunit = _resolve_repeat_markdown_table_width_hwpunit(
                rendered_region=rendered_region,
                insert_at=insert_at,
                section_container_width_hwpunit=section_container_width_hwpunit,
                style_catalog=style_catalog,
                width_mode=render_options.tables.repeat_markdown.width.mode,
                width_fallback=render_options.tables.repeat_markdown.width.fallback,
                anchor_paragraph=anchor_paragraph,
            )
            table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = (
                "RIGHT"
                if table_width_hwpunit is not None
                and render_options.tables.repeat_markdown.width.mode == "previous_bullet_indent"
                else None
            )
            if is_press_release_body_dynamic_table_block(block):
                table_width_hwpunit = estimate_table_content_width_hwpunit(
                    table_style_source,
                    table_spec,
                    max_width_hwpunit=section_container_width_hwpunit,
                )
                table_horz_align = "CENTER"
            table_paragraph = _render_dynamic_table_payload(
                table_style_source=table_style_source,
                table_payload=table_spec,
                table_id=table_id,
                target_header_root=header_root,
                table_width_hwpunit=table_width_hwpunit,
                width_policy=render_options.tables.repeat_markdown.column_width_policy,
                treat_as_char=render_options.tables.repeat_markdown.treat_as_char,
                table_horz_align=table_horz_align,
            )
            if table_horz_align == "CENTER":
                centered_para_pr_id_ref = _resolve_centered_para_pr_id(
                    base_para_pr_id_ref=table_paragraph.get("paraPrIDRef"),
                    header_root=header_root,
                    style_catalog=style_catalog,
                    centered_para_style_cache=centered_para_style_cache,
                )
                if centered_para_pr_id_ref is not None:
                    table_paragraph.set("paraPrIDRef", centered_para_pr_id_ref)
        except ValueError:
            warnings.append(
                f"'{block.spec.block_id}' 항목 안의 표를 만들지 못해 해당 표는 넣지 않았어요."
            )
            continue
        _reassign_clone_ids(table_paragraph, id_allocator)
        rendered_region.insert(insert_at, table_paragraph)
        insert_at += 1
        _refresh_style_catalog_in_place(style_catalog=style_catalog, header_root=header_root)


def _extract_repeat_dynamic_tables(
    item: dict[str, Any],
    *,
    block_id: str,
    warnings: list[str],
) -> list[str | TableSpec]:
    tables: list[str | TableSpec] = []
    for key in ("_markdown_tables", "markdown_tables"):
        raw_value = item.get(key)
        if raw_value is None:
            continue
        if isinstance(raw_value, str):
            candidate_values = [raw_value]
        elif isinstance(raw_value, list):
            candidate_values = raw_value
        else:
            continue
        for candidate in candidate_values:
            if not isinstance(candidate, str):
                continue
            stripped = candidate.strip()
            if stripped.startswith("|"):
                tables.append(candidate)
    for key in ("table", "tables", "_tables"):
        raw_value = item.get(key)
        if raw_value is None:
            continue
        if key == "table" or isinstance(raw_value, TableSpec) or isinstance(raw_value, dict):
            candidate_values = [raw_value]
        elif isinstance(raw_value, list):
            candidate_values = raw_value
        else:
            warnings.append(
                f"'{block_id}' 항목의 '{key}' 표 데이터 형식이 맞지 않아 해당 표는 넣지 않았어요."
            )
            continue
        for candidate in candidate_values:
            try:
                tables.append(_normalize_table_spec(candidate, field_key=f"{block_id}.{key}"))
            except ValueError:
                warnings.append(
                    f"'{block_id}' 항목의 표 데이터가 필요한 형식과 맞지 않아 해당 표는 넣지 않았어요."
                )
    return tables


def _paragraph_is_marker_only(paragraph: etree._Element) -> bool:
    text = "".join(paragraph.xpath(".//hp:t/text()", namespaces=NS)).strip()
    return text in {"◦", "∙", "•", "-", "–", "—", "▸", "※"}


def _paragraph_before_insert_target(
    container: etree._Element | list[etree._Element],
    insert_at: int,
) -> etree._Element | None:
    if insert_at <= 0:
        return None
    if isinstance(container, list):
        if insert_at > len(container):
            return None
        candidate = container[insert_at - 1]
        return candidate if etree.QName(candidate).localname == "p" else None
    children = list(container)
    if insert_at > len(children):
        return None
    candidate = children[insert_at - 1]
    return candidate if etree.QName(candidate).localname == "p" else None


def _apply_inline_pagination_markers_to_paragraphs(
    paragraphs: list[etree._Element],
    *,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
) -> None:
    marker_indexes: list[int] = []
    for index, paragraph in enumerate(paragraphs):
        if _parse_pagination_directive(_get_direct_paragraph_text(paragraph).strip()) != "page_break_before":
            continue
        target_paragraph = _resolve_local_pagination_target_paragraph(
            paragraphs=paragraphs,
            start_index=index + 1,
        )
        if target_paragraph is not None:
            target_para_pr_id_ref = _resolve_para_pr_id_with_page_break_before(
                base_para_pr_id_ref=target_paragraph.get("paraPrIDRef"),
                page_break_before=True,
                header_root=header_root,
                style_catalog=style_catalog,
                page_break_para_style_cache=page_break_para_style_cache,
            )
            if target_para_pr_id_ref is not None:
                target_paragraph.set("paraPrIDRef", target_para_pr_id_ref)
                _strip_linesegarray(target_paragraph)
                _strip_ancestor_table_host_linesegarrays_for_node(target_paragraph)
        marker_indexes.append(index)

    for index in reversed(marker_indexes):
        paragraph = paragraphs.pop(index)
        parent = paragraph.getparent()
        if parent is not None and paragraph in parent:
            parent.remove(paragraph)


def _apply_repeat_bound_pagination_directives_to_paragraphs(
    paragraphs: list[etree._Element],
    *,
    pagination_directives: list[PaginationDirectiveSpec],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
) -> None:
    for directive in pagination_directives:
        target_paragraph = _resolve_repeat_bound_pagination_target_paragraph(
            paragraphs=paragraphs,
            target_kind=directive.target_kind,
        )
        if target_paragraph is None:
            continue
        target_para_pr_id_ref = _resolve_para_pr_id_with_page_break_before(
            base_para_pr_id_ref=target_paragraph.get("paraPrIDRef"),
            page_break_before=directive.action == "page_break_before",
            header_root=header_root,
            style_catalog=style_catalog,
            page_break_para_style_cache=page_break_para_style_cache,
        )
        if target_para_pr_id_ref is not None:
            target_paragraph.set("paraPrIDRef", target_para_pr_id_ref)
            _strip_linesegarray(target_paragraph)
            _strip_ancestor_table_host_linesegarrays_for_node(target_paragraph)


def _resolve_local_pagination_target_paragraph(
    *,
    paragraphs: list[etree._Element],
    start_index: int,
) -> etree._Element | None:
    for paragraph in paragraphs[start_index:]:
        if _parse_pagination_directive(_get_direct_paragraph_text(paragraph).strip()) is not None:
            continue
        return paragraph
    return None


def _resolve_repeat_bound_pagination_target_paragraph(
    *,
    paragraphs: list[etree._Element],
    target_kind: str,
) -> etree._Element | None:
    for paragraph in paragraphs:
        if _parse_pagination_directive(_get_direct_paragraph_text(paragraph).strip()) is not None:
            continue
        if target_kind == "table_host_paragraph":
            if paragraph.xpath("./hp:run/hp:tbl", namespaces=NS):
                return paragraph
            continue
        return paragraph
    return None


def _repeat_markdown_table_insert_index(
    rendered_region: list[etree._Element],
    *,
    insert_before_footnotes: bool = True,
) -> int:
    if not insert_before_footnotes:
        return len(rendered_region)
    for index, paragraph in enumerate(rendered_region):
        paragraph_text = _get_direct_paragraph_text(paragraph)
        if _extract_footnote_anchor_prefix(paragraph_text) is not None:
            return index
    return len(rendered_region)


def _resolve_repeat_markdown_table_width_hwpunit(
    *,
    rendered_region: list[etree._Element],
    insert_at: int,
    section_container_width_hwpunit: int,
    style_catalog: dict[str, Any],
    width_mode: Literal["prototype", "previous_bullet_indent"] = "previous_bullet_indent",
    width_fallback: Literal["prototype"] = "prototype",
    anchor_paragraph: etree._Element | None = None,
) -> int | None:
    if width_mode == "prototype":
        return None
    if section_container_width_hwpunit <= 0:
        return None

    anchor_candidates: list[etree._Element] = []
    if insert_at > 0:
        anchor_candidates.extend(reversed(rendered_region[: min(insert_at, len(rendered_region))]))
    if anchor_paragraph is not None:
        anchor_candidates.append(anchor_paragraph)

    previous_paragraph: etree._Element | None = None
    bullet_anchor_prefix: str | None = None
    for candidate in anchor_candidates:
        candidate_prefix = _extract_bullet_anchor_prefix(_get_direct_paragraph_text(candidate))
        if candidate_prefix is None:
            continue
        previous_paragraph = candidate
        bullet_anchor_prefix = candidate_prefix
        break

    if previous_paragraph is None or bullet_anchor_prefix is None:
        return None

    indent_width_hwpunit = _measure_prefix_width_hwpunit(
        paragraph=previous_paragraph,
        prefix_text=bullet_anchor_prefix,
        style_catalog=style_catalog,
    )
    if indent_width_hwpunit <= 0:
        paragraph_layout = _paragraph_layout_from_style_catalog(
            style_catalog=style_catalog,
            para_pr_id_ref=previous_paragraph.get("paraPrIDRef"),
        )
        indent_width_hwpunit = _paragraph_first_line_start_hwpunit(paragraph_layout)
    if indent_width_hwpunit <= 0:
        return None if width_fallback == "prototype" else None
    container_width_hwpunit = _paragraph_container_width_hwpunit(
        paragraph=previous_paragraph,
        fallback_container_width_hwpunit=section_container_width_hwpunit,
    )
    if container_width_hwpunit <= 0:
        container_width_hwpunit = section_container_width_hwpunit
    if indent_width_hwpunit >= container_width_hwpunit:
        return None if width_fallback == "prototype" else None
    return max(container_width_hwpunit - indent_width_hwpunit, 1)


def _resolve_repeat_markdown_table_section_width_hwpunit(
    *,
    section_root: etree._Element,
    page_width_basis: Literal["page_minus_side_margins"],
) -> int:
    if page_width_basis == "page_minus_side_margins":
        return _page_body_width_excluding_side_margins_hwpunit(_page_layout_from_section(section_root))
    return _page_body_width_excluding_side_margins_hwpunit(_page_layout_from_section(section_root))


def _remove_local_block_markers(paragraphs: list[etree._Element], block_label: str) -> None:
    for paragraph in list(paragraphs):
        paragraph_text = _get_direct_paragraph_text(paragraph).strip()
        control_kind, control_label, _ = _parse_block_control_marker(paragraph_text)
        if control_kind is None or control_label != " ".join(block_label.split()):
            continue
        parent = paragraph.getparent()
        if parent is not None and paragraph in parent:
            parent.remove(paragraph)


def _remove_residual_repeat_control_markers(
    section_roots: list[etree._Element],
    repeat_blocks: list[AssemblyBlock],
) -> int:
    repeat_labels = {" ".join(block.spec.label.split()) for block in repeat_blocks}
    removed = 0
    for _, paragraph in list(_iter_all_document_paragraphs(section_roots)):
        paragraph_text = _get_direct_paragraph_text(paragraph).strip()
        control_kind, control_label, _ = _parse_block_control_marker(paragraph_text)
        if control_kind is None or control_label not in repeat_labels:
            continue
        parent = paragraph.getparent()
        if parent is None or paragraph not in parent:
            continue
        parent.remove(paragraph)
        removed += 1
    return removed


def _iter_all_document_paragraphs(
    section_roots: list[etree._Element],
) -> list[tuple[object, etree._Element]]:
    paragraphs: list[tuple[object, etree._Element]] = []
    for section_root in section_roots:
        for paragraph in section_root.xpath("./hp:p", namespaces=NS):
            parent = paragraph.getparent()
            paragraphs.append((parent if parent is not None else section_root, paragraph))
            paragraphs.extend(_iter_local_embedded_paragraphs(paragraph=paragraph, table_counter=[0]))
    return paragraphs


def _locate_row_regions(
    section_roots: list[etree._Element],
    block: AssemblyBlock,
) -> list[tuple[etree._Element, etree._Element, etree._Element]]:
    entries: list[tuple[etree._Element, etree._Element, etree._Element]] = []
    seen: set[tuple[int, int, int]] = set()
    for row_scope_path in block.spec.row_scope_paths:
        row_match = re.search(r"section_(\d{3}).*?/table_(\d{3})/row_(\d{2})$", row_scope_path)
        if row_match is None:
            continue
        section_index = int(row_match.group(1))
        table_index = int(row_match.group(2))
        row_index = int(row_match.group(3))
        key = (section_index, table_index, row_index)
        if key in seen or section_index >= len(section_roots):
            continue
        seen.add(key)
        section_root = section_roots[section_index]
        table_element = _find_table_element(section_root, table_index)
        row_element = _find_table_row_element(table_element, row_index)
        entries.append((section_root, table_element, row_element))
    return entries


def _find_local_block_marker_pairs(
    paragraphs: list[etree._Element],
    block_label: str,
) -> list[tuple[int, int]]:
    pairs: list[tuple[int, int]] = []
    open_indices: list[int] = []
    normalized_label = " ".join(block_label.split())
    for index, paragraph in enumerate(paragraphs):
        paragraph_text = _get_direct_paragraph_text(paragraph).strip()
        control_kind, control_label, _ = _parse_block_control_marker(paragraph_text)
        if control_label != normalized_label:
            continue
        if control_kind == "start":
            open_indices.append(index)
        elif control_kind == "end" and open_indices:
            pairs.append((open_indices.pop(), index))
    return pairs


def _iter_local_fragment_paragraphs(
    paragraphs: list[etree._Element],
) -> list[tuple[object, etree._Element]]:
    scoped: list[tuple[object, etree._Element]] = []
    table_counter = [0]
    for paragraph in paragraphs:
        parent = paragraph.getparent()
        scoped.append((parent if parent is not None else paragraphs, paragraph))
        scoped.extend(_iter_local_embedded_paragraphs(paragraph=paragraph, table_counter=table_counter))
    return scoped


def _get_direct_paragraph_text(paragraph: etree._Element) -> str:
    fragments: list[str] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            if etree.QName(child).localname != "t":
                continue
            fragments.append("".join(child.itertext()))
    return "".join(fragments)


def _iter_local_embedded_paragraphs(
    *,
    paragraph: etree._Element,
    table_counter: list[int],
) -> list[tuple[object, etree._Element]]:
    scoped: list[tuple[object, etree._Element]] = []
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                table_counter[0] += 1
                for row in child.xpath("./hp:tr", namespaces=NS):
                    for cell in row.xpath("./hp:tc", namespaces=NS):
                        sub_list = _find_child(cell, "subList")
                        if sub_list is None:
                            continue
                        for nested_paragraph in sub_list.xpath("./hp:p", namespaces=NS):
                            scoped.append((sub_list, nested_paragraph))
                            scoped.extend(
                                _iter_local_embedded_paragraphs(
                                    paragraph=nested_paragraph,
                                    table_counter=table_counter,
                                )
                            )
                continue
            if local_name != "ctrl":
                continue
            for control_name in ("header", "footer"):
                for control in child.xpath(f"./hp:{control_name}", namespaces=NS):
                    sub_list = _find_child(control, "subList")
                    if sub_list is None:
                        continue
                    for embedded_paragraph in sub_list.xpath("./hp:p", namespaces=NS):
                        scoped.append((sub_list, embedded_paragraph))
                        scoped.extend(
                            _iter_local_embedded_paragraphs(
                                paragraph=embedded_paragraph,
                                table_counter=table_counter,
                            )
                        )
    return scoped


def _locate_block_regions(
    section_roots: list[etree._Element],
    block: AssemblyBlock,
    *,
    retained_scope_paths: list[str] | None = None,
) -> list[tuple[etree._Element, list[tuple[str, etree._Element]]]]:
    spec = block.spec
    scoped_paragraphs: list[tuple[str, etree._Element]] = []
    seen_scope_paths: set[str] = set()
    scope_paths = retained_scope_paths or spec.paragraph_scope_paths or [
        occurrence.scope_path
        for field in block.item_fields
        for occurrence in field.occurrences
    ]
    for scope_path in scope_paths:
        if scope_path in seen_scope_paths:
            continue
        seen_scope_paths.add(scope_path)
        paragraph = _find_paragraph_by_scope_path_for_block(section_roots, scope_path)
        if paragraph is None:
            continue
        scoped_paragraphs.append((scope_path, paragraph))
    if not scoped_paragraphs:
        section_root = section_roots[spec.start_section_index]
        if spec.container_type == "body_paragraph":
            paragraph_parent = section_root
            paragraphs = section_root.xpath("./hp:p", namespaces=NS)
        else:
            paragraph_parent = _find_table_sub_list(section_root, spec.table_context)
            paragraphs = paragraph_parent.xpath("./hp:p", namespaces=NS)
        fallback = [
            (f"{spec.scope_path}/paragraph_{index:04d}", paragraph)
            for index, paragraph in enumerate(paragraphs[spec.start_paragraph_index : spec.end_paragraph_index + 1])
        ]
        return [(paragraph_parent, fallback)] if fallback else []

    regions: list[tuple[etree._Element, list[tuple[str, etree._Element]]]] = []
    current_parent: etree._Element | None = None
    current_region: list[tuple[str, etree._Element]] = []
    for scope_path, paragraph in scoped_paragraphs:
        paragraph_parent = paragraph.getparent()
        if current_parent is None or paragraph_parent is current_parent:
            current_parent = paragraph_parent
            current_region.append((scope_path, paragraph))
            continue
        regions.append((current_parent, current_region))
        current_parent = paragraph_parent
        current_region = [(scope_path, paragraph)]
    if current_parent is not None and current_region:
        regions.append((current_parent, current_region))
    return regions


def _collapse_scope_paths(scope_paths: list[str]) -> list[str]:
    retained: list[str] = []
    for scope_path in scope_paths:
        if any(scope_path.startswith(f"{existing}/") for existing in retained):
            continue
        retained.append(scope_path)
    return retained


def _nearest_retained_scope_path(scope_path: str, retained_scope_paths: list[str]) -> str:
    for retained_scope_path in retained_scope_paths:
        if scope_path == retained_scope_path or scope_path.startswith(f"{retained_scope_path}/"):
            return retained_scope_path
    return scope_path


def _find_paragraph_by_scope_path_for_block(
    section_roots: list[etree._Element],
    scope_path: str,
) -> etree._Element | None:
    match = re.match(r"section_(\d{3})/", scope_path)
    if match is None:
        return None
    section_index = int(match.group(1))
    if section_index >= len(section_roots):
        return None
    return _find_paragraph_by_scope_path(section_roots[section_index], section_index, scope_path)


def _find_paragraph_for_occurrence(
    section_roots: list[etree._Element],
    occurrence: AssemblyOccurrence,
) -> etree._Element:
    section_root = section_roots[occurrence.section_index]
    scoped_paragraph = _find_paragraph_by_scope_path(
        section_root,
        occurrence.section_index,
        occurrence.scope_path,
    )
    if scoped_paragraph is not None:
        return scoped_paragraph
    if occurrence.container_type == "body_paragraph":
        paragraphs = section_root.xpath("./hp:p", namespaces=NS)
    else:
        paragraph_parent = _find_table_sub_list(section_root, occurrence.table_context)
        paragraphs = paragraph_parent.xpath("./hp:p", namespaces=NS)
    try:
        return paragraphs[occurrence.paragraph_index]
    except IndexError as exc:
        raise DocumentReadError(
            f"Paragraph index {occurrence.paragraph_index} missing for occurrence {occurrence.occurrence_id}."
        ) from exc


def _remove_scope_paths(section_roots: list[etree._Element], scope_paths: list[str]) -> None:
    for scope_path in reversed(scope_paths):
        paragraph = _find_paragraph_by_scope_path_for_block(section_roots, scope_path)
        if paragraph is None:
            continue
        parent = paragraph.getparent()
        if parent is None:
            continue
        if paragraph in parent:
            parent.remove(paragraph)


def _empty_repeat_heading_scope_paths(block: AssemblyBlock) -> list[str]:
    """Remove only headings that are physically bound to this empty repeat block."""

    if block.spec.container_type != "body_paragraph":
        return block.spec.heading_scope_paths

    heading_scope_paths: list[str] = []
    for scope_path in block.spec.heading_scope_paths:
        position = _body_paragraph_position_from_scope_path(scope_path)
        if position is None:
            heading_scope_paths.append(scope_path)
            continue
        section_index, paragraph_index = position
        if section_index != block.spec.start_section_index:
            continue
        if paragraph_index == block.spec.start_paragraph_index - 1:
            heading_scope_paths.append(scope_path)
    return heading_scope_paths


def _body_paragraph_position_from_scope_path(scope_path: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"section_(\d{3})/paragraph_(\d{4})", scope_path)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _find_paragraph_by_scope_path(
    section_root: etree._Element,
    section_index: int,
    scope_path: str,
) -> etree._Element | None:
    paragraph_map = dict(_iter_section_scope_paragraphs(section_root, section_index))
    return paragraph_map.get(scope_path)


def _iter_section_scope_paragraphs(
    section_root: etree._Element,
    section_index: int,
) -> list[tuple[str, etree._Element]]:
    scoped: list[tuple[str, etree._Element]] = []
    table_counter = [0]
    for paragraph_index, paragraph in enumerate(section_root.xpath("./hp:p", namespaces=NS)):
        scope_path = f"section_{section_index:03d}/paragraph_{paragraph_index:04d}"
        scoped.append((scope_path, paragraph))
        scoped.extend(
            _iter_embedded_scope_paragraphs(
                paragraph=paragraph,
                section_index=section_index,
                parent_scope_path=scope_path,
                table_counter=table_counter,
            )
        )
    return scoped


def _iter_embedded_scope_paragraphs(
    *,
    paragraph: etree._Element,
    section_index: int,
    parent_scope_path: str,
    table_counter: list[int],
) -> list[tuple[str, etree._Element]]:
    scoped: list[tuple[str, etree._Element]] = []
    header_counter = 0
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                table_counter[0] += 1
                scoped.extend(
                    _iter_table_scope_paragraphs(
                        table_element=child,
                        section_index=section_index,
                        table_index=table_counter[0],
                        parent_scope_path=parent_scope_path,
                        table_counter=table_counter,
                    )
                )
                continue
            if local_name != "ctrl":
                continue
            for control_name in ("header", "footer"):
                controls = child.xpath(f"./hp:{control_name}", namespaces=NS)
                for control_index, control in enumerate(controls, start=header_counter):
                    sub_list = _find_child(control, "subList")
                    if sub_list is None:
                        continue
                    for paragraph_index, embedded_paragraph in enumerate(
                        sub_list.xpath("./hp:p", namespaces=NS),
                    ):
                        scope_path = (
                            f"section_{section_index:03d}/{control_name}_{control_index:03d}/"
                            f"paragraph_{paragraph_index:04d}"
                        )
                        scoped.append((scope_path, embedded_paragraph))
                        scoped.extend(
                            _iter_embedded_scope_paragraphs(
                                paragraph=embedded_paragraph,
                                section_index=section_index,
                                parent_scope_path=scope_path,
                                table_counter=table_counter,
                            )
                        )
                header_counter += len(controls)
    return scoped


def _iter_table_scope_paragraphs(
    *,
    table_element: etree._Element,
    section_index: int,
    table_index: int,
    parent_scope_path: str,
    table_counter: list[int],
) -> list[tuple[str, etree._Element]]:
    scoped: list[tuple[str, etree._Element]] = []
    for row_index, row in enumerate(table_element.xpath("./hp:tr", namespaces=NS)):
        for cell_index, cell in enumerate(row.xpath("./hp:tc", namespaces=NS)):
            cell_addr = _find_child(cell, "cellAddr")
            row_addr = _int_attr(cell_addr, "rowAddr", default=row_index)
            col_addr = _int_attr(cell_addr, "colAddr", default=cell_index)
            sub_list = _find_child(cell, "subList")
            if sub_list is None:
                continue
            for paragraph_index, nested_paragraph in enumerate(sub_list.xpath("./hp:p", namespaces=NS)):
                scope_path = (
                    f"{parent_scope_path}/table_{table_index:03d}/"
                    f"r{row_addr:02d}c{col_addr:02d}/paragraph_{paragraph_index:04d}"
                )
                scoped.append((scope_path, nested_paragraph))
                scoped.extend(
                    _iter_embedded_scope_paragraphs(
                        paragraph=nested_paragraph,
                        section_index=section_index,
                        parent_scope_path=scope_path,
                        table_counter=table_counter,
                    )
                )
    return scoped


def _find_table_sub_list(
    section_root: etree._Element,
    table_context: TableCellContext | None,
) -> etree._Element:
    if table_context is None:
        raise DocumentReadError("Table context is required for table-cell assembly.")
    table_element = _find_table_element(section_root, table_context.table_index)
    for row in table_element.xpath("./hp:tr", namespaces=NS):
        for cell in row.xpath("./hp:tc", namespaces=NS):
            cell_addr = _find_child(cell, "cellAddr")
            row_addr = _int_attr(cell_addr, "rowAddr")
            col_addr = _int_attr(cell_addr, "colAddr")
            if row_addr == table_context.row and col_addr == table_context.col:
                sub_list = _find_child(cell, "subList")
                if sub_list is None:
                    break
                return sub_list
    raise DocumentReadError(
        f"Failed to find table cell r{table_context.row}c{table_context.col} in table {table_context.table_index}."
    )


def _find_table_element(section_root: etree._Element, target_table_index: int) -> etree._Element:
    current_index = [0]
    for paragraph in section_root.xpath("./hp:p", namespaces=NS):
        table_element = _find_table_element_in_paragraph(
            paragraph=paragraph,
            target_table_index=target_table_index,
            current_index=current_index,
        )
        if table_element is not None:
            return table_element
    raise DocumentReadError(f"Failed to find table index {target_table_index} in section.")


def _find_table_element_in_paragraph(
    *,
    paragraph: etree._Element,
    target_table_index: int,
    current_index: list[int],
) -> etree._Element | None:
    for run in paragraph.xpath("./hp:run", namespaces=NS):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                current_index[0] += 1
                if current_index[0] == target_table_index:
                    return child
                nested_table = _find_table_element_in_table(
                    table_element=child,
                    target_table_index=target_table_index,
                    current_index=current_index,
                )
                if nested_table is not None:
                    return nested_table
                continue
            if local_name != "ctrl":
                continue
            for control_name in ("header", "footer"):
                for control in child.xpath(f"./hp:{control_name}", namespaces=NS):
                    sub_list = _find_child(control, "subList")
                    if sub_list is None:
                        continue
                    for embedded_paragraph in sub_list.xpath("./hp:p", namespaces=NS):
                        nested_table = _find_table_element_in_paragraph(
                            paragraph=embedded_paragraph,
                            target_table_index=target_table_index,
                            current_index=current_index,
                        )
                        if nested_table is not None:
                            return nested_table
    return None


def _find_table_element_in_table(
    *,
    table_element: etree._Element,
    target_table_index: int,
    current_index: list[int],
) -> etree._Element | None:
    for row in table_element.xpath("./hp:tr", namespaces=NS):
        for cell in row.xpath("./hp:tc", namespaces=NS):
            sub_list = _find_child(cell, "subList")
            if sub_list is None:
                continue
            for nested_paragraph in sub_list.xpath("./hp:p", namespaces=NS):
                nested_table = _find_table_element_in_paragraph(
                    paragraph=nested_paragraph,
                    target_table_index=target_table_index,
                    current_index=current_index,
                )
                if nested_table is not None:
                    return nested_table
    return None


def _find_table_row_element(table_element: etree._Element, target_row_index: int) -> etree._Element:
    for fallback_index, row in enumerate(table_element.xpath("./hp:tr", namespaces=NS)):
        first_cell = row.find(f"{{{PARA_NS}}}tc")
        cell_addr = _find_child(first_cell, "cellAddr") if first_cell is not None else None
        row_addr = _int_attr(cell_addr, "rowAddr", default=fallback_index)
        if row_addr == target_row_index:
            return row
    raise DocumentReadError(f"Failed to find row index {target_row_index} in table.")


@dataclass(frozen=True)
class _StyledCharacter:
    text: str
    bold: bool = False
    font_delta_hwpunit: int = 0
    superscript: bool = False
    text_color: str | None = None


@dataclass(frozen=True)
class _RenderedTextFragment:
    text: str
    bold: bool = False
    font_delta_hwpunit: int = 0
    superscript: bool = False
    text_color: str | None = None


def _replace_token_in_paragraph(
    paragraph: etree._Element,
    raw_token: str,
    value: str,
    *,
    occurrence: AssemblyOccurrence | None = None,
    prefix_text: str = "",
    parenthetical_shrink_enabled: bool = True,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    render_options: ResolvedTemplateRenderPolicy,
) -> bool:
    modified = False
    candidate_tokens: list[str] = []
    for candidate in _replacement_token_candidates(raw_token, occurrence=occurrence):
        if candidate and candidate not in candidate_tokens:
            candidate_tokens.append(candidate)
    target_paragraphs = [paragraph, *paragraph.xpath(".//hp:p", namespaces=NS)]
    for target_paragraph in target_paragraphs:
        paragraph_modified = False
        for run in list(target_paragraph.xpath("./hp:run", namespaces=NS)):
            text_nodes = [child for child in run if etree.QName(child).localname == "t"]
            if not text_nodes:
                continue
            text = "".join("".join(text_node.itertext()) for text_node in text_nodes)
            matched_token = next((candidate for candidate in candidate_tokens if candidate in text), None)
            if matched_token is None:
                continue
            replacement_runs = _build_replacement_runs(
                source_run=run,
                source_text=text,
                raw_token=matched_token,
                value=value,
                occurrence=occurrence,
                prefix_text=prefix_text,
                parenthetical_shrink_enabled=parenthetical_shrink_enabled,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                render_options=render_options,
            )
            run_parent = run.getparent()
            if run_parent is None:
                continue
            insert_at = run_parent.index(run)
            for replacement_run in replacement_runs:
                run_parent.insert(insert_at, replacement_run)
                insert_at += 1
            run_parent.remove(run)
            paragraph_modified = True
            modified = True
        if paragraph_modified:
            _strip_linesegarray(target_paragraph)
            if not _is_header_footer_descendant(target_paragraph):
                _strip_ancestor_table_host_linesegarrays_for_node(target_paragraph)
    if modified:
        _strip_linesegarray(paragraph)
        if not _is_header_footer_descendant(paragraph):
            _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
    return modified


def _is_header_footer_descendant(node: etree._Element) -> bool:
    return bool(node.xpath("ancestor::hp:header | ancestor::hp:footer", namespaces=NS))


def _replacement_token_candidates(
    raw_token: str,
    *,
    occurrence: AssemblyOccurrence | None,
) -> list[str]:
    candidates = [raw_token, raw_token.strip()]
    if occurrence is not None:
        for label in (occurrence.field_key, occurrence.field_label):
            if not label:
                continue
            candidates.extend(
                [
                    f"{{{{{label}}}}}",
                    f"{{{{ {label} }}}}",
                ]
            )
    return [candidate for candidate in candidates if candidate]


def _mixed_blocks_for_value(
    paragraph: etree._Element,
    occurrence: AssemblyOccurrence,
    value: str | TableSpec,
    *,
    warnings: list[str],
) -> list[TextBlock | MarkdownTableBlock | _DynamicTableSpecBlock] | None:
    if isinstance(value, TableSpec):
        if occurrence.container_type != "body_paragraph":
            warnings.append(
                f"'{occurrence.field_key}'에 표 데이터가 있지만 본문 문단 자리에서만 표를 넣을 수 있어요. "
                "해당 표는 넣지 않았습니다."
            )
            return None
        if paragraph.xpath("ancestor::hp:tbl", namespaces=NS):
            warnings.append(
                f"'{occurrence.field_key}'는 표 안의 자리라 자동 표 삽입을 할 수 없어요. "
                "해당 표는 넣지 않았습니다."
            )
            return None
        if not _paragraph_is_standalone_token(paragraph, occurrence.raw_token):
            warnings.append(
                f"'{occurrence.field_key}' 자리에는 표만 단독으로 있어야 해요. "
                "문장과 섞여 있어 해당 표는 넣지 않았습니다."
            )
            return None
        return [_DynamicTableSpecBlock(table_spec=value)]

    if occurrence.container_type != "body_paragraph":
        return None
    if paragraph.xpath("ancestor::hp:tbl", namespaces=NS):
        return None

    mixed_blocks = parse_mixed_markdown_blocks(value)
    if not any(isinstance(block, MarkdownTableBlock) for block in mixed_blocks):
        return None
    if not _paragraph_is_standalone_token(paragraph, occurrence.raw_token):
        warnings.append(
            f"'{occurrence.field_key}' 자리에는 표만 단독으로 있어야 해요. "
            "문장과 섞여 있어 해당 표는 넣지 않았습니다."
        )
        return None
    return mixed_blocks


def _replace_token_with_mixed_blocks(
    *,
    section_roots: list[etree._Element],
    paragraph: etree._Element,
    occurrence: AssemblyOccurrence,
    value: str | TableSpec,
    mixed_blocks: list[TextBlock | MarkdownTableBlock | _DynamicTableSpecBlock],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    render_options: ResolvedTemplateRenderPolicy,
    table_style_source: Path | None,
    id_allocator: dict[str, int],
) -> bool:
    parent = paragraph.getparent()
    if parent is None:
        return False

    insert_at = parent.index(paragraph)
    inserted = False
    for block in mixed_blocks:
        if isinstance(block, TextBlock):
            for paragraph_text in split_text_block_into_paragraphs(block.text):
                paragraph_clone = deepcopy(paragraph)
                if not _replace_token_in_paragraph(
                    paragraph_clone,
                    occurrence.raw_token,
                    paragraph_text,
                    occurrence=occurrence,
                    prefix_text=occurrence.prefix_text,
                    parenthetical_shrink_enabled=_should_apply_parenthetical_shrink_for_occurrence(occurrence),
                    header_root=header_root,
                    style_catalog=style_catalog,
                    derived_style_cache=derived_style_cache,
                    render_options=render_options,
                ):
                    continue
                parent.insert(insert_at, paragraph_clone)
                insert_at += 1
                inserted = True
                _register_paragraph_adjustment_context(
                    paragraph_adjustment_contexts,
                    paragraph=paragraph_clone,
                    occurrences=[occurrence],
                    replacements_by_token={occurrence.raw_token: paragraph_text},
                )
            continue

        if isinstance(block, MarkdownTableBlock):
            table_paragraph = _render_dynamic_table_payload(
                table_style_source=table_style_source,
                table_payload=block.table_ir.to_table_spec(
                    table_id=f"{occurrence.field_key}_markdown_table",
                    width_policy=render_options.tables.markdown_block.column_width_policy,
                    treat_as_char=render_options.tables.markdown_block.treat_as_char,
                ),
                table_id=f"{occurrence.field_key}_markdown_table",
                target_header_root=header_root,
                width_policy=render_options.tables.markdown_block.column_width_policy,
                treat_as_char=render_options.tables.markdown_block.treat_as_char,
            )
        else:
            table_paragraph = _render_dynamic_table_payload(
                table_style_source=table_style_source,
                table_payload=block.table_spec,
                table_id=f"{occurrence.field_key}_dynamic_table",
                target_header_root=header_root,
                width_policy=render_options.tables.markdown_block.column_width_policy,
                treat_as_char=render_options.tables.markdown_block.treat_as_char,
            )
        _reassign_clone_ids(table_paragraph, id_allocator)
        parent.insert(insert_at, table_paragraph)
        insert_at += 1
        inserted = True
        _strip_linesegarray(table_paragraph)
        _strip_ancestor_table_host_linesegarrays_for_node(table_paragraph)

    if not inserted:
        return False

    parent.remove(paragraph)
    _refresh_table_dimensions(section_roots)
    return True


def _replace_token_in_paragraph_with_image(
    *,
    paragraph: etree._Element,
    occurrence: AssemblyOccurrence,
    image_value: ImageFieldValue,
    archive_entries: dict[str, bytes],
    content_hpf_bytes: bytes | None,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
    id_allocator: dict[str, int],
    warnings: list[str],
) -> bytes | None:
    if occurrence.container_type != "table_cell":
        warnings.append(
            f"'{occurrence.field_key}'에 이미지가 있지만 표 셀 자리에서만 이미지를 넣을 수 있어요. "
            "해당 이미지는 넣지 않았습니다."
        )
        return content_hpf_bytes
    if not _paragraph_is_standalone_token(paragraph, occurrence.raw_token):
        warnings.append(
            f"'{occurrence.field_key}' 자리에는 이미지 필드만 단독으로 있어야 해요. "
            "문장과 섞여 있어 해당 이미지는 넣지 않았습니다."
        )
        return content_hpf_bytes

    table_cell = _find_ancestor_by_local_name(paragraph, "tc")
    if table_cell is None:
        warnings.append(
            f"'{occurrence.field_key}' 이미지를 넣을 표 셀을 찾지 못했어요. "
            "해당 이미지는 넣지 않았습니다."
        )
        return content_hpf_bytes

    _, updated_content_hpf_bytes = insert_inline_image_in_table_cell_paragraph(
        paragraph=paragraph,
        table_cell=table_cell,
        image_path=image_value.resolved_path,
        archive_entries=archive_entries,
        content_hpf_bytes=content_hpf_bytes,
        id_allocator=id_allocator,
    )

    centered_para_pr_id_ref = _resolve_centered_para_pr_id(
        base_para_pr_id_ref=paragraph.get("paraPrIDRef"),
        header_root=header_root,
        style_catalog=style_catalog,
        centered_para_style_cache=centered_para_style_cache,
    )
    if centered_para_pr_id_ref is not None:
        paragraph.set("paraPrIDRef", centered_para_pr_id_ref)

    _strip_linesegarray(paragraph)
    _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
    return updated_content_hpf_bytes


def _paragraph_is_standalone_token(paragraph: etree._Element, raw_token: str) -> bool:
    paragraph_text = _paragraph_text_value(paragraph).strip()
    candidate_tokens = {raw_token}
    stripped_token = raw_token.strip()
    if stripped_token:
        candidate_tokens.add(stripped_token)
    return paragraph_text in candidate_tokens


def _paragraph_text_value(paragraph: etree._Element) -> str:
    return "".join(paragraph.xpath("./hp:run/hp:t/text()", namespaces=NS))


def _render_markdown_table_block(
    *,
    block: MarkdownTableBlock,
    field_key: str,
    table_style_source: Path | None,
    target_header_root: etree._Element,
    render_options: ResolvedTemplateRenderPolicy,
) -> etree._Element:
    return _render_dynamic_table_payload(
        table_style_source=table_style_source,
        table_payload=block.table_ir.to_table_spec(table_id=f"{field_key}_markdown_table"),
        table_id=f"{field_key}_markdown_table",
        target_header_root=target_header_root,
        width_policy=render_options.tables.markdown_block.column_width_policy,
        treat_as_char=render_options.tables.markdown_block.treat_as_char,
    )


def _build_replacement_runs(
    *,
    source_run: etree._Element,
    source_text: str,
    raw_token: str,
    value: str,
    occurrence: AssemblyOccurrence | None,
    prefix_text: str,
    parenthetical_shrink_enabled: bool,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    render_options: ResolvedTemplateRenderPolicy,
) -> list[etree._Element]:
    source_char_pr_id_ref = source_run.get("charPrIDRef")
    rendered_fragments = _parse_rendered_text_fragments(
        value,
        occurrence=occurrence,
        prefix_text=prefix_text,
        parenthetical_shrink_enabled=parenthetical_shrink_enabled,
        render_options=render_options,
    )
    text_segments = source_text.split(raw_token)
    run_specs: list[tuple[str, str | None]] = []

    for index, segment_text in enumerate(text_segments):
        if segment_text:
            run_specs.append((segment_text, source_char_pr_id_ref))
        if index == len(text_segments) - 1:
            continue
        for fragment in rendered_fragments:
            if not fragment.text:
                continue
            run_specs.append(
                (
                    fragment.text,
                    _resolve_char_pr_id_for_fragment(
                        base_char_pr_id_ref=source_char_pr_id_ref,
                        fragment=fragment,
                        header_root=header_root,
                        style_catalog=style_catalog,
                        derived_style_cache=derived_style_cache,
                    ),
                )
            )

    run_specs = _normalize_leading_field_bullet_label_spacing_run_specs(run_specs)
    return [
        _clone_run_with_text(source_run, text=segment_text, char_pr_id_ref=char_pr_id_ref)
        for segment_text, char_pr_id_ref in run_specs
        if segment_text
    ]


def _normalize_leading_field_bullet_label_spacing_run_specs(
    run_specs: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    """Keep generated field-list bullets visually aligned with hanging-indent math."""

    if not run_specs:
        return run_specs
    combined_text = "".join(text for text, _ in run_specs)
    bullet_match = LEADING_FIELD_BULLET_WITHOUT_LABEL_SPACE_PATTERN.match(combined_text)
    if bullet_match is None:
        return run_specs

    insert_offset = bullet_match.end(1)
    cursor = 0
    normalized: list[tuple[str, str | None]] = []
    inserted = False
    for text, char_pr_id_ref in run_specs:
        next_cursor = cursor + len(text)
        if not inserted and cursor <= insert_offset <= next_cursor:
            local_offset = insert_offset - cursor
            normalized.append((f"{text[:local_offset]} {text[local_offset:]}", char_pr_id_ref))
            inserted = True
        else:
            normalized.append((text, char_pr_id_ref))
        cursor = next_cursor
    return normalized


def _parse_rendered_text_fragments(
    value: str,
    *,
    occurrence: AssemblyOccurrence | None = None,
    prefix_text: str = "",
    parenthetical_shrink_enabled: bool = True,
    render_options: ResolvedTemplateRenderPolicy,
) -> list[_RenderedTextFragment]:
    characters = _parse_markdown_bold_characters(value)
    characters = _apply_leading_parenthetical_emphasis(
        characters,
        prefix_text=prefix_text,
        enabled=render_options.parenthetical.leading.enabled,
        bold=render_options.parenthetical.leading.bold,
        text_color=_resolve_leading_parenthetical_text_color(
            occurrence=occurrence,
            render_options=render_options,
        ),
    )
    if render_options.footnote.inline_marker_superscript:
        characters = _apply_footnote_marker_superscript(characters)
    if parenthetical_shrink_enabled and render_options.parenthetical.secondary.shrink_enabled:
        parenthetical_delta_hwpunit = max(
            int(round(render_options.parenthetical.secondary.font_delta_pt * 100.0)),
            0,
        )
        if parenthetical_delta_hwpunit > 0:
            characters = _apply_parenthetical_font_delta(
                characters,
                prefix_text=prefix_text,
                parenthetical_delta_hwpunit=parenthetical_delta_hwpunit,
            )

    fragments: list[_RenderedTextFragment] = []
    for character in characters:
        if not character.text:
            continue
        if (
            fragments
            and fragments[-1].bold == character.bold
            and fragments[-1].font_delta_hwpunit == character.font_delta_hwpunit
            and fragments[-1].superscript == character.superscript
            and fragments[-1].text_color == character.text_color
        ):
            previous = fragments[-1]
            fragments[-1] = _RenderedTextFragment(
                text=previous.text + character.text,
                bold=previous.bold,
                font_delta_hwpunit=previous.font_delta_hwpunit,
                superscript=previous.superscript,
                text_color=previous.text_color,
            )
            continue
        fragments.append(
            _RenderedTextFragment(
                text=character.text,
                bold=character.bold,
                font_delta_hwpunit=character.font_delta_hwpunit,
                superscript=character.superscript,
                text_color=character.text_color,
            )
        )
    return fragments


def _resolve_leading_parenthetical_text_color(
    *,
    occurrence: AssemblyOccurrence | None,
    render_options: ResolvedTemplateRenderPolicy,
) -> str | None:
    return render_options.parenthetical.leading.text_color


def _parse_markdown_bold_characters(value: str) -> list[_StyledCharacter]:
    delimiter_positions: list[int] = []
    cursor = 0
    while cursor < len(value) - 1:
        if value.startswith("**", cursor):
            delimiter_positions.append(cursor)
            cursor += 2
            continue
        cursor += 1
    delimiter_actions = {
        delimiter_positions[index]: True
        for index in range((len(delimiter_positions) // 2) * 2)
    }

    characters: list[_StyledCharacter] = []
    bold_active = False
    cursor = 0
    while cursor < len(value):
        if value.startswith("**", cursor) and cursor in delimiter_actions:
            bold_active = not bold_active
            cursor += 2
            continue
        characters.append(_StyledCharacter(text=value[cursor], bold=bold_active))
        cursor += 1
    return characters


def _apply_parenthetical_font_delta(
    characters: list[_StyledCharacter],
    *,
    prefix_text: str = "",
    parenthetical_delta_hwpunit: int,
) -> list[_StyledCharacter]:
    updated = list(characters)
    parenthetical_ranges = _find_parenthetical_ranges(updated)

    if not parenthetical_ranges:
        return updated

    leading_parenthetical_range = _resolve_leading_parenthetical_range(
        characters=updated,
        prefix_text=prefix_text,
        parenthetical_ranges=parenthetical_ranges,
    )
    for start_index, end_index in parenthetical_ranges:
        if _is_weekday_date_parenthetical_range(updated, start_index, end_index):
            continue
        for apply_index in range(start_index, end_index + 1):
            existing = updated[apply_index]
            if (start_index, end_index) == leading_parenthetical_range:
                continue
            updated[apply_index] = _StyledCharacter(
                text=existing.text,
                bold=existing.bold,
                font_delta_hwpunit=max(existing.font_delta_hwpunit, parenthetical_delta_hwpunit),
                superscript=existing.superscript,
                text_color=existing.text_color,
            )
    return updated


def _is_weekday_date_parenthetical_range(
    characters: list[_StyledCharacter],
    start_index: int,
    end_index: int,
) -> bool:
    text = "".join(character.text for character in characters)
    parenthetical_text = text[start_index : end_index + 1]
    if not re.fullmatch(r"\([월화수목금토일]\)", parenthetical_text):
        return False
    before = text[:start_index]
    return re.search(
        r"(?:\d{2}|\d{4})\s*[./년-]\s*\d{1,2}\s*(?:[./월-]\s*)\d{1,2}\s*\.?\s*$",
        before,
    ) is not None


def _apply_leading_parenthetical_emphasis(
    characters: list[_StyledCharacter],
    *,
    prefix_text: str = "",
    enabled: bool,
    bold: bool,
    text_color: str | None,
) -> list[_StyledCharacter]:
    updated = list(characters)
    if not enabled:
        return updated
    parenthetical_ranges = _find_parenthetical_ranges(updated)
    if not parenthetical_ranges:
        return updated

    leading_parenthetical_range = _resolve_leading_parenthetical_range(
        characters=updated,
        prefix_text=prefix_text,
        parenthetical_ranges=parenthetical_ranges,
    )
    if leading_parenthetical_range is None:
        return updated

    start_index, end_index = leading_parenthetical_range
    for apply_index in range(start_index, end_index + 1):
        existing = updated[apply_index]
        updated[apply_index] = _StyledCharacter(
            text=existing.text,
            bold=bold or existing.bold,
            font_delta_hwpunit=existing.font_delta_hwpunit,
            superscript=existing.superscript,
            text_color=text_color if text_color is not None else existing.text_color,
        )
    return updated


def _apply_footnote_marker_superscript(characters: list[_StyledCharacter]) -> list[_StyledCharacter]:
    updated = list(characters)
    for index, character in enumerate(updated):
        if character.text != "*" or not _is_inline_footnote_marker(characters, index):
            continue
        updated[index] = _StyledCharacter(
            text=character.text,
            bold=character.bold,
            font_delta_hwpunit=character.font_delta_hwpunit,
            superscript=True,
            text_color=character.text_color,
        )
    return updated


def _apply_footnote_prefix_markers_to_document(
    *,
    section_roots: list[etree._Element],
    payload_data: dict[str, Any],
    marker_style: str,
) -> None:
    footnote_texts = set(_iter_payload_footnote_texts(payload_data))
    if not footnote_texts:
        return
    footnote_index = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            paragraph_text = _get_direct_paragraph_text(paragraph)
            match = LEADING_FOOTNOTE_ANCHOR_PATTERN.match(paragraph_text)
            if match is None:
                continue
            footnote_text = paragraph_text[match.end() :].strip()
            if footnote_text not in footnote_texts:
                continue
            footnote_index += 1
            marker = _footnote_marker_for_index(footnote_index, marker_style=marker_style)
            anchor = match.group("anchor")
            indent_width = len(anchor) - len(anchor.lstrip())
            replacement_anchor = f"{anchor[:indent_width]}{marker} "
            if _replace_paragraph_text_prefix(paragraph, match.group("anchor"), replacement_anchor):
                _strip_linesegarray(paragraph)


def _iter_payload_footnote_texts(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, list) and _is_footnote_payload_key(str(key)):
                for entry in item:
                    text = str(entry or "").strip()
                    if text:
                        yield normalize_dates_in_text(text)
                continue
            yield from _iter_payload_footnote_texts(item)
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_payload_footnote_texts(item)


def _is_footnote_payload_key(key: str) -> bool:
    normalized = _normalize_identifier(key)
    return "각주" in key or normalized == "footnotes"


def _footnote_marker_for_index(index: int, *, marker_style: str) -> str:
    if marker_style == "arabic_paren":
        return f"{index})"
    return "*" * max(index, 1)


def _replace_paragraph_text_prefix(
    paragraph: etree._Element,
    prefix: str,
    replacement: str,
) -> bool:
    remaining = len(prefix)
    modified = False
    for text_node in paragraph.xpath("./hp:run/hp:t", namespaces=NS):
        if remaining <= 0:
            break
        text = "".join(text_node.itertext())
        if not text:
            continue
        take = min(len(text), remaining)
        text_node.text = (replacement if not modified else "") + text[take:]
        for child in list(text_node):
            text_node.remove(child)
        remaining -= take
        modified = True
    if modified and remaining == 0:
        _remove_empty_text_only_runs(paragraph)
        return True
    return False


def _remove_empty_text_only_runs(paragraph: etree._Element) -> None:
    for run in list(paragraph.xpath("./hp:run", namespaces=NS)):
        children = list(run)
        if not children:
            continue
        if any(etree.QName(child).localname != "t" for child in children):
            continue
        if "".join(run.xpath("./hp:t/text()", namespaces=NS)):
            continue
        parent = run.getparent()
        if parent is not None:
            parent.remove(run)


def _apply_inline_footnote_marker_superscript_to_document(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> None:
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            _apply_inline_footnote_marker_superscript_to_paragraph(
                paragraph=paragraph,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
            )


def _apply_inline_footnote_marker_superscript_to_paragraph(
    *,
    paragraph: etree._Element,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> None:
    modified = False
    for run in list(paragraph.xpath("./hp:run", namespaces=NS)):
        if any(etree.QName(child).localname != "t" for child in run):
            continue
        run_text = "".join(run.xpath("./hp:t/text()", namespaces=NS))
        styled_characters = _apply_footnote_marker_superscript(
            [_StyledCharacter(text=character) for character in run_text]
        )
        if not any(character.superscript for character in styled_characters):
            continue
        replacement_runs = _build_runs_from_styled_characters(
            source_run=run,
            characters=styled_characters,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
        )
        if not replacement_runs:
            continue
        parent = run.getparent()
        if parent is None:
            continue
        insert_at = parent.index(run)
        parent.remove(run)
        for offset, replacement_run in enumerate(replacement_runs):
            parent.insert(insert_at + offset, replacement_run)
        modified = True
    if modified:
        _strip_linesegarray(paragraph)


def _is_inline_footnote_marker(characters: list[_StyledCharacter], index: int) -> bool:
    previous_character = _nearest_visible_character(characters, index, step=-1)
    if previous_character is None:
        return False
    next_character = characters[index + 1].text if index + 1 < len(characters) else None
    if next_character is not None and not next_character.isspace() and next_character.isalnum():
        return False
    return previous_character.isalnum() or previous_character in (")", "]", ">", "”", "\"", "'")


def _nearest_visible_character(
    characters: list[_StyledCharacter],
    index: int,
    *,
    step: int,
) -> str | None:
    cursor = index + step
    while 0 <= cursor < len(characters):
        candidate = characters[cursor].text
        if candidate and not candidate.isspace():
            return candidate
        cursor += step
    return None


def _build_runs_from_styled_characters(
    *,
    source_run: etree._Element,
    characters: list[_StyledCharacter],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> list[etree._Element]:
    source_char_pr_id_ref = source_run.get("charPrIDRef")
    fragments: list[_RenderedTextFragment] = []
    for character in characters:
        if not character.text:
            continue
        if (
            fragments
            and fragments[-1].bold == character.bold
            and fragments[-1].font_delta_hwpunit == character.font_delta_hwpunit
            and fragments[-1].superscript == character.superscript
            and fragments[-1].text_color == character.text_color
        ):
            previous = fragments[-1]
            fragments[-1] = _RenderedTextFragment(
                text=previous.text + character.text,
                bold=previous.bold,
                font_delta_hwpunit=previous.font_delta_hwpunit,
                superscript=previous.superscript,
                text_color=previous.text_color,
            )
            continue
        fragments.append(
            _RenderedTextFragment(
                text=character.text,
                bold=character.bold,
                font_delta_hwpunit=character.font_delta_hwpunit,
                superscript=character.superscript,
                text_color=character.text_color,
            )
        )

    return [
        _clone_run_with_text(
            source_run,
            text=fragment.text,
            char_pr_id_ref=_resolve_char_pr_id_for_fragment(
                base_char_pr_id_ref=source_char_pr_id_ref,
                fragment=fragment,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
            ),
        )
        for fragment in fragments
        if fragment.text
    ]


def _find_parenthetical_ranges(characters: list[_StyledCharacter]) -> list[tuple[int, int]]:
    open_indices: list[int] = []
    parenthetical_ranges: list[tuple[int, int]] = []
    for index, character in enumerate(characters):
        if character.text == "(":
            open_indices.append(index)
            continue
        if character.text != ")" or not open_indices:
            continue
        start_index = open_indices.pop()
        parenthetical_ranges.append((start_index, index))
    return parenthetical_ranges


def _resolve_leading_parenthetical_range(
    *,
    characters: list[_StyledCharacter],
    prefix_text: str,
    parenthetical_ranges: list[tuple[int, int]],
) -> tuple[int, int] | None:
    prefix_remainder = _strip_leading_bullet_anchor(prefix_text)
    if _first_visible_character(prefix_remainder) is not None:
        return None

    first_visible_value_index = _first_visible_character_index(characters)
    if first_visible_value_index is None:
        return None
    if characters[first_visible_value_index].text != "(":
        return None

    candidate_ranges = [
        item for item in parenthetical_ranges if item[0] == first_visible_value_index
    ]
    if not candidate_ranges:
        return None
    return max(candidate_ranges, key=lambda item: item[1])


def _strip_leading_bullet_anchor(prefix_text: str) -> str:
    bullet_anchor_match = LEADING_BULLET_ANCHOR_PATTERN.match(prefix_text)
    if bullet_anchor_match is None:
        return prefix_text
    return prefix_text[bullet_anchor_match.end("anchor") :]


def _first_visible_character(value: str) -> str | None:
    for character in value:
        if not character.isspace():
            return character
    return None


def _first_visible_character_index(characters: list[_StyledCharacter]) -> int | None:
    for index, character in enumerate(characters):
        if character.text and not character.text.isspace():
            return index
    return None


def _should_apply_parenthetical_shrink_for_occurrence(occurrence: AssemblyOccurrence) -> bool:
    if occurrence.container_type != "table_cell":
        return True
    if "/header_" not in occurrence.scope_path:
        return True
    return not _is_header_date_occurrence(occurrence)


def _resolve_char_pr_id_for_fragment(
    *,
    base_char_pr_id_ref: str | None,
    fragment: _RenderedTextFragment,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> str | None:
    return _resolve_char_pr_id_with_overrides(
        base_char_pr_id_ref=base_char_pr_id_ref,
        bold_override=fragment.bold,
        font_delta_hwpunit=fragment.font_delta_hwpunit,
        superscript_override=fragment.superscript,
        text_color_override=fragment.text_color,
        spacing_override=None,
        header_root=header_root,
        style_catalog=style_catalog,
        derived_style_cache=derived_style_cache,
    )


def _resolve_char_pr_id_with_overrides(
    *,
    base_char_pr_id_ref: str | None,
    bold_override: bool = False,
    font_delta_hwpunit: int = 0,
    superscript_override: bool = False,
    text_color_override: str | None = None,
    spacing_override: int | None = None,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> str | None:
    base_snapshot = style_catalog["char_pr"].get(base_char_pr_id_ref) if base_char_pr_id_ref else None
    base_is_bold = _child_snapshot(base_snapshot, "bold") is not None if base_snapshot is not None else False
    base_is_superscript = _child_snapshot(base_snapshot, "supscript") is not None if base_snapshot is not None else False
    base_text_color = base_snapshot.get("attrs", {}).get("textColor") if base_snapshot else None
    base_spacing = _style_map_value(_child_snapshot(base_snapshot, "spacing")) if base_snapshot else None
    effective_bold = base_is_bold or bold_override
    effective_superscript = base_is_superscript or superscript_override
    effective_text_color = text_color_override if text_color_override is not None else base_text_color
    effective_spacing = spacing_override if spacing_override is not None else base_spacing
    if (
        effective_bold == base_is_bold
        and effective_superscript == base_is_superscript
        and effective_text_color == base_text_color
        and font_delta_hwpunit <= 0
        and effective_spacing == base_spacing
    ):
        return base_char_pr_id_ref

    cache_key = (
        base_char_pr_id_ref,
        effective_bold,
        font_delta_hwpunit,
        effective_spacing,
        effective_superscript,
        effective_text_color,
    )
    if cache_key in derived_style_cache:
        return derived_style_cache[cache_key]

    if base_char_pr_id_ref is None:
        derived_style_cache[cache_key] = None
        return None

    base_char_pr = _find_char_pr_element(header_root, base_char_pr_id_ref)
    if base_char_pr is None:
        derived_style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref

    derived_char_pr = deepcopy(base_char_pr)
    derived_char_pr_id = str(style_catalog["next_char_pr_id"])
    style_catalog["next_char_pr_id"] += 1
    derived_char_pr.set("id", derived_char_pr_id)

    if effective_bold and _find_child(derived_char_pr, "bold") is None:
        _insert_char_pr_child_in_order(
            derived_char_pr,
            etree.Element(f"{{{HEAD_NS}}}bold"),
        )
    if effective_superscript and _find_child(derived_char_pr, "supscript") is None:
        _insert_char_pr_child_in_order(
            derived_char_pr,
            etree.Element(f"{{{HEAD_NS}}}supscript"),
        )
    if effective_text_color is not None:
        derived_char_pr.set("textColor", effective_text_color)

    if font_delta_hwpunit > 0:
        raw_height = derived_char_pr.get("height")
        try:
            base_height_hwpunit = int(raw_height) if raw_height is not None else None
        except ValueError:
            base_height_hwpunit = None
        if base_height_hwpunit is not None:
            derived_char_pr.set("height", str(max(base_height_hwpunit - font_delta_hwpunit, 100)))

    if spacing_override is not None:
        _set_style_map_child_value(derived_char_pr, "spacing", spacing_override)

    parent = base_char_pr.getparent()
    if parent is None:
        derived_style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref
    parent.append(derived_char_pr)
    _increment_item_count(parent)
    style_catalog["char_pr"][derived_char_pr_id] = _serialize_element(derived_char_pr)
    derived_style_cache[cache_key] = derived_char_pr_id
    return derived_char_pr_id


def _find_char_pr_element(header_root: etree._Element, char_pr_id_ref: str) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != "charPr":
            continue
        if element.get("id") == char_pr_id_ref:
            return element
    return None


def _clone_run_with_text(
    source_run: etree._Element,
    *,
    text: str,
    char_pr_id_ref: str | None,
) -> etree._Element:
    run_clone = deepcopy(source_run)
    for child in list(run_clone):
        run_clone.remove(child)
    if char_pr_id_ref is None:
        run_clone.attrib.pop("charPrIDRef", None)
    else:
        run_clone.set("charPrIDRef", char_pr_id_ref)
    text_element = etree.Element(f"{{{PARA_NS}}}t")
    text_element.text = text
    run_clone.append(text_element)
    return run_clone


def _insert_char_pr_child_in_order(parent: etree._Element, child: etree._Element) -> None:
    ordered_tags = [
        "fontRef",
        "ratio",
        "spacing",
        "relSz",
        "offset",
        "italic",
        "bold",
        "underline",
        "strikeout",
        "outline",
        "shadow",
        "emboss",
        "engrave",
        "supscript",
        "subscript",
        "symMark",
        "borderFill",
    ]
    target_index = ordered_tags.index(etree.QName(child).localname)
    for index, existing_child in enumerate(parent):
        existing_name = etree.QName(existing_child).localname
        if existing_name not in ordered_tags:
            continue
        if ordered_tags.index(existing_name) > target_index:
            parent.insert(index, child)
            return
    parent.append(child)


def _increment_item_count(parent: etree._Element) -> None:
    raw_item_count = parent.get("itemCnt")
    if raw_item_count in (None, ""):
        return
    try:
        item_count = int(raw_item_count)
    except ValueError:
        return
    parent.set("itemCnt", str(item_count + 1))


def _set_style_map_child_value(parent: etree._Element, child_name: str, value: int) -> None:
    child = _find_child(parent, child_name)
    if child is None:
        child = etree.Element(f"{{{HEAD_NS}}}{child_name}")
        _insert_char_pr_child_in_order(parent, child)
    for role in FONT_ROLE_ORDER:
        child.set(role, str(value))


def _apply_hanging_indent_adjustments(
    *,
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None],
    include_bullet_prefixes: bool,
    include_footnote_prefixes: bool,
) -> None:
    for adjustment_context in paragraph_adjustment_contexts.values():
        _apply_hanging_indent_adjustment(
            adjustment_context=adjustment_context,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
            include_bullet_prefixes=include_bullet_prefixes,
            include_footnote_prefixes=include_footnote_prefixes,
        )


def _apply_field_bullet_anchor_hanging_indent_to_table_cells(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None],
) -> bool:
    changed = False
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:tc/hp:subList/hp:p", namespaces=NS):
            paragraph_text = "".join(paragraph.xpath("./hp:run/hp:t/text()", namespaces=NS))
            anchor_match = LEADING_FIELD_BULLET_ANCHOR_TEXT_PATTERN.match(paragraph_text)
            if anchor_match is None:
                continue
            measurement_prefix = anchor_match.group("anchor")
            base_para_pr_id_ref = paragraph.get("paraPrIDRef")
            paragraph_layout = _paragraph_layout_from_style_catalog(
                style_catalog=style_catalog,
                para_pr_id_ref=base_para_pr_id_ref,
            )
            prefix_width_hwpunit = _measure_prefix_width_hwpunit(
                paragraph=paragraph,
                prefix_text=measurement_prefix,
                style_catalog=style_catalog,
            )
            if prefix_width_hwpunit <= 0:
                continue
            target_left_margin_hwpunit = _paragraph_first_line_start_hwpunit(paragraph_layout)
            para_pr_id_ref = _resolve_para_pr_id_with_layout_overrides(
                base_para_pr_id_ref=base_para_pr_id_ref,
                left_margin_hwpunit=target_left_margin_hwpunit,
                right_margin_hwpunit=paragraph_layout.right_margin_hwpunit,
                indentation_hwpunit=-prefix_width_hwpunit,
                force_left_align=True,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_para_style_cache=derived_para_style_cache,
            )
            if para_pr_id_ref is None:
                continue
            if paragraph.get("paraPrIDRef") == para_pr_id_ref:
                continue
            paragraph.set("paraPrIDRef", para_pr_id_ref)
            _strip_linesegarray(paragraph)
            _strip_ancestor_table_host_linesegarrays_for_node(paragraph)
            changed = True
    return changed


def _apply_hanging_indent_adjustment(
    *,
    adjustment_context: _ParagraphAdjustmentContext,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None],
    include_bullet_prefixes: bool,
    include_footnote_prefixes: bool,
) -> None:
    prefer_bullet_anchor_prefix = _adjustment_prefers_bullet_anchor_prefix(adjustment_context)
    selected_prefix = _select_hanging_indent_prefix(
        adjustment_context.occurrences,
        adjustment_context.replacements_by_token,
        include_bullet_prefixes=include_bullet_prefixes,
        include_footnote_prefixes=include_footnote_prefixes,
        prefer_bullet_anchor_prefix=prefer_bullet_anchor_prefix,
    )
    actual_footnote_prefix = _actual_footnote_anchor_prefix(
        adjustment_context.paragraph,
        include_footnote_prefixes=include_footnote_prefixes,
    )
    if actual_footnote_prefix is not None:
        selected_prefix = actual_footnote_prefix
        prefer_bullet_anchor_prefix = False
    if selected_prefix is None:
        return
    measurement_prefix = _hanging_indent_measurement_prefix(
        selected_prefix,
        prefer_bullet_anchor_prefix=prefer_bullet_anchor_prefix,
    )

    paragraph = adjustment_context.paragraph
    base_para_pr_id_ref = paragraph.get("paraPrIDRef")
    paragraph_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=base_para_pr_id_ref,
    )
    prefix_width_hwpunit = _measure_prefix_width_hwpunit(
        paragraph=paragraph,
        prefix_text=measurement_prefix,
        style_catalog=style_catalog,
    )
    if prefix_width_hwpunit <= 0:
        return

    first_line_start_hwpunit = _paragraph_first_line_start_hwpunit(paragraph_layout)
    target_left_margin_hwpunit = first_line_start_hwpunit
    target_indentation_hwpunit = -prefix_width_hwpunit
    para_pr_id_ref = _resolve_para_pr_id_with_layout_overrides(
        base_para_pr_id_ref=base_para_pr_id_ref,
        left_margin_hwpunit=target_left_margin_hwpunit,
        right_margin_hwpunit=paragraph_layout.right_margin_hwpunit,
        indentation_hwpunit=target_indentation_hwpunit,
        force_left_align=True,
        header_root=header_root,
        style_catalog=style_catalog,
        derived_para_style_cache=derived_para_style_cache,
    )
    if para_pr_id_ref is None:
        return
    paragraph.set("paraPrIDRef", para_pr_id_ref)
    _strip_linesegarray(paragraph)


def _select_hanging_indent_prefix(
    occurrences: list[AssemblyOccurrence],
    replacements_by_token: dict[str, str],
    *,
    include_bullet_prefixes: bool = True,
    include_footnote_prefixes: bool = True,
    prefer_bullet_anchor_prefix: bool = False,
) -> str | None:
    bullet_candidates: list[str] = []
    colon_candidates: list[str] = []
    for occurrence in occurrences:
        resolved_prefix = _resolve_visible_prefix_text(
            occurrence.prefix_text,
            replacements_by_token,
        )
        if not resolved_prefix:
            continue
        bullet_anchor_prefix = _extract_bullet_anchor_prefix(resolved_prefix)
        footnote_anchor_prefix = _extract_footnote_anchor_prefix(resolved_prefix)
        if (
            (include_bullet_prefixes and occurrence.paragraph_role == "bullet_item")
            or (include_bullet_prefixes and bullet_anchor_prefix is not None)
            or (include_footnote_prefixes and footnote_anchor_prefix is not None)
        ):
            anchor_prefix = (
                footnote_anchor_prefix if include_footnote_prefixes else None
            ) or (bullet_anchor_prefix if include_bullet_prefixes else None)
            colon_prefix = _is_colon_prefix(resolved_prefix)
            if (
                occurrence.paragraph_role == "bullet_item"
                or footnote_anchor_prefix is not None
                or not colon_prefix
                or prefer_bullet_anchor_prefix
                or _is_field_bullet_anchor_prefix(anchor_prefix or "")
            ):
                bullet_candidates.append(anchor_prefix or resolved_prefix)
            if colon_prefix:
                colon_candidates.append(resolved_prefix)
            continue
        if _is_colon_prefix(resolved_prefix):
            colon_candidates.append(resolved_prefix)

    if bullet_candidates:
        selected_bullet = max(bullet_candidates, key=len)
        if prefer_bullet_anchor_prefix or _is_field_bullet_anchor_prefix(selected_bullet):
            return selected_bullet
        matching_colon_candidates = [
            candidate for candidate in colon_candidates if candidate.startswith(selected_bullet)
        ]
        if matching_colon_candidates:
            return max(matching_colon_candidates, key=len)
        return selected_bullet
    if colon_candidates:
        return max(colon_candidates, key=len)
    return None


def _actual_footnote_anchor_prefix(
    paragraph: etree._Element,
    *,
    include_footnote_prefixes: bool,
) -> str | None:
    if not include_footnote_prefixes:
        return None
    paragraph_text = _get_direct_paragraph_text(paragraph)
    return _extract_footnote_anchor_prefix(paragraph_text)


def _is_field_bullet_anchor_prefix(prefix_text: str) -> bool:
    return prefix_text.strip() in {"◦", "∙", "•"}


def _resolve_visible_prefix_text(prefix_text: str, replacements_by_token: dict[str, str]) -> str:
    resolved_prefix = prefix_text
    for raw_token, replacement in sorted(replacements_by_token.items(), key=lambda item: len(item[0]), reverse=True):
        resolved_prefix = resolved_prefix.replace(raw_token, replacement)
    return _normalize_leading_field_bullet_label_spacing_text(resolved_prefix)


def _normalize_leading_field_bullet_label_spacing_text(text: str) -> str:
    return LEADING_FIELD_BULLET_WITHOUT_LABEL_SPACE_PATTERN.sub(r"\1 ", text, count=1)


def _extract_bullet_anchor_prefix(prefix_text: str) -> str | None:
    bullet_anchor_match = LEADING_BULLET_ANCHOR_PATTERN.match(prefix_text)
    if bullet_anchor_match is None:
        return None
    return bullet_anchor_match.group("anchor")


def _hanging_indent_measurement_prefix(
    prefix_text: str,
    *,
    prefer_bullet_anchor_prefix: bool,
) -> str:
    if not prefer_bullet_anchor_prefix:
        return prefix_text
    bullet_anchor_prefix = _extract_bullet_anchor_prefix(prefix_text)
    if bullet_anchor_prefix is None:
        return prefix_text
    if bullet_anchor_prefix.endswith((" ", "\t")):
        return bullet_anchor_prefix
    return f"{bullet_anchor_prefix} "


def _prefers_bullet_anchor_hanging_indent(paragraph: etree._Element) -> bool:
    return _ancestor_table_count(paragraph) >= 1


def _adjustment_prefers_bullet_anchor_prefix(
    adjustment_context: _ParagraphAdjustmentContext,
) -> bool:
    return adjustment_context.prefer_bullet_anchor_prefix or any(
        occurrence.container_type == "table_cell" and occurrence.table_context is not None
        for occurrence in adjustment_context.occurrences
    )


def _ancestor_table_count(element: etree._Element) -> int:
    count = 0
    parent = element.getparent()
    while parent is not None:
        if etree.QName(parent).localname == "tbl":
            count += 1
        parent = parent.getparent()
    return count


def _extract_footnote_anchor_prefix(prefix_text: str) -> str | None:
    footnote_anchor_match = LEADING_FOOTNOTE_ANCHOR_PATTERN.match(prefix_text)
    if footnote_anchor_match is None:
        return None
    return footnote_anchor_match.group("anchor")


def _is_colon_prefix(prefix_text: str) -> bool:
    stripped_prefix = prefix_text.rstrip()
    return stripped_prefix.endswith(":") or stripped_prefix.endswith("：")


def _measure_prefix_width_hwpunit(
    *,
    paragraph: etree._Element,
    prefix_text: str,
    style_catalog: dict[str, Any],
) -> int:
    paragraph_text = "".join(paragraph.xpath("./hp:run/hp:t/text()", namespaces=NS))
    if not prefix_text or not paragraph_text.startswith(prefix_text):
        primary_style_profile = _primary_paragraph_style_profile(paragraph, style_catalog)
        prediction = get_layout_backend("heuristic").measure_paragraph(
            text=prefix_text,
            style_profile=primary_style_profile,
            container_width_hwpunit=max(DEFAULT_CONTAINER_WIDTH_HWPUNIT, 1),
        )
        return prediction.predicted_width_hwpunit

    text_fragments = _collect_paragraph_fragments(paragraph)
    paragraph_style_profile = _resolved_style_to_style_profile(_resolve_run_style(text_fragments, style_catalog))
    prefix_runs: list[TextRun] = []
    remaining_text = prefix_text
    for fragment in text_fragments:
        if not remaining_text:
            break
        fragment_text = fragment["text"]
        if not fragment_text:
            continue
        take_count = min(len(fragment_text), len(remaining_text))
        prefix_runs.append(
            TextRun(
                text=fragment_text[:take_count],
                char_pr_id_ref=fragment["char_pr_id_ref"],
                style_profile=_style_profile_from_char_pr_id(
                    style_catalog=style_catalog,
                    char_pr_id_ref=fragment["char_pr_id_ref"],
                    fallback_style_profile=paragraph_style_profile,
                ),
            )
        )
        remaining_text = remaining_text[take_count:]

    prediction = get_layout_backend("heuristic").measure_paragraph(
        text=prefix_text,
        style_profile=paragraph_style_profile,
        container_width_hwpunit=max(DEFAULT_CONTAINER_WIDTH_HWPUNIT, 1),
        runs=prefix_runs,
    )
    bullet_anchor_prefix = _extract_bullet_anchor_prefix(prefix_text)
    if bullet_anchor_prefix is not None and bullet_anchor_prefix.strip() == prefix_text.strip():
        improved_width_hwpunit = predict_bullet_hanging_indent_hwpunit(
            prefix_text=prefix_text,
            paragraph_style_profile=paragraph_style_profile,
            runs=prefix_runs,
        )
        if improved_width_hwpunit is not None and improved_width_hwpunit > 0:
            return int(improved_width_hwpunit)
    return prediction.predicted_width_hwpunit


def _apply_rhwp_hanging_indent_adjustments(
    *,
    render_context: RhwpRenderContext,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    include_bullet_prefixes: bool,
    include_footnote_prefixes: bool,
    warnings: list[str],
) -> bool:
    changed = False
    for adjustment_context in paragraph_adjustment_contexts.values():
        prefer_bullet_anchor_prefix = _adjustment_prefers_bullet_anchor_prefix(adjustment_context)
        selected_prefix = _select_hanging_indent_prefix(
            adjustment_context.occurrences,
            adjustment_context.replacements_by_token,
            include_bullet_prefixes=include_bullet_prefixes,
            include_footnote_prefixes=include_footnote_prefixes,
            prefer_bullet_anchor_prefix=prefer_bullet_anchor_prefix,
        )
        actual_footnote_prefix = _actual_footnote_anchor_prefix(
            adjustment_context.paragraph,
            include_footnote_prefixes=include_footnote_prefixes,
        )
        if actual_footnote_prefix is not None:
            selected_prefix = actual_footnote_prefix
            prefer_bullet_anchor_prefix = False
        if selected_prefix is None:
            continue
        measurement_prefix = _hanging_indent_measurement_prefix(
            selected_prefix,
            prefer_bullet_anchor_prefix=prefer_bullet_anchor_prefix,
        )
        paragraph = adjustment_context.paragraph
        paragraph_text = "".join(paragraph.xpath(".//hp:t/text()", namespaces=NS))
        if "{{" in paragraph_text or "}}" in paragraph_text:
            continue
        if not paragraph_text.startswith(selected_prefix):
            warnings.append(
                f"rhwp 조판 기준으로 '{_paragraph_warning_label(paragraph_text)}' 문단의 "
                "내어쓰기 기준 prefix를 찾지 못했어요."
            )
            continue
        location = _find_paragraph_location(section_roots, paragraph)
        if location is None:
            warnings.append(
                f"'{_paragraph_warning_label(paragraph_text)}' 문단 위치를 다시 찾지 못해 "
                "내어쓰기를 적용하지 않았어요."
            )
            continue
        section_index, paragraph_index = location
        if paragraph_text.startswith(measurement_prefix):
            try:
                measurement = render_context.measure_text_run(
                    target={
                        "section_index": section_index,
                        "paragraph_index": None,
                        "json_path": None,
                        "target_text": paragraph_text,
                    },
                    range_utf16=[0, _utf16_len(measurement_prefix)],
                )
            except RhwpSidecarError as exc:
                warnings.append(
                    f"rhwp 조판 기준으로 '{_paragraph_warning_label(paragraph_text)}' 문단의 "
                    f"내어쓰기 기준 폭을 확인하지 못했어요. {exc}"
                )
                continue
            prefix_width_hwpunit = measurement.text_run_width_hwpunit
        else:
            warnings.append(
                f"rhwp 조판 기준으로 '{_paragraph_warning_label(paragraph_text)}' 문단의 "
                "내어쓰기 측정 prefix가 본문 시작과 맞지 않아 적용하지 않았어요."
            )
            continue
        if prefix_width_hwpunit <= 0:
            warnings.append(
                f"rhwp 조판 기준으로 '{_paragraph_warning_label(paragraph_text)}' 문단의 "
                "내어쓰기 기준 폭이 비어 있어 적용하지 않았어요."
            )
            continue
        base_para_pr_id_ref = paragraph.get("paraPrIDRef")
        paragraph_layout = _paragraph_layout_from_style_catalog(
            style_catalog=style_catalog,
            para_pr_id_ref=base_para_pr_id_ref,
        )
        para_pr_id_ref = _resolve_para_pr_id_with_layout_overrides(
            base_para_pr_id_ref=base_para_pr_id_ref,
            left_margin_hwpunit=_paragraph_first_line_start_hwpunit(paragraph_layout),
            right_margin_hwpunit=paragraph_layout.right_margin_hwpunit,
            indentation_hwpunit=-prefix_width_hwpunit,
            force_left_align=True,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_para_style_cache=derived_para_style_cache,
        )
        if para_pr_id_ref is None:
            continue
        had_linesegarray = bool(paragraph.xpath("./hp:linesegarray", namespaces=NS))
        if paragraph.get("paraPrIDRef") != para_pr_id_ref:
            paragraph.set("paraPrIDRef", para_pr_id_ref)
            changed = True
        _strip_linesegarray(paragraph)
        if had_linesegarray:
            changed = True
    return changed


def _find_paragraph_location(
    section_roots: list[etree._Element],
    target_paragraph: etree._Element,
) -> tuple[int, int] | None:
    for section_index, section_root in enumerate(section_roots):
        for paragraph_index, paragraph in enumerate(section_root.xpath(".//hp:p", namespaces=NS)):
            if paragraph is target_paragraph:
                return section_index, paragraph_index
    return None


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _primary_paragraph_style_profile(
    paragraph: etree._Element,
    style_catalog: dict[str, Any],
) -> StyleProfile:
    text_fragments = _collect_paragraph_fragments(paragraph)
    return _resolved_style_to_style_profile(_resolve_run_style(text_fragments, style_catalog))


def _apply_spacing_line_reduction(
    *,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    candidate_paragraph_ids: set[int],
    min_spacing: int,
    spacing_step: int,
    target_line_delta: int,
    layout_backend_name: str | None,
    warnings: list[str],
) -> None:
    if layout_backend_name == "rhwp_layer":
        return
    layout_backend = get_layout_backend(layout_backend_name)
    for section_root in section_roots:
        page_layout = _page_layout_from_section(section_root)
        section_container_width_hwpunit = _section_container_width_hwpunit(page_layout)
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            if id(paragraph) not in candidate_paragraph_ids:
                continue
            paragraph_ir = _paragraph_ir_from_xml(
                paragraph=paragraph,
                source_index=None,
                style_catalog=style_catalog,
                fallback_container_width_hwpunit=section_container_width_hwpunit,
            )
            if not paragraph_ir.text:
                continue
            if "{{" in paragraph_ir.text or "}}" in paragraph_ir.text:
                continue
            protected_prefix_len = _protected_spacing_prefix_length(paragraph_ir.text)
            if protected_prefix_len >= len(paragraph_ir.text):
                continue
            prediction_runs = _runs_with_spacing_after_prefix(
                paragraph_ir.runs,
                protected_prefix_len=protected_prefix_len,
                target_spacing=None,
            )
            prediction = layout_backend.measure_paragraph(
                text=paragraph_ir.text,
                style_profile=paragraph_ir.style_profile,
                container_width_hwpunit=paragraph_ir.container_width_hwpunit,
                paragraph_layout=paragraph_ir.paragraph_layout,
                runs=prediction_runs,
            )
            if prediction.predicted_line_count < 2:
                continue

            current_spacing = paragraph_ir.style_profile.spacing
            if current_spacing < min_spacing:
                continue

            target_line_count = max(prediction.predicted_line_count - target_line_delta, 1)
            target_spacing: int | None = None
            for spacing in range(current_spacing, min_spacing - 1, -spacing_step):
                if spacing == current_spacing:
                    continue
                tightened_runs = _runs_with_spacing_after_prefix(
                    paragraph_ir.runs,
                    protected_prefix_len=protected_prefix_len,
                    target_spacing=spacing,
                )
                tightened_prediction = layout_backend.measure_paragraph(
                    text=paragraph_ir.text,
                    style_profile=paragraph_ir.style_profile,
                    container_width_hwpunit=paragraph_ir.container_width_hwpunit,
                    paragraph_layout=paragraph_ir.paragraph_layout,
                    runs=tightened_runs,
                )
                if tightened_prediction.predicted_line_count == target_line_count:
                    target_spacing = spacing
                    break

            if target_spacing is None:
                failure_label = (
                    "예상 1"
                    if target_line_delta == 1
                    else f"예상 {target_line_delta}"
                )
                warnings.append(
                    f"자간만으로는 '{_paragraph_warning_label(paragraph_ir.text)}' 문단의 "
                    f"{failure_label} 줄 넘침을 줄이지 못했어요. 최소 자간: {min_spacing}, "
                    f"조판 기준: {layout_backend.name}"
                )
                continue

            _apply_spacing_override_to_paragraph(
                paragraph=paragraph,
                target_spacing=target_spacing,
                protected_prefix_len=protected_prefix_len,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
            )
            success_label = (
                "예상 1"
                if target_line_delta == 1
                else f"예상 {target_line_delta}"
            )
            spacing_label = "본문 자간" if protected_prefix_len > 0 else "자간"
            warnings.append(
                f"'{_paragraph_warning_label(paragraph_ir.text)}' 문단은 {spacing_label} {target_spacing}로 "
                f"{success_label} 줄을 줄였어요. 조판 기준: {layout_backend.name}"
            )


def _apply_press_release_title_autofit(
    *,
    source_path: Path,
    render_context: RhwpRenderContext,
    template_raw_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
    min_spacing: int,
    spacing_step: int,
    warnings: list[str],
) -> tuple[bool, RhwpRenderContext | None]:
    title_paragraph_ids = _press_release_title_paragraph_ids(paragraph_adjustment_contexts)
    if not title_paragraph_ids:
        return False, render_context
    targets = _collect_rhwp_spacing_targets(
        section_roots=section_roots,
        style_catalog=style_catalog,
        candidate_paragraph_ids=title_paragraph_ids,
        target_line_delta=1,
    )
    if not targets:
        return False, render_context
    target = targets[0]
    try:
        current_measurement = render_context.measure_paragraph(
            _rhwp_spacing_measurement_target(target)
        )
    except RhwpSidecarError as exc:
        warnings.append(f"보도자료 제목 줄 수를 확인하지 못했어요. {exc}")
        return False, render_context
    if current_measurement.line_count <= 2:
        return False, render_context

    changed = False
    spacing_changed = _apply_rhwp_spacing_line_reduction(
        source_path=source_path,
        render_context=render_context,
        template_raw_path=template_raw_path,
        section_names=section_names,
        section_roots=section_roots,
        header_root=header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
        style_catalog=style_catalog,
        derived_style_cache=derived_style_cache,
        candidate_paragraph_ids=title_paragraph_ids,
        min_spacing=min_spacing,
        spacing_step=spacing_step,
        target_line_delta=1,
        warnings=warnings,
    )
    if spacing_changed:
        changed = True
        _write_assembled_hwpx(
            template_raw_path=template_raw_path,
            resolved_output_path=source_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
        )
        clear_render_context(source_path)
        render_context = get_or_create_render_context(source_path)
        targets = _collect_rhwp_spacing_targets(
            section_roots=section_roots,
            style_catalog=style_catalog,
            candidate_paragraph_ids=title_paragraph_ids,
            target_line_delta=1,
        )
        if not targets:
            return changed, render_context
        target = targets[0]

    try:
        final_measurement = render_context.measure_paragraph(
            _rhwp_spacing_measurement_target(target)
        )
    except RhwpSidecarError as exc:
        warnings.append(f"보도자료 제목 자간 조정 후 줄 수를 확인하지 못했어요. {exc}")
        return changed, render_context
    if final_measurement.line_count <= 2:
        return changed, render_context
    height_changed = _expand_press_release_title_table_height(
        section_roots=section_roots,
        target=target,
        line_count=final_measurement.line_count,
        style_catalog=style_catalog,
    )
    if height_changed:
        warnings.append(
            f"보도자료 제목 표 높이를 {final_measurement.line_count}줄 기준으로 맞췄어요."
        )
        changed = True
        clear_render_context(source_path)
        return changed, None
    return changed, render_context


def _uses_appendix_title_autofit(template_id: str | None) -> bool:
    return is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID) or is_template_id(
        template_id,
        ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
    )


def _apply_appendix_title_autofit(
    *,
    source_path: Path,
    render_context: RhwpRenderContext,
    template_raw_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    min_spacing: int,
    spacing_step: int,
    warnings: list[str],
) -> bool:
    appendix_title_paragraph_keys = _appendix_title_paragraph_keys(section_roots)
    if not appendix_title_paragraph_keys:
        return False
    return _apply_rhwp_spacing_line_reduction(
        source_path=source_path,
        render_context=render_context,
        template_raw_path=template_raw_path,
        section_names=section_names,
        section_roots=section_roots,
        header_root=header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
        style_catalog=style_catalog,
        derived_style_cache=derived_style_cache,
        candidate_paragraph_ids=set(),
        candidate_paragraph_keys=appendix_title_paragraph_keys,
        min_spacing=min_spacing,
        spacing_step=spacing_step,
        target_line_delta=1,
        forced_desired_line_count=1,
        warnings=warnings,
    )


def _appendix_title_paragraph_keys(section_roots: list[etree._Element]) -> set[tuple[int, str]]:
    paragraph_keys: set[tuple[int, str]] = set()
    for section_index, section_root in enumerate(section_roots):
        for table in section_root.xpath(".//hp:tbl", namespaces=NS):
            first_row = next(iter(table.xpath("./hp:tr[1]", namespaces=NS)), None)
            if first_row is None:
                continue
            cells = first_row.xpath("./hp:tc", namespaces=NS)
            if len(cells) < 2:
                continue
            label_text = _table_cell_direct_text(cells[0]).strip()
            if not label_text.startswith("붙임"):
                continue
            for cell in cells[1:]:
                if not _table_cell_direct_text(cell).strip():
                    continue
                for paragraph in cell.xpath("./hp:subList/hp:p", namespaces=NS):
                    if _get_direct_paragraph_text(paragraph).strip():
                        paragraph_keys.add(
                            (section_index, paragraph.getroottree().getpath(paragraph))
                        )
    return paragraph_keys


def _table_cell_direct_text(table_cell: etree._Element) -> str:
    return "".join(
        _get_direct_paragraph_text(paragraph)
        for paragraph in table_cell.xpath("./hp:subList/hp:p", namespaces=NS)
    )


def _press_release_title_paragraph_ids(
    paragraph_adjustment_contexts: dict[int, _ParagraphAdjustmentContext],
) -> set[int]:
    return {
        paragraph_id
        for paragraph_id, context in paragraph_adjustment_contexts.items()
        if any(occurrence.field_key == "제목" for occurrence in context.occurrences)
    }


def _expand_press_release_title_table_height(
    *,
    section_roots: list[etree._Element],
    target: _RhwpSpacingAdjustmentTarget,
    line_count: int,
    style_catalog: dict[str, Any],
) -> bool:
    if line_count <= 2:
        return False
    paragraph = _paragraph_by_flat_index(
        section_roots[target.section_index],
        target.paragraph_index,
    )
    if paragraph is None:
        return False
    cell = _ancestor_by_local_name(paragraph, "tc")
    table = _ancestor_by_local_name(paragraph, "tbl")
    if cell is None or table is None:
        return False
    cell_size = _find_child(cell, "cellSz")
    table_size = _find_child(table, "sz")
    if cell_size is None or table_size is None:
        return False
    current_height = max(
        _int_attr(cell_size, "height"),
        _int_attr(table_size, "height"),
    )
    if current_height <= 0:
        return False
    _, _, line_spacing_type, line_spacing_value = _header_hiding_para_metrics(
        style_catalog=style_catalog,
        para_pr_id_ref=paragraph.get("paraPrIDRef"),
    )
    line_height_hwpunit = _line_height_for_header_hiding_hwpunit(
        font_size_pt=target.style_profile.size_pt,
        line_spacing_type=line_spacing_type,
        line_spacing_value=line_spacing_value,
    )
    if line_height_hwpunit <= 0:
        return False
    vertical_padding_hwpunit = current_height % line_height_hwpunit
    required_height = (line_count * line_height_hwpunit) + vertical_padding_hwpunit
    if required_height <= current_height:
        return False
    cell_size.set("height", str(required_height))
    table_size.set("height", str(required_height))
    return True


def _ancestor_by_local_name(element: etree._Element, local_name: str) -> etree._Element | None:
    for ancestor in element.iterancestors():
        if etree.QName(ancestor).localname == local_name:
            return ancestor
    return None


def _apply_rhwp_spacing_line_reduction(
    *,
    source_path: Path,
    render_context: RhwpRenderContext,
    template_raw_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    candidate_paragraph_ids: set[int],
    min_spacing: int,
    spacing_step: int,
    target_line_delta: int,
    warnings: list[str],
    forced_desired_line_count: int | None = None,
    candidate_paragraph_keys: set[tuple[int, str]] | None = None,
) -> bool:
    targets = _collect_rhwp_spacing_targets(
        section_roots=section_roots,
        style_catalog=style_catalog,
        candidate_paragraph_ids=candidate_paragraph_ids,
        candidate_paragraph_keys=candidate_paragraph_keys,
        target_line_delta=target_line_delta,
    )
    if not targets:
        return False
    render_context.diagnostics["spacing_target_count"] = targets and len(targets) or 0
    render_context.diagnostics["spacing_candidate_count"] = render_context.diagnostics.get(
        "spacing_candidate_count",
        0,
    )

    changed = False
    prepared_searches: list[_RhwpSpacingPreparedSearch] = []
    for target in targets:
        if target.current_spacing < min_spacing:
            continue
        try:
            measurement_target = _rhwp_spacing_measurement_target(target)
            current_measurement = render_context.measure_paragraph(measurement_target)
            current_line_count = current_measurement.line_count
        except RhwpSidecarError as exc:
            if (
                "target paragraph was not found" in str(exc)
                or "target paragraph was not found" in str(exc.details)
            ):
                continue
            warnings.append(
                f"rhwp 조판 기준으로 '{target.label}' 문단의 자간 후보를 확인하지 못했어요. "
                f"{exc}"
            )
            continue
        if current_line_count < 2:
            continue
        desired_line_count = (
            max(1, forced_desired_line_count)
            if forced_desired_line_count is not None
            else max(1, current_line_count - target.target_line_delta)
        )
        if current_line_count <= desired_line_count:
            continue
        target.target_line_delta = max(1, current_line_count - desired_line_count)
        cache_key = _rhwp_spacing_search_cache_key(
            target=target,
            min_spacing=min_spacing,
            spacing_step=spacing_step,
            current_line_count=current_line_count,
            desired_line_count=desired_line_count,
        )
        cached_result = _RHWP_SPACING_SEARCH_CACHE.get(cache_key)
        if cached_result is not None:
            search_result = _cached_rhwp_spacing_search_result(
                cached_result,
                current_line_count=current_line_count,
            )
            render_context.diagnostics["spacing_search_cache_hit_count"] = (
                render_context.diagnostics.get("spacing_search_cache_hit_count", 0) + 1
            )
            _record_rhwp_spacing_search(render_context, target, search_result)
            if _apply_rhwp_spacing_search_result(
                target=target,
                search_result=search_result,
                min_spacing=min_spacing,
                section_roots=section_roots,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                warnings=warnings,
            ):
                changed = True
            continue
        prepared_searches.append(
            _RhwpSpacingPreparedSearch(
                target=target,
                current_line_count=current_line_count,
                desired_line_count=desired_line_count,
                cache_key=cache_key,
            )
        )

    if not prepared_searches:
        return changed

    with tempfile.TemporaryDirectory(prefix="hwp-pretext-rhwp-fit-") as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        min_probe_measurements = _batch_measure_rhwp_min_spacing_candidates(
            temp_dir=temp_dir,
            template_raw_path=template_raw_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
            targets=[search.target for search in prepared_searches],
            min_spacing=min_spacing,
            render_context=render_context,
        )
        for prepared_search in prepared_searches:
            target = prepared_search.target

            try:
                search_result = _select_rhwp_spacing_candidate(
                    temp_dir=temp_dir,
                    template_raw_path=template_raw_path,
                    section_names=section_names,
                    section_roots=section_roots,
                    header_root=header_root,
                    archive_entries=archive_entries,
                    updated_content_hpf=updated_content_hpf,
                    target=target,
                    min_spacing=min_spacing,
                    spacing_step=spacing_step,
                    current_line_count=prepared_search.current_line_count,
                    desired_line_count=prepared_search.desired_line_count,
                    render_context=render_context,
                    min_measurement=min_probe_measurements.get(
                        _rhwp_spacing_target_identity(target)
                    ),
                    cache_key=prepared_search.cache_key,
                )
            except RhwpSidecarError as exc:
                if (
                    "target paragraph was not found" in str(exc)
                    or "target paragraph was not found" in str(exc.details)
                ):
                    continue
                warnings.append(
                    f"rhwp 조판 기준으로 '{target.label}' 문단의 자간 후보를 확인하지 못했어요. "
                    f"{exc}"
                )
                continue

            _record_rhwp_spacing_search(render_context, target, search_result)
            if _apply_rhwp_spacing_search_result(
                target=target,
                search_result=search_result,
                min_spacing=min_spacing,
                section_roots=section_roots,
                header_root=header_root,
                style_catalog=style_catalog,
                derived_style_cache=derived_style_cache,
                warnings=warnings,
            ):
                changed = True
    return changed


def _cached_rhwp_spacing_search_result(
    cached_result: _RhwpSpacingSearchResult,
    *,
    current_line_count: int,
) -> _RhwpSpacingSearchResult:
    return _RhwpSpacingSearchResult(
        status=cached_result.status,
        spacing=cached_result.spacing,
        boundary_spacing=cached_result.boundary_spacing,
        safety_margin=cached_result.safety_margin,
        current_line_count=current_line_count,
        resulting_line_count=cached_result.resulting_line_count,
        min_probe_line_count=cached_result.min_probe_line_count,
        candidate_count=0,
        elapsed_ms=0.0,
    )


def _apply_rhwp_spacing_search_result(
    *,
    target: _RhwpSpacingAdjustmentTarget,
    search_result: _RhwpSpacingSearchResult,
    min_spacing: int,
    section_roots: list[etree._Element],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
    warnings: list[str],
) -> bool:
    if search_result.status != "fit" or search_result.spacing is None:
        warnings.append(
            f"rhwp 조판 기준으로는 '{target.label}' 문단을 자간만으로 "
            f"예상 {target.target_line_delta} 줄 넘침을 줄이지 못했어요. "
            f"최소 자간: {min_spacing}"
        )
        return False

    paragraph = _paragraph_by_flat_index(
        section_roots[target.section_index],
        target.paragraph_index,
    )
    if paragraph is None:
        warnings.append(f"'{target.label}' 문단 위치를 다시 찾지 못해 자간을 적용하지 않았어요.")
        return False
    _apply_spacing_override_to_paragraph(
        paragraph=paragraph,
        target_spacing=search_result.spacing,
        protected_prefix_len=target.protected_prefix_len,
        header_root=header_root,
        style_catalog=style_catalog,
        derived_style_cache=derived_style_cache,
    )
    spacing_label = "본문 자간" if target.protected_prefix_len > 0 else "자간"
    warnings.append(
        f"'{target.label}' 문단은 rhwp 조판에서 최소 자간 {min_spacing} 확인 후 "
        f"{spacing_label} {search_result.spacing}를 적용해 예상 {target.target_line_delta} 줄을 줄였어요."
    )
    return True


def _batch_measure_rhwp_min_spacing_candidates(
    *,
    temp_dir: Path,
    template_raw_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    targets: list[_RhwpSpacingAdjustmentTarget],
    min_spacing: int,
    render_context: RhwpRenderContext,
) -> dict[tuple[int, int, int], Any]:
    measurable_targets = [target for target in targets if target.current_spacing >= min_spacing]
    if not measurable_targets:
        return {}
    started_at = time.perf_counter()
    candidate_path = temp_dir / f"min-spacing{min_spacing}-probe.hwpx"
    _write_rhwp_min_spacing_probe_hwpx(
        candidate_path=candidate_path,
        base_hwpx_path=template_raw_path,
        section_names=section_names,
        section_roots=section_roots,
        header_root=header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
        targets=measurable_targets,
        min_spacing=min_spacing,
    )
    try:
        probe_context = get_or_create_render_context(candidate_path)
    except RhwpSidecarError:
        return {}
    render_context.diagnostics["spacing_min_probe_batch_count"] = (
        render_context.diagnostics.get("spacing_min_probe_batch_count", 0) + 1
    )
    render_context.diagnostics["spacing_candidate_count"] = (
        render_context.diagnostics.get("spacing_candidate_count", 0) + 1
    )
    _record_rhwp_candidate_measurement(render_context, started_at)

    measurements: dict[tuple[int, int, int], Any] = {}
    for target in measurable_targets:
        try:
            measurements[_rhwp_spacing_target_identity(target)] = probe_context.measure_paragraph(
                _rhwp_spacing_measurement_target(target)
            )
        except RhwpSidecarError:
            continue
    return measurements


def _collect_rhwp_spacing_targets(
    *,
    section_roots: list[etree._Element],
    style_catalog: dict[str, Any],
    candidate_paragraph_ids: set[int],
    candidate_paragraph_keys: set[tuple[int, str]] | None = None,
    target_line_delta: int,
) -> list[_RhwpSpacingAdjustmentTarget]:
    targets: list[_RhwpSpacingAdjustmentTarget] = []
    for section_index, section_root in enumerate(section_roots):
        occurrence_by_text: dict[str, int] = {}
        for paragraph_index, paragraph in enumerate(section_root.xpath(".//hp:p", namespaces=NS)):
            paragraph_ir = _paragraph_ir_from_xml(
                paragraph=paragraph,
                source_index=None,
                style_catalog=style_catalog,
                fallback_container_width_hwpunit=DEFAULT_CONTAINER_WIDTH_HWPUNIT,
            )
            if not paragraph_ir.text:
                continue
            occurrence_key = _normalize_rhwp_spacing_text(paragraph_ir.text)
            occurrence_index = occurrence_by_text.get(occurrence_key, 0)
            occurrence_by_text[occurrence_key] = occurrence_index + 1
            matches_paragraph_id = id(paragraph) in candidate_paragraph_ids
            matches_paragraph_key = (
                candidate_paragraph_keys is not None
                and (section_index, paragraph.getroottree().getpath(paragraph))
                in candidate_paragraph_keys
            )
            if not matches_paragraph_id and not matches_paragraph_key:
                continue
            protected_prefix_len = _protected_spacing_prefix_length(paragraph_ir.text)
            if protected_prefix_len >= len(paragraph_ir.text):
                continue
            targets.append(
                _RhwpSpacingAdjustmentTarget(
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    occurrence_index=occurrence_index,
                    protected_prefix_len=protected_prefix_len,
                    current_spacing=paragraph_ir.style_profile.spacing,
                    target_line_delta=target_line_delta,
                    label=_paragraph_warning_label(paragraph_ir.text),
                    text=paragraph_ir.text,
                    style_profile=paragraph_ir.style_profile,
                    runs=paragraph_ir.runs,
                    paragraph_layout=paragraph_ir.paragraph_layout,
                    container_width_hwpunit=paragraph_ir.container_width_hwpunit,
                )
            )
    return targets


def _normalize_rhwp_spacing_text(value: str) -> str:
    return " ".join(str(value or "").split())


def _rhwp_spacing_measurement_target(target: _RhwpSpacingAdjustmentTarget) -> dict[str, Any]:
    return {
        "section_index": target.section_index,
        "paragraph_index": None,
        "json_path": None,
        "target_text": target.text,
        "occurrence_index": target.occurrence_index,
    }


def _record_rhwp_candidate_measurement(
    render_context: RhwpRenderContext,
    started_at: float,
) -> None:
    render_context.diagnostics["measure_paragraph_call_count"] = (
        render_context.diagnostics.get("measure_paragraph_call_count", 0) + 1
    )
    render_context.diagnostics["total_rhwp_ms"] = round(
        float(render_context.diagnostics.get("total_rhwp_ms", 0.0))
        + ((time.perf_counter() - started_at) * 1000.0),
        3,
    )


def _rhwp_spacing_target_identity(target: _RhwpSpacingAdjustmentTarget) -> tuple[int, int, int]:
    return (target.section_index, target.paragraph_index, target.occurrence_index)


def _select_rhwp_spacing_candidate(
    *,
    temp_dir: Path,
    template_raw_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    target: _RhwpSpacingAdjustmentTarget,
    min_spacing: int,
    spacing_step: int,
    current_line_count: int,
    desired_line_count: int,
    render_context: RhwpRenderContext,
    min_measurement: Any | None = None,
    cache_key: str | None = None,
) -> _RhwpSpacingSearchResult:
    started_at = time.perf_counter()
    if target.current_spacing <= min_spacing:
        return _RhwpSpacingSearchResult(
            status="skip",
            current_line_count=current_line_count,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
        )

    if cache_key is None:
        cache_key = _rhwp_spacing_search_cache_key(
            target=target,
            min_spacing=min_spacing,
            spacing_step=spacing_step,
            current_line_count=current_line_count,
            desired_line_count=desired_line_count,
        )
    cached_result = _RHWP_SPACING_SEARCH_CACHE.get(cache_key)
    if cached_result is not None:
        render_context.diagnostics["spacing_search_cache_hit_count"] = (
            render_context.diagnostics.get("spacing_search_cache_hit_count", 0) + 1
        )
        return _RhwpSpacingSearchResult(
            status=cached_result.status,
            spacing=cached_result.spacing,
            boundary_spacing=cached_result.boundary_spacing,
            safety_margin=cached_result.safety_margin,
            current_line_count=current_line_count,
            resulting_line_count=cached_result.resulting_line_count,
            min_probe_line_count=cached_result.min_probe_line_count,
            candidate_count=0,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
        )

    measurement_target = _rhwp_spacing_measurement_target(target)
    measured_by_spacing: dict[int, Any] = {}

    def measure_candidate(spacing: int):
        if spacing in measured_by_spacing:
            return measured_by_spacing[spacing]
        candidate_started_at = time.perf_counter()
        candidate_path = temp_dir / (
            f"s{target.section_index}-p{target.paragraph_index}-spacing{spacing}.hwpx"
        )
        _write_rhwp_spacing_candidate_hwpx(
            candidate_path=candidate_path,
            base_hwpx_path=template_raw_path,
            section_names=section_names,
            section_roots=section_roots,
            header_root=header_root,
            archive_entries=archive_entries,
            updated_content_hpf=updated_content_hpf,
            section_index=target.section_index,
            paragraph_index=target.paragraph_index,
            target_spacing=spacing,
            protected_prefix_len=target.protected_prefix_len,
        )
        candidate_context = get_or_create_render_context(candidate_path)
        measurement = candidate_context.measure_paragraph(measurement_target)
        measured_by_spacing[spacing] = measurement
        render_context.diagnostics["spacing_candidate_count"] = (
            render_context.diagnostics.get("spacing_candidate_count", 0) + 1
        )
        _record_rhwp_candidate_measurement(render_context, candidate_started_at)
        return measurement

    if min_measurement is not None:
        measured_by_spacing[min_spacing] = min_measurement
    else:
        min_measurement = measure_candidate(min_spacing)
    if min_measurement.line_count > desired_line_count:
        result = _RhwpSpacingSearchResult(
            status="not_fit",
            current_line_count=current_line_count,
            resulting_line_count=min_measurement.line_count,
            min_probe_line_count=min_measurement.line_count,
            candidate_count=len(measured_by_spacing),
            elapsed_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
        )
        _store_rhwp_spacing_search_cache(cache_key, result)
        return result

    candidate_spacings = _rhwp_spacing_candidate_grid(
        current_spacing=target.current_spacing,
        min_spacing=min_spacing,
        spacing_step=spacing_step,
    )
    low = 0
    high = len(candidate_spacings) - 1
    selected_index: int | None = None
    while low <= high:
        mid = (low + high) // 2
        spacing = candidate_spacings[mid]
        measurement = measure_candidate(spacing)
        if measurement.line_count <= desired_line_count:
            selected_index = mid
            high = mid - 1
        else:
            low = mid + 1

    if selected_index is None:
        selected_index = candidate_spacings.index(min_spacing)

    # Boundary verification keeps the chosen value closest to 0 even if a future
    # rhwp build shows a small non-monotonic edge around the binary-search split.
    while selected_index > 0:
        previous_index = selected_index - 1
        previous_spacing = candidate_spacings[previous_index]
        previous_measurement = measure_candidate(previous_spacing)
        if previous_measurement.line_count > desired_line_count:
            break
        selected_index = previous_index

    boundary_spacing = candidate_spacings[selected_index]
    safety_margin = _rhwp_spacing_safety_margin(spacing_step)
    selected_spacing = max(min_spacing, boundary_spacing - safety_margin)
    selected_safety_margin = max(0, boundary_spacing - selected_spacing)
    if selected_spacing == min_spacing and selected_safety_margin < safety_margin and min_spacing > -16:
        result = _RhwpSpacingSearchResult(
            status="not_fit",
            current_line_count=current_line_count,
            resulting_line_count=min_measurement.line_count,
            min_probe_line_count=min_measurement.line_count,
            candidate_count=len(measured_by_spacing),
            elapsed_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
        )
        _store_rhwp_spacing_search_cache(cache_key, result)
        return result
    selected_measurement = measure_candidate(selected_spacing)
    result = _RhwpSpacingSearchResult(
        status="fit",
        spacing=selected_spacing,
        boundary_spacing=boundary_spacing,
        safety_margin=selected_safety_margin,
        current_line_count=current_line_count,
        resulting_line_count=selected_measurement.line_count,
        min_probe_line_count=min_measurement.line_count,
        candidate_count=len(measured_by_spacing),
        elapsed_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
    )
    _store_rhwp_spacing_search_cache(cache_key, result)
    return result


def _rhwp_spacing_candidate_grid(
    *,
    current_spacing: int,
    min_spacing: int,
    spacing_step: int,
) -> list[int]:
    step = max(1, abs(int(spacing_step or 1)))
    spacings: list[int] = []
    spacing = current_spacing - step
    while spacing >= min_spacing:
        spacings.append(spacing)
        spacing -= step
    if min_spacing not in spacings:
        spacings.append(min_spacing)
    return sorted(set(spacings), reverse=True)


def _rhwp_spacing_safety_margin(spacing_step: int) -> int:
    return 2


_RHWP_SPACING_SEARCH_CACHE_MAX_SIZE = 512
_RHWP_SPACING_SEARCH_CACHE: dict[str, _RhwpSpacingSearchResult] = {}


def _rhwp_spacing_search_cache_key(
    *,
    target: _RhwpSpacingAdjustmentTarget,
    min_spacing: int,
    spacing_step: int,
    current_line_count: int,
    desired_line_count: int,
) -> str:
    payload = {
        "text": target.text,
        "protected_prefix_len": target.protected_prefix_len,
        "current_spacing": target.current_spacing,
        "target_line_delta": target.target_line_delta,
        "min_spacing": min_spacing,
        "spacing_step": spacing_step,
        "current_line_count": current_line_count,
        "desired_line_count": desired_line_count,
        "container_width_hwpunit": target.container_width_hwpunit,
        "style_profile": _model_cache_payload(target.style_profile),
        "paragraph_layout": _model_cache_payload(target.paragraph_layout),
        "runs": [
            {
                "text": run.text,
                "char_pr_id_ref": run.char_pr_id_ref if run.style_profile is None else None,
                "style_profile": _model_cache_payload(run.style_profile),
            }
            for run in target.runs
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _model_cache_payload(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _store_rhwp_spacing_search_cache(
    key: str,
    result: _RhwpSpacingSearchResult,
) -> None:
    if len(_RHWP_SPACING_SEARCH_CACHE) >= _RHWP_SPACING_SEARCH_CACHE_MAX_SIZE:
        _RHWP_SPACING_SEARCH_CACHE.pop(next(iter(_RHWP_SPACING_SEARCH_CACHE)))
    _RHWP_SPACING_SEARCH_CACHE[key] = _RhwpSpacingSearchResult(
        status=result.status,
        spacing=result.spacing,
        boundary_spacing=result.boundary_spacing,
        safety_margin=result.safety_margin,
        current_line_count=result.current_line_count,
        resulting_line_count=result.resulting_line_count,
        min_probe_line_count=result.min_probe_line_count,
        candidate_count=result.candidate_count,
        elapsed_ms=result.elapsed_ms,
    )


def _record_rhwp_spacing_search(
    render_context: RhwpRenderContext,
    target: _RhwpSpacingAdjustmentTarget,
    result: _RhwpSpacingSearchResult,
) -> None:
    searches = render_context.diagnostics.setdefault("spacing_searches", [])
    if isinstance(searches, list):
        searches.append(
            {
                "label": target.label,
                "algorithm": "min_probe_binary_search",
                "status": result.status,
                "selected_spacing": result.spacing,
                "boundary_spacing": result.boundary_spacing,
                "safety_margin": result.safety_margin,
                "current_line_count": result.current_line_count,
                "resulting_line_count": result.resulting_line_count,
                "min_probe_line_count": result.min_probe_line_count,
                "candidate_count": result.candidate_count,
                "elapsed_ms": result.elapsed_ms,
            }
        )
    render_context.diagnostics["spacing_binary_search_count"] = (
        render_context.diagnostics.get("spacing_binary_search_count", 0) + 1
    )
    render_context.diagnostics["spacing_binary_search_ms"] = round(
        float(render_context.diagnostics.get("spacing_binary_search_ms", 0.0))
        + result.elapsed_ms,
        3,
    )


def _solve_spacing_line_reduction_candidate(**_kwargs: Any) -> None:
    """Deprecated compatibility shim.

    rhwp spacing search now materializes candidate HWPX files and measures them
    through the render context. This function remains only so older tests or
    monkeypatches fail loudly if the legacy solver is accidentally called.
    """

    raise RuntimeError("legacy heuristic spacing solver is disabled; use rhwp candidate search")


def _write_rhwp_spacing_candidate_hwpx(
    *,
    candidate_path: Path,
    base_hwpx_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    section_index: int,
    paragraph_index: int,
    target_spacing: int,
    protected_prefix_len: int,
) -> None:
    candidate_section_roots = [deepcopy(root) for root in section_roots]
    candidate_header_root = deepcopy(header_root)
    candidate_style_catalog = _build_style_catalog(candidate_header_root)
    candidate_paragraph = _paragraph_by_flat_index(
        candidate_section_roots[section_index],
        paragraph_index,
    )
    if candidate_paragraph is None:
        raise RhwpSidecarError(
            "rhwp_autofit_failed",
            "자간 후보 문단 위치를 찾지 못했습니다.",
            details={"section_index": section_index, "paragraph_index": paragraph_index},
        )
    _apply_spacing_override_to_paragraph(
        paragraph=candidate_paragraph,
        target_spacing=target_spacing,
        protected_prefix_len=protected_prefix_len,
        header_root=candidate_header_root,
        style_catalog=candidate_style_catalog,
        derived_style_cache={},
    )
    _write_assembled_hwpx(
        template_raw_path=base_hwpx_path,
        resolved_output_path=candidate_path,
        section_names=section_names,
        section_roots=candidate_section_roots,
        header_root=candidate_header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
    )


def _write_rhwp_min_spacing_probe_hwpx(
    *,
    candidate_path: Path,
    base_hwpx_path: Path,
    section_names: list[str],
    section_roots: list[etree._Element],
    header_root: etree._Element,
    archive_entries: dict[str, bytes],
    updated_content_hpf: bytes | None,
    targets: list[_RhwpSpacingAdjustmentTarget],
    min_spacing: int,
) -> None:
    candidate_section_roots = [deepcopy(root) for root in section_roots]
    candidate_header_root = deepcopy(header_root)
    candidate_style_catalog = _build_style_catalog(candidate_header_root)
    for target in targets:
        candidate_paragraph = _paragraph_by_flat_index(
            candidate_section_roots[target.section_index],
            target.paragraph_index,
        )
        if candidate_paragraph is None:
            continue
        _apply_spacing_override_to_paragraph(
            paragraph=candidate_paragraph,
            target_spacing=min_spacing,
            protected_prefix_len=target.protected_prefix_len,
            header_root=candidate_header_root,
            style_catalog=candidate_style_catalog,
            derived_style_cache={},
        )
    _write_assembled_hwpx(
        template_raw_path=base_hwpx_path,
        resolved_output_path=candidate_path,
        section_names=section_names,
        section_roots=candidate_section_roots,
        header_root=candidate_header_root,
        archive_entries=archive_entries,
        updated_content_hpf=updated_content_hpf,
    )


def _paragraph_by_flat_index(section_root: etree._Element, paragraph_index: int) -> etree._Element | None:
    paragraphs = section_root.xpath(".//hp:p", namespaces=NS)
    if paragraph_index < 0 or paragraph_index >= len(paragraphs):
        return None
    return paragraphs[paragraph_index]


def _apply_pagination_directives(
    *,
    section_roots: list[etree._Element],
    pagination_directives: list[PaginationDirectiveSpec],
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
) -> None:
    for directive in sorted(
        pagination_directives,
        key=lambda entry: entry.scope_path,
        reverse=True,
    ):
        marker_paragraph = _find_paragraph_by_scope_path_for_block(section_roots, directive.scope_path)
        if marker_paragraph is None:
            raise DocumentReadError(
                f"Pagination marker paragraph was not found for directive {directive.directive_id}."
            )

        target_paragraph = _resolve_pagination_target_paragraph(
            marker_paragraph=marker_paragraph,
            target_kind=directive.target_kind,
        )
        if target_paragraph is None:
            raise DocumentReadError(
                f"Pagination target paragraph was not found for directive {directive.directive_id}."
            )

        target_para_pr_id_ref = _resolve_para_pr_id_with_page_break_before(
            base_para_pr_id_ref=target_paragraph.get("paraPrIDRef"),
            page_break_before=directive.action == "page_break_before",
            header_root=header_root,
            style_catalog=style_catalog,
            page_break_para_style_cache=page_break_para_style_cache,
        )
        if target_para_pr_id_ref is not None:
            target_paragraph.set("paraPrIDRef", target_para_pr_id_ref)
            _strip_linesegarray(target_paragraph)
            _strip_ancestor_table_host_linesegarrays_for_node(target_paragraph)

        marker_parent = marker_paragraph.getparent()
        if marker_parent is not None and marker_paragraph in marker_parent:
            marker_parent.remove(marker_paragraph)


def _resolve_pagination_target_paragraph(
    *,
    marker_paragraph: etree._Element,
    target_kind: str,
) -> etree._Element | None:
    parent = marker_paragraph.getparent()
    if parent is None:
        return None
    marker_index = parent.index(marker_paragraph)
    for next_index in range(marker_index + 1, len(parent)):
        candidate = parent[next_index]
        if etree.QName(candidate).localname != "p":
            continue
        if target_kind == "table_host_paragraph":
            if candidate.xpath("./hp:run/hp:tbl", namespaces=NS):
                return candidate
            return None
        return candidate
    return None


def _paragraph_warning_label(text: str, max_chars: int = 28) -> str:
    compact_text = " ".join(text.split())
    if len(compact_text) <= max_chars:
        return compact_text
    return compact_text[: max_chars - 1] + "…"


def _protected_spacing_prefix_length(text: str) -> int:
    bullet_anchor_match = LEADING_BULLET_ANCHOR_PATTERN.match(text)
    if bullet_anchor_match is None:
        return 0

    protected_len = bullet_anchor_match.end("anchor")
    label_match = LEADING_SPACING_PROTECTED_LABEL_PATTERN.match(text[protected_len:])
    if label_match is not None:
        protected_len += label_match.end()
    return protected_len


def _runs_with_spacing_after_prefix(
    runs: list[TextRun],
    *,
    protected_prefix_len: int,
    target_spacing: int | None,
) -> list[TextRun]:
    if target_spacing is None:
        return runs

    updated_runs: list[TextRun] = []
    remaining_protected_len = max(protected_prefix_len, 0)
    for run in runs:
        if not run.text:
            updated_runs.append(run)
            continue
        protected_text_len = min(len(run.text), remaining_protected_len)
        target_text = run.text[protected_text_len:]
        if protected_text_len > 0:
            updated_runs.append(run.model_copy(update={"text": run.text[:protected_text_len]}))
            remaining_protected_len -= protected_text_len
        if target_text:
            style_profile = run.style_profile
            if style_profile is not None:
                style_profile = style_profile.model_copy(update={"spacing": target_spacing})
            updated_runs.append(
                run.model_copy(
                    update={
                        "text": target_text,
                        "style_profile": style_profile,
                    }
                )
            )
    return updated_runs


def _apply_spacing_override_to_paragraph(
    *,
    paragraph: etree._Element,
    target_spacing: int,
    protected_prefix_len: int = 0,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_style_cache: dict[tuple[str | None, bool, int, int | None], str | None],
) -> None:
    remaining_protected_len = max(protected_prefix_len, 0)
    for run in list(paragraph.xpath("./hp:run", namespaces=NS)):
        if not run.xpath("./hp:t", namespaces=NS):
            continue
        run_text = "".join(run.xpath("./hp:t/text()", namespaces=NS))
        if not run_text:
            continue
        base_char_pr_id_ref = run.get("charPrIDRef")
        resolved_char_pr_id_ref = _resolve_char_pr_id_with_overrides(
            base_char_pr_id_ref=base_char_pr_id_ref,
            spacing_override=target_spacing,
            header_root=header_root,
            style_catalog=style_catalog,
            derived_style_cache=derived_style_cache,
        )

        protected_text_len = min(len(run_text), remaining_protected_len)
        target_text = run_text[protected_text_len:]
        if protected_text_len == 0:
            if resolved_char_pr_id_ref is None:
                run.attrib.pop("charPrIDRef", None)
            else:
                run.set("charPrIDRef", resolved_char_pr_id_ref)
            continue
        remaining_protected_len -= protected_text_len
        if not target_text:
            continue

        run_parent = run.getparent()
        if run_parent is None:
            continue
        insert_at = run_parent.index(run)
        run_parent.insert(
            insert_at,
            _clone_run_with_text(
                run,
                text=run_text[:protected_text_len],
                char_pr_id_ref=base_char_pr_id_ref,
            ),
        )
        run_parent.insert(
            insert_at + 1,
            _clone_run_with_text(
                run,
                text=target_text,
                char_pr_id_ref=resolved_char_pr_id_ref,
            ),
        )
        run_parent.remove(run)
    _strip_linesegarray(paragraph)


def _resolve_para_pr_id_with_page_break_before(
    *,
    base_para_pr_id_ref: str | None,
    page_break_before: bool,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    page_break_para_style_cache: dict[tuple[str | None, bool], str | None],
) -> str | None:
    cache_key = (base_para_pr_id_ref, page_break_before)
    if cache_key in page_break_para_style_cache:
        return page_break_para_style_cache[cache_key]
    if base_para_pr_id_ref is None:
        page_break_para_style_cache[cache_key] = None
        return None

    base_para_pr = _find_para_pr_element(header_root, base_para_pr_id_ref)
    if base_para_pr is None:
        page_break_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref

    if _para_pr_page_break_before(base_para_pr) == page_break_before:
        page_break_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref

    derived_para_pr = deepcopy(base_para_pr)
    derived_para_pr_id = str(style_catalog["next_para_pr_id"])
    style_catalog["next_para_pr_id"] += 1
    derived_para_pr.set("id", derived_para_pr_id)
    _set_para_pr_page_break_before(derived_para_pr, enabled=page_break_before)

    parent = base_para_pr.getparent()
    if parent is None:
        page_break_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref
    parent.append(derived_para_pr)
    _increment_item_count(parent)
    style_catalog["para_pr"][derived_para_pr_id] = _serialize_element(derived_para_pr)
    page_break_para_style_cache[cache_key] = derived_para_pr_id
    return derived_para_pr_id


def _resolve_para_pr_id_with_layout_overrides(
    *,
    base_para_pr_id_ref: str | None,
    left_margin_hwpunit: int,
    right_margin_hwpunit: int,
    indentation_hwpunit: int,
    force_left_align: bool,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    derived_para_style_cache: dict[tuple[str | None, int, int, int, bool], str | None],
) -> str | None:
    current_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=base_para_pr_id_ref,
    )
    if (
        current_layout.left_margin_hwpunit == left_margin_hwpunit
        and current_layout.right_margin_hwpunit == right_margin_hwpunit
        and current_layout.indentation_hwpunit == indentation_hwpunit
    ):
        return base_para_pr_id_ref

    cache_key = (
        base_para_pr_id_ref,
        int(left_margin_hwpunit),
        int(right_margin_hwpunit),
        int(indentation_hwpunit),
        force_left_align,
    )
    if cache_key in derived_para_style_cache:
        return derived_para_style_cache[cache_key]

    if base_para_pr_id_ref is None:
        derived_para_style_cache[cache_key] = None
        return None

    base_para_pr = _find_para_pr_element(header_root, base_para_pr_id_ref)
    if base_para_pr is None:
        derived_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref

    derived_para_pr = deepcopy(base_para_pr)
    derived_para_pr_id = str(style_catalog["next_para_pr_id"])
    style_catalog["next_para_pr_id"] += 1
    derived_para_pr.set("id", derived_para_pr_id)
    _set_para_pr_margin_values(
        derived_para_pr,
        left_margin_hwpunit=left_margin_hwpunit,
        right_margin_hwpunit=right_margin_hwpunit,
        indentation_hwpunit=indentation_hwpunit,
    )
    if force_left_align:
        _normalize_para_pr_alignment_for_hanging_indent(derived_para_pr)

    parent = base_para_pr.getparent()
    if parent is None:
        derived_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref
    parent.append(derived_para_pr)
    _increment_item_count(parent)
    style_catalog["para_pr"][derived_para_pr_id] = _serialize_element(derived_para_pr)
    derived_para_style_cache[cache_key] = derived_para_pr_id
    return derived_para_pr_id


def _resolve_para_pr_id_with_spacing_before_override(
    *,
    base_para_pr_id_ref: str | None,
    spacing_before_hwpunit: int,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> str | None:
    if base_para_pr_id_ref is None:
        return None
    current_spacing_before_hwpunit = _paragraph_spacing_before_hwpunit(
        style_catalog=style_catalog,
        para_pr_id_ref=base_para_pr_id_ref,
    )
    if current_spacing_before_hwpunit == spacing_before_hwpunit:
        return base_para_pr_id_ref

    base_para_pr = _find_para_pr_element(header_root, base_para_pr_id_ref)
    if base_para_pr is None:
        return base_para_pr_id_ref

    derived_para_pr = deepcopy(base_para_pr)
    derived_para_pr_id = str(style_catalog["next_para_pr_id"])
    style_catalog["next_para_pr_id"] += 1
    derived_para_pr.set("id", derived_para_pr_id)
    for branch_name, margin in _ensure_para_pr_margin_targets(derived_para_pr):
        _set_core_margin_value(
            margin,
            "prev",
            _serialize_para_margin_value(branch_name, spacing_before_hwpunit),
        )

    parent = base_para_pr.getparent()
    if parent is None:
        return base_para_pr_id_ref
    parent.append(derived_para_pr)
    _increment_item_count(parent)
    style_catalog["para_pr"][derived_para_pr_id] = _serialize_element(derived_para_pr)
    return derived_para_pr_id


def _resolve_centered_para_pr_id(
    *,
    base_para_pr_id_ref: str | None,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    centered_para_style_cache: dict[tuple[str | None, str], str | None],
) -> str | None:
    cache_key = (base_para_pr_id_ref, "CENTER")
    if cache_key in centered_para_style_cache:
        return centered_para_style_cache[cache_key]
    if base_para_pr_id_ref is None:
        centered_para_style_cache[cache_key] = None
        return None

    base_para_pr = _find_para_pr_element(header_root, base_para_pr_id_ref)
    if base_para_pr is None:
        centered_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref

    align = _find_child(base_para_pr, "align")
    if align is not None and align.get("horizontal") == "CENTER":
        centered_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref

    derived_para_pr = deepcopy(base_para_pr)
    derived_para_pr_id = str(style_catalog["next_para_pr_id"])
    style_catalog["next_para_pr_id"] += 1
    derived_para_pr.set("id", derived_para_pr_id)

    derived_align = _find_child(derived_para_pr, "align")
    if derived_align is None:
        derived_align = etree.Element(f"{{{HEAD_NS}}}align")
        derived_para_pr.append(derived_align)
    derived_align.set("horizontal", "CENTER")

    parent = base_para_pr.getparent()
    if parent is None:
        centered_para_style_cache[cache_key] = base_para_pr_id_ref
        return base_para_pr_id_ref
    parent.append(derived_para_pr)
    _increment_item_count(parent)
    style_catalog["para_pr"][derived_para_pr_id] = _serialize_element(derived_para_pr)
    centered_para_style_cache[cache_key] = derived_para_pr_id
    return derived_para_pr_id


def _set_para_pr_margin_values(
    para_pr: etree._Element,
    *,
    left_margin_hwpunit: int,
    right_margin_hwpunit: int,
    indentation_hwpunit: int,
) -> None:
    margin_targets = _ensure_para_pr_margin_targets(para_pr)
    for branch_name, margin in margin_targets:
        _set_core_margin_value(
            margin,
            "left",
            _serialize_para_margin_value(branch_name, left_margin_hwpunit),
        )
        _set_core_margin_value(
            margin,
            "right",
            _serialize_para_margin_value(branch_name, right_margin_hwpunit),
        )
        _set_core_margin_value(
            margin,
            "intent",
            _serialize_para_margin_value(branch_name, indentation_hwpunit),
        )


def _ensure_para_pr_margin_targets(
    para_pr: etree._Element,
) -> list[tuple[str, etree._Element]]:
    switch = _find_child(para_pr, "switch")
    if switch is not None:
        margin_targets: list[tuple[str, etree._Element]] = []
        for branch_name in ("case", "default"):
            branch = _find_child(switch, branch_name)
            if branch is None:
                continue
            margin = _find_child(branch, "margin")
            if margin is None:
                margin = etree.Element(f"{{{HEAD_NS}}}margin")
                branch.insert(0, margin)
            margin_targets.append((branch_name, margin))
        if margin_targets:
            return margin_targets

    margin = _find_child(para_pr, "margin")
    if margin is None:
        margin = etree.Element(f"{{{HEAD_NS}}}margin")
        para_pr.append(margin)
    return [("direct", margin)]


def _serialize_para_margin_value(branch_name: str, value_hwpunit: int) -> int:
    if branch_name == "default":
        return make_hwpunit_urc(value_hwpunit)
    return int(value_hwpunit)


def _para_pr_page_break_before(para_pr: etree._Element) -> bool:
    break_setting = _find_child(para_pr, "breakSetting")
    if break_setting is None:
        return False
    return break_setting.get("pageBreakBefore") == "1"


def _paragraph_first_line_start_hwpunit(paragraph_layout: ParagraphLayout) -> int:
    if paragraph_layout.indentation_hwpunit >= 0:
        return paragraph_layout.left_margin_hwpunit + paragraph_layout.indentation_hwpunit
    return paragraph_layout.left_margin_hwpunit


def _set_para_pr_page_break_before(para_pr: etree._Element, *, enabled: bool) -> None:
    break_setting = _find_child(para_pr, "breakSetting")
    if break_setting is None:
        align = _find_child(para_pr, "align")
        break_setting = etree.Element(f"{{{HEAD_NS}}}breakSetting")
        break_setting.set("breakLatinWord", "KEEP_WORD")
        break_setting.set("breakNonLatinWord", "KEEP_WORD")
        break_setting.set("widowOrphan", "0")
        break_setting.set("keepWithNext", "0")
        break_setting.set("keepLines", "0")
        break_setting.set("lineWrap", "BREAK")
        insert_index = para_pr.index(align) + 1 if align is not None else 0
        para_pr.insert(insert_index, break_setting)
    break_setting.set("pageBreakBefore", "1" if enabled else "0")


def _normalize_para_pr_alignment_for_hanging_indent(para_pr: etree._Element) -> None:
    align = _find_child(para_pr, "align")
    if align is None:
        return
    if align.get("horizontal") == "JUSTIFY":
        align.set("horizontal", "LEFT")


def _set_core_margin_value(margin: etree._Element, child_name: str, value_hwpunit: int) -> None:
    child = _find_child(margin, child_name)
    if child is None:
        child = etree.Element(f"{{{CORE_NS}}}{child_name}")
        child.set("unit", "HWPUNIT")
        margin.append(child)
    child.set("value", str(int(value_hwpunit)))


def _find_para_pr_element(header_root: etree._Element, para_pr_id_ref: str) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != "paraPr":
            continue
        if element.get("id") == para_pr_id_ref:
            return element
    return None


def _is_object_only_table_host_paragraph(paragraph: etree._Element) -> bool:
    if not paragraph.xpath("./hp:run[hp:tbl]", namespaces=NS):
        return False
    non_table_text = "".join(
        paragraph.xpath("./hp:run[not(hp:tbl)]//hp:t/text()", namespaces=NS)
    ).strip()
    return not non_table_text


def _build_document_ir(
    *,
    document_id: str,
    source_path: Path,
    section_roots: list[etree._Element],
    style_catalog: dict[str, Any],
    warnings: list[str],
) -> DocumentIR:
    paragraphs: list[ParagraphIR] = []
    source_index = 0
    for section_root in section_roots:
        page_layout = _page_layout_from_section(section_root)
        section_container_width_hwpunit = _section_container_width_hwpunit(page_layout)
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            paragraphs.append(
                _paragraph_ir_from_xml(
                    paragraph=paragraph,
                    source_index=source_index,
                    style_catalog=style_catalog,
                    fallback_container_width_hwpunit=section_container_width_hwpunit,
                )
            )
            source_index += 1
    return DocumentIR(
        document_id=document_id,
        source_path=str(source_path),
        paragraphs=paragraphs,
        warnings=warnings,
    )


def _build_preview_text(section_roots: list[etree._Element]) -> str:
    lines: list[str] = []
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            text = "".join(paragraph.xpath("./hp:run/hp:t/text()", namespaces=NS)).strip()
            if text:
                lines.append(f"<{text}>")
    return "\n".join(lines) + ("\n" if lines else "")


def _update_content_hpf_modified_date(content_hpf_bytes: bytes | None) -> bytes | None:
    if content_hpf_bytes is None:
        return None
    root = etree.fromstring(content_hpf_bytes)
    namespaces = {"opf": "http://www.idpf.org/2007/opf/"}
    modified_nodes = root.xpath('.//opf:meta[@name="ModifiedDate"]', namespaces=namespaces)
    if modified_nodes:
        modified_nodes[0].text = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


def _build_minimal_content_hpf(section_names: list[str]) -> bytes:
    opf_ns = "http://www.idpf.org/2007/opf/"
    package = etree.Element(
        f"{{{opf_ns}}}package",
        nsmap={"opf": opf_ns},
        version="",
        attrib={"unique-identifier": "", "id": ""},
    )
    metadata = etree.SubElement(package, f"{{{opf_ns}}}metadata")
    etree.SubElement(metadata, f"{{{opf_ns}}}title")
    language = etree.SubElement(metadata, f"{{{opf_ns}}}language")
    language.text = "ko"
    for name in ("creator", "subject", "description", "CreatedDate", "ModifiedDate", "date", "keyword"):
        meta = etree.SubElement(metadata, f"{{{opf_ns}}}meta", name=name, content="text")
        meta.text = ""
    manifest = etree.SubElement(package, f"{{{opf_ns}}}manifest")
    etree.SubElement(
        manifest,
        f"{{{opf_ns}}}item",
        id="header",
        href="Contents/header.xml",
        attrib={"media-type": "application/xml"},
    )
    for index, section_name in enumerate(section_names):
        etree.SubElement(
            manifest,
            f"{{{opf_ns}}}item",
            id=f"section{index}",
            href=section_name,
            attrib={"media-type": "application/xml"},
        )
    spine = etree.SubElement(package, f"{{{opf_ns}}}spine")
    etree.SubElement(spine, f"{{{opf_ns}}}itemref", idref="header")
    for index, _section_name in enumerate(section_names):
        etree.SubElement(spine, f"{{{opf_ns}}}itemref", idref=f"section{index}")
    return etree.tostring(package, encoding="UTF-8", xml_declaration=True, standalone=True)


def _resolve_run_style(
    text_fragments: list[dict[str, Any]],
    style_catalog: dict[str, Any],
) -> ResolvedPlaceholderStyle:
    for fragment in text_fragments:
        char_pr_id_ref = fragment["char_pr_id_ref"]
        resolved_style = _resolve_char_style(char_pr_id_ref=char_pr_id_ref, style_catalog=style_catalog)
        if resolved_style is not None:
            return resolved_style
    return ResolvedPlaceholderStyle()


def _paragraph_ir_from_xml(
    *,
    paragraph: etree._Element,
    source_index: int | None,
    style_catalog: dict[str, Any],
    fallback_container_width_hwpunit: int,
) -> ParagraphIR:
    text_fragments = _collect_paragraph_fragments(paragraph)
    text = "".join(fragment["text"] for fragment in text_fragments)
    paragraph_layout = _paragraph_layout_from_style_catalog(
        style_catalog=style_catalog,
        para_pr_id_ref=paragraph.get("paraPrIDRef"),
    )
    paragraph_style_profile = _resolved_style_to_style_profile(
        _resolve_run_style(text_fragments, style_catalog)
    )
    runs = [
        TextRun(
            text=fragment["text"],
            style_ref=_safe_string(paragraph.get("styleIDRef")),
            char_pr_id_ref=fragment["char_pr_id_ref"],
            style_profile=_style_profile_from_char_pr_id(
                style_catalog=style_catalog,
                char_pr_id_ref=fragment["char_pr_id_ref"],
                fallback_style_profile=paragraph_style_profile,
            ),
        )
        for fragment in text_fragments
        if fragment["text"]
    ]
    return ParagraphIR(
        paragraph_id=make_paragraph_id(source_index or 0),
        text=text,
        container_width_hwpunit=_paragraph_container_width_hwpunit(
            paragraph=paragraph,
            fallback_container_width_hwpunit=fallback_container_width_hwpunit,
        ),
        style_profile=paragraph_style_profile,
        paragraph_layout=paragraph_layout,
        runs=runs,
        source_index=source_index,
    )


def _page_layout_from_section(section_root: etree._Element) -> PageLayout | None:
    section_properties = section_root.xpath(".//hp:secPr", namespaces=NS)
    if not section_properties:
        return None
    page_properties = section_properties[0].xpath("./hp:pagePr", namespaces=NS)
    if not page_properties:
        return None
    page_properties_node = page_properties[0]
    margin_nodes = page_properties_node.xpath("./hp:margin", namespaces=NS)
    if not margin_nodes:
        return None
    margin_node = margin_nodes[0]
    column_properties = section_root.xpath(".//hp:colPr", namespaces=NS)
    column_count = int(column_properties[0].get("colCount", "1")) if column_properties else 1
    column_spacing_hwpunit = (
        int(section_properties[0].get("spaceColumns", "0"))
        if column_properties
        else 0
    )
    return PageLayout(
        paper_width_hwpunit=int(page_properties_node.get("width")),
        paper_height_hwpunit=int(page_properties_node.get("height")),
        landscape=page_properties_node.get("landscape") == "WIDELY",
        left_margin_hwpunit=int(margin_node.get("left")),
        right_margin_hwpunit=int(margin_node.get("right")),
        top_margin_hwpunit=int(margin_node.get("top")),
        bottom_margin_hwpunit=int(margin_node.get("bottom")),
        header_length_hwpunit=int(margin_node.get("header")),
        footer_length_hwpunit=int(margin_node.get("footer")),
        gutter_length_hwpunit=int(margin_node.get("gutter")),
        gutter_type=0,
        column_count=column_count,
        column_spacing_hwpunit=column_spacing_hwpunit,
    )


def _section_container_width_hwpunit(page_layout: PageLayout | None) -> int:
    if page_layout is None:
        return DEFAULT_CONTAINER_WIDTH_HWPUNIT
    line_width_metrics = calculate_line_width_metrics(page_layout=page_layout)
    return int(round(line_width_metrics.column_width_hwpunit))


def _page_body_width_excluding_side_margins_hwpunit(page_layout: PageLayout | None) -> int:
    if page_layout is None:
        return DEFAULT_CONTAINER_WIDTH_HWPUNIT
    return max(
        int(page_layout.paper_width_hwpunit)
        - int(page_layout.left_margin_hwpunit)
        - int(page_layout.right_margin_hwpunit),
        0,
    )


def _paragraph_layout_from_style_catalog(
    *,
    style_catalog: dict[str, Any],
    para_pr_id_ref: str | None,
) -> ParagraphLayout:
    if not para_pr_id_ref:
        return ParagraphLayout()
    paragraph_snapshot = style_catalog["para_pr"].get(para_pr_id_ref)
    if paragraph_snapshot is None:
        return ParagraphLayout()

    branch_name, margin_snapshot = _paragraph_margin_branch_snapshot(paragraph_snapshot)
    return ParagraphLayout(
        left_margin_hwpunit=_margin_value(margin_snapshot, "left", branch_name=branch_name),
        right_margin_hwpunit=_margin_value(margin_snapshot, "right", branch_name=branch_name),
        indentation_hwpunit=_margin_value(margin_snapshot, "intent", branch_name=branch_name),
    )


def _paragraph_margin_branch_snapshot(snapshot: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    switch_snapshot = _child_snapshot(snapshot, "switch")
    if switch_snapshot is not None:
        case_snapshot = _child_snapshot(switch_snapshot, "case")
        if case_snapshot is not None:
            margin_snapshot = _child_snapshot(case_snapshot, "margin")
            if margin_snapshot is not None:
                return "case", margin_snapshot
        default_snapshot = _child_snapshot(switch_snapshot, "default")
        if default_snapshot is not None:
            margin_snapshot = _child_snapshot(default_snapshot, "margin")
            if margin_snapshot is not None:
                return "default", margin_snapshot
    return "direct", _child_snapshot(snapshot, "margin")


def _margin_value(
    margin_snapshot: dict[str, Any] | None,
    tag: str,
    *,
    branch_name: str,
) -> int:
    if margin_snapshot is None:
        return 0
    value_snapshot = _child_snapshot(margin_snapshot, tag)
    if value_snapshot is None:
        return 0
    raw_value = value_snapshot.get("attrs", {}).get("value", 0)
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError):
        return 0
    if branch_name == "default":
        return decode_hwpunit_urc(parsed_value)
    return parsed_value


def _paragraph_container_width_hwpunit(
    *,
    paragraph: etree._Element,
    fallback_container_width_hwpunit: int,
) -> int:
    table_cell = _find_ancestor_by_local_name(paragraph, "tc")
    if table_cell is None:
        return fallback_container_width_hwpunit
    cell_size = _find_child(table_cell, "cellSz")
    if cell_size is None:
        return fallback_container_width_hwpunit
    raw_width = cell_size.get("width")
    if raw_width in (None, ""):
        return fallback_container_width_hwpunit
    try:
        return int(raw_width)
    except ValueError:
        return fallback_container_width_hwpunit


def _table_sort_key(table_context: TableCellContext | None) -> tuple[int, int, int]:
    if table_context is None:
        return (0, 0, 0)
    return (table_context.table_index, table_context.row, table_context.col)


def _section_sort_key(part_name: str) -> tuple[int, str]:
    match = re.search(r"section(\d+)\.xml$", part_name)
    if match is None:
        return (0, part_name)
    return (int(match.group(1)), part_name)


def _normalize_identifier(value: str) -> str:
    normalized = re.sub(r"[^\w]+", "_", value.strip(), flags=re.UNICODE)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized.lower()


def _paragraph_position_key(
    spec: RepeatBlockSpec,
    paragraph: etree._Element,
    fallback_index: int,
) -> int:
    paragraph_id = paragraph.get("id")
    if paragraph_id and paragraph_id in spec.clone_source_paragraph_ids:
        return spec.clone_source_paragraph_ids.index(paragraph_id)
    return spec.start_paragraph_index + fallback_index


def _read_xml_part(archive: ZipFile, part_name: str) -> etree._Element:
    return _read_xml_bytes(archive.read(part_name))


def _read_xml_bytes(payload: bytes) -> etree._Element:
    return etree.fromstring(payload)


def _safe_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
