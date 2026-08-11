"""Build faithful-enough editor preview JSON from template assembly output."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.domain import ParagraphIR, StyleProfile
from hwp_fit_mcp.editor.default_table_style import default_table_style_path
from hwp_fit_mcp.layout.base_calculator import calculate_text_width
from hwp_fit_mcp.layout_backends.registry import get_layout_backend
from hwp_fit_mcp.preview.models import (
    PreviewAction,
    PreviewBlock,
    PreviewDocument,
    PreviewInlineRun,
    PreviewLineOverlay,
    PreviewPage,
    PreviewTable,
    PreviewTableCell,
    PreviewTableCellContentItem,
    PreviewTableCellParagraph,
    PreviewTableRow,
)
from hwp_fit_mcp.preview.units import hwpunit_to_pt, spacing_to_letter_spacing_pt
from hwp_fit_mcp.rhwp_layer import get_or_create_render_context
from hwp_fit_mcp.rhwp_layer.sidecar import RhwpSidecarError
from hwp_fit_mcp.runtime_paths import project_root, template_root
from hwp_fit_mcp.template_engine import AssembledDocumentArtifact, TemplateRenderOptions
from hwp_fit_mcp.template_engine.date_normalizer import normalize_dates_in_text
from hwp_fit_mcp.template_engine.xml_utils import _text_node_content
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    UPLOADED_HWPX_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)

REPO_ROOT = project_root()
DEFAULT_TEMPLATE_ROOT = template_root()
PREVIEW_BLOCK_VERTICAL_CHROME_PT = 0.0
FIXED_TABLE_ROLES = {
    "header_table",
    "header_meta_table",
    "title_table",
    "template_fixed",
    "footer_table",
}


def build_preview_document(
    *,
    template_id: str,
    payload: dict[str, Any],
    artifact: AssembledDocumentArtifact,
    template_dir: str | Path | None = None,
    render_options: TemplateRenderOptions | None = None,
) -> PreviewDocument:
    """Create the editor preview contract for a freshly assembled document."""

    template_id = canonical_template_id(template_id)
    resolved_template_dir = (
        Path(template_dir) if template_dir is not None else DEFAULT_TEMPLATE_ROOT / template_id
    )
    style_index = _load_style_index(resolved_template_dir)
    template_style = _load_template_style_resources(resolved_template_dir)
    markdown_table_style = _load_markdown_table_style_resources(resolved_template_dir)
    assembled_style = _load_hwpx_style_resources(Path(artifact.output_hwpx_path)) or template_style
    inline_runs_by_path = _collect_inline_runs_by_json_path(
        hwpx_path=Path(artifact.output_hwpx_path),
        payload=payload,
        template_style=assembled_style,
    )
    markdown_table_layouts = _collect_markdown_table_layouts(
        hwpx_path=Path(artifact.output_hwpx_path),
        payload=payload,
        template_style=_markdown_preview_style_resources(
            assembled_style=assembled_style,
            markdown_table_style=markdown_table_style,
        ),
    )
    paragraph_matcher = _ParagraphMatcher(artifact.document_ir.paragraphs)
    warnings = list(artifact.warnings)

    prefer_assembled_preview = (
        is_template_id(template_id, UPLOADED_HWPX_TEMPLATE_ID)
        or _style_has_page_break_before(assembled_style)
    )
    blocks = []
    if not prefer_assembled_preview:
        blocks = _build_general_report_blocks(
            payload=payload,
            style_index=style_index,
            template_style=template_style,
            markdown_table_style=markdown_table_style,
            inline_runs_by_path=inline_runs_by_path,
            markdown_table_layouts=markdown_table_layouts,
            render_options=render_options or TemplateRenderOptions(),
            paragraph_matcher=paragraph_matcher,
        )
    if not blocks:
        blocks = _build_assembled_hwpx_blocks(
            hwpx_path=Path(artifact.output_hwpx_path),
            payload=payload,
            template_style=assembled_style,
            inline_runs_by_path=inline_runs_by_path,
            paragraph_matcher=paragraph_matcher,
            render_options=render_options or TemplateRenderOptions(),
        )
        if blocks:
            warnings.append("문서 파일 기준으로 미리보기를 만들었어요.")
        else:
            blocks = _build_generic_blocks(
                payload=payload,
                style_index=style_index,
                template_style=template_style,
                paragraph_matcher=paragraph_matcher,
            )
            warnings.append("문서 파일 구조를 읽지 못해 입력 내용 기준으로 미리보기를 만들었어요.")

    blocks = _apply_template_preview_metadata(
        template_id=template_id,
        payload=payload,
        blocks=blocks,
    )
    pages = _paginate_blocks(blocks, assembled_style)
    if (render_options or TemplateRenderOptions()).render_layer_backend == "rhwp_layer":
        rhwp_structural_blocks = _build_assembled_hwpx_blocks(
            hwpx_path=Path(artifact.output_hwpx_path),
            payload=payload,
            template_style=assembled_style,
            inline_runs_by_path=inline_runs_by_path,
            paragraph_matcher=paragraph_matcher,
            render_options=render_options or TemplateRenderOptions(),
        )
        pages = _attach_rhwp_render_layers(
            pages=pages,
            hwpx_path=Path(artifact.output_hwpx_path),
            blocks=blocks,
            structural_blocks=rhwp_structural_blocks,
            payload=payload,
        )
    return PreviewDocument(
        title=_preview_document_title(payload),
        template_id=template_id,
        pages=pages,
        source={
            "output_hwpx_path": artifact.output_hwpx_path,
            "template_dir": artifact.template_dir,
            "assembled_field_count": artifact.assembled_field_count,
            "rendered_repeat_counts": artifact.rendered_repeat_counts,
            "font_mapping": _preview_font_mapping(),
            "layout_backend": (render_options or TemplateRenderOptions()).layout_backend,
            **_preview_date_source(payload),
        },
        warnings=warnings,
    )


def _preview_document_title(payload: dict[str, Any]) -> str:
    for key in ("보고서_제목", "제목", "문서제목", "보도자료명", "title"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _preview_date_source(payload: dict[str, Any]) -> dict[str, str]:
    generation = payload.get("_speech_material_generation")
    if not isinstance(generation, dict):
        return {}
    date_roles = generation.get("date_roles")
    if not isinstance(date_roles, dict):
        return {}
    source: dict[str, str] = {}
    for role in ("document_written_date", "filename_date"):
        details = date_roles.get(role)
        value = str(details.get("value") or "").strip() if isinstance(details, dict) else ""
        if value:
            source[role] = value
    return source


def _attach_rhwp_render_layers(
    *,
    pages: list[PreviewPage],
    hwpx_path: Path,
    blocks: list[PreviewBlock],
    structural_blocks: list[PreviewBlock],
    payload: dict[str, Any],
) -> list[PreviewPage]:
    """Attach rhwp PageLayerTree JSON to preview pages.

    This is intentionally strict: if rhwp is selected as the render source, the
    editor should not silently fall back to browser CSS line breaking.
    """

    try:
        rhwp_context = get_or_create_render_context(hwpx_path)
        rhwp_render = rhwp_context.render
    except RhwpSidecarError:
        raise
    except Exception as exc:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "문서를 정확히 조판하지 못했어요. 기존 방식으로 추정하지 않고 멈췄어요.",
        ) from exc

    lookup = _preview_block_lookup(blocks)
    _merge_rhwp_structural_lookup(lookup, structural_blocks)
    appendix_title_overlays = _appendix_title_overlay_targets(payload)
    if not rhwp_render.pages:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "문서를 정확히 조판하지 못했어요. 기존 방식으로 추정하지 않고 멈췄어요.",
        )

    rendered_page_payloads: list[dict[str, Any]] = []
    for index, rendered_page in enumerate(rhwp_render.pages):
        page = pages[index] if index < len(pages) else PreviewPage(page_id=f"page-{index + 1:03d}")
        render_layer = rendered_page.render_layer
        line_overlays = [
            _line_overlay_with_preview_identity(
                item,
                lookup,
                appendix_title_overlays=appendix_title_overlays,
            )
            for item in rendered_page.line_overlays
            if not _is_non_selectable_rhwp_line_overlay(item, payload)
        ]
        line_overlays = _reconcile_line_overlay_paragraph_identity(line_overlays, lookup)
        unmapped_line_overlays = [item for item in line_overlays if not item.json_path]
        line_overlays = [item for item in line_overlays if item.json_path]
        paragraph_id_map = _line_overlay_paragraph_id_map(line_overlays)
        width_pt = _rhwp_layer_px_to_pt(render_layer.get("pageWidth")) or page.width_pt
        height_pt = _rhwp_layer_px_to_pt(render_layer.get("pageHeight")) or page.height_pt
        rendered_page_payloads.append(
            {
                "page": page,
                "render_layer": render_layer,
                "line_overlays": line_overlays,
                "unmapped_line_overlays": unmapped_line_overlays,
                "paragraph_id_map": paragraph_id_map,
                "width_pt": width_pt,
                "height_pt": height_pt,
                "rhwp_page_index": rendered_page.page_index,
            }
        )

    assigned_pages_by_block_id = _rhwp_block_page_assignments(
        blocks=blocks,
        line_overlay_pages=[payload["line_overlays"] for payload in rendered_page_payloads],
    )
    updated_pages: list[PreviewPage] = []
    for index, payload_data in enumerate(rendered_page_payloads):
        page = payload_data["page"]
        page_blocks = _blocks_for_rhwp_page(
            page_index=index,
            blocks=blocks,
            assigned_pages_by_block_id=assigned_pages_by_block_id,
            fallback_blocks=page.blocks,
            render_layer=payload_data["render_layer"],
            line_overlays=payload_data["line_overlays"],
        )
        updated_pages.append(
            page.model_copy(
                update={
                    "page_id": f"rhwp-page-{index + 1:03d}",
                    "width_pt": payload_data["width_pt"],
                    "height_pt": payload_data["height_pt"],
                    "render_layer": payload_data["render_layer"],
                    "line_overlays": payload_data["line_overlays"],
                    "blocks": page_blocks,
                    "diagnostics_hwpunit": {
                        **page.diagnostics_hwpunit,
                        "render_layer_backend": "rhwp_layer",
                        "rhwp_page_index": payload_data["rhwp_page_index"],
                        "unmapped_line_overlay_count": len(
                            payload_data["unmapped_line_overlays"]
                        ),
                        "paragraph_id_map": payload_data["paragraph_id_map"],
                        "unmapped_selectable_line_overlay_count": len(
                            payload_data["unmapped_line_overlays"]
                        ),
                        "unmapped_line_overlay_samples": _line_overlay_diagnostic_samples(
                            payload_data["unmapped_line_overlays"]
                        ),
                    },
                }
            )
        )
    return trim_trailing_empty_preview_pages(updated_pages)


def _line_overlay_diagnostic_samples(
    line_overlays: list[PreviewLineOverlay],
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for line in line_overlays[:limit]:
        samples.append(
            {
                "text_preview": line.text[:80],
                "paragraph_id": line.paragraph_id,
                "preview_id": line.preview_id,
                "section_index": line.section_index,
                "paragraph_index": line.paragraph_index,
                "line_index": line.line_index,
                "bbox": line.bbox,
            }
        )
    return samples


def _line_overlay_paragraph_id_map(
    line_overlays: list[PreviewLineOverlay],
) -> dict[str, dict[str, Any]]:
    by_source_paragraph_id: dict[str, list[dict[str, str]]] = {}
    by_paragraph_id: dict[str, list[dict[str, str]]] = {}
    by_json_path: dict[str, list[dict[str, str]]] = {}
    seen_targets: set[tuple[str, str, str, str]] = set()
    for line in line_overlays:
        source_paragraph_id = str(line.source_paragraph_id or "").strip()
        paragraph_id = str(line.paragraph_id or "").strip()
        if not source_paragraph_id or not paragraph_id:
            continue
        entry = {
            "source_paragraph_id": source_paragraph_id,
            "paragraph_id": paragraph_id,
        }
        if line.json_path:
            entry["json_path"] = line.json_path
        if line.preview_id:
            entry["preview_id"] = line.preview_id
        source_key = (
            source_paragraph_id,
            paragraph_id,
            str(line.json_path or ""),
            str(line.preview_id or ""),
        )
        if source_key in seen_targets:
            continue
        seen_targets.add(source_key)
        by_source_paragraph_id.setdefault(source_paragraph_id, []).append(entry)
        by_paragraph_id.setdefault(paragraph_id, []).append(entry)
        if line.json_path:
            by_json_path.setdefault(line.json_path, []).append(entry)
    return {
        "by_source_paragraph_id": by_source_paragraph_id,
        "by_paragraph_id": by_paragraph_id,
        "by_json_path": by_json_path,
    }


def _blocks_for_rhwp_page(
    *,
    page_index: int,
    blocks: list[PreviewBlock],
    assigned_pages_by_block_id: dict[int, set[int]],
    fallback_blocks: list[PreviewBlock],
    render_layer: dict[str, Any] | None = None,
    line_overlays: list[PreviewLineOverlay] | None = None,
) -> list[PreviewBlock]:
    """Return preview identity blocks that belong to the rendered rhwp page."""

    page_blocks: list[PreviewBlock] = []
    seen_block_ids: set[int] = set()
    split_source_preview_ids = _split_source_preview_ids_for_rhwp_page(
        page_index=page_index,
        blocks=[*fallback_blocks, *blocks],
        assigned_pages_by_block_id=assigned_pages_by_block_id,
    )
    for block in fallback_blocks:
        assigned_pages = assigned_pages_by_block_id.get(id(block))
        if block.role == "header_reserved_space":
            continue
        if assigned_pages is not None and page_index not in assigned_pages:
            continue
        if block.preview_id in split_source_preview_ids:
            continue
        page_blocks.append(block)
        seen_block_ids.add(id(block))

    for block in blocks:
        assigned_pages = assigned_pages_by_block_id.get(id(block))
        if assigned_pages is None or page_index not in assigned_pages:
            continue
        if id(block) in seen_block_ids:
            continue
        if block.role == "header_reserved_space":
            continue
        if block.preview_id in split_source_preview_ids:
            continue
        page_blocks.append(block)
        seen_block_ids.add(id(block))
    _append_rhwp_rendered_table_blocks(page_blocks, seen_block_ids, blocks, render_layer)
    return _table_page_parts_with_rhwp_overlay_rows(
        page_blocks,
        source_blocks=blocks,
        line_overlays=line_overlays or [],
    )


def _table_page_parts_with_rhwp_overlay_rows(
    page_blocks: list[PreviewBlock],
    *,
    source_blocks: list[PreviewBlock],
    line_overlays: list[PreviewLineOverlay],
) -> list[PreviewBlock]:
    overlay_paths = [line.json_path for line in line_overlays if line.json_path]
    if not overlay_paths:
        return page_blocks
    source_by_preview_id = {
        block.preview_id: block
        for block in source_blocks
        if block.table is not None and block.preview_id
    }
    updated_blocks: list[PreviewBlock] = []
    for block in page_blocks:
        split_source_id = str(block.diagnostics_hwpunit.get("split_from_preview_id") or "")
        source_block = source_by_preview_id.get(split_source_id)
        if block.table is None or source_block is None or source_block.table is None:
            updated_blocks.append(block)
            continue
        rows = _table_rows_for_rhwp_overlay_paths(source_block.table.rows, overlay_paths)
        if not rows or len(rows) <= len(block.table.rows):
            updated_blocks.append(block)
            continue
        part = block.model_copy(deep=True)
        assert part.table is not None
        part.table.rows = rows
        part.table.border_color = _dominant_border_color(rows)
        part.diagnostics_hwpunit["rhwp_overlay_row_sync"] = True
        updated_blocks.append(part)
    return updated_blocks


def _table_rows_for_rhwp_overlay_paths(
    rows: list[PreviewTableRow],
    overlay_paths: list[str],
) -> list[PreviewTableRow]:
    header_rows, body_rows = _table_header_and_body_rows(rows)
    matched_body_rows = [
        row
        for row in body_rows
        if _preview_table_row_matches_overlay_paths(row, overlay_paths)
    ]
    return [*header_rows, *matched_body_rows] if matched_body_rows else []


def _preview_table_row_matches_overlay_paths(
    row: PreviewTableRow,
    overlay_paths: list[str],
) -> bool:
    for cell in row.cells:
        if _preview_node_matches_rhwp_page(
            cell,
            overlay_keys=set(),
            overlay_paths=overlay_paths,
        ):
            return True
    return False


def _split_source_preview_ids_for_rhwp_page(
    *,
    page_index: int,
    blocks: list[PreviewBlock],
    assigned_pages_by_block_id: dict[int, set[int]],
) -> set[str]:
    split_source_preview_ids: set[str] = set()
    for block in blocks:
        split_source_id = block.diagnostics_hwpunit.get("split_from_preview_id")
        if not split_source_id:
            continue
        assigned_pages = assigned_pages_by_block_id.get(id(block))
        if assigned_pages is not None and page_index not in assigned_pages:
            continue
        split_source_preview_ids.add(str(split_source_id))
    return split_source_preview_ids


def _append_rhwp_rendered_table_blocks(
    page_blocks: list[PreviewBlock],
    seen_block_ids: set[int],
    blocks: list[PreviewBlock],
    render_layer: dict[str, Any] | None,
) -> None:
    rendered_table_text = _compact_overlay_match_text(
        _rhwp_render_layer_table_text(render_layer or {})
    )
    if not rendered_table_text:
        return
    split_source_preview_ids = {
        str(block.diagnostics_hwpunit.get("split_from_preview_id") or "")
        for block in page_blocks
        if block.diagnostics_hwpunit.get("split_from_preview_id")
    }
    for block in blocks:
        if (
            id(block) in seen_block_ids
            or block.role == "header_reserved_space"
            or block.table is None
            or block.preview_id in split_source_preview_ids
        ):
            continue
        if _table_block_matches_rhwp_rendered_text(block, rendered_table_text):
            page_blocks.append(block)
            seen_block_ids.add(id(block))


def _table_block_matches_rhwp_rendered_text(block: PreviewBlock, rendered_table_text: str) -> bool:
    if block.table is None:
        return False
    cell_texts = [
        _compact_overlay_match_text(cell.text)
        for row in block.table.rows
        for cell in row.cells
        if _compact_overlay_match_text(cell.text)
    ]
    if not cell_texts:
        return False
    whole_signature = "".join(cell_texts)
    if whole_signature and whole_signature in rendered_table_text:
        return True
    matched = [text for text in cell_texts if text in rendered_table_text]
    required = min(len(cell_texts), 4)
    return len(matched) >= required and len(matched) >= max(2, len(cell_texts) // 2)


def _rhwp_render_layer_table_text(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    root = node.get("root")
    if isinstance(root, dict):
        return _rhwp_render_layer_table_text(root)
    group_kind = node.get("groupKind") or node.get("group_kind") or {}
    parts: list[str] = []
    if group_kind.get("kind") == "tableCell":
        parts.extend(_rhwp_render_layer_text_runs(node))
        return " ".join(parts)
    child = node.get("child")
    if isinstance(child, dict):
        parts.append(_rhwp_render_layer_table_text(child))
    for item in node.get("children") or []:
        parts.append(_rhwp_render_layer_table_text(item))
    return " ".join(part for part in parts if part)


def _rhwp_render_layer_text_runs(node: Any) -> list[str]:
    if not isinstance(node, dict):
        return []
    parts = [
        str(op.get("text") or "")
        for op in node.get("ops") or []
        if isinstance(op, dict)
        and op.get("type") == "textRun"
        and str(op.get("text") or "").strip()
    ]
    child = node.get("child")
    if isinstance(child, dict):
        parts.extend(_rhwp_render_layer_text_runs(child))
    for item in node.get("children") or []:
        parts.extend(_rhwp_render_layer_text_runs(item))
    return parts


def _rhwp_block_page_assignments(
    *,
    blocks: list[PreviewBlock],
    line_overlay_pages: list[list[PreviewLineOverlay]],
) -> dict[int, set[int]]:
    assignments: dict[int, set[int]] = {}
    overlay_page_matchers = [
        _rhwp_page_overlay_matcher(line_overlays) for line_overlays in line_overlay_pages
    ]
    for page_index, (overlay_keys, overlay_paths) in enumerate(overlay_page_matchers):
        if not overlay_keys and not overlay_paths:
            continue
        for block in blocks:
            if _preview_node_matches_rhwp_page(
                block,
                overlay_keys=overlay_keys,
                overlay_paths=overlay_paths,
            ):
                assignments.setdefault(id(block), set()).add(page_index)
    return assignments


def _rhwp_page_overlay_matcher(
    line_overlays: list[PreviewLineOverlay],
) -> tuple[set[str], list[str]]:
    overlay_keys = {
        key
        for line in line_overlays
        for key in (line.json_path, line.preview_id, line.paragraph_id)
        if key
    }
    overlay_paths = [line.json_path for line in line_overlays if line.json_path]
    return overlay_keys, overlay_paths


def _preview_node_matches_rhwp_page(
    node: Any,
    *,
    overlay_keys: set[str],
    overlay_paths: list[str],
) -> bool:
    for key in (
        getattr(node, "json_path", None),
        getattr(node, "preview_id", None),
        getattr(node, "paragraph_id", None),
    ):
        if key and key in overlay_keys:
            return True
    json_path = getattr(node, "json_path", None)
    if json_path and any(_json_paths_related(json_path, path) for path in overlay_paths):
        return True

    table = getattr(node, "table", None)
    if table is not None:
        for row in table.rows:
            for cell in row.cells:
                if _preview_node_matches_rhwp_page(
                    cell,
                    overlay_keys=overlay_keys,
                    overlay_paths=overlay_paths,
                ):
                    return True
    for paragraph in getattr(node, "paragraphs", []) or []:
        if _preview_node_matches_rhwp_page(
            paragraph,
            overlay_keys=overlay_keys,
            overlay_paths=overlay_paths,
        ):
            return True
    for nested_table in getattr(node, "nested_tables", []) or []:
        for row in nested_table.rows:
            for cell in row.cells:
                if _preview_node_matches_rhwp_page(
                    cell,
                    overlay_keys=overlay_keys,
                    overlay_paths=overlay_paths,
                ):
                    return True
    for item in getattr(node, "content_items", []) or []:
        if _preview_node_matches_rhwp_page(
            item.paragraph,
            overlay_keys=overlay_keys,
            overlay_paths=overlay_paths,
        ):
            return True
        table = item.table
        if table is not None:
            for row in table.rows:
                for cell in row.cells:
                    if _preview_node_matches_rhwp_page(
                        cell,
                        overlay_keys=overlay_keys,
                        overlay_paths=overlay_paths,
                    ):
                        return True
    return False


def _json_paths_related(left: str, right: str) -> bool:
    if left == right:
        return True
    return right.startswith(f"{left}.") or left.startswith(f"{right}.")


def _rhwp_layer_px_to_pt(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    return round(numeric * 72.0 / 96.0, 3)


def _preview_block_lookup(blocks: list[PreviewBlock]) -> dict[str, Any]:
    lookup: dict[str, Any] = {"__nodes__": [], "__body_nodes__": [], "__cell_nodes__": []}
    for block in blocks:
        _add_preview_lookup_node(lookup, block)
    return lookup


def _merge_rhwp_structural_lookup(lookup: dict[str, Any], blocks: list[PreviewBlock]) -> None:
    for block in blocks:
        _merge_rhwp_structural_lookup_node(lookup, block)


def _merge_rhwp_structural_lookup_node(lookup: dict[str, Any], node: Any) -> None:
    if node is None:
        return
    diagnostics = getattr(node, "diagnostics_hwpunit", None)
    structural_key = (
        diagnostics.get("rhwp_structural_key") if isinstance(diagnostics, dict) else None
    )
    if structural_key:
        json_path = getattr(node, "json_path", None)
        preview_id = getattr(node, "preview_id", None)
        candidate = lookup.get(json_path or "") or lookup.get(preview_id or "")
        node_kind, _ = _preview_node_container_identity(node)
        candidate_kind, _ = _preview_node_container_identity(candidate)
        lookup[structural_key] = (
            candidate if candidate is not None and candidate_kind == node_kind else node
        )
        if node_kind == "table_cell" and node not in lookup.get("__cell_nodes__", []):
            lookup.setdefault("__cell_nodes__", []).append(node)
    table = getattr(node, "table", None)
    if table is not None:
        for row in table.rows:
            for cell in row.cells:
                _merge_rhwp_structural_lookup_node(lookup, cell)
    for paragraph in getattr(node, "paragraphs", []) or []:
        _merge_rhwp_structural_lookup_node(lookup, paragraph)
    for nested_table in getattr(node, "nested_tables", []) or []:
        for row in nested_table.rows:
            for cell in row.cells:
                _merge_rhwp_structural_lookup_node(lookup, cell)
    for item in getattr(node, "content_items", []) or []:
        _merge_rhwp_structural_lookup_node(lookup, item.paragraph)
        table = item.table
        if table is not None:
            for row in table.rows:
                for cell in row.cells:
                    _merge_rhwp_structural_lookup_node(lookup, cell)


def _add_preview_lookup_node(lookup: dict[str, Any], node: Any) -> None:
    if node is None:
        return
    diagnostics = getattr(node, "diagnostics_hwpunit", None)
    structural_key = (
        diagnostics.get("rhwp_structural_key") if isinstance(diagnostics, dict) else None
    )
    if structural_key:
        lookup[structural_key] = node
    if getattr(node, "json_path", None):
        lookup[node.json_path] = node
    if getattr(node, "preview_id", None):
        lookup[node.preview_id] = node
    if getattr(node, "paragraph_id", None):
        lookup[node.paragraph_id] = node
    if getattr(node, "json_path", None) and isinstance(getattr(node, "text", None), str):
        lookup["__nodes__"].append(node)
        container_kind, _ = _preview_node_container_identity(node)
        lookup["__cell_nodes__" if container_kind == "table_cell" else "__body_nodes__"].append(
            node
        )
    table = getattr(node, "table", None)
    if table is not None:
        for row in table.rows:
            for cell in row.cells:
                _add_preview_lookup_node(lookup, cell)
    for paragraph in getattr(node, "paragraphs", []) or []:
        _add_preview_lookup_node(lookup, paragraph)
    for nested_table in getattr(node, "nested_tables", []) or []:
        for row in nested_table.rows:
            for cell in row.cells:
                _add_preview_lookup_node(lookup, cell)
    for item in getattr(node, "content_items", []) or []:
        _add_preview_lookup_node(lookup, item.paragraph)
        table = item.table
        if table is not None:
            for row in table.rows:
                for cell in row.cells:
                    _add_preview_lookup_node(lookup, cell)


def _line_overlay_with_preview_identity(
    item: Any,
    lookup: dict[str, Any],
    *,
    appendix_title_overlays: dict[str, tuple[str, str]],
) -> PreviewLineOverlay:
    data = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
    source_paragraph_id = str(data.get("paragraph_id") or "").strip()
    if source_paragraph_id:
        data["source_paragraph_id"] = source_paragraph_id
    block = None
    has_cell_context = data.get("cell_context") is not None
    cell_context = _normalized_cell_context(data.get("cell_context"))
    if cell_context is not None:
        data["cell_context"] = cell_context
    structural_key = (
        _rhwp_cell_structural_key(
            section_index=data.get("section_index"),
            parent_para_index=cell_context.get("parent_para_index"),
            path=cell_context.get("path"),
        )
        if has_cell_context and cell_context is not None
        else _rhwp_body_structural_key(
            data.get("section_index"),
            data.get("paragraph_index"),
        )
    )
    if structural_key and structural_key in lookup:
        block = lookup[structural_key]
    for key in (data.get("json_path"), data.get("preview_id"), data.get("paragraph_id")):
        if block is not None:
            break
        if key and key in lookup:
            candidate = lookup[key]
            candidate_kind, _ = _preview_node_container_identity(candidate)
            if not has_cell_context or candidate_kind == "table_cell":
                block = candidate
                break
    if block is None and not has_cell_context and not data.get("json_path"):
        appendix_target = _match_appendix_title_overlay(
            data.get("text") or "", appendix_title_overlays
        )
        if appendix_target is not None:
            json_path, preview_id = appendix_target
            data["json_path"] = json_path
            data["preview_id"] = preview_id
            block = lookup.get(json_path) or lookup.get(preview_id)
    labeled_block = None
    if block is None and not has_cell_context:
        labeled_block = _match_preview_lookup_node_by_text(
            data.get("text") or "",
            _preview_lookup_nodes_with_side_labels(lookup),
        )
        if labeled_block is not None:
            block = labeled_block
    if block is None:
        block = _match_preview_lookup_node_by_text(
            data.get("text") or "",
            lookup.get("__cell_nodes__" if has_cell_context else "__nodes__", []),
        )
    block = _prefer_text_matched_line_overlay_target(
        data.get("text") or "",
        block,
        lookup.get("__cell_nodes__" if has_cell_context else "__nodes__", []),
    )
    if block is not None:
        container_kind, table_role = _preview_node_container_identity(block)
        data["container_kind"] = container_kind
        if table_role:
            data["table_role"] = table_role
        if not data.get("preview_id"):
            data["preview_id"] = block.preview_id
        if not data.get("json_path"):
            data["json_path"] = block.json_path
        canonical_paragraph_id = str(getattr(block, "paragraph_id", "") or "").strip()
        if canonical_paragraph_id:
            data["paragraph_id"] = canonical_paragraph_id
        elif not data.get("paragraph_id"):
            data["paragraph_id"] = block.paragraph_id
        if table_role in FIXED_TABLE_ROLES:
            data["side_label"] = None
        elif not data.get("side_label"):
            side_label = str(getattr(block, "side_label", "") or "").strip()
            if side_label:
                data["side_label"] = side_label
    id_mapping = {}
    if source_paragraph_id:
        id_mapping["source_paragraph_id"] = source_paragraph_id
    if data.get("paragraph_id"):
        id_mapping["paragraph_id"] = str(data.get("paragraph_id") or "")
    if data.get("json_path"):
        id_mapping["json_path"] = str(data.get("json_path") or "")
    if data.get("preview_id"):
        id_mapping["preview_id"] = str(data.get("preview_id") or "")
    if id_mapping:
        data["id_mapping"] = id_mapping
    return PreviewLineOverlay.model_validate(data)


def _prefer_text_matched_line_overlay_target(
    text: str,
    current: Any | None,
    nodes: list[Any],
) -> Any | None:
    if current is None or _line_overlay_text_matches_preview_node(text, current):
        return current
    matched = _match_preview_lookup_node_by_text(text, nodes)
    return matched or current


def _line_overlay_text_matches_preview_node(text: str, node: Any) -> bool:
    line_text = _normalize_overlay_match_text(text)
    node_text = _normalize_overlay_match_text(getattr(node, "text", ""))
    if len(line_text) < 2 or len(node_text) < 2:
        return False
    if line_text == node_text or line_text in node_text or node_text in line_text:
        return True
    compact_line = _compact_overlay_match_text(line_text)
    compact_node = _compact_overlay_match_text(node_text)
    return bool(
        compact_line
        and compact_node
        and (compact_line in compact_node or compact_node in compact_line)
    )


def _rhwp_body_structural_key(section_index: Any, paragraph_index: Any) -> str | None:
    if not isinstance(section_index, int) or not isinstance(paragraph_index, int):
        return None
    return f"body:s{section_index}:p{paragraph_index}"


def _rhwp_cell_structural_key(
    *,
    section_index: Any,
    parent_para_index: Any,
    path: Any,
) -> str | None:
    if not isinstance(section_index, int) or not isinstance(parent_para_index, int):
        return None
    normalized_path = _normalized_cell_path(path)
    if not normalized_path:
        return None
    encoded_path = "/".join(
        "c{control_index}:x{cell_index}:p{cell_para_index}:d{text_direction}".format(**entry)
        for entry in normalized_path
    )
    return f"cell:s{section_index}:p{parent_para_index}:{encoded_path}"


def _normalized_cell_context(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    data = value.model_dump(mode="python") if hasattr(value, "model_dump") else value
    if not isinstance(data, dict):
        return None
    parent_para_index = data.get("parent_para_index", data.get("parentParaIndex"))
    path = _normalized_cell_path(data.get("path", data.get("cellPath")))
    if not isinstance(parent_para_index, int) or not path:
        return None
    return {"parent_para_index": parent_para_index, "path": path}


def _normalized_cell_path(value: Any) -> list[dict[str, int]]:
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, int]] = []
    for item in value:
        data = item.model_dump(mode="python") if hasattr(item, "model_dump") else item
        if not isinstance(data, dict):
            return []
        entry = {
            "control_index": data.get("control_index", data.get("controlIndex")),
            "cell_index": data.get("cell_index", data.get("cellIndex")),
            "cell_para_index": data.get("cell_para_index", data.get("cellParaIndex")),
            "text_direction": data.get("text_direction", data.get("textDirection", 0)),
        }
        if not all(isinstance(entry[key], int) for key in entry):
            return []
        normalized.append(entry)
    return normalized


def _preview_node_container_identity(node: Any) -> tuple[str, str | None]:
    diagnostics = getattr(node, "diagnostics_hwpunit", None)
    if not isinstance(diagnostics, dict):
        return "body", None
    container_kind = str(diagnostics.get("container_kind") or "body")
    table_role = str(diagnostics.get("table_role") or "").strip() or None
    return container_kind, table_role


def _appendix_title_overlay_targets(payload: dict[str, Any]) -> dict[str, tuple[str, str]]:
    targets: dict[str, tuple[str, str]] = {}
    for appendix_index, item in enumerate(payload.get("붙임목록", [])):
        if not isinstance(item, dict):
            continue
        title = str(item.get("붙임명") or "").strip()
        if not title:
            continue
        json_path = f"붙임목록[{appendix_index}].붙임명"
        preview_id = json_path.replace(".", "__").replace("[", "_").replace("]", "")
        compact_title = _compact_overlay_match_text(title)
        if compact_title:
            targets[compact_title] = (json_path, preview_id)
        rendered_title = _compact_overlay_match_text(f"붙임{appendix_index + 1}{title}")
        if rendered_title:
            targets[rendered_title] = (json_path, preview_id)
    return targets


def _match_appendix_title_overlay(
    text: str,
    appendix_title_overlays: dict[str, tuple[str, str]],
) -> tuple[str, str] | None:
    compact_text = _compact_overlay_match_text(text)
    if not compact_text or not compact_text.startswith("붙임"):
        return None
    best_key = ""
    best_target = None
    for key, target in appendix_title_overlays.items():
        if key and key in compact_text and len(key) > len(best_key):
            best_key = key
            best_target = target
    return best_target


def _is_non_selectable_rhwp_line_overlay(item: Any, payload: dict[str, Any]) -> bool:
    data = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
    bbox = data.get("bbox") or {}
    try:
        width = float(bbox.get("width", bbox.get("w", 0)) or 0)
        height = float(bbox.get("height", bbox.get("h", 0)) or 0)
    except (TypeError, ValueError):
        width = height = 0.0
    if not str(data.get("text") or "").strip() or width <= 0 or height <= 0:
        return True
    return _is_header_meta_line_overlay_data(data, payload)


def _is_header_meta_line_overlay_data(data: dict[str, Any], payload: dict[str, Any]) -> bool:
    text = _compact_overlay_match_text(data.get("text") or "")
    if not text:
        return False
    department = _compact_overlay_match_text(str(payload.get("부서명") or ""))
    written_date = _compact_overlay_match_text(str(payload.get("작성일자") or ""))
    if department and written_date and department in text and written_date in text:
        return True
    return text in {value for value in (department, written_date) if value}


def _reconcile_line_overlay_paragraph_identity(
    line_overlays: list[PreviewLineOverlay],
    lookup: dict[str, Any],
) -> list[PreviewLineOverlay]:
    grouped: dict[str, list[PreviewLineOverlay]] = {}
    for item in line_overlays:
        if item.paragraph_id and item.container_kind != "table_cell":
            grouped.setdefault(item.paragraph_id, []).append(item)

    replacement_by_paragraph: dict[str, Any] = {}
    for paragraph_id, items in grouped.items():
        if len(items) < 2:
            continue
        combined_text = _normalize_overlay_match_text(" ".join(item.text for item in items))
        if len(combined_text) < 2:
            continue
        candidates = []
        for item in items:
            for key in (item.json_path, item.preview_id):
                if key and key in lookup:
                    candidate = lookup[key]
                    if candidate not in candidates:
                        candidates.append(candidate)
        if sum(1 for candidate in candidates if getattr(candidate, "side_label", None)) > 1:
            continue
        best = _best_preview_node_for_combined_line_text(combined_text, candidates)
        if best is not None and _combined_line_text_matches_preview_node(combined_text, best):
            replacement_by_paragraph[paragraph_id] = best

    if not replacement_by_paragraph:
        return line_overlays

    reconciled: list[PreviewLineOverlay] = []
    for item in line_overlays:
        replacement = replacement_by_paragraph.get(item.paragraph_id or "")
        if replacement is None:
            reconciled.append(item)
            continue
        reconciled.append(
            item.model_copy(
                update={
                    "preview_id": replacement.preview_id,
                    "json_path": replacement.json_path,
                    "paragraph_id": replacement.paragraph_id or item.paragraph_id,
                    "id_mapping": {
                        **item.id_mapping,
                        "paragraph_id": replacement.paragraph_id or item.paragraph_id or "",
                        "json_path": replacement.json_path or "",
                        "preview_id": replacement.preview_id or "",
                    },
                    "side_label": str(getattr(replacement, "side_label", "") or "").strip()
                    or item.side_label,
                }
            )
        )
    return reconciled


def _best_preview_node_for_combined_line_text(text: str, candidates: list[Any]) -> Any | None:
    best = None
    best_score = 0
    compact_text = _compact_overlay_match_text(text)
    for candidate in candidates:
        candidate_text = _normalize_overlay_match_text(getattr(candidate, "text", ""))
        compact_candidate_text = _compact_overlay_match_text(candidate_text)
        if len(candidate_text) < 2:
            continue
        if candidate_text == text:
            score = len(candidate_text) * 3
        elif text in candidate_text:
            score = len(text) * 2
        elif candidate_text in text:
            score = len(candidate_text)
        elif compact_text and compact_text in compact_candidate_text:
            score = len(compact_text) * 2
        elif compact_candidate_text and compact_candidate_text in compact_text:
            score = len(compact_candidate_text)
        else:
            continue
        if score > best_score:
            best = candidate
            best_score = score
    return best


def _combined_line_text_matches_preview_node(text: str, node: Any) -> bool:
    node_text = _normalize_overlay_match_text(getattr(node, "text", ""))
    if len(node_text) < 2:
        return False
    if node_text == text:
        return True
    compact_text = _compact_overlay_match_text(text)
    compact_node_text = _compact_overlay_match_text(node_text)
    if not compact_text or not compact_node_text:
        return False
    if compact_node_text == compact_text:
        return True
    if compact_node_text in compact_text:
        return len(compact_node_text) >= len(compact_text) * 0.75
    return False


def _match_preview_lookup_node_by_text(text: str, nodes: list[Any]) -> Any | None:
    normalized_line = _normalize_overlay_match_text(text)
    if len(normalized_line) < 2:
        return None
    nodes = _dedupe_preview_nodes_for_text_match(nodes)
    contained_nodes = [
        node
        for node in nodes
        if (
            len(_normalize_overlay_match_text(getattr(node, "text", ""))) >= 2
            and _normalize_overlay_match_text(getattr(node, "text", "")) in normalized_line
            and _normalize_overlay_match_text(getattr(node, "text", "")) != normalized_line
        )
    ]
    if len(contained_nodes) > 1:
        return None
    best_node = None
    best_score = 0
    for node in nodes:
        node_text = _normalize_overlay_match_text(getattr(node, "text", ""))
        if len(node_text) < 2:
            continue
        if normalized_line == node_text:
            return node
        if normalized_line in node_text:
            score = len(normalized_line)
        elif node_text in normalized_line:
            score = len(node_text)
        else:
            continue
        if score > best_score:
            best_node = node
            best_score = score
    return best_node


def _preview_lookup_nodes_with_side_labels(lookup: dict[str, Any]) -> list[Any]:
    return [
        node
        for node in lookup.get("__nodes__", [])
        if str(getattr(node, "side_label", "") or "").strip()
    ]


def _dedupe_preview_nodes_for_text_match(nodes: list[Any]) -> list[Any]:
    deduped: list[Any] = []
    seen: set[tuple[Any, ...]] = set()
    for node in nodes:
        key = (
            getattr(node, "json_path", None),
            getattr(node, "preview_id", None),
            getattr(node, "paragraph_id", None),
            _normalize_overlay_match_text(getattr(node, "text", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(node)
    return deduped


def _normalize_overlay_match_text(value: str) -> str:
    text = str(value or "").translate(_TYPOGRAPHIC_PUNCTUATION_TRANSLATION)
    text = normalize_dates_in_text(text)
    text = " ".join(text.split())
    return text.lstrip("□◦-·*▵△ ")


def _compact_overlay_match_text(value: str) -> str:
    return "".join(_normalize_overlay_match_text(value).split())


def _apply_template_preview_metadata(
    *,
    template_id: str,
    payload: dict[str, Any],
    blocks: list[PreviewBlock],
) -> list[PreviewBlock]:
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return _apply_press_release_side_labels(payload=payload, blocks=blocks)
    if is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return _apply_general_report_appendix_selection_targets(
            payload=payload,
            blocks=blocks,
        )
    return blocks


def _apply_general_report_appendix_selection_targets(
    *,
    payload: dict[str, Any],
    blocks: list[PreviewBlock],
) -> list[PreviewBlock]:
    targets = _general_report_appendix_selection_targets(payload)
    if not targets:
        return blocks
    for block in blocks:
        _apply_appendix_selection_target_to_node(block, targets)
    return blocks


def _apply_appendix_selection_target_to_node(
    node: Any,
    targets: dict[int, dict[str, Any]],
) -> None:
    table = getattr(node, "table", None)
    if table is not None:
        for row in table.rows:
            for cell in row.cells:
                _apply_appendix_selection_target_to_cell(cell, targets)
                _apply_appendix_selection_target_to_node(cell, targets)
    for paragraph in getattr(node, "paragraphs", []) or []:
        _apply_appendix_selection_target_to_node(paragraph, targets)
    for nested_table in getattr(node, "nested_tables", []) or []:
        for row in nested_table.rows:
            for cell in row.cells:
                _apply_appendix_selection_target_to_cell(cell, targets)
                _apply_appendix_selection_target_to_node(cell, targets)
    for item in getattr(node, "content_items", []) or []:
        _apply_appendix_selection_target_to_node(item.paragraph, targets)
        table = item.table
        if table is not None:
            for row in table.rows:
                for cell in row.cells:
                    _apply_appendix_selection_target_to_cell(cell, targets)
                    _apply_appendix_selection_target_to_node(cell, targets)


def _apply_appendix_selection_target_to_cell(
    cell: PreviewTableCell,
    targets: dict[int, dict[str, Any]],
) -> None:
    match = re.fullmatch(r"\s*붙임\s*(\d+)\s*", cell.text or "")
    if match is None:
        return
    appendix_index = int(match.group(1)) - 1
    selection_target = targets.get(appendix_index)
    if selection_target is None:
        return
    cell.json_path = None
    cell.selectable = True
    cell.selection_target = dict(selection_target)


def _general_report_appendix_selection_targets(
    payload: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    appendices = payload.get("붙임목록")
    if not isinstance(appendices, list):
        return {}
    targets: dict[int, dict[str, Any]] = {}
    for appendix_index, appendix in enumerate(appendices):
        if not isinstance(appendix, dict):
            continue
        json_path = f"붙임목록[{appendix_index}]"
        json_paths = _general_report_appendix_content_json_paths(appendix, appendix_index)
        if not json_paths:
            continue
        targets[appendix_index] = {
            "kind": "appendix_block",
            "json_path": json_path,
            "json_paths": json_paths,
            "selection_keys": json_paths,
            "label": f"붙임{appendix_index + 1} 전체 선택",
        }
    return targets


def _general_report_appendix_content_json_paths(
    appendix: dict[str, Any],
    appendix_index: int,
) -> list[str]:
    paths: list[str] = []
    prefix = f"붙임목록[{appendix_index}]"
    if str(appendix.get("붙임명") or "").strip():
        paths.append(f"{prefix}.붙임명")
    for headline_index, headline in enumerate(appendix.get("헤드라인목록", [])):
        if not isinstance(headline, dict):
            continue
        headline_path = f"{prefix}.헤드라인목록[{headline_index}]"
        if str(headline.get("헤드라인") or "").strip():
            paths.append(f"{headline_path}.헤드라인")
        for upper_index, upper in enumerate(headline.get("상위항목목록", [])):
            if not isinstance(upper, dict):
                continue
            upper_path = f"{headline_path}.상위항목목록[{upper_index}]"
            if str(upper.get("상위항목") or "").strip():
                paths.append(f"{upper_path}.상위항목")
            for table_key in ("table", "tables", "_tables"):
                raw_tables = upper.get(table_key)
                if isinstance(raw_tables, dict):
                    paths.append(f"{upper_path}.{table_key}")
                elif isinstance(raw_tables, list):
                    for table_index, table in enumerate(raw_tables):
                        if isinstance(table, dict):
                            paths.append(f"{upper_path}.{table_key}[{table_index}]")
            for footnote_index, footnote in enumerate(upper.get("상위_각주", [])):
                if str(footnote or "").strip():
                    paths.append(f"{upper_path}.상위_각주[{footnote_index}]")
            for lower_index, lower in enumerate(upper.get("하위항목목록", [])):
                if not isinstance(lower, dict):
                    continue
                lower_path = f"{upper_path}.하위항목목록[{lower_index}]"
                if str(lower.get("하위항목") or "").strip():
                    paths.append(f"{lower_path}.하위항목")
                for footnote_index, footnote in enumerate(lower.get("하위_각주", [])):
                    if str(footnote or "").strip():
                        paths.append(f"{lower_path}.하위_각주[{footnote_index}]")
    return paths


def _apply_press_release_side_labels(
    *,
    payload: dict[str, Any],
    blocks: list[PreviewBlock],
) -> list[PreviewBlock]:
    section_entries = _press_release_section_entries(payload)
    if not section_entries:
        return blocks
    entry_by_text = {_normalize_value_match_text(entry["text"]): entry for entry in section_entries}
    entry_by_path = {entry["path"]: entry for entry in section_entries if entry.get("path")}
    updated: list[PreviewBlock] = []
    for block in blocks:
        path_entry = entry_by_path.get(block.json_path or "")
        if path_entry is not None:
            updated.append(_press_release_body_block(block, path_entry))
            continue
        split_blocks = _split_press_release_body_block(block, section_entries)
        if split_blocks:
            updated.extend(split_blocks)
            continue
        if block.table is not None:
            updated.append(block)
            continue
        entry = _press_release_section_for_text(block.text, entry_by_text)
        if entry is None:
            updated.append(block)
            continue
        updated.append(_press_release_body_block(block, entry))
    return updated


def _press_release_section_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    paragraph_items = payload.get("문단목록")
    if isinstance(paragraph_items, list):
        entries = []
        for index, item in enumerate(paragraph_items):
            if not isinstance(item, dict):
                continue
            text = str(item.get("내용") or item.get("text") or "").strip()
            if not text:
                continue
            entries.append(
                {
                    "index": index,
                    "label": str(item.get("문단명") or item.get("label") or ""),
                    "text": text,
                    "path": f"문단목록[{index}].내용",
                }
            )
        if entries:
            return entries

    sections = payload.get("_press_release_body_sections")
    if isinstance(sections, list):
        return [
            {
                "index": index,
                "label": str(section.get("label") or ""),
                "text": str(section.get("text") or "").strip(),
                "path": f"_press_release_body_sections[{index}].text",
            }
            for index, section in enumerate(sections)
            if isinstance(section, dict) and str(section.get("text") or "").strip()
        ]

    labels = payload.get("_preview_section_labels")
    body = payload.get("본문")
    if not isinstance(labels, dict) or not isinstance(body, str):
        return []
    body_parts = [part.strip() for part in re.split(r"\n\s*\n", body) if part.strip()]
    return [
        {
            "index": index,
            "label": str(labels.get(f"본문#{index}") or ""),
            "text": part,
            "path": f"_press_release_body_sections[{index}].text",
        }
        for index, part in enumerate(body_parts)
    ]


def _press_release_section_for_text(
    text: str,
    entry_by_text: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    normalized = _normalize_value_match_text(text)
    if not normalized:
        return None
    for part_text, entry in entry_by_text.items():
        if not part_text:
            continue
        if normalized == part_text:
            return entry
        if len(normalized) >= 20 and normalized in part_text:
            return entry
        if len(part_text) >= 20 and part_text in normalized:
            return entry
    return None


def _press_release_body_block(block: PreviewBlock, entry: dict[str, Any]) -> PreviewBlock:
    path = str(entry["path"])
    text = str(entry["text"])
    layout_pt = _press_release_body_layout(block, text)
    return block.model_copy(
        update={
            "preview_id": path.replace(".", "__").replace("[", "_").replace("]", ""),
            "json_path": path,
            "text": text,
            "role": "press_release_body",
            "side_label": str(entry["label"] or ""),
            "selectable": True,
            "layout_pt": layout_pt,
            "inline_runs": [
                PreviewInlineRun(text=text, style_pt=dict(block.style_pt)),
            ],
        }
    )


def _press_release_body_layout(block: PreviewBlock, text: str) -> dict[str, Any]:
    layout_pt = dict(block.layout_pt)
    font_size_pt = float(block.style_pt.get("font_size") or 11.0)
    line_height_pt = float(block.style_pt.get("line_height") or font_size_pt * 1.5)
    estimated_line_count = _estimate_text_line_count(
        text=text,
        font_size_pt=font_size_pt,
        width_pt=float(layout_pt.get("width") or 481.89),
        margin_left_pt=float(layout_pt.get("margin_left") or 0.0),
        margin_right_pt=float(layout_pt.get("margin_right") or 0.0),
        text_indent_pt=float(layout_pt.get("text_indent") or 0.0),
        marker=None,
    )
    layout_pt["estimated_line_count"] = estimated_line_count
    layout_pt["estimated_height"] = round((line_height_pt * estimated_line_count) + 5.0, 3)
    layout_pt["page_break_before"] = False
    return layout_pt


def _split_press_release_body_block(
    block: PreviewBlock,
    section_entries: list[dict[str, Any]],
) -> list[PreviewBlock]:
    full_text = block.text
    inline_text = "".join(run.text for run in block.inline_runs)
    if len(inline_text) > len(full_text):
        full_text = inline_text
    normalized_block = _normalize_value_match_text(full_text)
    if not normalized_block:
        return []
    matched = [
        entry
        for entry in section_entries
        if _normalize_value_match_text(str(entry["text"])) in normalized_block
    ]
    if len(matched) < 2:
        return []
    return [_press_release_body_block(block, entry) for entry in matched]


def _load_style_index(template_dir: Path) -> dict[str, dict[str, Any]]:
    style_path = template_dir / "style_profile.json"
    if not style_path.exists():
        return {}
    with style_path.open(encoding="utf-8") as style_file:
        profile = json.load(style_file)
    index: dict[str, dict[str, Any]] = {}
    for field in profile.get("fields", []):
        key = field.get("key")
        if not key or key in index:
            continue
        index[key] = field
    return index


def _build_general_report_blocks(
    *,
    payload: dict[str, Any],
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    markdown_table_style: dict[str, Any] | None,
    inline_runs_by_path: dict[str, list[PreviewInlineRun]],
    markdown_table_layouts: list[dict[str, Any]],
    render_options: TemplateRenderOptions,
    paragraph_matcher: _ParagraphMatcher,
) -> list[PreviewBlock]:
    headline_items, headline_path_prefix = _general_report_headline_items(payload)
    if not headline_items:
        return []
    blocks: list[PreviewBlock] = []
    pending_markdown_table_layouts = list(markdown_table_layouts)
    footnote_marker_index = 0
    header_table = _make_header_table_block(
        payload=payload,
        style_index=style_index,
        template_style=template_style,
        paragraph_matcher=paragraph_matcher,
    )
    if header_table is not None:
        blocks.append(header_table)
    title = payload.get("보고서_제목")
    if isinstance(title, str) and title:
        blocks.append(
            _make_single_cell_table_block(
                preview_id="title-table",
                json_path="보고서_제목",
                text=title,
                role="title_table",
                style_key="보고서_제목",
                style_index=style_index,
                template_style=template_style,
                paragraph_matcher=paragraph_matcher,
            )
        )

    for headline_index, headline_item in enumerate(headline_items):
        if not isinstance(headline_item, dict):
            continue
        previous_upper_block: PreviewBlock | None = None
        headline = headline_item.get("헤드라인")
        if isinstance(headline, str) and headline:
            blocks.append(
                _make_block(
                    json_path=f"{headline_path_prefix}[{headline_index}].헤드라인",
                    text=headline,
                    role="headline",
                    marker="□",
                    style_key="헤드라인",
                    style_index=style_index,
                    template_style=template_style,
                    inline_runs_by_path=inline_runs_by_path,
                    render_options=render_options,
                    paragraph_matcher=paragraph_matcher,
                )
            )
        for upper_index, upper_item in enumerate(headline_item.get("상위항목목록", [])):
            if not isinstance(upper_item, dict):
                continue
            upper = upper_item.get("상위항목")
            if isinstance(upper, str) and upper:
                previous_upper_block = _make_block(
                    json_path=(
                        f"{headline_path_prefix}[{headline_index}].상위항목목록"
                        f"[{upper_index}].상위항목"
                    ),
                    text=upper,
                    role="upper_item",
                    marker="◦",
                    style_key="상위항목",
                    style_index=style_index,
                    template_style=template_style,
                    inline_runs_by_path=inline_runs_by_path,
                    render_options=render_options,
                    paragraph_matcher=paragraph_matcher,
                )
                blocks.append(previous_upper_block)
            for explanation_index, explanation in enumerate(upper_item.get("상위_부가설명", [])):
                if isinstance(explanation, str) and explanation:
                    blocks.append(
                        _make_block(
                            json_path=(
                                f"{headline_path_prefix}[{headline_index}].상위항목목록"
                                f"[{upper_index}].상위_부가설명[{explanation_index}]"
                            ),
                            text=explanation,
                            role="upper_explanation",
                            marker="※",
                            style_key="상위_부가설명",
                            style_index=style_index,
                            template_style=template_style,
                            inline_runs_by_path=inline_runs_by_path,
                            render_options=render_options,
                            paragraph_matcher=paragraph_matcher,
                        )
                    )
            upper_path = f"{headline_path_prefix}[{headline_index}].상위항목목록[{upper_index}]"
            for table_index, table_entry in enumerate(
                _repeat_table_preview_entries(upper_item, base_path=upper_path)
            ):
                if table_entry["rows"]:
                    blocks.append(
                        _make_table_block(
                            preview_id=f"table-{headline_index}-{upper_index}-{table_index}",
                            raw_rows=table_entry["rows"],
                            role="markdown_table",
                            template_style=template_style,
                            markdown_table_style=markdown_table_style,
                            anchor_block=previous_upper_block,
                            assembled_layout=(
                                pending_markdown_table_layouts.pop(0)
                                if pending_markdown_table_layouts
                                else None
                            ),
                            width_mode=render_options.repeat_markdown_table_width_mode,
                            json_path=table_entry["json_path"],
                            header_row_count=table_entry["header_row_count"],
                            header_col_count=table_entry["header_col_count"],
                            cell_aligns=table_entry["cell_aligns"],
                            actions=table_entry["actions"],
                        )
                    )
            for list_block_index, list_entry in enumerate(
                _list_block_preview_entries(upper_item, base_path=upper_path)
            ):
                if list_entry["items"]:
                    blocks.append(
                        _make_list_block(
                            preview_id=(
                                f"list-block-{headline_index}-{upper_index}-{list_block_index}"
                            ),
                            items=list_entry["items"],
                            role="list_block_table",
                            style_index=style_index,
                            template_style=template_style,
                            paragraph_matcher=paragraph_matcher,
                            json_path=list_entry["json_path"],
                        )
                    )
            for footnote_index, footnote in enumerate(upper_item.get("상위_각주", [])):
                if isinstance(footnote, str) and footnote:
                    footnote_marker_index += 1
                    blocks.append(
                        _make_block(
                            json_path=(
                                f"{headline_path_prefix}[{headline_index}].상위항목목록"
                                f"[{upper_index}].상위_각주[{footnote_index}]"
                            ),
                            text=footnote,
                            role="upper_footnote",
                            marker=_preview_footnote_marker(
                                footnote_marker_index,
                                render_options=render_options,
                            ),
                            style_key="상위_각주",
                            style_index=style_index,
                            template_style=template_style,
                            inline_runs_by_path=inline_runs_by_path,
                            render_options=render_options,
                            paragraph_matcher=paragraph_matcher,
                        )
                    )
            for lower_index, lower_item in enumerate(upper_item.get("하위항목목록", [])):
                if not isinstance(lower_item, dict):
                    continue
                lower = lower_item.get("하위항목")
                previous_lower_block: PreviewBlock | None = None
                if isinstance(lower, str) and lower:
                    previous_lower_block = _make_block(
                        json_path=(
                            f"{headline_path_prefix}[{headline_index}].상위항목목록"
                            f"[{upper_index}].하위항목목록[{lower_index}].하위항목"
                        ),
                        text=lower,
                        role="lower_item",
                        marker="-",
                        style_key="하위항목",
                        style_index=style_index,
                        template_style=template_style,
                        inline_runs_by_path=inline_runs_by_path,
                        render_options=render_options,
                        paragraph_matcher=paragraph_matcher,
                    )
                    blocks.append(previous_lower_block)
                for explanation_index, explanation in enumerate(
                    lower_item.get("하위_부가설명", [])
                ):
                    if isinstance(explanation, str) and explanation:
                        blocks.append(
                            _make_block(
                                json_path=(
                                    f"{headline_path_prefix}[{headline_index}].상위항목목록"
                                    f"[{upper_index}].하위항목목록[{lower_index}]"
                                    f".하위_부가설명[{explanation_index}]"
                                ),
                                text=explanation,
                                role="lower_explanation",
                                marker="※",
                                style_key="하위_부가설명",
                                style_index=style_index,
                                template_style=template_style,
                                inline_runs_by_path=inline_runs_by_path,
                                render_options=render_options,
                                paragraph_matcher=paragraph_matcher,
                            )
                        )
                lower_path = (
                    f"{headline_path_prefix}[{headline_index}].상위항목목록"
                    f"[{upper_index}].하위항목목록[{lower_index}]"
                )
                for table_index, table_entry in enumerate(
                    _repeat_table_preview_entries(lower_item, base_path=lower_path)
                ):
                    if table_entry["rows"]:
                        blocks.append(
                            _make_table_block(
                                preview_id=(
                                    f"lower-table-{headline_index}-{upper_index}-"
                                    f"{lower_index}-{table_index}"
                                ),
                                raw_rows=table_entry["rows"],
                                role="markdown_table",
                                template_style=template_style,
                                markdown_table_style=markdown_table_style,
                                anchor_block=previous_lower_block or previous_upper_block,
                                assembled_layout=(
                                    pending_markdown_table_layouts.pop(0)
                                    if pending_markdown_table_layouts
                                    else None
                                ),
                                width_mode=render_options.repeat_markdown_table_width_mode,
                                json_path=table_entry["json_path"],
                                header_row_count=table_entry["header_row_count"],
                                header_col_count=table_entry["header_col_count"],
                                cell_aligns=table_entry["cell_aligns"],
                                actions=table_entry["actions"],
                            )
                        )
                for footnote_index, footnote in enumerate(lower_item.get("하위_각주", [])):
                    if isinstance(footnote, str) and footnote:
                        footnote_marker_index += 1
                        blocks.append(
                            _make_block(
                                json_path=(
                                    f"{headline_path_prefix}[{headline_index}].상위항목목록"
                                    f"[{upper_index}].하위항목목록[{lower_index}]"
                                    f".하위_각주[{footnote_index}]"
                                ),
                                text=footnote,
                                role="lower_footnote",
                                marker=_preview_footnote_marker(
                                    footnote_marker_index,
                                    render_options=render_options,
                                ),
                                style_key="하위_각주",
                                style_index=style_index,
                                template_style=template_style,
                                inline_runs_by_path=inline_runs_by_path,
                                render_options=render_options,
                                paragraph_matcher=paragraph_matcher,
                            )
                        )
    for appendix_index, appendix_item in enumerate(payload.get("붙임목록", [])):
        if not isinstance(appendix_item, dict):
            continue
        appendix_title = appendix_item.get("붙임명")
        if isinstance(appendix_title, str) and appendix_title:
            blocks.append(
                _make_block(
                    json_path=f"붙임목록[{appendix_index}].붙임명",
                    text=appendix_title,
                    role="appendix_title",
                    marker=None,
                    style_key="헤드라인",
                    style_index=style_index,
                    template_style=template_style,
                    inline_runs_by_path=inline_runs_by_path,
                    render_options=render_options,
                    paragraph_matcher=paragraph_matcher,
                )
            )
        for headline_index, headline_item in enumerate(appendix_item.get("헤드라인목록", [])):
            if not isinstance(headline_item, dict):
                continue
            previous_upper_block = None
            headline = headline_item.get("헤드라인")
            if isinstance(headline, str) and headline:
                blocks.append(
                    _make_block(
                        json_path=f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}].헤드라인",
                        text=headline,
                        role="headline",
                        marker="□",
                        style_key="헤드라인",
                        style_index=style_index,
                        template_style=template_style,
                        inline_runs_by_path=inline_runs_by_path,
                        render_options=render_options,
                        paragraph_matcher=paragraph_matcher,
                    )
                )
            for upper_index, upper_item in enumerate(headline_item.get("상위항목목록", [])):
                if not isinstance(upper_item, dict):
                    continue
                upper = upper_item.get("상위항목")
                if isinstance(upper, str) and upper:
                    previous_upper_block = _make_block(
                        json_path=(
                            f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}]"
                            f".상위항목목록[{upper_index}].상위항목"
                        ),
                        text=upper,
                        role="upper_item",
                        marker="◦",
                        style_key="상위항목",
                        style_index=style_index,
                        template_style=template_style,
                        inline_runs_by_path=inline_runs_by_path,
                        render_options=render_options,
                        paragraph_matcher=paragraph_matcher,
                    )
                    blocks.append(previous_upper_block)
                upper_path = (
                    f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}]"
                    f".상위항목목록[{upper_index}]"
                )
                for table_index, table_entry in enumerate(
                    _repeat_table_preview_entries(upper_item, base_path=upper_path)
                ):
                    if table_entry["rows"]:
                        blocks.append(
                            _make_table_block(
                                preview_id=(
                                    f"appendix-table-{appendix_index}-{headline_index}-"
                                    f"{upper_index}-{table_index}"
                                ),
                                raw_rows=table_entry["rows"],
                                role="markdown_table",
                                template_style=template_style,
                                markdown_table_style=markdown_table_style,
                                anchor_block=previous_upper_block,
                                assembled_layout=(
                                    pending_markdown_table_layouts.pop(0)
                                    if pending_markdown_table_layouts
                                    else None
                                ),
                                width_mode=render_options.repeat_markdown_table_width_mode,
                                json_path=table_entry["json_path"],
                                header_row_count=table_entry["header_row_count"],
                                header_col_count=table_entry["header_col_count"],
                                cell_aligns=table_entry["cell_aligns"],
                                actions=table_entry["actions"],
                            )
                        )
                for list_block_index, list_entry in enumerate(
                    _list_block_preview_entries(upper_item, base_path=upper_path)
                ):
                    if list_entry["items"]:
                        blocks.append(
                            _make_list_block(
                                preview_id=(
                                    f"appendix-list-block-{appendix_index}-"
                                    f"{headline_index}-{upper_index}-{list_block_index}"
                                ),
                                items=list_entry["items"],
                                role="list_block_table",
                                style_index=style_index,
                                template_style=template_style,
                                paragraph_matcher=paragraph_matcher,
                                json_path=list_entry["json_path"],
                            )
                        )
                for footnote_index, footnote in enumerate(upper_item.get("상위_각주", [])):
                    if isinstance(footnote, str) and footnote:
                        footnote_marker_index += 1
                        blocks.append(
                            _make_block(
                                json_path=f"{upper_path}.상위_각주[{footnote_index}]",
                                text=footnote,
                                role="upper_footnote",
                                marker=_preview_footnote_marker(
                                    footnote_marker_index,
                                    render_options=render_options,
                                ),
                                style_key="상위_각주",
                                style_index=style_index,
                                template_style=template_style,
                                inline_runs_by_path=inline_runs_by_path,
                                render_options=render_options,
                                paragraph_matcher=paragraph_matcher,
                            )
                        )
                for lower_index, lower_item in enumerate(upper_item.get("하위항목목록", [])):
                    if not isinstance(lower_item, dict):
                        continue
                    lower = lower_item.get("하위항목")
                    previous_lower_block: PreviewBlock | None = None
                    if isinstance(lower, str) and lower:
                        previous_lower_block = _make_block(
                            json_path=(
                                f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}]"
                                f".상위항목목록[{upper_index}].하위항목목록[{lower_index}].하위항목"
                            ),
                            text=lower,
                            role="lower_item",
                            marker="-",
                            style_key="하위항목",
                            style_index=style_index,
                            template_style=template_style,
                            inline_runs_by_path=inline_runs_by_path,
                            render_options=render_options,
                            paragraph_matcher=paragraph_matcher,
                        )
                        blocks.append(previous_lower_block)
                    lower_path = (
                        f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}]"
                        f".상위항목목록[{upper_index}].하위항목목록[{lower_index}]"
                    )
                    for explanation_index, explanation in enumerate(
                        lower_item.get("하위_부가설명", [])
                    ):
                        if isinstance(explanation, str) and explanation:
                            blocks.append(
                                _make_block(
                                    json_path=(f"{lower_path}.하위_부가설명[{explanation_index}]"),
                                    text=explanation,
                                    role="lower_explanation",
                                    marker="※",
                                    style_key="하위_부가설명",
                                    style_index=style_index,
                                    template_style=template_style,
                                    inline_runs_by_path=inline_runs_by_path,
                                    render_options=render_options,
                                    paragraph_matcher=paragraph_matcher,
                                )
                            )
                    for table_index, table_entry in enumerate(
                        _repeat_table_preview_entries(lower_item, base_path=lower_path)
                    ):
                        if table_entry["rows"]:
                            blocks.append(
                                _make_table_block(
                                    preview_id=(
                                        f"appendix-lower-table-{appendix_index}-{headline_index}-"
                                        f"{upper_index}-{lower_index}-{table_index}"
                                    ),
                                    raw_rows=table_entry["rows"],
                                    role="markdown_table",
                                    template_style=template_style,
                                    markdown_table_style=markdown_table_style,
                                    anchor_block=previous_lower_block or previous_upper_block,
                                    assembled_layout=(
                                        pending_markdown_table_layouts.pop(0)
                                        if pending_markdown_table_layouts
                                        else None
                                    ),
                                    width_mode=render_options.repeat_markdown_table_width_mode,
                                    json_path=table_entry["json_path"],
                                    header_row_count=table_entry["header_row_count"],
                                    header_col_count=table_entry["header_col_count"],
                                    cell_aligns=table_entry["cell_aligns"],
                                    actions=table_entry["actions"],
                                )
                            )
                    for footnote_index, footnote in enumerate(lower_item.get("하위_각주", [])):
                        if isinstance(footnote, str) and footnote:
                            footnote_marker_index += 1
                            blocks.append(
                                _make_block(
                                    json_path=f"{lower_path}.하위_각주[{footnote_index}]",
                                    text=footnote,
                                    role="lower_footnote",
                                    marker=_preview_footnote_marker(
                                        footnote_marker_index,
                                        render_options=render_options,
                                    ),
                                    style_key="하위_각주",
                                    style_index=style_index,
                                    template_style=template_style,
                                    inline_runs_by_path=inline_runs_by_path,
                                    render_options=render_options,
                                    paragraph_matcher=paragraph_matcher,
                                )
                            )
    return blocks


def _preview_footnote_marker(
    index: int,
    *,
    render_options: TemplateRenderOptions,
) -> str:
    if render_options.footnote_marker_style == "arabic_paren":
        return f"{index})"
    return "*" * max(index, 1)


def _general_report_headline_items(payload: dict[str, Any]) -> tuple[list[Any], str]:
    body = payload.get("본문")
    if (
        isinstance(body, list)
        and body
        and isinstance(body[0], dict)
        and isinstance(body[0].get("헤드라인목록"), list)
    ):
        return body[0]["헤드라인목록"], "본문[0].헤드라인목록"
    headlines = payload.get("헤드라인목록")
    if isinstance(headlines, list):
        return headlines, "헤드라인목록"
    return [], "헤드라인목록"


def _repeat_table_preview_entries(item: dict[str, Any], *, base_path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for markdown_key in ("_markdown_tables", "markdown_tables"):
        for markdown_index, markdown_table in enumerate(item.get(markdown_key, [])):
            if not isinstance(markdown_table, str) or not markdown_table.strip():
                continue
            json_path = f"{base_path}.{markdown_key}[{markdown_index}]"
            entries.append(
                {
                    "rows": _parse_markdown_table_rows(markdown_table),
                    "json_path": json_path,
                    "header_row_count": 1,
                    "header_col_count": 0,
                    "cell_aligns": None,
                    "actions": [],
                    "source": markdown_key,
                    "source_index": markdown_index,
                }
            )
    for key in ("table", "tables", "_tables"):
        raw_value = item.get(key)
        if raw_value is None:
            continue
        if key == "table" or isinstance(raw_value, dict):
            candidates = [(raw_value, f"{base_path}.{key}")]
        elif isinstance(raw_value, list):
            candidates = [
                (candidate, f"{base_path}.{key}[{index}]")
                for index, candidate in enumerate(raw_value)
            ]
        else:
            continue
        for candidate, json_path in candidates:
            if not isinstance(candidate, dict):
                continue
            rows = _table_payload_rows(candidate)
            if not rows:
                continue
            actions = [
                PreviewAction(
                    id="transpose_table",
                    label="표 회전",
                    target_kind="table",
                    target_json_path=json_path,
                )
            ]
            entries.append(
                {
                    "rows": rows,
                    "json_path": json_path,
                    "header_row_count": int(candidate.get("header_row_count") or 0),
                    "header_col_count": int(candidate.get("header_col_count") or 0),
                    "cell_aligns": _table_payload_cell_aligns(candidate),
                    "actions": actions,
                    "source": key,
                    "source_index": None,
                }
            )
    return entries


def _list_block_preview_entries(item: dict[str, Any], *, base_path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    raw_blocks = item.get("리스트블록")
    if not isinstance(raw_blocks, list):
        return entries
    for list_block_index, list_block in enumerate(raw_blocks):
        if not isinstance(list_block, dict):
            continue
        raw_items = list_block.get("리스트항목목록")
        if not isinstance(raw_items, list):
            continue
        items: list[dict[str, str]] = []
        for item_index, raw_item in enumerate(raw_items):
            if not isinstance(raw_item, dict):
                continue
            text = str(raw_item.get("리스트항목") or "").strip()
            if not text:
                continue
            items.append(
                {
                    "text": text,
                    "json_path": (
                        f"{base_path}.리스트블록[{list_block_index}]"
                        f".리스트항목목록[{item_index}].리스트항목"
                    ),
                }
            )
        entries.append(
            {
                "items": items,
                "json_path": f"{base_path}.리스트블록[{list_block_index}]",
            }
        )
    return entries


def _table_payload_rows(table_payload: dict[str, Any]) -> list[list[str]]:
    rows = table_payload.get("rows")
    if not isinstance(rows, list):
        return []
    normalized_rows: list[list[str]] = []
    width: int | None = None
    for row in rows:
        if not isinstance(row, list):
            return []
        normalized_row = [str(cell) for cell in row]
        if width is None:
            width = len(normalized_row)
        if width <= 0 or len(normalized_row) != width:
            return []
        normalized_rows.append(normalized_row)
    return normalized_rows


def _table_payload_matrix(table_payload: dict[str, Any]) -> list[list[str]]:
    return [
        [_normalize_value_match_text(cell) for cell in row]
        for row in _table_payload_rows(table_payload)
    ]


def _table_payload_cell_aligns(table_payload: dict[str, Any]) -> list[list[str | None]] | None:
    cell_aligns = table_payload.get("cell_aligns")
    if not isinstance(cell_aligns, list):
        return None
    normalized: list[list[str | None]] = []
    for row in cell_aligns:
        if not isinstance(row, list):
            return None
        normalized.append(
            [align if align in {"left", "center", "right"} else None for align in row]
        )
    return normalized


def _build_generic_blocks(
    *,
    payload: dict[str, Any],
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
) -> list[PreviewBlock]:
    blocks: list[PreviewBlock] = []
    for path, value in _iter_scalar_paths(payload):
        if isinstance(value, str) and value:
            style_key = path.rsplit(".", maxsplit=1)[-1]
            blocks.append(
                _make_block(
                    json_path=path,
                    text=value,
                    role="paragraph",
                    style_key=style_key,
                    style_index=style_index,
                    template_style=template_style,
                    paragraph_matcher=paragraph_matcher,
                )
            )
    return blocks


def _build_assembled_hwpx_blocks(
    *,
    hwpx_path: Path,
    payload: dict[str, Any],
    template_style: dict[str, Any],
    inline_runs_by_path: dict[str, list[PreviewInlineRun]],
    paragraph_matcher: _ParagraphMatcher,
    render_options: TemplateRenderOptions,
) -> list[PreviewBlock]:
    if not hwpx_path.exists():
        return []
    value_matcher = _ValuePathMatcher(payload)
    blocks: list[PreviewBlock] = []
    try:
        with ZipFile(hwpx_path) as archive:
            section_names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.startswith("Contents/section") and name.endswith(".xml")
                ),
                key=_section_sort_key,
            )
            section_roots = [etree.fromstring(archive.read(name)) for name in section_names]
            embedded_images = _load_embedded_image_data_urls(archive)
    except Exception:
        return []

    for section_index, section_root in enumerate(section_roots):
        blocks.extend(
            _build_header_footer_blocks(
                section_root=section_root,
                section_index=section_index,
                value_matcher=value_matcher,
                template_style=template_style,
                paragraph_matcher=paragraph_matcher,
                embedded_images=embedded_images,
            )
        )
        for paragraph_index, paragraph in enumerate(
            section_root.xpath(
                "./hp:p", namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
            )
        ):
            tables = paragraph.xpath(
                "./hp:run/hp:tbl", namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
            )
            if tables:
                for table_index, table in enumerate(tables):
                    table_block = _make_xml_table_block(
                        host_paragraph=paragraph,
                        table=table,
                        section_index=section_index,
                        paragraph_index=paragraph_index,
                        table_index=table_index,
                        value_matcher=value_matcher,
                        template_style=template_style,
                        paragraph_matcher=paragraph_matcher,
                        embedded_images=embedded_images,
                    )
                    if table_block.table and table_block.table.rows:
                        blocks.append(table_block)
                continue
            text = _preview_visible_text(_paragraph_text_without_tables(paragraph)).strip()
            if not text:
                blocks.append(
                    _make_xml_paragraph_block(
                        paragraph=paragraph,
                        text="",
                        json_path=None,
                        fallback_id=f"section-{section_index}-blank-paragraph-{paragraph_index}",
                        role="template_blank_line",
                        template_style=template_style,
                        paragraph_matcher=paragraph_matcher,
                        embedded_images=embedded_images,
                        render_options=render_options,
                        rhwp_structural_key=_rhwp_body_structural_key(
                            section_index, paragraph_index
                        ),
                    )
                )
                continue
            matched_path = value_matcher.match(text)
            block = _make_xml_paragraph_block(
                paragraph=paragraph,
                text=text,
                json_path=matched_path,
                fallback_id=f"section-{section_index}-paragraph-{paragraph_index}",
                role=_infer_preview_role(text=text, json_path=matched_path),
                template_style=template_style,
                paragraph_matcher=paragraph_matcher,
                embedded_images=embedded_images,
                render_options=render_options,
                rhwp_structural_key=_rhwp_body_structural_key(section_index, paragraph_index),
            )
            blocks.append(block)
    return blocks


def _build_header_footer_blocks(
    *,
    section_root: etree._Element,
    section_index: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    embedded_images: dict[str, dict[str, str]],
) -> list[PreviewBlock]:
    blocks: list[PreviewBlock] = []
    namespace = {"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
    for control_name in ("header", "footer"):
        control_blocks: list[PreviewBlock] = []
        for control_index, control in enumerate(
            section_root.xpath(f".//hp:{control_name}", namespaces=namespace)
        ):
            sub_list = _first_child(control, "subList")
            if sub_list is None:
                continue
            for paragraph_index, paragraph in enumerate(
                sub_list.xpath("./hp:p", namespaces=namespace)
            ):
                for table_index, table in enumerate(
                    paragraph.xpath("./hp:run/hp:tbl", namespaces=namespace)
                ):
                    block = _make_xml_table_block(
                        host_paragraph=paragraph,
                        table=table,
                        section_index=section_index,
                        paragraph_index=paragraph_index,
                        table_index=table_index,
                        value_matcher=value_matcher,
                        template_style=template_style,
                        paragraph_matcher=paragraph_matcher,
                        embedded_images=embedded_images,
                        role=f"{control_name}_table",
                        preview_id_prefix=f"{control_name}-{control_index}",
                    )
                    if (
                        block.table
                        and block.table.rows
                        and _table_has_visible_or_bound_content(block)
                    ):
                        control_blocks.append(block)
        bound_blocks = [block for block in control_blocks if _table_has_bound_content(block)]
        blocks.extend(bound_blocks or control_blocks)
    return blocks


def _make_xml_paragraph_block(
    *,
    paragraph: etree._Element,
    text: str,
    json_path: str | None,
    fallback_id: str,
    role: str,
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    embedded_images: dict[str, dict[str, str]] | None = None,
    render_options: TemplateRenderOptions | None = None,
    rhwp_structural_key: str | None = None,
) -> PreviewBlock:
    paragraph_ir = paragraph_matcher.match(text)
    profile = paragraph_ir.style_profile if paragraph_ir is not None else None
    font_size_pt = float(profile.size_pt if profile is not None else 11.0)
    spacing = int(profile.spacing if profile is not None else 0)
    ratio = int(profile.ratio if profile is not None else 100)
    char_style = _char_style_for_paragraph(paragraph, template_style)
    font_face = str(
        char_style.get("font_face") or (profile.font if profile is not None else "맑은 고딕")
    )
    text_color = str(char_style.get("text_color") or "#000000")
    bold = (
        bool(char_style.get("bold"))
        or _looks_like_heading(text)
        or _is_headline_source_font(font_face)
    )
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref), {})
    paragraph_spacing = _paragraph_spacing_pt(para_metrics)
    marker, clean_text = _split_marker(text)
    display_text = clean_text if marker else text
    left_margin_hwpunit = (
        paragraph_ir.paragraph_layout.left_margin_hwpunit if paragraph_ir is not None else None
    )
    right_margin_hwpunit = (
        paragraph_ir.paragraph_layout.right_margin_hwpunit if paragraph_ir is not None else None
    )
    indentation_hwpunit = (
        paragraph_ir.paragraph_layout.indentation_hwpunit if paragraph_ir is not None else None
    )
    margin_left_pt = hwpunit_to_pt(left_margin_hwpunit) or _role_margin_left_pt(role)
    text_width_pt = hwpunit_to_pt(
        paragraph_ir.container_width_hwpunit if paragraph_ir is not None else None
    )
    line_height_pt = _paragraph_line_height_pt(
        font_size_pt=font_size_pt,
        para_metrics=para_metrics,
    )
    layout_measurement = _measure_preview_paragraph_layout(
        text=display_text,
        paragraph=paragraph_ir,
        fallback_font_size_pt=font_size_pt,
        render_options=render_options or TemplateRenderOptions(),
        fallback_width_pt=text_width_pt,
        margin_left_pt=margin_left_pt,
        margin_right_pt=hwpunit_to_pt(right_margin_hwpunit) or 0.0,
        text_indent_pt=hwpunit_to_pt(indentation_hwpunit) or 0.0,
        marker=marker,
    )
    estimated_line_count = layout_measurement["estimated_line_count"]
    preview_id = (json_path or fallback_id).replace(".", "__").replace("[", "_").replace("]", "")
    return PreviewBlock(
        preview_id=preview_id,
        json_path=json_path,
        paragraph_id=paragraph_ir.paragraph_id if paragraph_ir is not None else paragraph.get("id"),
        text=display_text,
        role=role,
        marker=marker,
        selectable=json_path is not None,
        style_pt={
            "font_size": font_size_pt,
            "line_height": line_height_pt,
            "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
            "ratio_percent": ratio,
            "bold": bold,
            "font_family": _css_font_family(font_face),
            "color": text_color,
            "align": _align_from_para_pr(para_pr_id_ref, template_style),
        },
        inline_runs=_paragraph_inline_runs(
            paragraph=paragraph,
            template_style=template_style,
            fallback_style_pt={
                "font_size": font_size_pt,
                "line_height": line_height_pt,
                "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
                "font_family": _css_font_family(font_face),
                "color": text_color,
                "bold": bold,
                "italic": False,
            },
            strip_marker=marker,
            embedded_images=embedded_images,
        ),
        layout_pt={
            "margin_left": margin_left_pt,
            "margin_right": hwpunit_to_pt(right_margin_hwpunit) or 0.0,
            "text_indent": hwpunit_to_pt(indentation_hwpunit) or 0.0,
            "width": text_width_pt,
            "page_break_before": bool(para_metrics.get("page_break_before")),
            "estimated_height": round(line_height_pt * estimated_line_count, 3),
            "estimated_line_count": estimated_line_count,
            "line_spacing_kind": para_metrics.get("line_spacing_kind"),
            "line_spacing_value": para_metrics.get("line_spacing_value"),
            "layout_backend": layout_measurement["layout_backend"],
            **paragraph_spacing,
        },
        diagnostics_hwpunit={
            "left_margin_hwpunit": left_margin_hwpunit,
            "right_margin_hwpunit": right_margin_hwpunit,
            "indentation_hwpunit": indentation_hwpunit,
            "spacing": spacing,
            "ratio": ratio,
            "style_source": "assembled_hwpx",
            "para_pr_id_ref": para_pr_id_ref,
            "char_pr_id_ref": _first_run_char_pr_id(paragraph),
            "line_spacing": para_metrics.get("line_spacing"),
            "margin_hwpunit": para_metrics.get("margin_hwpunit", {}),
            "layout_backend": layout_measurement["layout_backend"],
            "layout": layout_measurement["diagnostics_hwpunit"],
            "rhwp_structural_key": rhwp_structural_key,
        },
    )


def _make_xml_table_block(
    *,
    host_paragraph: etree._Element,
    table: etree._Element,
    section_index: int,
    paragraph_index: int,
    table_index: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    role: str = "template_table",
    preview_id_prefix: str = "table",
    depth: int = 0,
    embedded_images: dict[str, dict[str, str]] | None = None,
    parent_cell_path: list[dict[str, int]] | None = None,
    control_index: int | None = None,
) -> PreviewBlock:
    table_role = str(table.get("data-hwp-pretext-table-role") or role).strip() or role
    rhwp_control_index = (
        _rhwp_control_index_for_table(host_paragraph, table, fallback=table_index)
        if control_index is None
        else control_index
    )
    table_id = table.get("id", f"table-{section_index}-{paragraph_index}-{table_index}")
    table_meta = template_style.get("tables", {}).get(table_id, {})
    table_char_style = _char_style_for_table(table, template_style)
    host_para_pr_id_ref = host_paragraph.get("paraPrIDRef")
    host_para_metrics = template_style.get("para", {}).get(str(host_para_pr_id_ref), {})
    rows: list[PreviewTableRow] = []
    cell_index = 0
    for row_index, row in enumerate(
        table.xpath("./hp:tr", namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"})
    ):
        cells: list[PreviewTableCell] = []
        for fallback_col, cell in enumerate(
            row.xpath("./hp:tc", namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"})
        ):
            addr = _first_child(cell, "cellAddr")
            span = _first_child(cell, "cellSpan")
            col = _int_attr(addr, "colAddr") or fallback_col
            row_span = max(_int_attr(span, "rowSpan") or 1, 1)
            col_span = max(_int_attr(span, "colSpan") or 1, 1)
            content_items = _make_cell_content_items(
                cell=cell,
                table_id=table_id,
                table_index=rhwp_control_index,
                row_index=row_index,
                col=col,
                cell_index=cell_index,
                host_paragraph=host_paragraph,
                section_index=section_index,
                paragraph_index=paragraph_index,
                value_matcher=value_matcher,
                template_style=template_style,
                table_char_style=table_char_style,
                paragraph_matcher=paragraph_matcher,
                depth=depth,
                embedded_images=embedded_images,
                parent_cell_path=parent_cell_path or [],
                table_role=table_role,
            )
            paragraph_previews = [
                item.paragraph
                for item in content_items
                if item.type == "paragraph" and item.paragraph
            ]
            text_paragraphs = [
                paragraph for paragraph in paragraph_previews if paragraph.text.strip()
            ]
            cell_text = "\n".join(paragraph.text for paragraph in text_paragraphs).strip()
            matched_path = text_paragraphs[0].json_path if len(text_paragraphs) == 1 else None
            primary_paragraph = (
                text_paragraphs[0]
                if text_paragraphs
                else (paragraph_previews[0] if paragraph_previews else None)
            )
            nested_tables = [
                item.table for item in content_items if item.type == "table" and item.table
            ]
            cell_meta = template_style.get("cells", {}).get((table_id, row_index, col), {})
            cells.append(
                PreviewTableCell(
                    preview_id=(matched_path or f"{table_id}-{row_index}-{col}")
                    .replace(".", "__")
                    .replace("[", "_")
                    .replace("]", ""),
                    json_path=matched_path,
                    paragraph_id=primary_paragraph.paragraph_id
                    if primary_paragraph is not None
                    else None,
                    text=cell_text,
                    row_span=row_span,
                    col_span=col_span,
                    align=primary_paragraph.align if primary_paragraph is not None else "left",
                    header=matched_path is None and bool(cell_text) and row_index == 0,
                    selectable=matched_path is not None,
                    style_pt=(
                        dict(primary_paragraph.style_pt)
                        if primary_paragraph is not None
                        else _fallback_table_cell_style(table_char_style)
                    ),
                    inline_runs=(
                        list(primary_paragraph.inline_runs) if primary_paragraph is not None else []
                    ),
                    layout_pt=_cell_layout_pt(table_meta=table_meta, cell_meta=cell_meta),
                    border=_border_css(template_style, cell_meta.get("border_fill_id_ref")),
                    diagnostics_hwpunit={
                        "table_id": table_id,
                        "row": row_index,
                        "col": col,
                        "row_span": row_span,
                        "col_span": col_span,
                        "style_source": "assembled_hwpx",
                        "container_kind": "table_cell",
                        "table_role": table_role,
                        "char_pr_id_ref": (
                            primary_paragraph.diagnostics_hwpunit.get("char_pr_id_ref")
                            if primary_paragraph is not None
                            else None
                        ),
                        "width_hwpunit": cell_meta.get("width_hwpunit"),
                        "height_hwpunit": cell_meta.get("height_hwpunit"),
                    },
                    paragraphs=paragraph_previews,
                    nested_tables=nested_tables,
                    content_items=content_items,
                )
            )
            cell_index += 1
        if cells and (
            any(cell.text.strip() for cell in cells)
            or any(cell.nested_tables for cell in cells)
            or any(_cell_preserves_visible_geometry(cell) for cell in cells)
        ):
            rows.append(PreviewTableRow(cells=cells))
    list_block_json_path = _list_block_table_json_path(rows)
    if list_block_json_path:
        rows = _rows_with_list_block_roles(rows)
    table_json_path = list_block_json_path or value_matcher.match_table(
        [[cell.text for cell in row.cells] for row in rows]
    )
    table_is_markdown_source = _is_markdown_table_json_path(table_json_path)
    if table_json_path and not table_is_markdown_source and not list_block_json_path:
        rows = _rows_with_table_json_paths(rows, table_json_path)
    actions = (
        [
            PreviewAction(
                id="transpose_table",
                label="표 회전",
                target_kind="table",
                target_json_path=table_json_path,
            )
        ]
        if table_json_path and not table_is_markdown_source and not list_block_json_path
        else []
    )
    return PreviewBlock(
        preview_id=f"{preview_id_prefix}-{section_index}-{paragraph_index}-{table_index}",
        json_path=table_json_path,
        text="",
        role="list_block_table" if list_block_json_path else table_role,
        selectable=table_json_path is not None,
        style_pt={
            "font_family": _css_font_family(str(table_char_style.get("font_face") or "맑은 고딕")),
            "color": table_char_style.get("text_color") or "#000000",
            "bold": bool(table_char_style.get("bold")),
        },
        layout_pt={
            **_table_layout_pt(table_meta),
            "page_break_before": bool(host_para_metrics.get("page_break_before")),
            "estimated_height": _table_height_pt(table_meta, rows),
        },
        diagnostics_hwpunit={
            "table_id": table_id,
            "table_role": table_role,
            "host_para_pr_id_ref": host_para_pr_id_ref,
            **_table_diagnostics(table_meta),
        },
        actions=actions,
        table=PreviewTable(
            rows=rows,
            border_color=_dominant_border_color(rows),
            style_pt={
                "border_collapse": "collapse",
                "font_family": _css_font_family(
                    str(table_char_style.get("font_face") or "맑은 고딕")
                ),
                "color": table_char_style.get("text_color") or "#000000",
                "bold": bool(table_char_style.get("bold")),
            },
            layout_pt=_table_layout_pt(table_meta),
        ),
    )


def _list_block_table_json_path(rows: list[PreviewTableRow]) -> str | None:
    list_block_paths: set[str] = set()
    saw_list_item = False
    for row in rows:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                if not paragraph.text.strip():
                    continue
                item_path = _list_block_item_json_path(paragraph.json_path)
                if item_path is None:
                    return None
                saw_list_item = True
                list_block_paths.add(item_path)
    if not saw_list_item or len(list_block_paths) != 1:
        return None
    return next(iter(list_block_paths))


def _list_block_item_json_path(json_path: str | None) -> str | None:
    if not json_path:
        return None
    match = re.match(
        r"^(.*?리스트블록\[\d+\])\.리스트항목목록\[\d+\]\.리스트항목$",
        json_path,
    )
    return match.group(1) if match else None


def _rows_with_list_block_roles(rows: list[PreviewTableRow]) -> list[PreviewTableRow]:
    updated_rows: list[PreviewTableRow] = []
    for row in rows:
        updated_cells: list[PreviewTableCell] = []
        for cell in row.cells:
            updated_paragraphs = [
                paragraph.model_copy(update={"role": "list_block_item", "selectable": True})
                if _list_block_item_json_path(paragraph.json_path)
                else paragraph
                for paragraph in cell.paragraphs
            ]
            updated_paragraph_iter = iter(updated_paragraphs)
            updated_items = [
                item.model_copy(update={"paragraph": next(updated_paragraph_iter)})
                if item.type == "paragraph" and item.paragraph
                else item
                for item in cell.content_items
            ]
            updated_cells.append(
                cell.model_copy(
                    update={
                        "header": False,
                        "selectable": False,
                        "paragraphs": updated_paragraphs,
                        "content_items": updated_items,
                    }
                )
            )
        updated_rows.append(row.model_copy(update={"cells": updated_cells}))
    return updated_rows


def _rows_with_table_json_paths(
    rows: list[PreviewTableRow],
    table_json_path: str,
) -> list[PreviewTableRow]:
    updated_rows: list[PreviewTableRow] = []
    table_selection_target = (
        _empty_body_table_selection_target(rows, table_json_path)
        if _is_header_only_preview_table(rows)
        else None
    )
    for row_index, row in enumerate(rows):
        updated_cells: list[PreviewTableCell] = []
        for cell_index, cell in enumerate(row.cells):
            cell_path = f"{table_json_path}.rows[{row_index}][{cell_index}]"
            updated_cells.append(
                cell.model_copy(
                    update={
                        "json_path": cell.json_path or cell_path,
                        "preview_id": (cell.json_path or cell_path)
                        .replace(".", "__")
                        .replace("[", "_")
                        .replace("]", ""),
                        "selectable": True,
                        "header": cell.header or row_index == 0,
                        "selection_target": table_selection_target,
                        "diagnostics_hwpunit": {
                            **cell.diagnostics_hwpunit,
                            "row": row_index,
                            "col": cell_index,
                            "row_span": cell.row_span,
                            "col_span": cell.col_span,
                        },
                    }
                )
            )
        updated_rows.append(row.model_copy(update={"cells": updated_cells}))
    return updated_rows


def _is_header_only_preview_table(rows: list[PreviewTableRow]) -> bool:
    return len(rows) == 1 and any(cell.text.strip() for cell in rows[0].cells)


def _empty_body_table_selection_target(
    rows: list[PreviewTableRow],
    table_json_path: str,
) -> dict[str, Any]:
    table_text = "\n".join(
        " | ".join(cell.text.strip() for cell in row.cells).strip()
        for row in rows
        if any(cell.text.strip() for cell in row.cells)
    )
    return {
        "kind": "table",
        "target_kind": "table",
        "json_path": table_json_path,
        "json_paths": [table_json_path],
        "selection_keys": [table_json_path],
        "preview_id": table_json_path.replace(".", "__").replace("[", "_").replace("]", ""),
        "text": table_text,
        "selectable": True,
    }


def _make_block(
    *,
    json_path: str,
    text: str,
    role: str,
    style_key: str,
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    marker: str | None = None,
    inline_runs_by_path: dict[str, list[PreviewInlineRun]] | None = None,
    render_options: TemplateRenderOptions | None = None,
) -> PreviewBlock:
    paragraph = paragraph_matcher.match(text)
    font_size_pt = _first_number(style_index.get(style_key, {}).get("font_size_pt"), 11.0)
    spacing = int(_first_number(style_index.get(style_key, {}).get("spacing"), 0))
    ratio = int(_first_number(style_index.get(style_key, {}).get("ratio"), 100))
    occurrence = _first_occurrence(style_index.get(style_key, {}))
    resolved_style = occurrence.get("resolved_style", {}) if occurrence else {}
    para_pr_id_ref = resolved_style.get("para_pr_id_ref")
    para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref), {})
    paragraph_spacing = _paragraph_spacing_pt(para_metrics)
    paragraph_id = paragraph.paragraph_id if paragraph is not None else None
    container_width_hwpunit = paragraph.container_width_hwpunit if paragraph is not None else None
    left_margin_hwpunit = paragraph.paragraph_layout.left_margin_hwpunit if paragraph else None
    right_margin_hwpunit = paragraph.paragraph_layout.right_margin_hwpunit if paragraph else None
    indentation_hwpunit = (
        paragraph.paragraph_layout.indentation_hwpunit if paragraph is not None else None
    )
    line_height_pt = _paragraph_line_height_pt(
        font_size_pt=font_size_pt,
        para_metrics=para_metrics,
    )
    margin_left_pt = hwpunit_to_pt(left_margin_hwpunit)
    if margin_left_pt is None or margin_left_pt == 0:
        margin_left_pt = _role_margin_left_pt(role)
    text_width_pt = hwpunit_to_pt(container_width_hwpunit)
    layout_measurement = _measure_preview_paragraph_layout(
        text=text,
        paragraph=paragraph,
        fallback_font_size_pt=font_size_pt,
        render_options=render_options or TemplateRenderOptions(),
        fallback_width_pt=text_width_pt,
        margin_left_pt=margin_left_pt,
        margin_right_pt=hwpunit_to_pt(right_margin_hwpunit) or 0.0,
        text_indent_pt=hwpunit_to_pt(indentation_hwpunit) or 0.0,
        marker=marker,
    )
    estimated_line_count = layout_measurement["estimated_line_count"]
    preview_id = json_path.replace(".", "__").replace("[", "_").replace("]", "")
    return PreviewBlock(
        preview_id=preview_id,
        json_path=json_path,
        paragraph_id=paragraph_id,
        text=text,
        role=role,
        marker=marker,
        style_pt={
            "font_size": font_size_pt,
            "line_height": line_height_pt,
            "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
            "ratio_percent": ratio,
            "bold": bool(style_index.get(style_key, {}).get("bold")) or role in {"headline"},
            "font_family": _font_family_for_key(style_index, style_key),
            "color": _text_color_for_key(style_index, style_key),
        },
        inline_runs=(
            list((inline_runs_by_path or {}).get(json_path) or [])
            or _paragraph_ir_inline_runs(
                paragraph=paragraph,
                template_style=template_style,
                fallback_style_pt={
                    "font_size": font_size_pt,
                    "line_height": line_height_pt,
                    "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
                    "font_family": _font_family_for_key(style_index, style_key),
                    "color": _text_color_for_key(style_index, style_key),
                    "bold": bool(style_index.get(style_key, {}).get("bold"))
                    or role in {"headline"},
                },
                strip_marker=marker,
            )
            or _synthetic_inline_runs_for_text(
                text=text,
                json_path=json_path,
                fallback_style_pt={
                    "font_size": font_size_pt,
                    "line_height": line_height_pt,
                    "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
                    "font_family": _font_family_for_key(style_index, style_key),
                    "color": _text_color_for_key(style_index, style_key),
                    "bold": bool(style_index.get(style_key, {}).get("bold"))
                    or role in {"headline"},
                },
                render_options=render_options or TemplateRenderOptions(),
            )
        ),
        layout_pt={
            "margin_left": margin_left_pt,
            "margin_right": hwpunit_to_pt(right_margin_hwpunit) or 0.0,
            "text_indent": hwpunit_to_pt(indentation_hwpunit) or 0.0,
            "width": text_width_pt,
            "page_break_before": bool(para_metrics.get("page_break_before")),
            "estimated_height": round(line_height_pt * estimated_line_count, 3),
            "estimated_line_count": estimated_line_count,
            "layout_backend": layout_measurement["layout_backend"],
            **paragraph_spacing,
        },
        diagnostics_hwpunit={
            "container_width_hwpunit": container_width_hwpunit,
            "left_margin_hwpunit": left_margin_hwpunit,
            "right_margin_hwpunit": right_margin_hwpunit,
            "indentation_hwpunit": indentation_hwpunit,
            "spacing": spacing,
            "ratio": ratio,
            "style_source": "style_profile",
            "para_pr_id_ref": para_pr_id_ref,
            "margin_hwpunit": para_metrics.get("margin_hwpunit", {}),
            "layout_backend": layout_measurement["layout_backend"],
            "layout": layout_measurement["diagnostics_hwpunit"],
        },
    )


def _make_table_block(
    *,
    preview_id: str,
    table_markdown: str | None = None,
    raw_rows: list[list[str]] | None = None,
    role: str,
    template_style: dict[str, Any],
    markdown_table_style: dict[str, Any] | None = None,
    anchor_block: PreviewBlock | None = None,
    assembled_layout: dict[str, Any] | None = None,
    width_mode: str = "previous_bullet_indent",
    json_path: str | None = None,
    header_row_count: int = 1,
    header_col_count: int = 0,
    cell_aligns: list[list[str | None]] | None = None,
    actions: list[PreviewAction] | None = None,
) -> PreviewBlock:
    markdown_style = (
        assembled_layout.get("style_resources")
        if isinstance(assembled_layout, dict)
        and isinstance(assembled_layout.get("style_resources"), dict)
        else markdown_table_style or _load_markdown_table_style_resources() or template_style
    )
    resolved_rows = (
        raw_rows if raw_rows is not None else _parse_markdown_table_rows(table_markdown or "")
    )
    page_width = _page_body_width_pt(template_style)
    table_width = _first_number(
        assembled_layout.get("width_pt") if assembled_layout else None,
        _repeat_markdown_table_width_pt(
            template_style=template_style,
            markdown_style=markdown_style,
            anchor_block=anchor_block,
            width_mode=width_mode,
        ),
    )
    template_table_layout = _markdown_table_source_layout_pt(markdown_style)
    assembled_table_layout = (
        assembled_layout.get("layout_pt")
        if isinstance(assembled_layout, dict)
        and isinstance(assembled_layout.get("layout_pt"), dict)
        else {}
    )
    margin_top = _first_number(
        [assembled_table_layout.get("margin_top"), template_table_layout.get("margin_top")],
        0.0,
    )
    margin_bottom = _first_number(
        [assembled_table_layout.get("margin_bottom"), template_table_layout.get("margin_bottom")],
        0.0,
    )
    cell_spacing = _first_number(
        [assembled_table_layout.get("cell_spacing"), template_table_layout.get("cell_spacing")],
        0.0,
    )
    resolved_cell_aligns = cell_aligns
    if resolved_cell_aligns is None and isinstance(assembled_layout, dict):
        assembled_cell_aligns = assembled_layout.get("cell_aligns")
        if isinstance(assembled_cell_aligns, list):
            resolved_cell_aligns = assembled_cell_aligns
    header_row_count = int(
        assembled_layout.get("header_row_count", header_row_count)
        if isinstance(assembled_layout, dict)
        else header_row_count
    )
    header_col_count = int(
        assembled_layout.get("header_col_count", header_col_count)
        if isinstance(assembled_layout, dict)
        else header_col_count
    )
    rows = _make_markdown_preview_rows(
        resolved_rows,
        markdown_style,
        table_width_pt=table_width,
        column_widths_pt=(
            assembled_layout.get("column_widths_pt") if isinstance(assembled_layout, dict) else None
        ),
        cell_metas=(
            assembled_layout.get("cell_metas") if isinstance(assembled_layout, dict) else None
        ),
        header_row_count=header_row_count,
        header_col_count=header_col_count,
        cell_aligns=resolved_cell_aligns,
    )
    if json_path and not _is_markdown_table_json_path(json_path):
        rows = _rows_with_table_json_paths(rows, json_path)
    table_align = (
        "right" if anchor_block is not None and width_mode == "previous_bullet_indent" else "left"
    )
    margin_left = 18.0
    if table_align == "right" and page_width > table_width:
        margin_left = round(page_width - table_width, 3)
    estimated_height = sum(_row_estimated_height_pt(row) for row in rows) + 8.0
    return PreviewBlock(
        preview_id=preview_id,
        json_path=json_path,
        text="",
        role=role,
        selectable=bool(json_path),
        style_pt={
            "font_size": 10.0,
            "line_height": 15.5,
            "letter_spacing": 0.0,
            "font_family": _css_font_family("함초롬돋움"),
        },
        layout_pt={
            "margin_left": margin_left,
            "width": table_width,
            "estimated_height": estimated_height,
            "margin_top": margin_top,
            "margin_bottom": margin_bottom,
            "cell_spacing": cell_spacing,
            "treat_as_char": True,
            "table_align": table_align,
        },
        diagnostics_hwpunit={
            "style_source": markdown_style.get("style_source") or "default_table_style.hwpx",
            "position": {
                "effective_align": table_align,
                "width_mode": width_mode,
                "source": "assembled_hwpx" if assembled_layout else "preview_estimate",
            },
        },
        actions=list(actions or []),
        table=PreviewTable(
            rows=rows,
            border_color=_dominant_border_color(rows),
            style_pt={
                "border_collapse": "collapse",
                "font_family": _css_font_family("함초롬돋움"),
            },
            layout_pt={"width": table_width},
        ),
    )


def _make_list_block(
    *,
    preview_id: str,
    items: list[dict[str, str]],
    role: str,
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    json_path: str | None,
) -> PreviewBlock:
    table_id = _table_id_for_key(style_index, "리스트항목")
    table_context = _table_context_for_key(style_index, "리스트항목")
    table_meta = _table_meta_with_context(
        template_style.get("tables", {}).get(table_id or "", {}),
        table_context,
    )
    cell_meta = {
        **template_style.get("cells", {}).get((str(table_id or ""), 0, 0), {}),
        "width_hwpunit": table_context.get("width_hwpunit"),
        "height_hwpunit": table_context.get("height_hwpunit"),
    }
    field = style_index.get("리스트항목", {})
    occurrence = _first_occurrence(field)
    resolved_style = occurrence.get("resolved_style", {}) if occurrence else {}
    para_pr_id_ref = resolved_style.get("para_pr_id_ref")
    para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref), {})
    font_size_pt = float(
        resolved_style.get("font_size_pt") or _first_number(field.get("font_size_pt"), 12.0)
    )
    spacing = int(resolved_style.get("spacing") or _first_number(field.get("spacing"), 0))
    ratio = int(resolved_style.get("ratio") or _first_number(field.get("ratio"), 100))
    font_face = resolved_style.get("font_face")
    font_family = (
        _css_font_family(str(font_face))
        if font_face
        else _font_family_for_key(style_index, "리스트항목")
    )
    line_height_pt = _paragraph_line_height_pt(
        font_size_pt=font_size_pt,
        para_metrics=para_metrics,
    )
    style_pt = {
        "font_size": font_size_pt,
        "line_height": line_height_pt,
        "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
        "ratio_percent": ratio,
        "font_family": font_family,
        "color": resolved_style.get("text_color") or _text_color_for_key(style_index, "리스트항목"),
        "bold": bool(resolved_style.get("bold")),
        "italic": bool(resolved_style.get("italic")),
    }
    paragraph_layout = {
        **_paragraph_spacing_pt(para_metrics),
        "line_spacing_kind": para_metrics.get("line_spacing_kind"),
        "line_spacing_value": para_metrics.get("line_spacing_value"),
        "margin_left": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("left")) or 0.0,
        "margin_right": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("right")) or 0.0,
        "text_indent": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("indent")) or 0.0,
    }
    paragraphs: list[PreviewTableCellParagraph] = []
    for item_index, item in enumerate(items):
        item_text = item["text"]
        display_text = f"▸{item_text}"
        paragraph = paragraph_matcher.match(display_text)
        item_json_path = item["json_path"]
        paragraphs.append(
            PreviewTableCellParagraph(
                preview_id=item_json_path.replace(".", "__").replace("[", "_").replace("]", ""),
                json_path=item_json_path,
                paragraph_id=paragraph.paragraph_id if paragraph is not None else None,
                text=display_text,
                role="list_block_item",
                align=_align_from_para_pr(para_pr_id_ref, template_style),
                selectable=True,
                style_pt=style_pt,
                inline_runs=[PreviewInlineRun(text=display_text, style_pt=style_pt)],
                layout_pt=paragraph_layout,
                diagnostics_hwpunit={
                    "table_id": table_id,
                    "row": 0,
                    "col": 0,
                    "paragraph_index": item_index,
                    "para_pr_id_ref": para_pr_id_ref,
                    "char_pr_id_ref": resolved_style.get("char_pr_id_ref"),
                    "style_source": "style_profile",
                    "line_spacing": para_metrics.get("line_spacing"),
                    "margin_hwpunit": para_metrics.get("margin_hwpunit", {}),
                },
            )
        )
    content_items = [
        PreviewTableCellContentItem(type="paragraph", paragraph=paragraph)
        for paragraph in paragraphs
    ]
    cell = PreviewTableCell(
        preview_id=(json_path or preview_id).replace(".", "__").replace("[", "_").replace("]", ""),
        json_path=json_path,
        paragraph_id=paragraphs[0].paragraph_id if paragraphs else None,
        text="\n".join(paragraph.text for paragraph in paragraphs),
        align=_align_from_para_pr(para_pr_id_ref, template_style),
        selectable=False,
        style_pt=style_pt,
        layout_pt=_cell_layout_pt(table_meta=table_meta, cell_meta=cell_meta),
        border=_border_css(template_style, cell_meta.get("border_fill_id_ref")),
        diagnostics_hwpunit={
            "table_id": table_id,
            "row": 0,
            "col": 0,
            "style_source": "style_profile",
            "width_hwpunit": cell_meta.get("width_hwpunit"),
            "height_hwpunit": cell_meta.get("height_hwpunit"),
        },
        paragraphs=paragraphs,
        content_items=content_items,
    )
    rows = [PreviewTableRow(cells=[cell])]
    layout_pt = _table_layout_pt(table_meta)
    layout_pt["estimated_height"] = _table_height_pt(table_meta, rows)
    return PreviewBlock(
        preview_id=preview_id,
        json_path=json_path,
        text="",
        role=role,
        selectable=False,
        style_pt={
            "font_family": font_family,
            "color": style_pt["color"],
            "bold": bool(style_pt.get("bold")),
        },
        layout_pt=layout_pt,
        diagnostics_hwpunit={
            "table_id": table_id,
            **_table_diagnostics(table_meta),
        },
        table=PreviewTable(
            rows=rows,
            border_color=_dominant_border_color(rows),
            style_pt={
                "border_collapse": "collapse",
                "font_family": font_family,
                "color": style_pt["color"],
                "bold": bool(style_pt.get("bold")),
            },
            layout_pt=_table_layout_pt(table_meta),
        ),
    )


def _make_header_table_block(
    *,
    payload: dict[str, Any],
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
) -> PreviewBlock | None:
    department = payload.get("부서명")
    date = payload.get("작성일자")
    if not isinstance(department, str) and not isinstance(date, str):
        return None
    table_id = _table_id_for_key(style_index, "부서명") or _table_id_for_key(
        style_index,
        "작성일자",
    )
    table_context = _table_context_for_key(style_index, "부서명") or _table_context_for_key(
        style_index,
        "작성일자",
    )
    table_meta = _table_meta_with_context(
        template_style.get("tables", {}).get(table_id or "", {}),
        table_context,
    )
    rows = [
        PreviewTableRow(
            cells=[
                _make_field_cell(
                    json_path="부서명",
                    text=department if isinstance(department, str) else "",
                    style_key="부서명",
                    style_index=style_index,
                    template_style=template_style,
                    paragraph_matcher=paragraph_matcher,
                    fallback_col=0,
                    fallback_table_id=table_id,
                ),
                _make_blank_cell(
                    table_id=table_id,
                    col=1,
                    template_style=template_style,
                ),
                _make_field_cell(
                    json_path="작성일자",
                    text=date if isinstance(date, str) else "",
                    style_key="작성일자",
                    style_index=style_index,
                    template_style=template_style,
                    paragraph_matcher=paragraph_matcher,
                    fallback_col=2,
                    fallback_table_id=table_id,
                ),
            ]
        )
    ]
    return PreviewBlock(
        preview_id="header-meta-table",
        text="",
        role="header_meta_table",
        selectable=False,
        layout_pt={
            **_table_layout_pt(table_meta),
            "estimated_height": _table_height_pt(table_meta, rows),
        },
        diagnostics_hwpunit={"table_id": table_id, **_table_diagnostics(table_meta)},
        table=PreviewTable(
            rows=rows,
            border_color=_dominant_border_color(rows),
            style_pt={"border_collapse": "collapse"},
            layout_pt=_table_layout_pt(table_meta),
        ),
    )


def _make_single_cell_table_block(
    *,
    preview_id: str,
    json_path: str,
    text: str,
    role: str,
    style_key: str,
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
) -> PreviewBlock:
    table_id = _table_id_for_key(style_index, style_key)
    table_meta = _table_meta_with_context(
        template_style.get("tables", {}).get(table_id or "", {}),
        _table_context_for_key(style_index, style_key),
    )
    cell = _make_field_cell(
        json_path=json_path,
        text=text,
        style_key=style_key,
        style_index=style_index,
        template_style=template_style,
        paragraph_matcher=paragraph_matcher,
        fallback_col=0,
        fallback_table_id=table_id,
    )
    return PreviewBlock(
        preview_id=preview_id,
        text="",
        role=role,
        selectable=False,
        layout_pt={
            **_table_layout_pt(table_meta),
            "margin_top": 14.0,
            "margin_bottom": 18.0,
            "estimated_height": _table_height_pt(table_meta, [PreviewTableRow(cells=[cell])])
            + 32.0,
        },
        diagnostics_hwpunit={"table_id": table_id, **_table_diagnostics(table_meta)},
        table=PreviewTable(
            rows=[PreviewTableRow(cells=[cell])],
            border_color=_dominant_border_color([PreviewTableRow(cells=[cell])]),
            layout_pt=_table_layout_pt(table_meta),
        ),
    )


def _make_field_cell(
    *,
    json_path: str,
    text: str,
    style_key: str,
    style_index: dict[str, dict[str, Any]],
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    fallback_col: int,
    fallback_table_id: str | None,
) -> PreviewTableCell:
    paragraph = paragraph_matcher.match(text)
    field = style_index.get(style_key, {})
    occurrence = _first_occurrence(field)
    table_context = occurrence.get("table_context", {}) if occurrence else {}
    table_id = str(table_context.get("table_id") or fallback_table_id or "")
    col = int(table_context.get("col", fallback_col))
    cell_meta = template_style.get("cells", {}).get((table_id, 0, col), {})
    resolved_style = occurrence.get("resolved_style", {}) if occurrence else {}
    font_size_pt = float(
        resolved_style.get("font_size_pt") or _first_number(field.get("font_size_pt"), 11.0)
    )
    spacing = int(resolved_style.get("spacing") or _first_number(field.get("spacing"), 0))
    font_face = str(resolved_style.get("font_face") or _font_family_for_key(style_index, style_key))
    para_pr_id_ref = resolved_style.get("para_pr_id_ref")
    align = _align_from_para_pr(para_pr_id_ref, template_style)
    para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref), {})
    preview_id = json_path.replace(".", "__").replace("[", "_").replace("]", "")
    return PreviewTableCell(
        preview_id=preview_id,
        json_path=json_path,
        paragraph_id=paragraph.paragraph_id if paragraph is not None else None,
        text=text,
        align=align,
        selectable=True,
        style_pt={
            "font_size": font_size_pt,
            "line_height": round(font_size_pt * 1.55, 3),
            "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
            "font_family": _css_font_family(font_face),
            "color": resolved_style.get("text_color")
            or _text_color_for_key(style_index, style_key),
            "bold": bool(resolved_style.get("bold")) or _is_headline_source_font(font_face),
            "italic": bool(resolved_style.get("italic")),
        },
        inline_runs=_paragraph_ir_inline_runs(
            paragraph=paragraph,
            template_style=template_style,
            fallback_style_pt={
                "font_size": font_size_pt,
                "line_height": round(font_size_pt * 1.55, 3),
                "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
                "font_family": _css_font_family(font_face),
                "color": resolved_style.get("text_color")
                or _text_color_for_key(style_index, style_key),
                "bold": bool(resolved_style.get("bold")) or _is_headline_source_font(font_face),
                "italic": bool(resolved_style.get("italic")),
            },
        ),
        layout_pt={
            **_cell_layout_pt(
                table_meta=template_style.get("tables", {}).get(table_id, {}),
                cell_meta={
                    **cell_meta,
                    "width_hwpunit": cell_meta.get("width_hwpunit")
                    or table_context.get("width_hwpunit"),
                    "height_hwpunit": cell_meta.get("height_hwpunit")
                    or table_context.get("height_hwpunit"),
                },
            ),
            "page_break_before": bool(para_metrics.get("page_break_before")),
        },
        border=_border_css(template_style, cell_meta.get("border_fill_id_ref")),
        diagnostics_hwpunit={
            "table_id": table_id,
            "col": col,
            "border_fill_id_ref": cell_meta.get("border_fill_id_ref"),
            "width_hwpunit": cell_meta.get("width_hwpunit"),
            "height_hwpunit": cell_meta.get("height_hwpunit"),
            "para_pr_id_ref": para_pr_id_ref,
        },
    )


def _make_blank_cell(
    *,
    table_id: str | None,
    col: int,
    template_style: dict[str, Any],
) -> PreviewTableCell:
    cell_meta = template_style.get("cells", {}).get((str(table_id or ""), 0, col), {})
    return PreviewTableCell(
        text="",
        selectable=False,
        layout_pt=_cell_layout_pt(
            table_meta=template_style.get("tables", {}).get(str(table_id or ""), {}),
            cell_meta=cell_meta,
        ),
        border=_border_css(template_style, cell_meta.get("border_fill_id_ref")),
        diagnostics_hwpunit={
            "table_id": table_id,
            "col": col,
            "border_fill_id_ref": cell_meta.get("border_fill_id_ref"),
        },
    )


def _make_cell_paragraphs(
    *,
    cell: etree._Element,
    table_id: str,
    table_index: int | None = None,
    row_index: int,
    col: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    table_char_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
) -> list[PreviewTableCellParagraph]:
    paragraphs: list[PreviewTableCellParagraph] = []
    for paragraph_index, paragraph in enumerate(_cell_direct_paragraphs(cell)):
        paragraph_preview = _make_cell_paragraph_preview(
            paragraph=paragraph,
            table_id=table_id,
            table_index=table_index,
            row_index=row_index,
            col=col,
            paragraph_index=paragraph_index,
            value_matcher=value_matcher,
            template_style=template_style,
            table_char_style=table_char_style,
            paragraph_matcher=paragraph_matcher,
        )
        if paragraph_preview is not None:
            paragraphs.append(paragraph_preview)
    return paragraphs


def _make_cell_content_items(
    *,
    cell: etree._Element,
    table_id: str,
    table_index: int,
    row_index: int,
    col: int,
    cell_index: int,
    host_paragraph: etree._Element,
    section_index: int,
    paragraph_index: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    table_char_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    depth: int,
    embedded_images: dict[str, dict[str, str]] | None = None,
    parent_cell_path: list[dict[str, int]],
    table_role: str,
) -> list[PreviewTableCellContentItem]:
    items: list[PreviewTableCellContentItem] = []
    if depth >= 4:
        max_nested_depth = True
    else:
        max_nested_depth = False
    for child_index, paragraph in enumerate(_cell_direct_paragraphs(cell)):
        paragraph_preview = _make_cell_paragraph_preview(
            paragraph=paragraph,
            table_id=table_id,
            section_index=section_index,
            host_paragraph_index=paragraph_index,
            table_index=table_index,
            row_index=row_index,
            col=col,
            cell_index=cell_index,
            paragraph_index=child_index,
            value_matcher=value_matcher,
            template_style=template_style,
            table_char_style=table_char_style,
            paragraph_matcher=paragraph_matcher,
            embedded_images=embedded_images,
            parent_cell_path=parent_cell_path,
            text_direction=_cell_text_direction(cell),
            table_role=table_role,
        )
        if paragraph_preview is not None:
            items.append(PreviewTableCellContentItem(type="paragraph", paragraph=paragraph_preview))
        if max_nested_depth:
            continue
        for nested_index, nested_table in enumerate(_paragraph_direct_nested_tables(paragraph)):
            nested_block = _make_xml_table_block(
                host_paragraph=paragraph if paragraph is not None else host_paragraph,
                table=nested_table,
                section_index=section_index,
                paragraph_index=paragraph_index,
                table_index=child_index * 100 + nested_index,
                value_matcher=value_matcher,
                template_style=template_style,
                paragraph_matcher=paragraph_matcher,
                role=(
                    table_role
                    if table_role in FIXED_TABLE_ROLES
                    else "nested_template_table"
                ),
                preview_id_prefix="nested-table",
                depth=depth + 1,
                embedded_images=embedded_images,
                parent_cell_path=[
                    *parent_cell_path,
                    {
                        "control_index": table_index,
                        "cell_index": cell_index,
                        "cell_para_index": child_index,
                        "text_direction": _cell_text_direction(cell),
                    },
                ],
            )
            if nested_block.table is not None and nested_block.table.rows:
                items.append(PreviewTableCellContentItem(type="table", table=nested_block.table))
    return items


def _cell_text_direction(cell: etree._Element) -> int:
    sub_list = _first_child(cell, "subList")
    if sub_list is None:
        return 0
    return 1 if str(sub_list.get("textDirection") or "").upper() == "VERTICAL" else 0


def _rhwp_control_index_for_table(
    paragraph: etree._Element,
    table: etree._Element,
    *,
    fallback: int,
) -> int:
    control_tags = {
        "tbl",
        "pic",
        "switch",
        "chart",
        "ole",
        "rect",
        "ellipse",
        "line",
        "arc",
        "polygon",
        "curve",
        "container",
        "ctrl",
        "compose",
        "dutmal",
        "equation",
        "btn",
        "checkBtn",
        "radioBtn",
        "comboBox",
        "edit",
    }
    control_index = 0
    for run in paragraph:
        if etree.QName(run).localname != "run":
            continue
        for child in run:
            if child is table:
                return control_index
            if etree.QName(child).localname in control_tags:
                control_index += 1
    return fallback


def _make_cell_paragraph_preview(
    *,
    paragraph: etree._Element,
    table_id: str,
    section_index: int | None = None,
    host_paragraph_index: int | None = None,
    table_index: int | None = None,
    row_index: int,
    col: int,
    cell_index: int | None = None,
    paragraph_index: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    table_char_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    embedded_images: dict[str, dict[str, str]] | None = None,
    parent_cell_path: list[dict[str, int]] | None = None,
    text_direction: int = 0,
    table_role: str | None = None,
) -> PreviewTableCellParagraph | None:
    text = _preview_visible_text(_paragraph_direct_text(paragraph)).strip()
    has_embedded_image = _paragraph_has_embedded_image(paragraph)
    if not text and not has_embedded_image:
        return None
    matched_path = value_matcher.match(text)
    paragraph_ir = paragraph_matcher.match(text)
    profile = paragraph_ir.style_profile if paragraph_ir is not None else None
    char_style = _char_style_for_paragraph(paragraph, template_style)
    font_size_pt = float(
        char_style.get("font_size_pt") or (profile.size_pt if profile is not None else 10.0)
    )
    spacing = int(
        char_style.get("spacing")
        if char_style.get("spacing") is not None
        else (profile.spacing if profile is not None else 0)
    )
    ratio = int(
        char_style.get("ratio")
        if char_style.get("ratio") is not None
        else (profile.ratio if profile is not None else 100)
    )
    font_face = str(
        char_style.get("font_face")
        or (profile.font if profile is not None else None)
        or table_char_style.get("font_face")
        or "맑은 고딕"
    )
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref), {})
    text_color = str(
        char_style.get("text_color") or table_char_style.get("text_color") or "#000000"
    )
    bold = (
        bool(char_style.get("bold"))
        or bool(table_char_style.get("bold"))
        or _looks_like_heading(text)
        or _is_headline_source_font(font_face)
    )
    preview_id = (
        (matched_path or f"{table_id}-{row_index}-{col}-paragraph-{paragraph_index}")
        .replace(".", "__")
        .replace("[", "_")
        .replace("]", "")
    )
    cell_path = (
        [
            *(parent_cell_path or []),
            {
                "control_index": table_index,
                "cell_index": cell_index,
                "cell_para_index": paragraph_index,
                "text_direction": text_direction,
            },
        ]
        if isinstance(section_index, int)
        and isinstance(host_paragraph_index, int)
        and isinstance(table_index, int)
        and isinstance(cell_index, int)
        else None
    )
    rhwp_structural_key = _rhwp_cell_structural_key(
        section_index=section_index,
        parent_para_index=host_paragraph_index,
        path=cell_path,
    )
    line_height_pt = _paragraph_line_height_pt(
        font_size_pt=font_size_pt,
        para_metrics=para_metrics,
    )
    paragraph_spacing = _paragraph_spacing_pt(para_metrics)
    return PreviewTableCellParagraph(
        preview_id=preview_id,
        json_path=matched_path,
        paragraph_id=(
            paragraph_ir.paragraph_id if paragraph_ir is not None else paragraph.get("id")
        ),
        text=text,
        align=_align_from_para_pr(para_pr_id_ref, template_style),
        selectable=matched_path is not None,
        style_pt={
            "font_size": font_size_pt,
            "line_height": line_height_pt,
            "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
            "font_family": _css_font_family(font_face),
            "color": text_color,
            "bold": bold,
            "italic": bool(char_style.get("italic")),
            "ratio_percent": ratio,
        },
        inline_runs=_paragraph_inline_runs(
            paragraph=paragraph,
            template_style=template_style,
            fallback_style_pt={
                "font_size": font_size_pt,
                "line_height": line_height_pt,
                "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
                "font_family": _css_font_family(font_face),
                "color": text_color,
                "bold": bold,
                "italic": bool(char_style.get("italic")),
                "ratio_percent": ratio,
            },
            embedded_images=embedded_images,
        ),
        layout_pt={
            **paragraph_spacing,
            "line_spacing_kind": para_metrics.get("line_spacing_kind"),
            "line_spacing_value": para_metrics.get("line_spacing_value"),
            "margin_left": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("left")) or 0.0,
            "margin_right": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("right"))
            or 0.0,
            "text_indent": hwpunit_to_pt(para_metrics.get("margin_hwpunit", {}).get("indent"))
            or 0.0,
        },
        diagnostics_hwpunit={
            "table_id": table_id,
            "row": row_index,
            "col": col,
            "paragraph_index": paragraph_index,
            "para_pr_id_ref": para_pr_id_ref,
            "char_pr_id_ref": _first_run_char_pr_id(paragraph),
            "style_source": "assembled_hwpx",
            "container_kind": "table_cell",
            "table_role": table_role,
            "rhwp_cell_path": cell_path,
            "line_spacing": para_metrics.get("line_spacing"),
            "margin_hwpunit": para_metrics.get("margin_hwpunit", {}),
            "rhwp_structural_key": rhwp_structural_key,
        },
    )


def _make_cell_nested_tables(
    *,
    cell: etree._Element,
    host_paragraph: etree._Element,
    section_index: int,
    paragraph_index: int,
    value_matcher: _ValuePathMatcher,
    template_style: dict[str, Any],
    paragraph_matcher: _ParagraphMatcher,
    depth: int,
) -> list[PreviewTable]:
    if depth >= 4:
        return []
    nested: list[PreviewTable] = []
    for nested_index, nested_table in enumerate(_cell_direct_nested_tables(cell)):
        nested_block = _make_xml_table_block(
            host_paragraph=host_paragraph,
            table=nested_table,
            section_index=section_index,
            paragraph_index=paragraph_index,
            table_index=nested_index,
            value_matcher=value_matcher,
            template_style=template_style,
            paragraph_matcher=paragraph_matcher,
            role="nested_template_table",
            preview_id_prefix="nested-table",
            depth=depth + 1,
        )
        if nested_block.table is not None and nested_block.table.rows:
            nested.append(nested_block.table)
    return nested


def _fallback_table_cell_style(table_char_style: dict[str, Any]) -> dict[str, Any]:
    font_size_pt = float(table_char_style.get("font_size_pt") or 10.0)
    spacing = int(table_char_style.get("spacing") or 0)
    font_face = str(table_char_style.get("font_face") or "맑은 고딕")
    return {
        "font_size": font_size_pt,
        "line_height": round(font_size_pt * 1.45, 3),
        "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
        "font_family": _css_font_family(font_face),
        "color": table_char_style.get("text_color") or "#000000",
        "bold": bool(table_char_style.get("bold")),
        "italic": bool(table_char_style.get("italic")),
    }


def _cell_layout_pt(*, table_meta: dict[str, Any], cell_meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "width": hwpunit_to_pt(cell_meta.get("width_hwpunit")),
        "height": hwpunit_to_pt(cell_meta.get("height_hwpunit")),
        "padding_left": hwpunit_to_pt(
            _effective_cell_padding_hwpunit(table_meta, cell_meta, "left")
        )
        or 0.0,
        "padding_right": hwpunit_to_pt(
            _effective_cell_padding_hwpunit(table_meta, cell_meta, "right")
        )
        or 0.0,
        "padding_top": hwpunit_to_pt(_effective_cell_padding_hwpunit(table_meta, cell_meta, "top"))
        or 0.0,
        "padding_bottom": hwpunit_to_pt(
            _effective_cell_padding_hwpunit(table_meta, cell_meta, "bottom")
        )
        or 0.0,
        "vertical_align": cell_meta.get("vertical_align", "middle"),
    }


def _effective_cell_padding_hwpunit(
    table_meta: dict[str, Any],
    cell_meta: dict[str, Any],
    side: str,
) -> int | None:
    cell_value = cell_meta.get(f"padding_{side}_hwpunit")
    if isinstance(cell_value, int | float) and cell_value != 0:
        return int(cell_value)
    table_value = table_meta.get("in_margin", {}).get(side)
    if isinstance(table_value, int | float):
        return int(table_value)
    return int(cell_value) if isinstance(cell_value, int | float) else None


def _parse_markdown_table_rows(markdown_table: str) -> list[list[str]]:
    parsed_rows: list[list[str]] = []
    lines = [line.strip() for line in markdown_table.splitlines() if line.strip()]
    for line in lines:
        if not line.startswith("|"):
            continue
        cells = [cell.strip().replace("<br>", "\n") for cell in line.strip("|").split("|")]
        if cells and all(set(cell) <= {":", "-"} for cell in cells):
            continue
        parsed_rows.append(cells)
    return parsed_rows


def _make_markdown_preview_rows(
    raw_rows: list[list[str]],
    template_style: dict[str, Any],
    table_width_pt: float | None = None,
    column_widths_pt: list[float] | None = None,
    cell_metas: list[list[dict[str, Any]]] | None = None,
    header_row_count: int = 1,
    header_col_count: int = 0,
    cell_aligns: list[list[str | None]] | None = None,
) -> list[PreviewTableRow]:
    if not raw_rows:
        return []
    table_id = _first_table_id(template_style)
    table_width = table_width_pt or _markdown_table_width_pt(template_style)
    col_count = max((len(row) for row in raw_rows), default=1)
    if (
        isinstance(column_widths_pt, list)
        and len(column_widths_pt) >= col_count
        and all(
            isinstance(width, int | float) and width > 0 for width in column_widths_pt[:col_count]
        )
    ):
        column_widths = [round(float(width), 3) for width in column_widths_pt[:col_count]]
    else:
        column_widths = _markdown_column_widths(raw_rows, table_width)
    rows: list[PreviewTableRow] = []
    for row_index, raw_cells in enumerate(raw_rows):
        row_estimated_height = _markdown_row_height_pt(
            raw_cells,
            column_widths,
            row_index=row_index,
            row_count=len(raw_rows),
            template_style=template_style,
            table_id=table_id,
            cell_metas=cell_metas,
        )
        row_cell_size_height = _markdown_row_cell_size_height_pt(
            cell_metas=cell_metas,
            row_index=row_index,
        )
        row_height = row_cell_size_height or row_estimated_height
        cells: list[PreviewTableCell] = []
        for col_index, raw_text in enumerate(raw_cells):
            cell_meta = _markdown_cell_meta_for_position(
                template_style=template_style,
                table_id=table_id,
                row_index=row_index,
                row_count=len(raw_rows),
                col_index=col_index,
                col_count=len(raw_cells),
                cell_metas=cell_metas,
            )
            clean_text, has_bold = _clean_markdown_cell_text(raw_text)
            style_pt = _markdown_cell_style_pt(
                template_style=template_style,
                cell_meta=cell_meta,
                row_index=row_index,
                has_bold=has_bold,
            )
            align = _table_cell_align(
                cell_aligns=cell_aligns,
                row_index=row_index,
                col_index=col_index,
                is_header=row_index < header_row_count or col_index < header_col_count,
            )
            cells.append(
                PreviewTableCell(
                    preview_id=f"markdown-{row_index}-{col_index}",
                    text=clean_text,
                    align=align,
                    header=row_index < header_row_count or col_index < header_col_count,
                    selectable=False,
                    style_pt=style_pt,
                    layout_pt={
                        "width": column_widths[col_index],
                        "height": row_height,
                        "estimated_height": max(row_height, row_estimated_height),
                        "padding_left": _hwpunit_attr_to_pt(cell_meta.get("padding_left_hwpunit")),
                        "padding_right": _hwpunit_attr_to_pt(
                            cell_meta.get("padding_right_hwpunit")
                        ),
                        "padding_top": _hwpunit_attr_to_pt(cell_meta.get("padding_top_hwpunit")),
                        "padding_bottom": _hwpunit_attr_to_pt(
                            cell_meta.get("padding_bottom_hwpunit")
                        ),
                        "vertical_align": cell_meta.get("vertical_align", "middle"),
                    },
                    border=_border_css(template_style, cell_meta.get("border_fill_id_ref")),
                    diagnostics_hwpunit={
                        "style_source": "default_table_style.hwpx",
                        "border_fill_id_ref": cell_meta.get("border_fill_id_ref"),
                        "table_id": table_id,
                        "row": row_index,
                        "col": col_index,
                        "row_span": 1,
                        "col_span": 1,
                    },
                )
            )
        rows.append(PreviewTableRow(cells=cells))
    return rows


def _table_cell_align(
    *,
    cell_aligns: list[list[str | None]] | None,
    row_index: int,
    col_index: int,
    is_header: bool,
) -> Literal["left", "center", "right"]:
    if (
        isinstance(cell_aligns, list)
        and row_index < len(cell_aligns)
        and isinstance(cell_aligns[row_index], list)
        and col_index < len(cell_aligns[row_index])
    ):
        align = cell_aligns[row_index][col_index]
        if align in {"left", "center", "right"}:
            return align
    return "center" if is_header else "left"


def _paginate_blocks(
    blocks: list[PreviewBlock],
    template_style: dict[str, Any],
) -> list[PreviewPage]:
    page_metrics = template_style.get("page", _default_page_metrics())
    width_pt = hwpunit_to_pt(page_metrics.get("width_hwpunit")) or 595.276
    height_pt = hwpunit_to_pt(page_metrics.get("height_hwpunit")) or 841.89
    margin_hwpunit = page_metrics.get("margin_hwpunit", {})
    margin_pt = {
        "top": hwpunit_to_pt(margin_hwpunit.get("top")) or 0.0,
        "right": hwpunit_to_pt(margin_hwpunit.get("right")) or 0.0,
        "bottom": hwpunit_to_pt(margin_hwpunit.get("bottom")) or 0.0,
        "left": hwpunit_to_pt(margin_hwpunit.get("left")) or 0.0,
        "header": hwpunit_to_pt(margin_hwpunit.get("header")) or 0.0,
        "footer": hwpunit_to_pt(margin_hwpunit.get("footer")) or 0.0,
    }
    usable_height_pt = _page_body_usable_height_pt(height_pt=height_pt, margin_pt=margin_pt)
    header_reserve_height_pt = _header_reserve_height_pt(blocks)
    pages: list[PreviewPage] = []
    current_blocks, current_height = _new_preview_page_state(
        page_index=0,
        header_reserve_height_pt=header_reserve_height_pt,
    )
    for block in blocks:
        if _is_splittable_table_block(block):
            if bool(block.layout_pt.get("page_break_before")) and current_blocks:
                pages.append(
                    _make_page(
                        page_index=len(pages),
                        width_pt=width_pt,
                        height_pt=height_pt,
                        margin_pt=margin_pt,
                        blocks=current_blocks,
                        page_metrics=page_metrics,
                    )
                )
                current_blocks, current_height = _new_preview_page_state(
                    page_index=len(pages),
                    header_reserve_height_pt=header_reserve_height_pt,
                )
            for part in _split_table_block_for_pages(
                block,
                usable_height_pt=usable_height_pt,
                first_page_remaining_pt=max(0.0, usable_height_pt - current_height),
            ):
                part_height = _block_estimated_height_pt(part)
                if current_blocks and current_height + part_height > usable_height_pt:
                    pages.append(
                        _make_page(
                            page_index=len(pages),
                            width_pt=width_pt,
                            height_pt=height_pt,
                            margin_pt=margin_pt,
                            blocks=current_blocks,
                            page_metrics=page_metrics,
                        )
                    )
                    current_blocks, current_height = _new_preview_page_state(
                        page_index=len(pages),
                        header_reserve_height_pt=header_reserve_height_pt,
                    )
                current_blocks.append(part)
                current_height += part_height
            continue
        block_height = _block_estimated_height_pt(block)
        forced_break = bool(block.layout_pt.get("page_break_before"))
        if current_blocks and (forced_break or current_height + block_height > usable_height_pt):
            pages.append(
                _make_page(
                    page_index=len(pages),
                    width_pt=width_pt,
                    height_pt=height_pt,
                    margin_pt=margin_pt,
                    blocks=current_blocks,
                    page_metrics=page_metrics,
                )
            )
            current_blocks, current_height = _new_preview_page_state(
                page_index=len(pages),
                header_reserve_height_pt=header_reserve_height_pt,
            )
        current_blocks.append(block)
        current_height += block_height
    if current_blocks or not pages:
        pages.append(
            _make_page(
                page_index=len(pages),
                width_pt=width_pt,
                height_pt=height_pt,
                margin_pt=margin_pt,
                blocks=current_blocks,
                page_metrics=page_metrics,
            )
        )
    return trim_trailing_empty_preview_pages(pages)


def trim_trailing_empty_preview_pages(pages: list[PreviewPage]) -> list[PreviewPage]:
    if len(pages) <= 1:
        return pages
    trimmed = list(pages)
    while len(trimmed) > 1 and _is_trailing_empty_preview_page(trimmed[-1]):
        trimmed.pop()
    return trimmed


def _is_trailing_empty_preview_page(page: PreviewPage) -> bool:
    if any(line.text.strip() for line in page.line_overlays):
        return False
    return not any(_preview_block_has_meaningful_content(block) for block in page.blocks)


def _preview_block_has_meaningful_content(block: PreviewBlock) -> bool:
    if block.role == "header_reserved_space":
        return False
    if block.json_path or block.selectable or block.actions:
        return True
    if block.text.strip() or _inline_runs_have_meaningful_content(block.inline_runs):
        return True
    if block.table is not None and _preview_table_has_meaningful_content(block.table):
        return True
    return False


def _preview_table_has_meaningful_content(table: PreviewTable) -> bool:
    return any(
        _preview_table_cell_has_meaningful_content(cell) for row in table.rows for cell in row.cells
    )


def _preview_table_cell_has_meaningful_content(cell: PreviewTableCell) -> bool:
    if cell.json_path or cell.selectable or cell.selection_target:
        return True
    if cell.text.strip() or _inline_runs_have_meaningful_content(cell.inline_runs):
        return True
    if any(
        _preview_table_cell_paragraph_has_meaningful_content(paragraph)
        for paragraph in cell.paragraphs
    ):
        return True
    if any(_preview_table_has_meaningful_content(table) for table in cell.nested_tables):
        return True
    for item in cell.content_items:
        if item.paragraph is not None and _preview_table_cell_paragraph_has_meaningful_content(
            item.paragraph
        ):
            return True
        if item.table is not None and _preview_table_has_meaningful_content(item.table):
            return True
    return False


def _preview_table_cell_paragraph_has_meaningful_content(
    paragraph: PreviewTableCellParagraph,
) -> bool:
    return (
        bool(paragraph.json_path or paragraph.selectable)
        or paragraph.text.strip() != ""
        or _inline_runs_have_meaningful_content(paragraph.inline_runs)
    )


def _inline_runs_have_meaningful_content(inline_runs: list[PreviewInlineRun]) -> bool:
    return any(run.text.strip() for run in inline_runs)


def _render_layer_has_meaningful_content(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    root = node.get("root")
    if isinstance(root, dict) and _render_layer_has_meaningful_content(root):
        return True
    for op in node.get("ops") or []:
        if not isinstance(op, dict):
            continue
        op_type = op.get("type")
        if op_type == "textRun" and str(op.get("text") or "").strip():
            return True
        if op_type in {"image", "picture", "bitmap", "rawSvg"}:
            return True
    child = node.get("child")
    if isinstance(child, dict) and _render_layer_has_meaningful_content(child):
        return True
    return any(
        _render_layer_has_meaningful_content(child_node)
        for child_node in node.get("children") or []
        if isinstance(child_node, dict)
    )


def _page_body_usable_height_pt(*, height_pt: float, margin_pt: dict[str, float]) -> float:
    """Return the HWP body-flow height inside the page top/bottom margins."""

    return max(
        1.0,
        height_pt
        - float(margin_pt.get("top") or 0.0)
        - float(margin_pt.get("bottom") or 0.0)
    )


def _new_preview_page_state(
    *,
    page_index: int,
    header_reserve_height_pt: float,
) -> tuple[list[PreviewBlock], float]:
    if page_index <= 0 or header_reserve_height_pt <= 0:
        return [], 0.0
    spacer = PreviewBlock(
        preview_id=f"header-reserved-space-{page_index + 1:03d}",
        text="",
        role="header_reserved_space",
        selectable=False,
        style_pt={},
        layout_pt={
            "height": round(header_reserve_height_pt, 3),
            "estimated_height": round(header_reserve_height_pt, 3),
            "margin_top": 0.0,
            "margin_bottom": 0.0,
        },
        diagnostics_hwpunit={
            "reason": "document_has_header_but_page_header_not_rendered",
        },
    )
    return [spacer], header_reserve_height_pt


def _header_reserve_height_pt(blocks: list[PreviewBlock]) -> float:
    header_heights = [
        _block_estimated_height_pt(block)
        for block in blocks
        if block.role in {"header_table", "header_meta_table"}
    ]
    return round(max(header_heights), 3) if header_heights else 0.0


def _make_page(
    *,
    page_index: int,
    width_pt: float,
    height_pt: float,
    margin_pt: dict[str, float],
    blocks: list[PreviewBlock],
    page_metrics: dict[str, Any],
) -> PreviewPage:
    margin_hwpunit = page_metrics.get("margin_hwpunit", {})
    return PreviewPage(
        page_id=f"page-{page_index + 1:03d}",
        width_pt=width_pt,
        height_pt=height_pt,
        margin_pt=margin_pt,
        diagnostics_hwpunit={
            "width_hwpunit": page_metrics.get("width_hwpunit"),
            "height_hwpunit": page_metrics.get("height_hwpunit"),
            "margin_hwpunit": margin_hwpunit,
            "header_hwpunit": margin_hwpunit.get("header"),
            "footer_hwpunit": margin_hwpunit.get("footer"),
            "gutter_hwpunit": margin_hwpunit.get("gutter"),
            "landscape": page_metrics.get("landscape"),
            "gutter_type": page_metrics.get("gutter_type"),
        },
        blocks=blocks,
    )


def _block_estimated_height_pt(block: PreviewBlock) -> float:
    if block.role == "header_reserved_space":
        height = block.layout_pt.get("estimated_height") or block.layout_pt.get("height")
        return float(height) if isinstance(height, int | float) and height > 0 else 0.0
    if block.table is not None:
        return _table_block_flow_height_pt(block)
    height = block.layout_pt.get("estimated_height")
    if isinstance(height, int | float) and height > 0:
        return (
            float(height)
            + _block_paragraph_spacing_before_pt(block)
            + _block_paragraph_spacing_after_pt(block)
            + PREVIEW_BLOCK_VERTICAL_CHROME_PT
        )
    line_height = block.style_pt.get("line_height")
    if not isinstance(line_height, int | float):
        line_height = 17.0
    return (
        float(line_height)
        + _block_paragraph_spacing_before_pt(block)
        + _block_paragraph_spacing_after_pt(block)
        + PREVIEW_BLOCK_VERTICAL_CHROME_PT
    )


def _paragraph_spacing_pt(para_metrics: dict[str, Any] | None) -> dict[str, float]:
    margin_hwpunit = (para_metrics or {}).get("margin_hwpunit", {})
    return {
        "paragraph_spacing_before": hwpunit_to_pt(margin_hwpunit.get("prev")) or 0.0,
        "paragraph_spacing_after": hwpunit_to_pt(margin_hwpunit.get("next")) or 0.0,
    }


def _block_paragraph_spacing_before_pt(block: PreviewBlock) -> float:
    value = block.layout_pt.get("paragraph_spacing_before")
    if isinstance(value, int | float):
        return float(value)
    value = block.style_pt.get("paragraph_spacing_before")
    return float(value) if isinstance(value, int | float) else 0.0


def _block_paragraph_spacing_after_pt(block: PreviewBlock) -> float:
    value = block.layout_pt.get("paragraph_spacing_after")
    if isinstance(value, int | float):
        return float(value)
    value = block.style_pt.get("paragraph_spacing_after")
    return float(value) if isinstance(value, int | float) else 0.0


def _table_block_flow_height_pt(block: PreviewBlock) -> float:
    margin_top = float(block.layout_pt.get("margin_top") or 0.0)
    margin_bottom = float(block.layout_pt.get("margin_bottom") or 0.0)
    row_height = (
        sum(_row_estimated_height_pt(row) for row in block.table.rows) if block.table else 0.0
    )
    row_flow_height = row_height + margin_top + margin_bottom if row_height > 0 else 0.0
    if _is_major_work_body_table_block(block):
        return row_flow_height or margin_top + margin_bottom
    height = block.layout_pt.get("estimated_height")
    if not isinstance(height, int | float) or height <= 0:
        height = block.layout_pt.get("height")
    if isinstance(height, int | float) and height > 0:
        margins_already_included = (
            row_height > 0 and float(height) >= row_height + margin_top + margin_bottom - 0.5
        )
        if margins_already_included:
            return max(float(height), row_flow_height)
        return max(float(height) + margin_top + margin_bottom, row_flow_height)
    if block.table is not None:
        return max(24.0, row_height) + margin_top + margin_bottom
    return margin_top + margin_bottom


def _is_splittable_table_block(block: PreviewBlock) -> bool:
    return (
        block.table is not None
        and len(block.table.rows) > 1
        and block.layout_pt.get("treat_as_char") is False
    )


def _split_table_block_for_pages(
    block: PreviewBlock,
    *,
    usable_height_pt: float,
    first_page_remaining_pt: float,
) -> list[PreviewBlock]:
    if block.table is None:
        return [block]
    row_heights = _table_split_row_heights_pt(block)
    margin_top = float(block.layout_pt.get("margin_top") or 0.0)
    margin_bottom = float(block.layout_pt.get("margin_bottom") or 0.0)
    full_rows_height = sum(row_heights) + margin_top + margin_bottom
    if full_rows_height <= max(1.0, first_page_remaining_pt):
        return [_table_block_with_split_heights(block, row_heights)]

    header_rows, body_rows = _table_header_and_body_rows(block.table.rows)
    if not body_rows:
        return [block]
    header_count = len(header_rows)
    header_heights = row_heights[:header_count]
    body_row_heights = row_heights[header_count:]
    header_height = sum(header_heights)
    first_part_min_height = margin_top + header_height + body_row_heights[0]
    if full_rows_height <= usable_height_pt and first_part_min_height > first_page_remaining_pt:
        return [_table_block_with_split_heights(block, row_heights)]
    parts: list[PreviewBlock] = []
    cursor = 0
    first_part = True
    while cursor < len(body_rows):
        available = first_page_remaining_pt if first_part else usable_height_pt
        if available <= 0:
            available = usable_height_pt
        fixed_height = (margin_top if first_part else 0.0) + header_height
        rows_for_part: list[PreviewTableRow] = []
        rows_for_part_heights: list[float] = []
        rows_height = 0.0
        while cursor < len(body_rows):
            row = body_rows[cursor]
            row_height = body_row_heights[cursor]
            would_fit = fixed_height + rows_height + row_height <= available
            if rows_for_part and not would_fit:
                break
            rows_for_part.append(row)
            rows_for_part_heights.append(row_height)
            rows_height += row_height
            cursor += 1
            if not would_fit:
                break
        if not rows_for_part and cursor < len(body_rows):
            rows_for_part.append(body_rows[cursor])
            row_height = body_row_heights[cursor]
            rows_for_part_heights.append(row_height)
            rows_height += row_height
            cursor += 1
        parts.append(
            _make_table_page_part(
                block,
                rows=_rows_with_split_heights(
                    [*header_rows, *rows_for_part],
                    [*header_heights, *rows_for_part_heights],
                ),
                part_index=len(parts),
                is_first=first_part,
                is_last=cursor >= len(body_rows),
                estimated_height=fixed_height
                + rows_height
                + (margin_bottom if cursor >= len(body_rows) else 0.0),
            )
        )
        first_part = False
    return parts or [block]


def _table_header_and_body_rows(
    rows: list[PreviewTableRow],
) -> tuple[list[PreviewTableRow], list[PreviewTableRow]]:
    if rows and all(cell.header for cell in rows[0].cells):
        return [rows[0]], rows[1:]
    return [], rows


def _make_table_page_part(
    block: PreviewBlock,
    *,
    rows: list[PreviewTableRow],
    part_index: int,
    is_first: bool,
    is_last: bool,
    estimated_height: float,
) -> PreviewBlock:
    part = block.model_copy(deep=True)
    assert part.table is not None
    part.preview_id = f"{block.preview_id}__pagepart_{part_index + 1}"
    part.table.rows = rows
    part.table.border_color = _dominant_border_color(rows)
    part.layout_pt["estimated_height"] = round(estimated_height, 3)
    part.layout_pt["margin_top"] = block.layout_pt.get("margin_top") if is_first else 0.0
    part.layout_pt["margin_bottom"] = block.layout_pt.get("margin_bottom") if is_last else 0.0
    part.layout_pt["page_break_before"] = (
        bool(block.layout_pt.get("page_break_before")) if is_first else False
    )
    part.layout_pt["split_part_index"] = part_index
    part.layout_pt["split_continuation"] = not is_first
    part.diagnostics_hwpunit["split_from_preview_id"] = block.preview_id
    return part


def _row_estimated_height_pt(row: PreviewTableRow) -> float:
    if _is_major_work_department_row(row):
        return _major_work_department_row_height_pt(row)
    heights = [
        cell.layout_pt.get("estimated_height") or cell.layout_pt.get("height")
        for cell in row.cells
        if isinstance(
            cell.layout_pt.get("estimated_height") or cell.layout_pt.get("height"),
            int | float,
        )
    ]
    for cell in row.cells:
        content_height = _table_cell_content_flow_height_pt(cell)
        if content_height > 0:
            heights.append(content_height)
    return float(max(heights)) if heights else 24.0


def _table_cell_content_flow_height_pt(cell: PreviewTableCell) -> float:
    width_pt = float(cell.layout_pt.get("width") or 0.0)
    padding_left = float(cell.layout_pt.get("padding_left") or 0.0)
    padding_right = float(cell.layout_pt.get("padding_right") or 0.0)
    padding_top = float(cell.layout_pt.get("padding_top") or 0.0)
    padding_bottom = float(cell.layout_pt.get("padding_bottom") or 0.0)
    content_width_pt = max(24.0, width_pt - padding_left - padding_right) if width_pt > 0 else None
    content_height = _table_cell_ordered_content_height_pt(cell, content_width_pt, padding_top)
    if content_height <= 0:
        return 0.0
    return round(content_height + padding_top + padding_bottom, 3)


def _table_cell_ordered_content_height_pt(
    cell: PreviewTableCell,
    content_width_pt: float | None,
    padding_top_pt: float = 0.0,
) -> float:
    if cell.content_items:
        content_height = 0.0
        first_visible_seen = False
        for item in cell.content_items:
            if item.type == "paragraph" and item.paragraph is not None:
                text = str(item.paragraph.text or "")
                if not text.strip():
                    continue
                paragraph_height = _paragraph_content_flow_height_pt(
                    text=text,
                    style_pt=item.paragraph.style_pt,
                    layout_pt=item.paragraph.layout_pt,
                    width_pt=content_width_pt,
                )
                if not first_visible_seen and padding_top_pt > 0:
                    paragraph_height = max(
                        0.0,
                        paragraph_height
                        - min(
                            padding_top_pt,
                            float(item.paragraph.layout_pt.get("paragraph_spacing_before") or 0.0),
                        ),
                    )
                content_height += paragraph_height
                first_visible_seen = True
            elif item.type == "table" and item.table is not None:
                content_height += sum(_row_estimated_height_pt(row) for row in item.table.rows)
                first_visible_seen = True
        if content_height > 0:
            return content_height
    paragraph_heights: list[float] = []
    first_visible_seen = False
    for paragraph in cell.paragraphs:
        text = str(paragraph.text or "")
        if not text.strip():
            continue
        paragraph_height = _paragraph_content_flow_height_pt(
            text=text,
            style_pt=paragraph.style_pt,
            layout_pt=paragraph.layout_pt,
            width_pt=content_width_pt,
        )
        if not first_visible_seen and padding_top_pt > 0:
            paragraph_height = max(
                0.0,
                paragraph_height
                - min(
                    padding_top_pt,
                    float(paragraph.layout_pt.get("paragraph_spacing_before") or 0.0),
                ),
            )
        paragraph_heights.append(paragraph_height)
        first_visible_seen = True
    if not paragraph_heights and str(cell.text or "").strip():
        paragraph_heights.append(
            _paragraph_content_flow_height_pt(
                text=str(cell.text or ""),
                style_pt=cell.style_pt,
                layout_pt={},
                width_pt=content_width_pt,
            )
        )
    nested_table_heights = [
        sum(_row_estimated_height_pt(row) for row in table.rows)
        for table in cell.nested_tables
        if table.rows
    ]
    return sum(paragraph_heights) + sum(nested_table_heights)


def _is_major_work_body_table_block(block: PreviewBlock) -> bool:
    if block.role != "template_table" or block.table is None:
        return False
    if block.layout_pt.get("treat_as_char") is not False:
        return False
    if not block.table.rows or len(block.table.rows[0].cells) < 2:
        return False
    return (
        block.table.rows[0].cells[0].text.strip() == "과"
        and block.table.rows[0].cells[1].text.strip() == "추진 사항"
    )


def _is_major_work_department_row(row: PreviewTableRow) -> bool:
    if len(row.cells) < 2:
        return False
    left, right = row.cells[0], row.cells[1]
    if left.header or right.header:
        return False
    return bool(left.text.strip()) and (
        bool(right.nested_tables)
        or any(item.type == "table" and item.table is not None for item in right.content_items)
    )


def _major_work_department_row_height_pt(row: PreviewTableRow) -> float:
    content_heights = [
        _table_cell_content_flow_height_pt(cell)
        for cell in row.cells[1:]
    ]
    visible_heights = [height for height in content_heights if height > 0]
    row_layout_heights = [
        float(cell.layout_pt.get("height") or 0.0)
        for cell in row.cells
        if isinstance(cell.layout_pt.get("height"), int | float)
    ]
    if row_layout_heights and max(row_layout_heights) - min(row_layout_heights) <= 0.01:
        row_layout_height = max(row_layout_heights)
        if row_layout_height > 0 and (
            not visible_heights or row_layout_height <= max(visible_heights) * 1.25
        ):
            return round(row_layout_height, 3)
    if visible_heights:
        return round(max(visible_heights), 3)
    fallback_heights = [
        cell.layout_pt.get("estimated_height") or cell.layout_pt.get("height")
        for cell in row.cells
        if isinstance(
            cell.layout_pt.get("estimated_height") or cell.layout_pt.get("height"),
            int | float,
        )
    ]
    return float(max(fallback_heights)) if fallback_heights else 24.0


def _paragraph_content_flow_height_pt(
    *,
    text: str,
    style_pt: dict[str, Any],
    layout_pt: dict[str, Any],
    width_pt: float | None,
) -> float:
    font_size_pt = float(style_pt.get("font_size") or 11.0)
    line_height_pt = float(style_pt.get("line_height") or font_size_pt * 1.45)
    line_count = _estimate_table_text_line_count(
        text=text,
        style_pt=style_pt,
        width_pt=width_pt,
    )
    return round(
        (line_height_pt * max(1, line_count))
        + float(layout_pt.get("paragraph_spacing_before") or 0.0)
        + float(layout_pt.get("paragraph_spacing_after") or 0.0),
        3,
    )


def _measure_preview_paragraph_layout(
    *,
    text: str,
    paragraph: ParagraphIR | None,
    fallback_font_size_pt: float,
    render_options: TemplateRenderOptions,
    fallback_width_pt: float | None,
    margin_left_pt: float,
    margin_right_pt: float,
    text_indent_pt: float,
    marker: str | None = None,
) -> dict[str, Any]:
    if paragraph is None:
        estimated_line_count = _estimate_text_line_count(
            text=text,
            font_size_pt=fallback_font_size_pt,
            width_pt=fallback_width_pt,
            margin_left_pt=margin_left_pt,
            margin_right_pt=margin_right_pt,
            text_indent_pt=text_indent_pt,
            marker=marker,
        )
        return {
            "layout_backend": "preview_estimate",
            "estimated_line_count": estimated_line_count,
            "diagnostics_hwpunit": {
                "source": "preview_estimate",
                "line_count": estimated_line_count,
            },
        }

    if render_options.layout_backend == "rhwp_layer":
        estimated_line_count = _estimate_text_line_count(
            text=text,
            font_size_pt=fallback_font_size_pt,
            width_pt=fallback_width_pt,
            margin_left_pt=margin_left_pt,
            margin_right_pt=margin_right_pt,
            text_indent_pt=text_indent_pt,
            marker=marker,
        )
        return {
            "layout_backend": "rhwp_layer",
            "estimated_line_count": estimated_line_count,
            "diagnostics_hwpunit": {
                "source": "rhwp_layer_pending_layer_attachment",
                "line_count": estimated_line_count,
            },
        }

    measurement = get_layout_backend(render_options.layout_backend).measure_paragraph(
        text=text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
    )
    return {
        "layout_backend": measurement.backend,
        "estimated_line_count": measurement.predicted_line_count,
        "diagnostics_hwpunit": {
            "source": measurement.backend,
            "line_count": measurement.predicted_line_count,
            "predicted_width_hwpunit": measurement.predicted_width_hwpunit,
            "line_starts": measurement.line_start_indices,
            "line_widths_hwpunit": measurement.line_widths_hwpunit,
            "first_line_width_hwpunit": measurement.first_line_width_hwpunit,
            "hanging_line_width_hwpunit": measurement.hanging_line_width_hwpunit,
        },
    }


def _table_split_row_heights_pt(block: PreviewBlock) -> list[float]:
    if block.table is None:
        return []
    raw_heights = [_row_estimated_height_pt(row) for row in block.table.rows]
    raw_total = sum(raw_heights)
    margin_top = float(block.layout_pt.get("margin_top") or 0.0)
    margin_bottom = float(block.layout_pt.get("margin_bottom") or 0.0)
    target_height = block.layout_pt.get("height") or block.layout_pt.get("estimated_height")
    if not isinstance(target_height, int | float) or target_height <= 0 or raw_total <= 0:
        return raw_heights
    target_rows_height = max(1.0, float(target_height) - margin_top - margin_bottom)
    if raw_total <= target_rows_height:
        return raw_heights
    if block.role == "template_table" and block.layout_pt.get("treat_as_char") is False:
        return raw_heights
    if raw_total > target_rows_height * 1.5:
        return [_content_estimated_row_height_pt(row) for row in block.table.rows]
    scale = target_rows_height / raw_total
    return [round(max(18.0, height * scale), 3) for height in raw_heights]


def _content_estimated_row_height_pt(row: PreviewTableRow) -> float:
    heights: list[float] = []
    for cell in row.cells:
        font_size = float(cell.style_pt.get("font_size") or 10.0)
        line_height = float(cell.style_pt.get("line_height") or font_size * 1.45)
        width = float(cell.layout_pt.get("width") or 120.0)
        padding_top = float(cell.layout_pt.get("padding_top") or 0.0)
        padding_bottom = float(cell.layout_pt.get("padding_bottom") or 0.0)
        usable_width = max(24.0, width - 10.0)
        chars_per_line = max(4, int(usable_width / max(4.5, font_size * 0.78)))
        lines = 0
        for segment in cell.text.splitlines() or [cell.text]:
            segment_length = max(1, len(segment.strip()))
            lines += max(1, (segment_length + chars_per_line - 1) // chars_per_line)
        heights.append(line_height * max(1, lines) + padding_top + padding_bottom)
    return round(max(22.0, *heights), 3)


def _rows_with_split_heights(
    rows: list[PreviewTableRow],
    heights: list[float],
) -> list[PreviewTableRow]:
    adjusted_rows: list[PreviewTableRow] = []
    for row, height in zip(rows, heights, strict=False):
        adjusted = row.model_copy(deep=True)
        for cell in adjusted.cells:
            cell.layout_pt["height"] = round(height, 3)
        adjusted_rows.append(adjusted)
    return adjusted_rows


def _table_block_with_split_heights(
    block: PreviewBlock,
    heights: list[float],
) -> PreviewBlock:
    if block.table is None or not heights:
        return block
    adjusted = block.model_copy(deep=True)
    if adjusted.table is None:
        return adjusted
    adjusted.table.rows = _rows_with_split_heights(adjusted.table.rows, heights)
    margin_top = float(adjusted.layout_pt.get("margin_top") or 0.0)
    margin_bottom = float(adjusted.layout_pt.get("margin_bottom") or 0.0)
    adjusted.layout_pt["estimated_height"] = round(sum(heights) + margin_top + margin_bottom, 3)
    return adjusted


def _table_has_visible_or_bound_content(block: PreviewBlock) -> bool:
    if block.table is None:
        return False
    return any(
        bool(cell.text.strip() or cell.json_path or _cell_has_inline_image(cell))
        for row in block.table.rows
        for cell in row.cells
    )


def _table_has_bound_content(block: PreviewBlock) -> bool:
    if block.table is None:
        return False
    return any(bool(cell.json_path) for row in block.table.rows for cell in row.cells)


def _first_table_id(template_style: dict[str, Any]) -> str | None:
    table_ids = list(template_style.get("tables", {}).keys())
    return str(table_ids[0]) if table_ids else None


def _markdown_table_width_pt(template_style: dict[str, Any]) -> float:
    table_id = _first_table_id(template_style)
    table_meta = template_style.get("tables", {}).get(table_id or "", {})
    return hwpunit_to_pt(table_meta.get("width_hwpunit")) or 455.0


def _markdown_table_source_layout_pt(template_style: dict[str, Any]) -> dict[str, Any]:
    table_id = _first_table_id(template_style)
    table_meta = template_style.get("tables", {}).get(table_id or "", {})
    if not table_meta:
        return {}
    return _table_layout_pt(table_meta)


def _repeat_markdown_table_width_pt(
    *,
    template_style: dict[str, Any],
    markdown_style: dict[str, Any],
    anchor_block: PreviewBlock | None,
    width_mode: str,
) -> float:
    prototype_width = _markdown_table_width_pt(markdown_style)
    if width_mode != "previous_bullet_indent" or anchor_block is None:
        return prototype_width
    page_width = _page_body_width_pt(template_style)
    anchor_start = _repeat_markdown_table_anchor_offset_pt(anchor_block)
    if page_width <= 0 or anchor_start <= 0 or anchor_start >= page_width:
        return prototype_width
    return max(page_width - anchor_start, 1.0)


def _repeat_markdown_table_anchor_offset_pt(anchor_block: PreviewBlock) -> float:
    margin_left = float(anchor_block.layout_pt.get("margin_left") or 0.0)
    if not anchor_block.marker:
        return margin_left
    font_size = float(anchor_block.style_pt.get("font_size") or 11.0)
    marker_width = max(5.0, font_size * 0.45)
    marker_gap = 7.0
    return round(margin_left + marker_width + marker_gap, 3)


def _page_body_width_pt(template_style: dict[str, Any]) -> float:
    page = template_style.get("page", _default_page_metrics())
    margin = page.get("margin_hwpunit", {})
    width_hwpunit = page.get("width_hwpunit")
    if not isinstance(width_hwpunit, int | float):
        return 0.0
    body_width_hwpunit = (
        width_hwpunit
        - int(margin.get("left") or 0)
        - int(margin.get("right") or 0)
        - int(margin.get("gutter") or 0)
    )
    return hwpunit_to_pt(max(body_width_hwpunit, 0)) or 0.0


def _markdown_column_widths(raw_rows: list[list[str]], table_width_pt: float) -> list[float]:
    col_count = max((len(row) for row in raw_rows), default=1)
    weights: list[float] = []
    for col_index in range(col_count):
        longest = 1
        for row in raw_rows:
            if col_index >= len(row):
                continue
            clean_text, _ = _clean_markdown_cell_text(row[col_index])
            segments = [segment.strip() for segment in clean_text.splitlines()] or [clean_text]
            longest = max(longest, *(len(segment) for segment in segments if segment))
        weights.append(max(6.0, min(float(longest), 28.0)))
    total_weight = sum(weights) or 1.0
    min_width = 54.0 if col_count >= 4 else 72.0
    widths = [max(min_width, table_width_pt * weight / total_weight) for weight in weights]
    overflow = sum(widths) - table_width_pt
    if overflow > 0:
        flexible = [index for index, width in enumerate(widths) if width > min_width]
        while overflow > 0.001 and flexible:
            share = overflow / len(flexible)
            next_flexible = []
            for index in flexible:
                reduction = min(share, widths[index] - min_width)
                widths[index] -= reduction
                overflow -= reduction
                if widths[index] > min_width + 0.001:
                    next_flexible.append(index)
            flexible = next_flexible
    return [round(width, 3) for width in widths]


def _markdown_row_height_pt(
    raw_cells: list[str],
    column_widths: list[float],
    *,
    row_index: int,
    row_count: int,
    template_style: dict[str, Any],
    table_id: str | None,
    cell_metas: list[list[dict[str, Any]]] | None = None,
) -> float:
    max_height = 0.0
    for col_index, raw_text in enumerate(raw_cells):
        width = column_widths[col_index] if col_index < len(column_widths) else 90.0
        clean_text, has_bold = _clean_markdown_cell_text(raw_text)
        cell_meta = _markdown_cell_meta_for_position(
            template_style=template_style,
            table_id=table_id,
            row_index=row_index,
            row_count=row_count,
            col_index=col_index,
            col_count=len(raw_cells),
            cell_metas=cell_metas,
        )
        style_pt = _markdown_cell_style_pt(
            template_style=template_style,
            cell_meta=cell_meta,
            row_index=row_index,
            has_bold=has_bold,
        )
        font_size_pt = float(style_pt.get("font_size") or 12.0)
        line_height_pt = float(style_pt.get("line_height") or font_size_pt * 1.45)
        padding_left_pt = _hwpunit_attr_to_pt(cell_meta.get("padding_left_hwpunit"))
        padding_right_pt = _hwpunit_attr_to_pt(cell_meta.get("padding_right_hwpunit"))
        padding_top_pt = _hwpunit_attr_to_pt(cell_meta.get("padding_top_hwpunit"))
        padding_bottom_pt = _hwpunit_attr_to_pt(cell_meta.get("padding_bottom_hwpunit"))
        line_count = _estimate_table_text_line_count(
            text=clean_text,
            style_pt=style_pt,
            width_pt=max(24.0, width - padding_left_pt - padding_right_pt),
        )
        max_height = max(
            max_height,
            (line_height_pt * max(1, line_count)) + padding_top_pt + padding_bottom_pt,
        )
    return round(max_height, 3)


def _estimate_table_text_line_count(
    *,
    text: str,
    style_pt: dict[str, Any],
    width_pt: float | None,
) -> int:
    usable_width_hwpunit = int(round(max(24.0, float(width_pt or 0.0)) * 100))
    if usable_width_hwpunit <= 0:
        return 1
    profile = _style_profile_from_preview_style(style_pt)
    return (
        sum(
            len(
                _wrap_table_line_for_width(
                    text=segment,
                    style_profile=profile,
                    usable_width_hwpunit=usable_width_hwpunit,
                )
            )
            for segment in str(text).split("\n")
        )
        or 1
    )


def _wrap_table_line_for_width(
    *,
    text: str,
    style_profile: StyleProfile,
    usable_width_hwpunit: int,
) -> list[str]:
    if not text.strip():
        return [""]
    lines: list[str] = []
    current = ""
    cursor = 0
    while cursor < len(text):
        if text.startswith("**", cursor):
            current += "**"
            cursor += 2
            continue
        char = text[cursor]
        candidate = f"{current}{char}"
        candidate_width_hwpunit = calculate_text_width(
            _strip_markdown_bold(candidate),
            style_profile.font,
            style_profile.size_pt,
            style_profile.spacing,
            ratio=style_profile.ratio,
        )
        if _strip_markdown_bold(current).strip() and candidate_width_hwpunit > usable_width_hwpunit:
            wrapped_line, carry = _split_line_at_last_space(current)
            if wrapped_line:
                lines.append(wrapped_line)
                current = f"{carry}{char}".lstrip() if carry else ("" if char.isspace() else char)
            else:
                lines.append(current.rstrip())
                current = "" if char.isspace() else char
        else:
            current = candidate
        cursor += 1
    lines.append(current.rstrip())
    return lines


def _style_profile_from_preview_style(style_pt: dict[str, Any]) -> StyleProfile:
    font_size_pt = float(style_pt.get("font_size") or 11.0)
    return StyleProfile(
        font=_preview_style_font_face(style_pt),
        size_pt=font_size_pt,
        spacing=int(style_pt.get("letter_spacing_source") or style_pt.get("spacing") or 0),
        ratio=int(style_pt.get("ratio_percent") or style_pt.get("ratio") or 100),
    )


def _preview_style_font_face(style_pt: dict[str, Any]) -> str:
    font_face = str(style_pt.get("font_face") or "").strip()
    if font_face:
        return font_face
    font_family = str(style_pt.get("font_family") or "").strip()
    if not font_family:
        return "맑은 고딕"
    first_family = font_family.split(",", 1)[0].strip()
    return first_family.strip("\"'") or "맑은 고딕"


def _strip_markdown_bold(value: str) -> str:
    return value.replace("**", "")


def _split_line_at_last_space(text: str) -> tuple[str | None, str]:
    stripped_text = _strip_markdown_bold(text)
    if not stripped_text.strip():
        return None, ""
    last_space_index = max((match.start() for match in re.finditer(r"\s+", text)), default=-1)
    if last_space_index <= 0:
        return None, text
    head = text[:last_space_index].rstrip()
    tail = text[last_space_index:].lstrip()
    if not _strip_markdown_bold(head).strip() or not _strip_markdown_bold(tail).strip():
        return None, text
    return head, tail


def _hwpunit_attr_to_pt(value: Any) -> float:
    converted = hwpunit_to_pt(value)
    return float(converted) if isinstance(converted, int | float) else 0.0


def _markdown_row_cell_size_height_pt(
    *,
    cell_metas: list[list[dict[str, Any]]] | None,
    row_index: int,
) -> float | None:
    if not isinstance(cell_metas, list) or row_index >= len(cell_metas):
        return None
    heights = [
        hwpunit_to_pt(cell_meta.get("height_hwpunit"))
        for cell_meta in cell_metas[row_index]
        if isinstance(cell_meta, dict)
    ]
    resolved = [height for height in heights if isinstance(height, int | float) and height > 0]
    if not resolved:
        return None
    return round(max(float(height) for height in resolved), 3)


def _markdown_cell_meta_for_position(
    *,
    template_style: dict[str, Any],
    table_id: str | None,
    row_index: int,
    row_count: int,
    col_index: int,
    col_count: int,
    cell_metas: list[list[dict[str, Any]]] | None,
) -> dict[str, Any]:
    if (
        isinstance(cell_metas, list)
        and row_index < len(cell_metas)
        and isinstance(cell_metas[row_index], list)
        and col_index < len(cell_metas[row_index])
        and isinstance(cell_metas[row_index][col_index], dict)
    ):
        return cell_metas[row_index][col_index]
    return _markdown_cell_meta(
        template_style=template_style,
        table_id=table_id,
        row_index=row_index,
        row_count=row_count,
        col_index=col_index,
        col_count=col_count,
    )


def _markdown_cell_style_pt(
    *,
    template_style: dict[str, Any],
    cell_meta: dict[str, Any],
    row_index: int,
    has_bold: bool,
) -> dict[str, Any]:
    extracted_styles = template_style.get("markdown_cell_styles", {})
    extracted_style = (
        extracted_styles.get("header") if row_index == 0 else extracted_styles.get("body")
    )
    if isinstance(extracted_style, dict) and extracted_style:
        font_size_pt = float(extracted_style.get("font_size") or 12.0)
        spacing = int(extracted_style.get("letter_spacing_source") or 0)
        para_pr_id_ref = extracted_style.get("para_pr_id_ref") or cell_meta.get("para_pr_id_ref")
        para_metrics = template_style.get("para", {}).get(str(para_pr_id_ref or ""), {})
        return {
            "font_size": font_size_pt,
            "line_height": _paragraph_line_height_pt(
                font_size_pt=font_size_pt,
                para_metrics=para_metrics,
            ),
            "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
            "letter_spacing_source": spacing,
            "spacing": spacing,
            "font_family": extracted_style.get("font_family") or _css_font_family("맑은 고딕"),
            "font_face": extracted_style.get("font_face") or "맑은 고딕",
            "color": extracted_style.get("color") or "#000000",
            "bold": bool(extracted_style.get("bold")) or has_bold or row_index == 0,
            "italic": bool(extracted_style.get("italic")),
            "ratio_percent": int(extracted_style.get("ratio_percent") or 100),
            "ratio": int(extracted_style.get("ratio_percent") or 100),
        }
    char_style = template_style.get("char", {}).get(str(cell_meta.get("char_pr_id_ref") or ""), {})
    fallback_font_size_pt = 13.0 if row_index == 0 else 12.0
    font_size_pt = float(char_style.get("font_size_pt") or fallback_font_size_pt)
    para_metrics = template_style.get("para", {}).get(
        str(cell_meta.get("para_pr_id_ref") or ""), {}
    )
    line_height_pt = _paragraph_line_height_pt(
        font_size_pt=font_size_pt,
        para_metrics=para_metrics,
    )
    spacing = int(char_style.get("spacing") or 0)
    ratio = int(char_style.get("ratio") or 100)
    return {
        "font_size": font_size_pt,
        "line_height": line_height_pt,
        "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
        "letter_spacing_source": spacing,
        "spacing": spacing,
        "font_family": _css_font_family(str(char_style.get("font_face") or "맑은 고딕")),
        "font_face": str(char_style.get("font_face") or "맑은 고딕"),
        "color": char_style.get("text_color") or "#000000",
        "bold": bool(char_style.get("bold")) or has_bold or row_index == 0,
        "italic": bool(char_style.get("italic")),
        "ratio_percent": ratio,
        "ratio": ratio,
    }


def _markdown_cell_meta(
    *,
    template_style: dict[str, Any],
    table_id: str | None,
    row_index: int,
    row_count: int,
    col_index: int,
    col_count: int,
) -> dict[str, Any]:
    cells = template_style.get("cells", {})
    row_candidates = [
        row
        for candidate_table_id, row, _ in cells.keys()
        if candidate_table_id == str(table_id or "")
    ]
    col_candidates = [
        col
        for candidate_table_id, _, col in cells.keys()
        if candidate_table_id == str(table_id or "")
    ]
    max_row = max(row_candidates, default=0)
    max_col = max(col_candidates, default=0)
    if row_count <= max_row + 1:
        source_row = row_index
    elif row_index == 0:
        source_row = 0
    elif row_index == row_count - 1:
        source_row = max_row
    else:
        source_row = min(2 if max_row >= 3 else 1, max_row)
    if col_count <= max_col + 1:
        source_col = col_index
    elif col_index == 0:
        source_col = 0
    elif col_index == col_count - 1:
        source_col = max_col
    else:
        source_col = min(1, max_col)
    return cells.get((str(table_id or ""), source_row, source_col), {})


def _clean_markdown_cell_text(text: str) -> tuple[str, bool]:
    has_bold = "**" in text
    return text.replace("**", "").strip(), has_bold


def _cell_preserves_visible_geometry(cell: PreviewTableCell) -> bool:
    if _cell_has_inline_image(cell):
        return True
    height = cell.layout_pt.get("height")
    if isinstance(height, int | float) and height > 0:
        return True
    width = cell.layout_pt.get("width")
    if isinstance(width, int | float) and width > 0:
        return True
    border = cell.border or {}
    for side in ("top", "right", "bottom", "left"):
        side_style = border.get(side, {})
        if side_style.get("style") != "none" and float(side_style.get("width") or 0) > 0:
            return True
    return bool(border.get("background_color"))


def _load_template_style_resources(template_dir: Path) -> dict[str, Any]:
    template_path = template_dir / "template_raw.hwpx"
    if not template_path.exists():
        return {
            "page": _load_extracted_page_metrics(template_dir) or _default_page_metrics(),
            "tables": {},
            "cells": {},
            "borders": {},
            "para": {},
            "para_align": {},
            "char": {},
        }
    with ZipFile(template_path) as archive:
        header_root = etree.fromstring(archive.read("Contents/header.xml"))
        section_roots = [
            etree.fromstring(archive.read(name))
            for name in sorted(
                item
                for item in archive.namelist()
                if item.startswith("Contents/section") and item.endswith(".xml")
            )
        ]
    resources = {
        "page": (
            _extract_page_metrics(section_roots[0]) if section_roots else _default_page_metrics()
        ),
        "tables": {},
        "cells": {},
        "borders": _extract_border_fills(header_root),
        "para": _extract_para_metrics(header_root),
        "para_align": {},
        "char": _extract_char_metrics(header_root),
    }
    resources["para_align"] = {
        para_id: metrics.get("align", "left") for para_id, metrics in resources["para"].items()
    }
    for section_root in section_roots:
        _extract_table_metrics(section_root, resources)
    return resources


def _load_extracted_page_metrics(template_dir: Path) -> dict[str, Any] | None:
    style_path = template_dir / "style_profile.json"
    if not style_path.exists():
        return None
    try:
        profile = json.loads(style_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    page_layout = profile.get("page_layout")
    if not isinstance(page_layout, dict):
        return None
    margin_hwpunit = page_layout.get("margin_hwpunit")
    if not isinstance(margin_hwpunit, dict):
        margin_hwpunit = {}
    return {
        "width_hwpunit": page_layout.get("paper_width_hwpunit") or 0,
        "height_hwpunit": page_layout.get("paper_height_hwpunit") or 0,
        "landscape": page_layout.get("landscape"),
        "gutter_type": page_layout.get("gutter_type"),
        "margin_hwpunit": {
            "left": margin_hwpunit.get("left") or 0,
            "right": margin_hwpunit.get("right") or 0,
            "top": margin_hwpunit.get("top") or 0,
            "bottom": margin_hwpunit.get("bottom") or 0,
            "header": margin_hwpunit.get("header") or 0,
            "footer": margin_hwpunit.get("footer") or 0,
            "gutter": margin_hwpunit.get("gutter") or 0,
        },
    }


def _load_embedded_image_data_urls(archive: ZipFile) -> dict[str, dict[str, str]]:
    try:
        content_root = etree.fromstring(archive.read("Contents/content.hpf"))
    except Exception:
        return {}
    namespace = {"opf": "http://www.idpf.org/2007/opf/"}
    images: dict[str, dict[str, str]] = {}
    for item in content_root.xpath(".//opf:item", namespaces=namespace):
        item_id = str(item.get("id") or "")
        href = str(item.get("href") or "")
        media_type = _normalize_image_media_type(str(item.get("media-type") or ""))
        if not item_id or not href or not media_type.startswith("image/"):
            continue
        try:
            raw = archive.read(href)
        except Exception:
            continue
        encoded = base64.b64encode(raw).decode("ascii")
        images[item_id] = {
            "src": f"data:{media_type};base64,{encoded}",
            "media_type": media_type,
            "href": href,
        }
    return images


def _normalize_image_media_type(value: str) -> str:
    normalized = value.strip().lower()
    if normalized in {"image/jpg", "image/pjpeg"}:
        return "image/jpeg"
    if normalized.startswith("image/"):
        return normalized
    return "image/png"


def _load_hwpx_style_resources(hwpx_path: Path) -> dict[str, Any] | None:
    if not hwpx_path.exists():
        return None
    try:
        with ZipFile(hwpx_path) as archive:
            header_root = etree.fromstring(archive.read("Contents/header.xml"))
            section_roots = [
                etree.fromstring(archive.read(name))
                for name in sorted(
                    item
                    for item in archive.namelist()
                    if item.startswith("Contents/section") and item.endswith(".xml")
                )
            ]
    except Exception:
        return None
    resources = {
        "page": (
            _extract_page_metrics(section_roots[0]) if section_roots else _default_page_metrics()
        ),
        "tables": {},
        "cells": {},
        "borders": _extract_border_fills(header_root),
        "para": _extract_para_metrics(header_root),
        "para_align": {},
        "char": _extract_char_metrics(header_root),
    }
    resources["para_align"] = {
        para_id: metrics.get("align", "left") for para_id, metrics in resources["para"].items()
    }
    for section_root in section_roots:
        _extract_table_metrics(section_root, resources)
    return resources


def _load_markdown_table_style_resources(template_dir: Path | None = None) -> dict[str, Any] | None:
    if template_dir is not None:
        packaged_style = _load_extracted_markdown_table_style_resources(template_dir)
        if packaged_style is not None:
            return packaged_style
    try:
        with default_table_style_path() as style_path:
            return _load_hwpx_style_resources(style_path)
    except Exception:
        return None


def _load_extracted_markdown_table_style_resources(template_dir: Path) -> dict[str, Any] | None:
    manifest_path = template_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    configured_source = manifest.get("default_table_style_source")
    if not isinstance(configured_source, str) or not configured_source:
        return None
    table_source = (template_dir / configured_source).resolve()
    table_package_dir = table_source.parent
    style_resources = _load_hwpx_style_resources(table_source)
    if style_resources is None:
        return None
    style_resources["markdown_cell_styles"] = _load_markdown_cell_styles_from_package(
        table_package_dir
    )
    style_resources["style_source"] = configured_source
    return style_resources


def _markdown_preview_style_resources(
    *,
    assembled_style: dict[str, Any],
    markdown_table_style: dict[str, Any] | None,
) -> dict[str, Any]:
    if not markdown_table_style:
        return assembled_style
    merged = dict(assembled_style)
    if "markdown_cell_styles" in markdown_table_style:
        merged["markdown_cell_styles"] = markdown_table_style["markdown_cell_styles"]
    if "style_source" in markdown_table_style:
        merged["style_source"] = markdown_table_style["style_source"]
    return merged


def _load_markdown_cell_styles_from_package(table_package_dir: Path) -> dict[str, dict[str, Any]]:
    style_index = _load_style_index(table_package_dir)
    return {
        "header": _markdown_style_from_extracted_field(style_index.get("표_헤더셀", {})),
        "body": _markdown_style_from_extracted_field(style_index.get("표_본문셀", {})),
    }


def _markdown_style_from_extracted_field(field: dict[str, Any]) -> dict[str, Any]:
    occurrence = _first_occurrence(field)
    resolved_style = occurrence.get("resolved_style", {}) if occurrence else {}
    font_size_pt = _first_number(
        field.get("font_size_pt"),
        float(resolved_style.get("font_size_pt") or 12.0),
    )
    spacing = _first_number(field.get("spacing"), float(resolved_style.get("spacing") or 0))
    ratio = _first_number(field.get("ratio"), float(resolved_style.get("ratio") or 100))
    font_face = (
        resolved_style.get("font_face") or (field.get("font_faces") or [None])[0] or "맑은 고딕"
    )
    return {
        "font_size": float(font_size_pt or 12.0),
        "font_family": _css_font_family(str(font_face)),
        "letter_spacing_source": int(spacing or 0),
        "ratio_percent": int(ratio or 100),
        "bold": bool(field.get("bold") or resolved_style.get("bold")),
        "italic": bool(field.get("italic") or resolved_style.get("italic")),
        "color": resolved_style.get("text_color")
        or _first_text(field.get("text_color"))
        or "#000000",
        "char_pr_id_ref": resolved_style.get("char_pr_id_ref"),
        "para_pr_id_ref": resolved_style.get("para_pr_id_ref"),
    }


def _collect_markdown_table_layouts(
    *,
    hwpx_path: Path,
    payload: dict[str, Any],
    template_style: dict[str, Any],
) -> list[dict[str, Any]]:
    pending_headers = list(_payload_preview_table_headers(payload))
    pending_headers = [header for header in pending_headers if header]
    if not pending_headers or not hwpx_path.exists():
        return []
    try:
        with ZipFile(hwpx_path) as archive:
            section_roots = [
                etree.fromstring(archive.read(name))
                for name in sorted(
                    item
                    for item in archive.namelist()
                    if item.startswith("Contents/section") and item.endswith(".xml")
                )
            ]
    except Exception:
        return []

    layouts: list[dict[str, Any]] = []
    next_header_index = 0
    for section_root in section_roots:
        for table in section_root.xpath(".//*[local-name()='tbl']"):
            if next_header_index >= len(pending_headers):
                return layouts
            first_row_cells = table.xpath("./*[local-name()='tr'][1]/*[local-name()='tc']")
            header_cells = [
                _normalize_table_cell_text(_cell_text(cell)) for cell in first_row_cells
            ]
            if header_cells != pending_headers[next_header_index]:
                continue
            table_size = _first_child(table, "sz")
            width_hwpunit = _int_attr(table_size, "width")
            width_pt = hwpunit_to_pt(width_hwpunit)
            column_widths_hwpunit: list[int] = []
            column_widths_pt: list[float] = []
            cell_metas: list[list[dict[str, Any]]] = []
            cell_aligns = _table_cell_aligns_from_xml(table, template_style)
            for row in table.xpath("./*[local-name()='tr']"):
                row_metas: list[dict[str, Any]] = []
                for cell in row.xpath("./*[local-name()='tc']"):
                    row_metas.append(
                        _table_cell_meta_from_xml(cell, table_id=str(table.get("id") or ""))
                    )
                if row_metas:
                    cell_metas.append(row_metas)
            for cell_meta in cell_metas[0] if cell_metas else []:
                cell_width_hwpunit = cell_meta.get("width_hwpunit")
                cell_width_pt = hwpunit_to_pt(cell_width_hwpunit)
                if isinstance(cell_width_hwpunit, int | float) and cell_width_pt is not None:
                    column_widths_hwpunit.append(int(cell_width_hwpunit))
                    column_widths_pt.append(cell_width_pt)
            for cell in first_row_cells[len(column_widths_pt) :]:
                cell_size = _first_child(cell, "cellSz")
                cell_width_hwpunit = _int_attr(cell_size, "width")
                cell_width_pt = hwpunit_to_pt(cell_width_hwpunit)
                if cell_width_hwpunit is not None and cell_width_pt is not None:
                    column_widths_hwpunit.append(cell_width_hwpunit)
                    column_widths_pt.append(cell_width_pt)
            if width_pt is not None:
                layouts.append(
                    {
                        "width_pt": width_pt,
                        "width_hwpunit": width_hwpunit,
                        "layout_pt": _table_layout_pt(
                            {
                                "width_hwpunit": width_hwpunit,
                                "cell_spacing_hwpunit": _int_value(table.get("cellSpacing")),
                                "out_margin": _margin_attrs(_first_child(table, "outMargin")),
                                "position": _table_position_attrs(
                                    _first_child(table, "pos"),
                                    host_para_align="left",
                                ),
                            }
                        ),
                        "column_widths_pt": column_widths_pt,
                        "column_widths_hwpunit": column_widths_hwpunit,
                        "cell_metas": cell_metas,
                        "cell_aligns": cell_aligns,
                        "style_resources": template_style,
                    }
                )
                next_header_index += 1
    return layouts


def _table_cell_aligns_from_xml(
    table: etree._Element,
    template_style: dict[str, Any],
) -> list[list[str | None]]:
    cell_aligns: list[list[str | None]] = []
    for row in table.xpath("./*[local-name()='tr']"):
        row_aligns: list[str | None] = []
        for cell in row.xpath("./*[local-name()='tc']"):
            paragraph = next(
                (
                    element
                    for element in cell.xpath(".//*[local-name()='p']")
                    if etree.QName(element).localname == "p"
                ),
                None,
            )
            row_aligns.append(
                _align_from_para_pr(paragraph.get("paraPrIDRef"), template_style)
                if paragraph is not None
                else None
            )
        if row_aligns:
            cell_aligns.append(row_aligns)
    return cell_aligns


def _payload_preview_table_headers(payload: dict[str, Any]) -> Iterator[list[str]]:
    headline_items, _path_prefix = _general_report_headline_items(payload)
    for headline_index, headline_item in enumerate(headline_items):
        if not isinstance(headline_item, dict):
            continue
        for upper_index, upper_item in enumerate(headline_item.get("상위항목목록", [])):
            if not isinstance(upper_item, dict):
                continue
            for table_entry in _repeat_table_preview_entries(
                upper_item,
                base_path=f"헤드라인목록[{headline_index}].상위항목목록[{upper_index}]",
            ):
                if table_entry["rows"]:
                    yield list(table_entry["rows"][0])
    for appendix_index, appendix_item in enumerate(payload.get("붙임목록", [])):
        if not isinstance(appendix_item, dict):
            continue
        for headline_index, headline_item in enumerate(appendix_item.get("헤드라인목록", [])):
            if not isinstance(headline_item, dict):
                continue
            for upper_index, upper_item in enumerate(headline_item.get("상위항목목록", [])):
                if not isinstance(upper_item, dict):
                    continue
                for table_entry in _repeat_table_preview_entries(
                    upper_item,
                    base_path=(
                        f"붙임목록[{appendix_index}].헤드라인목록[{headline_index}]"
                        f".상위항목목록[{upper_index}]"
                    ),
                ):
                    if table_entry["rows"]:
                        yield list(table_entry["rows"][0])


def _markdown_header_cells(markdown_table: str) -> list[str]:
    rows = _parse_markdown_table_rows(markdown_table)
    if not rows:
        return []
    return [_normalize_table_cell_text(_clean_markdown_cell_text(cell)[0]) for cell in rows[0]]


def _normalize_table_cell_text(text: str) -> str:
    return "\n".join(line.strip() for line in text.strip().splitlines())


def _collect_inline_runs_by_json_path(
    *,
    hwpx_path: Path,
    payload: dict[str, Any],
    template_style: dict[str, Any],
) -> dict[str, list[PreviewInlineRun]]:
    if not hwpx_path.exists():
        return {}
    value_matcher = _ValuePathMatcher(payload)
    collected: dict[str, list[PreviewInlineRun]] = {}
    try:
        with ZipFile(hwpx_path) as archive:
            section_names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.startswith("Contents/section") and name.endswith(".xml")
                ),
                key=_section_sort_key,
            )
            section_roots = [etree.fromstring(archive.read(name)) for name in section_names]
    except Exception:
        return {}

    for section_root in section_roots:
        for paragraph in section_root.xpath(
            ".//hp:p",
            namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
        ):
            if paragraph.xpath(
                "./hp:run/hp:tbl", namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
            ):
                continue
            text = _preview_visible_text(_paragraph_direct_text(paragraph)).strip()
            if not text:
                continue
            marker, display_text = _split_marker(text)
            matched_path = value_matcher.match(display_text if marker else text)
            if matched_path is None:
                continue
            fallback_style = _preview_style_for_paragraph(paragraph, template_style)
            runs = _paragraph_inline_runs(
                paragraph=paragraph,
                template_style=template_style,
                fallback_style_pt=fallback_style,
                strip_marker=marker,
            )
            if runs:
                collected[matched_path] = runs
    return collected


def _style_has_page_break_before(template_style: dict[str, Any]) -> bool:
    return any(
        bool(metrics.get("page_break_before"))
        for metrics in template_style.get("para", {}).values()
        if isinstance(metrics, dict)
    )


def _extract_page_metrics(section_root: etree._Element) -> dict[str, Any]:
    page_pr = next(
        (element for element in section_root.iter() if etree.QName(element).localname == "pagePr"),
        None,
    )
    if page_pr is None:
        return _default_page_metrics()
    margin = _first_child(page_pr, "margin")
    margin_values = _margin_attrs(margin)
    return {
        "width_hwpunit": _int_attr(page_pr, "width"),
        "height_hwpunit": _int_attr(page_pr, "height"),
        "landscape": page_pr.get("landscape"),
        "gutter_type": page_pr.get("gutterType"),
        "margin_hwpunit": {
            "left": margin_values.get("left") or 0,
            "right": margin_values.get("right") or 0,
            "top": margin_values.get("top") or 0,
            "bottom": margin_values.get("bottom") or 0,
            "header": _int_attr(margin, "header") or 0,
            "footer": _int_attr(margin, "footer") or 0,
            "gutter": _int_attr(margin, "gutter") or 0,
        },
    }


def _default_page_metrics() -> dict[str, Any]:
    return {
        "width_hwpunit": 59528,
        "height_hwpunit": 84186,
        "landscape": "NARROWLY",
        "gutter_type": "LEFT_ONLY",
        "margin_hwpunit": {
            "left": 5669,
            "right": 5669,
            "top": 2834,
            "bottom": 2834,
            "header": 2834,
            "footer": 2834,
            "gutter": 0,
        },
    }


def _extract_para_metrics(header_root: etree._Element) -> dict[str, dict[str, Any]]:
    metrics: dict[str, dict[str, Any]] = {}
    for element in header_root.iter():
        if etree.QName(element).localname != "paraPr" or not element.get("id"):
            continue
        align_node = next(
            (child for child in element if etree.QName(child).localname == "align"),
            None,
        )
        horizontal = align_node.get("horizontal", "LEFT") if align_node is not None else "LEFT"
        break_node = next(
            (child for child in element if etree.QName(child).localname == "breakSetting"),
            None,
        )
        border_node = next(
            (child for child in element if etree.QName(child).localname == "border"),
            None,
        )
        line_spacing_node = _para_pr_property_node(element, "lineSpacing")
        margin_node = _para_pr_property_node(element, "margin")
        line_spacing_type = line_spacing_node.get("type") if line_spacing_node is not None else None
        line_spacing_value = _int_attr(line_spacing_node, "value")
        metrics[element.get("id", "")] = {
            "align": horizontal.lower(),
            "condense": _int_value(element.get("condense")) or 0,
            "font_line_height": element.get("fontLineHeight") == "1",
            "snap_to_grid": element.get("snapToGrid") == "1",
            "page_break_before": (
                break_node.get("pageBreakBefore") == "1" if break_node is not None else False
            ),
            "line_wrap": break_node.get("lineWrap", "BREAK") if break_node is not None else "BREAK",
            "line_spacing": {
                "type": line_spacing_type,
                "value": line_spacing_value,
                "unit": line_spacing_node.get("unit") if line_spacing_node is not None else None,
            },
            "line_spacing_kind": line_spacing_type,
            "line_spacing_value": line_spacing_value,
            "margin_hwpunit": {
                "left": _margin_node_value(margin_node, "left"),
                "right": _margin_node_value(margin_node, "right"),
                "prev": _margin_node_value(margin_node, "prev"),
                "next": _margin_node_value(margin_node, "next"),
                "indent": _margin_node_value(margin_node, "intent"),
            },
            "border_offsets_hwpunit": {
                "left": _int_attr(border_node, "offsetLeft") or 0,
                "right": _int_attr(border_node, "offsetRight") or 0,
                "top": _int_attr(border_node, "offsetTop") or 0,
                "bottom": _int_attr(border_node, "offsetBottom") or 0,
            },
        }
    return metrics


def _extract_char_metrics(header_root: etree._Element) -> dict[str, dict[str, Any]]:
    font_faces_by_lang = _extract_font_faces_by_lang(header_root)
    metrics: dict[str, dict[str, Any]] = {}
    for element in header_root.iter():
        if etree.QName(element).localname != "charPr" or not element.get("id"):
            continue
        font_faces = _resolve_font_faces_from_ref(
            _first_child(element, "fontRef"),
            font_faces_by_lang,
        )
        metrics[element.get("id", "")] = {
            "font_face": font_faces[0] if font_faces else None,
            "font_faces": font_faces,
            "font_size_pt": hwpunit_to_pt(_int_value(element.get("height"))),
            "text_color": _css_color(element.get("textColor")),
            "spacing": _style_map_value(_first_child(element, "spacing")),
            "ratio": _style_map_value(_first_child(element, "ratio")),
            "bold": any(etree.QName(child).localname == "bold" for child in element),
            "italic": any(etree.QName(child).localname == "italic" for child in element),
        }
    return metrics


def _extract_font_faces_by_lang(header_root: etree._Element) -> dict[str, dict[str, str]]:
    font_faces: dict[str, dict[str, str]] = {}
    for element in header_root.iter():
        if etree.QName(element).localname != "fontface":
            continue
        font_faces[element.get("lang", "").lower()] = {
            child.get("id", ""): child.get("face", "")
            for child in element
            if etree.QName(child).localname == "font" and child.get("id")
        }
    return font_faces


def _resolve_font_faces_from_ref(
    font_ref: etree._Element | None,
    font_faces_by_lang: dict[str, dict[str, str]],
) -> list[str]:
    if font_ref is None:
        return []
    ordered_faces: list[str] = []
    for role in ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user"):
        font_id = font_ref.get(role)
        if not font_id:
            continue
        for language_map in font_faces_by_lang.values():
            face = language_map.get(font_id)
            if face and face not in ordered_faces:
                ordered_faces.append(face)
                break
    return ordered_faces


def _style_map_value(style_node: etree._Element | None) -> int | None:
    if style_node is None:
        return None
    for key in ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user"):
        value = _int_value(style_node.get(key))
        if value is not None:
            return value
    return None


def _extract_border_fills(header_root: etree._Element) -> dict[str, dict[str, Any]]:
    borders: dict[str, dict[str, Any]] = {}
    for element in header_root.iter():
        if etree.QName(element).localname != "borderFill" or not element.get("id"):
            continue
        borders[element.get("id", "")] = {
            "background_color": _fill_color(element),
            "left": _border_side(element, "leftBorder"),
            "right": _border_side(element, "rightBorder"),
            "top": _border_side(element, "topBorder"),
            "bottom": _border_side(element, "bottomBorder"),
        }
    return borders


def _extract_table_metrics(section_root: etree._Element, resources: dict[str, Any]) -> None:
    for table in section_root.xpath(".//*[local-name()='tbl']"):
        table_id = table.get("id", "")
        table_size = _first_child(table, "sz")
        position = _first_child(table, "pos")
        in_margin = _first_child(table, "inMargin")
        out_margin = _first_child(table, "outMargin")
        host_paragraph = _first_ancestor(table, "p")
        host_para_pr_id_ref = (
            host_paragraph.get("paraPrIDRef") if host_paragraph is not None else None
        )
        host_para_align = resources.get("para_align", {}).get(str(host_para_pr_id_ref), "left")
        resources["tables"][table_id] = {
            "width_hwpunit": _int_attr(table_size, "width"),
            "height_hwpunit": _int_attr(table_size, "height"),
            "border_fill_id_ref": table.get("borderFillIDRef"),
            "cell_spacing_hwpunit": _int_value(table.get("cellSpacing")),
            "text_wrap": table.get("textWrap"),
            "text_flow": table.get("textFlow"),
            "in_margin": _margin_attrs(in_margin),
            "out_margin": _margin_attrs(out_margin),
            "position": _table_position_attrs(position, host_para_align=host_para_align),
            "host_para_pr_id_ref": host_para_pr_id_ref,
            "host_para_align": host_para_align,
        }
        for cell in table.xpath("./*[local-name()='tr']/*[local-name()='tc']"):
            addr = _first_child(cell, "cellAddr")
            row = _int_attr(addr, "rowAddr") or 0
            col = _int_attr(addr, "colAddr") or 0
            resources["cells"][(table_id, row, col)] = _table_cell_meta_from_xml(
                cell,
                table_id=table_id,
            )


def _table_cell_meta_from_xml(cell: etree._Element, *, table_id: str) -> dict[str, Any]:
    addr = _first_child(cell, "cellAddr")
    size = _first_child(cell, "cellSz")
    margin = _first_child(cell, "cellMargin")
    sub_list = _first_child(cell, "subList")
    first_paragraph = _first_cell_paragraph(cell)
    first_run = (
        first_paragraph.xpath("./*[local-name()='run'][1]") if first_paragraph is not None else []
    )
    margin_values = _margin_attrs(margin)
    return {
        "table_id": table_id,
        "row": _int_attr(addr, "rowAddr") or 0,
        "col": _int_attr(addr, "colAddr") or 0,
        "width_hwpunit": _int_attr(size, "width"),
        "height_hwpunit": _int_attr(size, "height"),
        "padding_left_hwpunit": margin_values.get("left"),
        "padding_right_hwpunit": margin_values.get("right"),
        "padding_top_hwpunit": margin_values.get("top"),
        "padding_bottom_hwpunit": margin_values.get("bottom"),
        "vertical_align": _vertical_align(sub_list),
        "border_fill_id_ref": cell.get("borderFillIDRef"),
        "para_pr_id_ref": (
            first_paragraph.get("paraPrIDRef") if first_paragraph is not None else None
        ),
        "char_pr_id_ref": first_run[0].get("charPrIDRef") if first_run else None,
    }


def _border_css(template_style: dict[str, Any], border_fill_id_ref: str | None) -> dict[str, Any]:
    border_fill = template_style.get("borders", {}).get(str(border_fill_id_ref or ""), {})
    return {
        "background_color": border_fill.get("background_color"),
        "left": border_fill.get("left", _empty_border_side()),
        "right": border_fill.get("right", _empty_border_side()),
        "top": border_fill.get("top", _empty_border_side()),
        "bottom": border_fill.get("bottom", _empty_border_side()),
    }


def _border_side(element: etree._Element, local_name: str) -> dict[str, Any]:
    side = _first_child(element, local_name)
    if side is None or side.get("type") == "NONE":
        return _empty_border_side()
    border_type = side.get("type", "SOLID")
    return {
        "style": _css_border_style(border_type),
        "width": _measurement_to_pt(side.get("width")),
        "color": side.get("color", "#000000"),
        "hwp_type": border_type,
    }


def _empty_border_side() -> dict[str, Any]:
    return {"style": "none", "width": 0.0, "color": "transparent", "hwp_type": "NONE"}


def _css_border_style(border_type: str) -> str:
    normalized = border_type.upper()
    if normalized in {"SOLID", "THICK", "SLIM_THICK", "THICK_SLIM"}:
        return "solid"
    if normalized in {"DASH", "DASH_DOT", "DASH_DOT_DOT", "LONG_DASH"}:
        return "dashed"
    if normalized in {"DOT"}:
        return "dotted"
    if normalized in {"DOUBLE", "DOUBLE_SLIM", "SLIM_THICK_SLIM"}:
        return "double"
    return "solid"


def _fill_color(element: etree._Element) -> str | None:
    for child in element.iter():
        if etree.QName(child).localname == "winBrush":
            color = child.get("faceColor")
            if color and color.lower() != "none":
                return color
    return None


def _css_color(value: str | None) -> str | None:
    if not value or value.lower() == "none":
        return None
    return value


def _char_style_for_paragraph(
    paragraph: etree._Element | None,
    template_style: dict[str, Any],
) -> dict[str, Any]:
    return _char_style_for_id(_first_run_char_pr_id(paragraph), template_style)


def _preview_style_for_paragraph(
    paragraph: etree._Element,
    template_style: dict[str, Any],
) -> dict[str, Any]:
    char_style = _char_style_for_paragraph(paragraph, template_style)
    font_size_pt = float(char_style.get("font_size_pt") or 11.0)
    spacing = int(char_style.get("spacing") if char_style.get("spacing") is not None else 0)
    return {
        "font_size": font_size_pt,
        "line_height": _paragraph_line_height_pt(
            font_size_pt=font_size_pt,
            para_metrics=template_style.get("para", {}).get(str(paragraph.get("paraPrIDRef")), {}),
        ),
        "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
        "font_family": _css_font_family(str(char_style.get("font_face") or "맑은 고딕")),
        "color": char_style.get("text_color") or "#000000",
        "bold": bool(char_style.get("bold")),
        "italic": bool(char_style.get("italic")),
        "ratio_percent": char_style.get("ratio"),
    }


def _char_style_for_table(
    table: etree._Element,
    template_style: dict[str, Any],
) -> dict[str, Any]:
    parent = table.getparent()
    char_pr_id_ref = parent.get("charPrIDRef") if parent is not None else None
    return _char_style_for_id(char_pr_id_ref, template_style)


def _char_style_for_id(
    char_pr_id_ref: str | None,
    template_style: dict[str, Any],
) -> dict[str, Any]:
    if not char_pr_id_ref:
        return {}
    return template_style.get("char", {}).get(str(char_pr_id_ref), {})


def _first_run_char_pr_id(paragraph: etree._Element | None) -> str | None:
    if paragraph is None:
        return None
    for text_node in paragraph.xpath(
        "./hp:run//hp:t",
        namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
    ):
        if _has_ancestor_between(text_node, paragraph, "tbl"):
            continue
        if not "".join(text_node.itertext()).strip():
            continue
        char_pr_id_ref = _nearest_ancestor_run_char_pr_id(text_node)
        if char_pr_id_ref:
            return char_pr_id_ref
    return None


def _nearest_ancestor_run_char_pr_id(element: etree._Element) -> str | None:
    for ancestor in element.iterancestors():
        if etree.QName(ancestor).localname == "run":
            return ancestor.get("charPrIDRef")
    return None


def _measurement_to_pt(value: str | None) -> float:
    if not value:
        return 0.0
    stripped = value.strip()
    try:
        number = float(stripped.split()[0])
    except (ValueError, IndexError):
        return 0.0
    if "mm" in stripped:
        return round(number * 72.0 / 25.4, 3)
    return number


def _table_id_for_key(style_index: dict[str, dict[str, Any]], key: str) -> str | None:
    occurrence = _first_occurrence(style_index.get(key, {}))
    if not occurrence:
        return None
    table_context = occurrence.get("table_context", {})
    table_id = table_context.get("table_id")
    return str(table_id) if table_id is not None else None


def _table_context_for_key(style_index: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
    occurrence = _first_occurrence(style_index.get(key, {}))
    if not occurrence:
        return {}
    table_context = occurrence.get("table_context", {})
    return table_context if isinstance(table_context, dict) else {}


def _table_meta_with_context(
    table_meta: dict[str, Any],
    table_context: dict[str, Any],
) -> dict[str, Any]:
    if not table_context:
        return table_meta
    merged = dict(table_meta)
    position = dict(merged.get("position", {}))
    for key in (
        "treat_as_char",
        "affect_lspacing",
        "flow_with_text",
        "allow_overlap",
        "hold_anchor_and_so",
        "vert_rel_to",
        "horz_rel_to",
        "vert_align",
        "horz_align",
        "effective_align",
        "vert_offset_hwpunit",
        "horz_offset_hwpunit",
    ):
        if key in table_context and table_context[key] is not None:
            position[key] = table_context[key]
    if position:
        merged["position"] = position
    for key in ("text_wrap", "text_flow", "host_para_pr_id_ref", "host_para_align"):
        if key in table_context and table_context[key] is not None:
            merged[key] = table_context[key]
    return merged


def _first_occurrence(field: dict[str, Any]) -> dict[str, Any]:
    occurrences = field.get("occurrences")
    if isinstance(occurrences, list) and occurrences:
        return occurrences[0]
    return {}


def _font_family_for_key(style_index: dict[str, dict[str, Any]], key: str) -> str:
    occurrence = _first_occurrence(style_index.get(key, {}))
    resolved_style = occurrence.get("resolved_style", {}) if occurrence else {}
    font_face = resolved_style.get("font_face")
    if font_face:
        return _css_font_family(str(font_face))
    font_faces = style_index.get(key, {}).get("font_faces") or []
    if font_faces:
        return _css_font_family(str(font_faces[0]))
    return "Apple SD Gothic Neo, Malgun Gothic, sans-serif"


FONT_FAMILY_ALIASES: dict[str, tuple[str, ...]] = {
    "문체부 바탕체": (
        "문체부 바탕체",
        "KoPub World Batang",
        "KoPub Batang",
        "MBatang",
        "바탕",
        "Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "AppleMyungjo",
        "serif",
    ),
    "MBatang": (
        "문체부 바탕체",
        "KoPub World Batang",
        "KoPub Batang",
        "MBatang",
        "바탕",
        "Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "AppleMyungjo",
        "serif",
    ),
    "함초롬바탕": (
        "함초롬바탕",
        "HCR Batang",
        "KoPub Batang",
        "Noto Serif KR",
        "AppleMyungjo",
        "serif",
    ),
    "한양신명조": (
        "한양신명조",
        "문체부 바탕체",
        "MBatang",
        "KoPub Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "serif",
    ),
    "휴먼명조": (
        "휴먼명조",
        "문체부 바탕체",
        "MBatang",
        "KoPub Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "serif",
    ),
    "명조": (
        "명조",
        "바탕",
        "KoPub Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "serif",
    ),
    "바탕": (
        "바탕",
        "Batang",
        "KoPub Batang",
        "함초롬바탕",
        "HCR Batang",
        "Noto Serif KR",
        "serif",
    ),
    "맑은 고딕": (
        "Nanum Gothic Local",
        "맑은 고딕",
        "Malgun Gothic",
        "Noto Sans KR Local",
        "Pretendard",
        "Apple SD Gothic Neo",
        "Noto Sans KR",
        "sans-serif",
    ),
    "한양중고딕": (
        "HY중고딕",
        "HYGothic-Medium",
        "한양중고딕",
        "중고딕",
        "함초롬돋움",
        "HCR Dotum",
        "Nanum Gothic Local",
        "맑은 고딕",
        "Noto Sans KR Local",
        "Pretendard",
        "sans-serif",
    ),
    "중고딕": (
        "HY중고딕",
        "HYGothic-Medium",
        "중고딕",
        "한양중고딕",
        "함초롬돋움",
        "HCR Dotum",
        "Nanum Gothic Local",
        "맑은 고딕",
        "Noto Sans KR Local",
        "Pretendard",
        "sans-serif",
    ),
    "함초롬돋움": (
        "함초롬돋움",
        "HCR Dotum",
        "Nanum Gothic Local",
        "맑은 고딕",
        "Noto Sans KR Local",
        "Pretendard",
        "sans-serif",
    ),
    "휴먼고딕": (
        "휴먼고딕",
        "함초롬돋움",
        "HCR Dotum",
        "Nanum Gothic Local",
        "맑은 고딕",
        "Noto Sans KR Local",
        "Pretendard",
        "sans-serif",
    ),
    "돋움체": (
        "돋움체",
        "DotumChe",
        "돋움",
        "Dotum",
        "함초롬돋움",
        "HCR Dotum",
        "Pretendard",
        "Noto Sans KR Local",
        "sans-serif",
    ),
    "HCI Hollyhock": (
        "HCI Hollyhock",
        "HY헤드라인M",
        "헤드라인A",
        "HeadlineA",
        "함초롬돋움",
        "HCR Dotum",
        "sans-serif",
    ),
    "Times New Roman": (
        "Times New Roman",
        "Times",
        "KoPub Batang",
        "serif",
    ),
}


def _preview_font_mapping() -> dict[str, str]:
    return {
        source_font: _css_font_family(source_font)
        for source_font in (
            "HY헤드라인M",
            "헤드라인A",
            "문체부 바탕체",
            "맑은 고딕",
            "한양중고딕",
            "중고딕",
            "HY중고딕",
            "함초롬돋움",
            "함초롬바탕",
        )
    }


def _css_font_family(font_face: str) -> str:
    if _is_headline_source_font(font_face):
        return (
            '"HY헤드라인M", "헤드라인A", "HeadlineA", "S-Core Dream", '
            '"Apple SD Gothic Neo", "Malgun Gothic", sans-serif'
        )
    if "sans-serif" in font_face:
        return font_face
    aliases = FONT_FAMILY_ALIASES.get(font_face)
    if aliases:
        return _format_font_family_chain(aliases)
    return _format_font_family_chain(
        (font_face, "Apple SD Gothic Neo", "Malgun Gothic", "Noto Sans KR Local", "sans-serif")
    )


def _format_font_family_chain(font_faces: tuple[str, ...]) -> str:
    css_faces = [
        item if item in {"serif", "sans-serif", "monospace"} else _quote_font_family(item)
        for item in font_faces
    ]
    return ", ".join(css_faces)


def _quote_font_family(font_face: str) -> str:
    escaped = font_face.replace('"', '\\"')
    return f'"{escaped}"'


def _is_headline_source_font(font_face: str) -> bool:
    return any(
        source_font in font_face for source_font in ("HY헤드라인M", "헤드라인A", "S-Core Dream")
    )


def _text_color_for_key(style_index: dict[str, dict[str, Any]], key: str) -> str:
    colors = style_index.get(key, {}).get("text_color") or []
    return str(colors[0]) if colors else "#000000"


def _align_from_para_pr(para_pr_id_ref: Any, template_style: dict[str, Any]) -> str:
    align = template_style.get("para_align", {}).get(str(para_pr_id_ref), "left")
    if align == "right":
        return "right"
    if align == "center":
        return "center"
    if align == "justify":
        return "justify"
    return "left"


def _table_layout_pt(table_meta: dict[str, Any]) -> dict[str, Any]:
    out_margin = table_meta.get("out_margin", {})
    position = table_meta.get("position", {})
    table_align = _table_alignment(table_meta)
    horz_offset_pt = hwpunit_to_pt(position.get("horz_offset_hwpunit")) or 0.0
    vert_offset_pt = hwpunit_to_pt(position.get("vert_offset_hwpunit")) or 0.0
    return {
        "width": hwpunit_to_pt(table_meta.get("width_hwpunit")),
        "height": hwpunit_to_pt(table_meta.get("height_hwpunit")),
        "margin_left": (hwpunit_to_pt(out_margin.get("left")) or 0.0) + horz_offset_pt,
        "margin_right": hwpunit_to_pt(out_margin.get("right")) or 0.0,
        "margin_top": (hwpunit_to_pt(out_margin.get("top")) or 0.0) + vert_offset_pt,
        "margin_bottom": hwpunit_to_pt(out_margin.get("bottom")) or 0.0,
        "cell_spacing": hwpunit_to_pt(table_meta.get("cell_spacing_hwpunit")) or 0.0,
        "table_align": table_align,
        "treat_as_char": bool(position.get("treat_as_char")),
        "horz_align": position.get("horz_align", "left"),
        "horz_rel_to": position.get("horz_rel_to"),
        "vert_align": position.get("vert_align"),
        "flow_with_text": bool(position.get("flow_with_text")),
    }


def _table_diagnostics(table_meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "width_hwpunit": table_meta.get("width_hwpunit"),
        "height_hwpunit": table_meta.get("height_hwpunit"),
        "border_fill_id_ref": table_meta.get("border_fill_id_ref"),
        "text_wrap": table_meta.get("text_wrap"),
        "text_flow": table_meta.get("text_flow"),
        "host_para_pr_id_ref": table_meta.get("host_para_pr_id_ref"),
        "host_para_align": table_meta.get("host_para_align"),
        "position": table_meta.get("position", {}),
    }


def _table_position_attrs(
    position: etree._Element | None,
    *,
    host_para_align: str,
) -> dict[str, Any]:
    if position is None:
        return {
            "treat_as_char": False,
            "horz_align": "left",
            "effective_align": _normalize_align(host_para_align),
        }
    treat_as_char = position.get("treatAsChar") == "1"
    horz_align = _normalize_align(position.get("horzAlign"))
    paragraph_align = _normalize_align(host_para_align)
    effective_align = horz_align if horz_align in {"center", "right"} else paragraph_align
    return {
        "treat_as_char": treat_as_char,
        "affect_lspacing": position.get("affectLSpacing") == "1",
        "flow_with_text": position.get("flowWithText") == "1",
        "allow_overlap": position.get("allowOverlap") == "1",
        "hold_anchor_and_so": position.get("holdAnchorAndSO") == "1",
        "vert_rel_to": position.get("vertRelTo"),
        "horz_rel_to": position.get("horzRelTo"),
        "vert_align": str(position.get("vertAlign") or "TOP").lower(),
        "horz_align": horz_align,
        "effective_align": effective_align if treat_as_char else horz_align,
        "vert_offset_hwpunit": _int_attr(position, "vertOffset") or 0,
        "horz_offset_hwpunit": _int_attr(position, "horzOffset") or 0,
    }


def _table_alignment(table_meta: dict[str, Any]) -> str:
    position = table_meta.get("position", {})
    align = _normalize_align(position.get("effective_align") or position.get("horz_align"))
    if align in {"center", "right"}:
        return align
    return "left"


def _normalize_align(value: Any) -> str:
    normalized = str(value or "left").lower()
    if normalized in {"center", "right", "justify"}:
        return normalized
    return "left"


def _dominant_border_color(rows: list[PreviewTableRow]) -> str:
    for row in rows:
        for cell in row.cells:
            for side in ("top", "right", "bottom", "left"):
                color = cell.border.get(side, {}).get("color")
                if color and color != "transparent":
                    return color
    return "#000000"


def _first_child(element: etree._Element, local_name: str) -> etree._Element | None:
    return next((child for child in element if etree.QName(child).localname == local_name), None)


def _para_pr_property_node(para_pr: etree._Element, local_name: str) -> etree._Element | None:
    for switch_node in para_pr:
        if etree.QName(switch_node).localname != "switch":
            continue
        fallback = None
        for branch in switch_node:
            candidate = _first_child(branch, local_name)
            if candidate is None:
                continue
            if fallback is None:
                fallback = candidate
            required_namespace = branch.get(
                "{http://www.hancom.co.kr/hwpml/2011/paragraph}required-namespace"
            ) or branch.get("required-namespace")
            if (
                etree.QName(branch).localname == "case"
                and required_namespace == "http://www.hancom.co.kr/hwpml/2016/HwpUnitChar"
            ):
                return candidate
        if fallback is not None:
            return fallback
    return _first_child(para_pr, local_name)


def _margin_node_value(margin_node: etree._Element | None, key: str) -> int:
    direct_value = _int_attr(margin_node, key)
    if direct_value is not None:
        return direct_value
    if margin_node is None:
        return 0
    for child in margin_node:
        if etree.QName(child).localname != key:
            continue
        child_value = _int_attr(child, "value")
        return child_value if child_value is not None else 0
    return 0


def _first_ancestor(element: etree._Element, local_name: str) -> etree._Element | None:
    return next(
        (
            ancestor
            for ancestor in element.iterancestors()
            if etree.QName(ancestor).localname == local_name
        ),
        None,
    )


def _int_attr(element: etree._Element | None, attr: str) -> int | None:
    if element is None:
        return None
    return _int_value(element.get(attr))


def _int_value(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _margin_attrs(element: etree._Element | None) -> dict[str, int | None]:
    return {
        "left": _int_attr(element, "left"),
        "right": _int_attr(element, "right"),
        "top": _int_attr(element, "top"),
        "bottom": _int_attr(element, "bottom"),
    }


def _vertical_align(element: etree._Element | None) -> str:
    value = element.get("vertAlign", "CENTER") if element is not None else "CENTER"
    if value == "BOTTOM":
        return "bottom"
    if value == "TOP":
        return "top"
    return "middle"


def _paragraph_line_height_pt(*, font_size_pt: float, para_metrics: dict[str, Any]) -> float:
    line_spacing = para_metrics.get("line_spacing", {})
    value = line_spacing.get("value") if isinstance(line_spacing, dict) else None
    spacing_type = (
        str(line_spacing.get("type") or "").lower() if isinstance(line_spacing, dict) else ""
    )
    if isinstance(value, int | float) and value > 0:
        if spacing_type in {"percent", "ratio"} or value <= 300:
            return round(font_size_pt * float(value) / 100.0, 3)
        return hwpunit_to_pt(int(value)) or round(font_size_pt * 1.45, 3)
    return round(font_size_pt * 1.45, 3)


def _line_height_pt(
    font_size_pt: float,
    paragraph: ParagraphIR | None,
    template_style: dict[str, Any],
) -> float:
    if paragraph is None:
        return round(font_size_pt * 1.62, 3)
    para_metrics = template_style.get("para", {})
    for run in paragraph.runs:
        if run.char_pr_id_ref:
            # HWP line height data is not fully encoded in the extracted template yet.
            # Keep this deterministic and expose the source as a preview estimate.
            break
    return round(font_size_pt * (1.5 if para_metrics else 1.62), 3)


def _estimate_text_line_count(
    *,
    text: str,
    font_size_pt: float,
    width_pt: float | None,
    margin_left_pt: float,
    margin_right_pt: float = 0.0,
    text_indent_pt: float = 0.0,
    marker: str | None = None,
) -> int:
    base_width = width_pt or 481.89
    usable_width = max(
        24.0,
        base_width - max(0.0, margin_left_pt) - max(0.0, margin_right_pt),
    )
    if text_indent_pt > 0:
        usable_width = max(24.0, usable_width - text_indent_pt)
    if marker:
        usable_width = max(24.0, usable_width - font_size_pt * 1.8)
    average_char_width = max(4.0, font_size_pt * 0.78)
    chars_per_line = max(1, int(usable_width / average_char_width))
    normalized_length = max(1, len(text.replace("\n", "")))
    explicit_lines = max(1, text.count("\n") + 1)
    predicted_lines = (normalized_length + chars_per_line - 1) // chars_per_line
    return max(explicit_lines, predicted_lines)


def _table_height_pt(table_meta: dict[str, Any], rows: list[PreviewTableRow]) -> float:
    height = hwpunit_to_pt(table_meta.get("height_hwpunit"))
    if height:
        out_margin = table_meta.get("out_margin", {})
        return (
            height
            + (hwpunit_to_pt(out_margin.get("top")) or 0.0)
            + (hwpunit_to_pt(out_margin.get("bottom")) or 0.0)
        )
    return sum(_row_estimated_height_pt(row) for row in rows)


def _iter_scalar_paths(data: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(data, dict):
        for key, value in data.items():
            if str(key).startswith("_"):
                continue
            path = f"{prefix}.{key}" if prefix else key
            yield from _iter_scalar_paths(value, path)
        return
    if isinstance(data, list):
        for index, value in enumerate(data):
            yield from _iter_scalar_paths(value, f"{prefix}[{index}]")
        return
    yield prefix, data


def _first_number(values: Any, fallback: float) -> float:
    if isinstance(values, list):
        for value in values:
            if isinstance(value, int | float):
                return float(value)
            if isinstance(value, str) and value.strip():
                try:
                    return float(value)
                except ValueError:
                    continue
        return fallback
    if isinstance(values, int | float):
        return float(values)
    if isinstance(values, str) and values.strip():
        try:
            return float(values)
        except ValueError:
            return fallback
    return fallback


def _first_text(values: Any) -> str | None:
    if isinstance(values, list) and values:
        return str(values[0])
    if isinstance(values, str):
        return values
    return None


def _role_margin_left_pt(role: str) -> float:
    return {
        "department": 0.0,
        "date": 0.0,
        "title": 0.0,
        "headline": 0.0,
        "upper_item": 13.0,
        "lower_item": 31.0,
        "upper_explanation": 31.75,
        "lower_explanation": 31.75,
        "upper_footnote": 31.75,
        "lower_footnote": 31.75,
        "paragraph": 0.0,
    }.get(role, 0.0)


def _section_sort_key(part_name: str) -> tuple[int, str]:
    stem = Path(part_name).stem
    suffix = stem.replace("section", "", 1)
    try:
        return (int(suffix), part_name)
    except ValueError:
        return (0, part_name)


def _paragraph_text_without_tables(paragraph: etree._Element) -> str:
    fragments: list[str] = []
    for text_node in paragraph.xpath(".//*[local-name()='t']"):
        if any(etree.QName(ancestor).localname == "tbl" for ancestor in text_node.iterancestors()):
            continue
        fragments.append(_text_node_content(text_node))
    return "".join(fragments)


def _paragraph_text(paragraph: etree._Element) -> str:
    text_nodes = paragraph.xpath(".//*[local-name()='t']")
    return "".join(_text_node_content(text_node) for text_node in text_nodes)


def _paragraph_direct_text(paragraph: etree._Element) -> str:
    fragments: list[str] = []
    for text_node in paragraph.xpath(
        "./hp:run//hp:t",
        namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
    ):
        if _has_ancestor_between(text_node, paragraph, "tbl"):
            continue
        fragments.append(_text_node_content(text_node))
    return "".join(fragments)


def _paragraph_has_embedded_image(paragraph: etree._Element) -> bool:
    return bool(
        paragraph.xpath(
            "./hp:run/hp:pic | ./hp:run//hp:pic",
            namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
        )
    )


def _preview_image_run_from_pic(
    *,
    pic: etree._Element,
    embedded_images: dict[str, dict[str, str]],
    style_pt: dict[str, Any],
) -> PreviewInlineRun | None:
    namespace = {
        "hp": "http://www.hancom.co.kr/hwpml/2011/paragraph",
        "hc": "http://www.hancom.co.kr/hwpml/2011/core",
    }
    binary_ids = pic.xpath("./hc:img/@binaryItemIDRef", namespaces=namespace)
    binary_id = str(binary_ids[0]) if binary_ids else ""
    image = embedded_images.get(binary_id)
    if not image:
        return None
    size = _preview_pic_size_pt(pic)
    return PreviewInlineRun(
        text="",
        kind="image",
        style_pt=style_pt,
        image={
            "src": image["src"],
            "media_type": image.get("media_type") or "image/png",
            "binary_id": binary_id,
            "alt": "문서 이미지",
            **size,
        },
    )


def _preview_pic_size_pt(pic: etree._Element) -> dict[str, float]:
    namespace = {"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
    size_element = _first_child(pic, "sz")
    if size_element is None:
        size_element = _first_child(pic, "orgSz")
    if size_element is None:
        return {}
    width_pt = hwpunit_to_pt(_int_attr(size_element, "width"))
    height_pt = hwpunit_to_pt(_int_attr(size_element, "height"))
    size: dict[str, float] = {}
    if width_pt and width_pt > 0:
        size["width_pt"] = round(width_pt, 3)
    if height_pt and height_pt > 0:
        size["height_pt"] = round(height_pt, 3)
    if size:
        return size
    dim_width = pic.xpath("./hp:imgDim/@dimwidth", namespaces=namespace)
    dim_height = pic.xpath("./hp:imgDim/@dimheight", namespaces=namespace)
    width_pt = hwpunit_to_pt(int(dim_width[0])) if dim_width else None
    height_pt = hwpunit_to_pt(int(dim_height[0])) if dim_height else None
    if width_pt and width_pt > 0:
        size["width_pt"] = round(width_pt, 3)
    if height_pt and height_pt > 0:
        size["height_pt"] = round(height_pt, 3)
    return size


def _paragraph_inline_runs(
    *,
    paragraph: etree._Element | None,
    template_style: dict[str, Any],
    fallback_style_pt: dict[str, Any],
    strip_marker: str | None = None,
    embedded_images: dict[str, dict[str, str]] | None = None,
) -> list[PreviewInlineRun]:
    if paragraph is None:
        return []
    runs: list[PreviewInlineRun] = []
    namespace = {
        "hp": "http://www.hancom.co.kr/hwpml/2011/paragraph",
        "hc": "http://www.hancom.co.kr/hwpml/2011/core",
    }
    for run in paragraph.xpath(
        "./hp:run",
        namespaces=namespace,
    ):
        char_pr_id_ref = run.get("charPrIDRef")
        style_pt = _inline_style_pt(
            char_pr_id_ref=char_pr_id_ref,
            template_style=template_style,
            fallback_style_pt=fallback_style_pt,
        )
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "t":
                text = _text_node_content(child)
                if text:
                    runs.append(PreviewInlineRun(text=text, style_pt=style_pt))
                continue
            if local_name == "pic":
                image_run = _preview_image_run_from_pic(
                    pic=child,
                    embedded_images=embedded_images or {},
                    style_pt=style_pt,
                )
                if image_run is not None:
                    runs.append(image_run)
                continue
            if local_name == "container":
                runs.extend(
                    _container_inline_runs(
                        container=child,
                        template_style=template_style,
                        embedded_images=embedded_images or {},
                        style_pt=style_pt,
                    )
                )
    return _strip_marker_from_inline_runs(runs, strip_marker)


def _container_inline_runs(
    *,
    container: etree._Element,
    template_style: dict[str, Any],
    embedded_images: dict[str, dict[str, str]],
    style_pt: dict[str, Any],
) -> list[PreviewInlineRun]:
    runs: list[PreviewInlineRun] = []
    for descendant in container.iterdescendants():
        local_name = etree.QName(descendant).localname
        if local_name == "pic":
            image_run = _preview_image_run_from_pic(
                pic=descendant,
                embedded_images=embedded_images,
                style_pt=style_pt,
            )
            if image_run is not None:
                runs.append(image_run)
            continue
        if local_name != "t":
            continue
        if _has_ancestor_between(descendant, container, "tbl"):
            continue
        text = _text_node_content(descendant)
        if text:
            runs.append(
                PreviewInlineRun(
                    text=text,
                    style_pt=_inline_style_pt(
                        char_pr_id_ref=_nearest_ancestor_run_char_pr_id(descendant),
                        template_style=template_style,
                        fallback_style_pt=style_pt,
                    ),
                )
            )
    return runs


def _has_ancestor_between(
    element: etree._Element,
    stop: etree._Element,
    local_name: str,
) -> bool:
    parent = element.getparent()
    while parent is not None and parent is not stop:
        if etree.QName(parent).localname == local_name:
            return True
        parent = parent.getparent()
    return False


def _paragraph_ir_inline_runs(
    *,
    paragraph: ParagraphIR | None,
    template_style: dict[str, Any],
    fallback_style_pt: dict[str, Any],
    strip_marker: str | None = None,
) -> list[PreviewInlineRun]:
    if paragraph is None:
        return []
    runs = [
        PreviewInlineRun(
            text=run.text,
            style_pt=_inline_style_pt(
                char_pr_id_ref=run.char_pr_id_ref,
                template_style=template_style,
                fallback_style_pt=fallback_style_pt,
            ),
        )
        for run in paragraph.runs
        if run.text
    ]
    return _strip_marker_from_inline_runs(runs, strip_marker)


def _inline_style_pt(
    *,
    char_pr_id_ref: str | None,
    template_style: dict[str, Any],
    fallback_style_pt: dict[str, Any],
) -> dict[str, Any]:
    char_style = _char_style_for_id(char_pr_id_ref, template_style)
    font_size_pt = float(
        char_style.get("font_size_pt") or fallback_style_pt.get("font_size") or 11.0
    )
    spacing = int(char_style.get("spacing") if char_style.get("spacing") is not None else 0)
    font_face = str(char_style.get("font_face") or fallback_style_pt.get("font_family") or "")
    bold = bool(char_style.get("bold")) if char_style else bool(fallback_style_pt.get("bold"))
    italic = bool(char_style.get("italic")) if char_style else bool(fallback_style_pt.get("italic"))
    return {
        **fallback_style_pt,
        "font_size": font_size_pt,
        "letter_spacing": spacing_to_letter_spacing_pt(spacing, font_size_pt),
        "font_family": _css_font_family(font_face),
        "color": char_style.get("text_color") or fallback_style_pt.get("color"),
        "bold": bold,
        "italic": italic,
        "ratio_percent": char_style.get("ratio") or fallback_style_pt.get("ratio_percent"),
    }


def _strip_marker_from_inline_runs(
    runs: list[PreviewInlineRun],
    marker: str | None,
) -> list[PreviewInlineRun]:
    if not marker or not runs:
        return runs
    combined = "".join(run.text for run in runs)
    stripped = combined.lstrip()
    if not stripped.startswith(marker):
        return runs
    prefix_length = len(combined) - len(stripped) + len(marker)
    while prefix_length < len(combined) and combined[prefix_length].isspace():
        prefix_length += 1
    return _drop_inline_run_prefix(runs, prefix_length)


def _drop_inline_run_prefix(
    runs: list[PreviewInlineRun],
    prefix_length: int,
) -> list[PreviewInlineRun]:
    remaining = prefix_length
    updated: list[PreviewInlineRun] = []
    for run in runs:
        if remaining >= len(run.text):
            remaining -= len(run.text)
            continue
        text = run.text[remaining:] if remaining else run.text
        remaining = 0
        if text:
            updated.append(PreviewInlineRun(text=text, style_pt=run.style_pt))
    return updated


def _synthetic_inline_runs_for_text(
    *,
    text: str,
    json_path: str,
    fallback_style_pt: dict[str, Any],
    render_options: TemplateRenderOptions,
) -> list[PreviewInlineRun]:
    if not text:
        return []
    ranges = _parenthetical_ranges(text)
    if not ranges:
        return [PreviewInlineRun(text=text, style_pt=fallback_style_pt)]
    leading_range = ranges[0] if text[: ranges[0][0]].strip() == "" else None
    boundaries = sorted({0, len(text), *(index for item in ranges for index in (item[0], item[1]))})
    runs: list[PreviewInlineRun] = []
    for start, end in zip(boundaries, boundaries[1:], strict=False):
        segment = text[start:end]
        if not segment:
            continue
        style = dict(fallback_style_pt)
        parenthetical_range = next(
            (item for item in ranges if item[0] <= start and end <= item[1]),
            None,
        )
        if parenthetical_range is not None:
            if (
                leading_range == parenthetical_range
                and render_options.leading_parenthetical_enabled
            ):
                style["bold"] = bool(render_options.leading_parenthetical_bold) or bool(
                    style.get("bold")
                )
                color = (
                    "#000000"
                    if "리스트항목" in json_path
                    else render_options.leading_parenthetical_text_color
                )
                if color:
                    style["color"] = color
            elif (
                parenthetical_range != leading_range
                and render_options.shrink_parenthetical_text
                and not _is_weekday_date_parenthetical_range(text, parenthetical_range)
            ):
                style["font_size"] = max(
                    float(style.get("font_size") or 11.0)
                    - float(render_options.parenthetical_font_delta_pt),
                    1.0,
                )
        runs.append(PreviewInlineRun(text=segment, style_pt=style))
    return _merge_inline_runs(runs)


def _parenthetical_ranges(text: str) -> list[tuple[int, int]]:
    stack: list[int] = []
    ranges: list[tuple[int, int]] = []
    for index, character in enumerate(text):
        if character == "(":
            stack.append(index)
        elif character == ")" and stack:
            ranges.append((stack.pop(), index + 1))
    return sorted(ranges)


def _is_weekday_date_parenthetical_range(text: str, range_: tuple[int, int]) -> bool:
    start, end = range_
    if re.fullmatch(r"\([월화수목금토일]\)", text[start:end]) is None:
        return False
    before = text[:start]
    return (
        re.search(
            r"(?:\d{2}|\d{4})\s*[./년-]\s*\d{1,2}\s*(?:[./월-]\s*)\d{1,2}\s*\.?\s*$",
            before,
        )
        is not None
    )


def _merge_inline_runs(runs: list[PreviewInlineRun]) -> list[PreviewInlineRun]:
    merged: list[PreviewInlineRun] = []
    for run in runs:
        if merged and merged[-1].style_pt == run.style_pt:
            merged[-1] = PreviewInlineRun(
                text=merged[-1].text + run.text,
                style_pt=merged[-1].style_pt,
            )
        else:
            merged.append(run)
    return merged


def _cell_text(cell: etree._Element) -> str:
    paragraphs = []
    for paragraph in _cell_direct_paragraphs(cell):
        text = _paragraph_direct_text(paragraph).strip()
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs)


def _first_cell_paragraph(cell: etree._Element) -> etree._Element | None:
    paragraphs = _cell_direct_paragraphs(cell)
    return paragraphs[0] if paragraphs else None


def _cell_direct_paragraphs(cell: etree._Element) -> list[etree._Element]:
    return cell.xpath(
        "./hp:subList/hp:p",
        namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
    )


def _cell_direct_nested_tables(cell: etree._Element) -> list[etree._Element]:
    return cell.xpath(
        "./hp:subList/hp:p/hp:run/hp:tbl",
        namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
    )


def _paragraph_direct_nested_tables(paragraph: etree._Element) -> list[etree._Element]:
    return paragraph.xpath(
        "./hp:run/hp:tbl",
        namespaces={"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"},
    )


def _split_marker(text: str) -> tuple[str | None, str]:
    stripped = text.lstrip()
    footnote_match = re.match(r"^(?P<marker>(?:\*+|\d+\)))\s+", stripped)
    if footnote_match is not None:
        marker = footnote_match.group("marker")
        return marker, stripped[footnote_match.end() :].lstrip()
    for marker in ("□", "◦", "○", "●", "※", "*", "▸", "▷", "▶", "-", "–", "—"):
        if stripped.startswith(marker):
            return marker, stripped[len(marker) :].lstrip()
    return None, text


def _preview_visible_text(text: str) -> str:
    visible_lines = []
    for line in text.splitlines() or [text]:
        stripped = line.strip()
        if not stripped:
            continue
        if _is_template_control_text(stripped):
            continue
        visible_lines.append(line)
    return "\n".join(visible_lines)


def _is_template_control_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if "{{" in stripped and "}}" in stripped:
        return True
    if stripped.startswith("[[") and stripped.endswith("]]"):
        return True
    return False


def _cell_has_inline_image(cell: PreviewTableCell) -> bool:
    for run in cell.inline_runs:
        if run.kind == "image" and run.image:
            return True
    for paragraph in cell.paragraphs:
        if any(run.kind == "image" and run.image for run in paragraph.inline_runs):
            return True
    return False


def _infer_preview_role(*, text: str, json_path: str | None) -> str:
    path = str(json_path or "")
    if path.endswith(".상위_각주") or ".상위_각주[" in path:
        return "upper_footnote"
    if path.endswith(".하위_각주") or ".하위_각주[" in path:
        return "lower_footnote"
    if path.endswith(".상위_부가설명") or ".상위_부가설명[" in path:
        return "upper_explanation"
    if path.endswith(".하위_부가설명") or ".하위_부가설명[" in path:
        return "lower_explanation"
    marker, _ = _split_marker(text)
    if marker == "□":
        return "headline"
    if marker in {"◦", "○", "●"}:
        return "upper_item"
    if marker in {"-", "–", "—", "▸", "▷", "▶", "※"}:
        return "lower_item"
    if json_path in {"부서명", "작성일자"}:
        return "paragraph_meta"
    if _looks_like_heading(text):
        return "headline"
    return "paragraph"


def _looks_like_heading(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith(("□", "■", "Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ", "Ⅴ")):
        return True
    return len(stripped) <= 32 and stripped.endswith(("개요", "현황", "계획", "분석", "결과"))


class _ParagraphMatcher:
    def __init__(self, paragraphs: list[ParagraphIR]) -> None:
        self._remaining = [paragraph for paragraph in paragraphs if paragraph.text.strip()]

    def match(self, text: str) -> ParagraphIR | None:
        normalized_text = _normalize_match_text(text)
        best_index = None
        best_score = 0
        for index, paragraph in enumerate(self._remaining):
            paragraph_text = _normalize_match_text(paragraph.text)
            if not paragraph_text:
                continue
            score = 0
            if normalized_text == paragraph_text:
                score = len(normalized_text) + 1000
            elif normalized_text in paragraph_text or paragraph_text in normalized_text:
                score = min(len(normalized_text), len(paragraph_text))
            if score > best_score:
                best_index = index
                best_score = score
        if best_index is None:
            return None
        return self._remaining.pop(best_index)


def _normalize_match_text(text: str) -> str:
    return "".join(text.split())


_MARKDOWN_STYLE_MARKER_RE = re.compile(r"(\*\*|__|`)")
_LEADING_PREVIEW_BULLET_RE = re.compile(r"^[\s\u00a0]*(?:[-–—•●○◦▪▫▸▶▷>]\s*)+")
_TYPOGRAPHIC_PUNCTUATION_TRANSLATION = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‛": "'",
        "′": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "″": '"',
    }
)


def _normalize_value_match_text(text: str) -> str:
    normalized = str(text).translate(_TYPOGRAPHIC_PUNCTUATION_TRANSLATION)
    normalized = normalize_dates_in_text(normalized)
    normalized = _MARKDOWN_STYLE_MARKER_RE.sub("", normalized)
    normalized = _LEADING_PREVIEW_BULLET_RE.sub("", normalized)
    return _normalize_match_text(normalized)


class _ValuePathMatcher:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._entries = [
            {"path": path, "text": value, "used": False}
            for path, value in _iter_scalar_paths(payload)
            if isinstance(value, str) and value and not _is_markdown_table_json_path(path)
        ]
        self._table_entries = [
            {"path": path, "matrix": matrix, "used": False}
            for path, matrix in _iter_table_payload_matrices(payload)
            if matrix
        ]

    def match(self, text: str) -> str | None:
        normalized_text = _normalize_value_match_text(text)
        if not normalized_text:
            return None
        best_index = None
        best_score = 0
        for index, entry in enumerate(self._entries):
            if entry["used"]:
                continue
            value_text = _normalize_value_match_text(str(entry["text"]))
            if not value_text:
                continue
            score = 0
            if normalized_text == value_text:
                score = len(value_text) + 1000
            elif value_text in normalized_text:
                if len(value_text) < 4:
                    continue
                score = len(value_text)
            elif normalized_text in value_text and len(normalized_text) >= 4:
                score = len(normalized_text)
            if score > best_score:
                best_index = index
                best_score = score
        if best_index is None:
            return None
        self._entries[best_index]["used"] = True
        return str(self._entries[best_index]["path"])

    def match_table(self, rows: list[list[str]]) -> str | None:
        matrix = [[_normalize_value_match_text(cell) for cell in row] for row in rows]
        if not matrix:
            return None
        for entry in self._table_entries:
            if entry["used"]:
                continue
            if entry["matrix"] == matrix:
                entry["used"] = True
                return str(entry["path"])
        return None


def _iter_table_payload_matrices(
    node: Any, prefix: str = ""
) -> Iterator[tuple[str, list[list[str]]]]:
    if isinstance(node, dict):
        if prefix and isinstance(node.get("rows"), list):
            matrix = _table_payload_matrix(node)
            if matrix:
                yield prefix, matrix
        for key, value in node.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from _iter_table_payload_matrices(value, child_prefix)
        return
    if isinstance(node, list):
        for index, value in enumerate(node):
            yield from _iter_table_payload_matrices(value, f"{prefix}[{index}]")
        return
    if isinstance(node, str) and _is_markdown_table_json_path(prefix):
        matrix = _markdown_table_payload_matrix(node)
        if matrix:
            yield prefix, matrix


def _markdown_table_payload_matrix(markdown_table: str) -> list[list[str]]:
    return [
        [_normalize_value_match_text(cell) for cell in row]
        for row in _parse_markdown_table_rows(markdown_table)
    ]


def _is_markdown_table_json_path(json_path: str | None) -> bool:
    return bool(
        json_path
        and re.search(
            r"(?:^|\.)(?:_markdown_tables|markdown_tables)\[\d+\]$",
            json_path,
        )
    )
