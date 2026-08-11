"""In-memory rhwp render context for one assembled HWPX render pass."""

from __future__ import annotations

import hashlib
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from hwp_fit_mcp.rhwp_layer.sidecar import (
    RhwpParagraphMeasurement,
    RhwpRenderDocumentResponse,
    RhwpTextRunMeasurement,
    _px_to_hwpunit,
    measure_paragraph_layout,
    measure_text_run,
    render_document,
)

_CellContextKey = tuple[int, tuple[tuple[int, int, int, int], ...]]


@dataclass(slots=True)
class _TextRunOverlay:
    page_index: int | None
    section_index: int | None
    paragraph_index: int | None
    line_index: int
    text: str
    text_range_utf16: list[int]
    bbox: dict[str, float]
    line_bbox: dict[str, float]
    positions: list[float]
    cell_context: _CellContextKey | None = None


@dataclass(slots=True)
class RhwpRenderContext:
    source_path: Path
    source_digest: str
    render: RhwpRenderDocumentResponse
    text_runs: list[_TextRunOverlay]
    diagnostics: dict[str, Any] = field(default_factory=dict)
    _measure_text_run_cache: dict[tuple[str, int, int], RhwpTextRunMeasurement] = field(
        default_factory=dict
    )
    _measure_paragraph_cache: dict[str, RhwpParagraphMeasurement] = field(default_factory=dict)

    def measure_paragraph(self, target: dict[str, Any]) -> RhwpParagraphMeasurement:
        key = _target_key(target)
        if key in self._measure_paragraph_cache:
            self.diagnostics["cache_hit_count"] = self.diagnostics.get("cache_hit_count", 0) + 1
            return self._measure_paragraph_cache[key]
        started = time.perf_counter()
        text_run_measurement = _measure_paragraph_from_text_run_group(
            self.text_runs,
            target,
            started_at=started,
        )
        if text_run_measurement is not None:
            self._measure_paragraph_cache[key] = text_run_measurement
            return text_run_measurement

        lines = [
            line
            for page in self.render.pages
            for line in page.line_overlays
            if _line_matches_target(line, target)
        ]
        if lines:
            line_widths_px = [_bbox_width_px(line.bbox) for line in lines]
            measurement = RhwpParagraphMeasurement(
                backend="rhwp_layer",
                status="ok",
                target=_normalize_target(target),
                line_count=len(lines),
                line_starts_utf16=[
                    line.text_range_utf16[0]
                    for line in lines
                    if len(line.text_range_utf16) == 2
                ],
                line_ranges_utf16=[
                    line.text_range_utf16
                    for line in lines
                    if len(line.text_range_utf16) == 2
                ],
                line_widths_px=line_widths_px,
                line_widths_hwpunit=[_px_to_hwpunit(width) for width in line_widths_px],
                line_content_starts_hwpunit=None,
                line_bboxes_px=[line.bbox for line in lines],
                page_index=lines[0].page_index,
                column_index=None,
                timing_ms=round((time.perf_counter() - started) * 1000.0, 3),
                diagnostics={
                    "source": "render_context",
                    "measurement_unit": "HWPUNIT",
                    "raw_unit": "px",
                },
            )
            self._measure_paragraph_cache[key] = measurement
            return measurement

        self.diagnostics["lazy_measure_count"] = self.diagnostics.get("lazy_measure_count", 0) + 1
        self.diagnostics["measure_paragraph_call_count"] = (
            self.diagnostics.get("measure_paragraph_call_count", 0) + 1
        )
        measurement = measure_paragraph_layout(source_path=self.source_path, target=target)
        self._measure_paragraph_cache[key] = measurement
        return measurement

    def measure_text_run(
        self,
        *,
        target: dict[str, Any],
        range_utf16: list[int],
    ) -> RhwpTextRunMeasurement:
        key = (_target_key(target), range_utf16[0], range_utf16[1])
        if key in self._measure_text_run_cache:
            self.diagnostics["cache_hit_count"] = self.diagnostics.get("cache_hit_count", 0) + 1
            return self._measure_text_run_cache[key]

        started = time.perf_counter()
        for runs in _text_run_groups_matching_target(self.text_runs, target):
            text = _slice_joined_text(runs, range_utf16[0], range_utf16[1])
            width_px = sum(
                _clipped_run_width_px(run, range_utf16[0], range_utf16[1])
                for run in runs
            )
            measurement = RhwpTextRunMeasurement(
                backend="rhwp_layer",
                status="ok",
                target=_normalize_target(target),
                text=text,
                range_utf16=range_utf16,
                text_run_width_px=width_px,
                text_run_width_hwpunit=_px_to_hwpunit(width_px),
                glyph_positions_px=_merge_clipped_positions(
                    runs, range_utf16[0], range_utf16[1]
                ),
                page_index=runs[0].page_index,
                line_index=runs[0].line_index,
                line_bbox_px=runs[0].line_bbox,
                run_bboxes_px=[run.bbox for run in runs],
                timing_ms=round((time.perf_counter() - started) * 1000.0, 3),
                diagnostics={
                    "source": "render_context",
                    "match_source": "text_run_group",
                    "measurement_unit": "HWPUNIT",
                    "raw_unit": "px",
                },
            )
            self._measure_text_run_cache[key] = measurement
            return measurement

        matching_lines = [
            line
            for page in self.render.pages
            for line in page.line_overlays
            if _line_matches_target(line, target)
        ]
        if matching_lines:
            section_index = matching_lines[0].section_index
            paragraph_index = matching_lines[0].paragraph_index
            cell_context = _cell_context_key(matching_lines[0].cell_context)
            target_lines = [
                line
                for line in matching_lines
                if _ranges_overlap(line.text_range_utf16, range_utf16)
            ]
            if not target_lines:
                target_lines = matching_lines
            runs = [
                run
                for run in self.text_runs
                if run.section_index == section_index
                and run.paragraph_index == paragraph_index
                and run.cell_context == cell_context
                and _ranges_overlap(run.text_range_utf16, range_utf16)
                and any(_same_bbox(run.line_bbox, line.bbox) for line in target_lines)
            ]
            runs.sort(key=lambda run: run.text_range_utf16[0] if run.text_range_utf16 else 10**9)
            if runs:
                text = _slice_joined_text(runs, range_utf16[0], range_utf16[1])
                width_px = sum(_clipped_run_width_px(run, range_utf16[0], range_utf16[1]) for run in runs)
                measurement = RhwpTextRunMeasurement(
                    backend="rhwp_layer",
                    status="ok",
                    target=_normalize_target(target),
                    text=text,
                    range_utf16=range_utf16,
                    text_run_width_px=width_px,
                    text_run_width_hwpunit=_px_to_hwpunit(width_px),
                    glyph_positions_px=_merge_clipped_positions(runs, range_utf16[0], range_utf16[1]),
                    page_index=runs[0].page_index,
                    line_index=runs[0].line_index,
                    line_bbox_px=runs[0].line_bbox,
                    run_bboxes_px=[run.bbox for run in runs],
                    timing_ms=round((time.perf_counter() - started) * 1000.0, 3),
                    diagnostics={
                        "source": "render_context",
                        "measurement_unit": "HWPUNIT",
                        "raw_unit": "px",
                    },
                )
                self._measure_text_run_cache[key] = measurement
                return measurement

        self.diagnostics["lazy_measure_count"] = self.diagnostics.get("lazy_measure_count", 0) + 1
        self.diagnostics["measure_text_run_call_count"] = (
            self.diagnostics.get("measure_text_run_call_count", 0) + 1
        )
        measurement = measure_text_run(
            source_path=self.source_path,
            target=target,
            range_utf16=range_utf16,
        )
        self._measure_text_run_cache[key] = measurement
        return measurement


DEFAULT_RENDER_CONTEXT_CACHE_TTL_SECONDS = 300.0
DEFAULT_RENDER_CONTEXT_CACHE_MAX_ENTRIES = 32
_CONTEXT_BY_KEY: OrderedDict[str, RhwpRenderContext] = OrderedDict()
_CONTEXT_LAST_USED: dict[str, float] = {}
_CONTEXT_LOCK = RLock()


def get_or_create_render_context(source_path: str | Path) -> RhwpRenderContext:
    resolved = Path(source_path).expanduser().resolve()
    digest = _source_digest(resolved)
    key = _render_context_cache_key(resolved, digest)
    now = time.monotonic()
    with _CONTEXT_LOCK:
        _prune_render_context_cache(now=now)
        existing = _CONTEXT_BY_KEY.get(key)
        if existing is not None and existing.source_digest == digest:
            existing.diagnostics["cache_hit_count"] = existing.diagnostics.get("cache_hit_count", 0) + 1
            _CONTEXT_LAST_USED[key] = now
            _CONTEXT_BY_KEY.move_to_end(key)
            return existing
    started = time.perf_counter()
    render = render_document(source_path=resolved)
    context = RhwpRenderContext(
        source_path=resolved,
        source_digest=digest,
        render=render,
        text_runs=_extract_text_runs(render),
        diagnostics={
            "rhwp_render_call_count": 1,
            "measure_text_run_call_count": 0,
            "measure_paragraph_call_count": 0,
            "cache_hit_count": 0,
            "lazy_measure_count": 0,
            "total_rhwp_ms": render.diagnostics.get("sidecar_call_ms", 0),
            "context_build_ms": round((time.perf_counter() - started) * 1000.0, 3),
        },
    )
    with _CONTEXT_LOCK:
        existing = _CONTEXT_BY_KEY.get(key)
        if existing is not None and existing.source_digest == digest:
            existing.diagnostics["cache_hit_count"] = existing.diagnostics.get("cache_hit_count", 0) + 1
            _CONTEXT_LAST_USED[key] = time.monotonic()
            _CONTEXT_BY_KEY.move_to_end(key)
            return existing
        _CONTEXT_BY_KEY[key] = context
        _CONTEXT_LAST_USED[key] = time.monotonic()
        _prune_render_context_cache(now=time.monotonic())
    return context


def clear_render_context(source_path: str | Path) -> None:
    resolved = Path(source_path).expanduser().resolve()
    with _CONTEXT_LOCK:
        stale_keys = [
            key
            for key, context in _CONTEXT_BY_KEY.items()
            if context.source_path.expanduser().resolve() == resolved
        ]
        for key in stale_keys:
            _CONTEXT_BY_KEY.pop(key, None)
            _CONTEXT_LAST_USED.pop(key, None)


def store_render_context(context: RhwpRenderContext) -> None:
    key = _render_context_cache_key(
        context.source_path.expanduser().resolve(),
        context.source_digest,
    )
    with _CONTEXT_LOCK:
        _CONTEXT_BY_KEY[key] = context
        _CONTEXT_LAST_USED[key] = time.monotonic()
        _prune_render_context_cache(now=time.monotonic())


def _prune_render_context_cache(*, now: float) -> None:
    ttl_seconds = _cache_ttl_seconds()
    if ttl_seconds > 0:
        stale_keys = [
            key
            for key, last_used in _CONTEXT_LAST_USED.items()
            if now - last_used > ttl_seconds
        ]
        for key in stale_keys:
            _CONTEXT_BY_KEY.pop(key, None)
            _CONTEXT_LAST_USED.pop(key, None)
    max_entries = _cache_max_entries()
    while len(_CONTEXT_BY_KEY) > max_entries:
        evicted_key, _context = _CONTEXT_BY_KEY.popitem(last=False)
        _CONTEXT_LAST_USED.pop(evicted_key, None)


def _render_context_cache_key(source_path: Path, digest: str) -> str:
    artifact_id = _artifact_id_for_source_path(source_path)
    return f"{artifact_id}:{digest}"


def _artifact_id_for_source_path(source_path: Path) -> str:
    parts = source_path.parts
    for marker in ("artifacts", "pending_patches"):
        if marker in parts:
            index = parts.index(marker)
            if index + 1 < len(parts):
                return parts[index + 1]
    return source_path.parent.name or source_path.stem


def _cache_ttl_seconds() -> float:
    raw = os.environ.get("HWP_PRETEXT_RHWP_CONTEXT_CACHE_TTL_SECONDS", "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_RENDER_CONTEXT_CACHE_TTL_SECONDS
    except ValueError:
        value = DEFAULT_RENDER_CONTEXT_CACHE_TTL_SECONDS
    return max(0.0, value)


def _cache_max_entries() -> int:
    raw = os.environ.get("HWP_PRETEXT_RHWP_CONTEXT_CACHE_MAX_ENTRIES", "")
    try:
        value = int(raw) if raw.strip() else DEFAULT_RENDER_CONTEXT_CACHE_MAX_ENTRIES
    except ValueError:
        value = DEFAULT_RENDER_CONTEXT_CACHE_MAX_ENTRIES
    return max(1, value)


def _cell_context_key(value: Any) -> _CellContextKey | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        return None
    parent_para_index = value.get("parent_para_index", value.get("parentParaIndex"))
    raw_path = value.get("cell_path", value.get("cellPath", value.get("path")))
    if not isinstance(parent_para_index, int) or not isinstance(raw_path, list):
        return None
    path: list[tuple[int, int, int, int]] = []
    for raw_entry in raw_path:
        if hasattr(raw_entry, "model_dump"):
            raw_entry = raw_entry.model_dump()
        if not isinstance(raw_entry, dict):
            return None
        control_index = raw_entry.get("control_index", raw_entry.get("controlIndex"))
        cell_index = raw_entry.get("cell_index", raw_entry.get("cellIndex"))
        cell_para_index = raw_entry.get("cell_para_index", raw_entry.get("cellParaIndex"))
        text_direction = raw_entry.get("text_direction", raw_entry.get("textDirection", 0))
        if not all(
            isinstance(item, int)
            for item in (control_index, cell_index, cell_para_index, text_direction)
        ):
            return None
        path.append((control_index, cell_index, cell_para_index, text_direction))
    return (parent_para_index, tuple(path))


def _extract_text_runs(render: RhwpRenderDocumentResponse) -> list[_TextRunOverlay]:
    overlays: list[_TextRunOverlay] = []
    for page in render.pages:
        _walk_layer_node(
            page.render_layer.get("root"),
            overlays=overlays,
            page_index=page.page_index,
            current_section=None,
            current_para=None,
            current_line_index_by_para={},
            current_line_bbox=None,
            char_offsets={},
        )
    return overlays


def _walk_layer_node(
    node: Any,
    *,
    overlays: list[_TextRunOverlay],
    page_index: int,
    current_section: int | None,
    current_para: int | None,
    current_line_index_by_para: dict[tuple[int, int, _CellContextKey | None, str], int],
    current_line_bbox: dict[str, float] | None,
    char_offsets: dict[tuple[int, int, _CellContextKey | None], int],
) -> None:
    if not isinstance(node, dict):
        return
    group_kind = node.get("groupKind")
    next_section = current_section
    next_para = current_para
    next_line_bbox = current_line_bbox
    if isinstance(group_kind, dict):
        if isinstance(group_kind.get("sectionIndex"), int):
            next_section = group_kind["sectionIndex"]
        if isinstance(group_kind.get("paraIndex"), int):
            next_para = group_kind["paraIndex"]
        if group_kind.get("kind") == "textLine" and isinstance(node.get("bounds"), dict):
            next_line_bbox = node["bounds"]
    if node.get("kind") == "leaf":
        for op in node.get("ops") or []:
            if isinstance(op, dict) and op.get("type") == "textRun":
                _push_text_run(
                    op,
                    overlays=overlays,
                    page_index=page_index,
                    section_index=next_section,
                    paragraph_index=next_para,
                    line_index_by_para=current_line_index_by_para,
                    line_bbox=next_line_bbox,
                    char_offsets=char_offsets,
                )
    child = node.get("child")
    if isinstance(child, dict):
        _walk_layer_node(
            child,
            overlays=overlays,
            page_index=page_index,
            current_section=next_section,
            current_para=next_para,
            current_line_index_by_para=current_line_index_by_para,
            current_line_bbox=next_line_bbox,
            char_offsets=char_offsets,
        )
    for child_node in node.get("children") or []:
        _walk_layer_node(
            child_node,
            overlays=overlays,
            page_index=page_index,
            current_section=next_section,
            current_para=next_para,
            current_line_index_by_para=current_line_index_by_para,
            current_line_bbox=next_line_bbox,
            char_offsets=char_offsets,
        )


def _push_text_run(
    op: dict[str, Any],
    *,
    overlays: list[_TextRunOverlay],
    page_index: int,
    section_index: int | None,
    paragraph_index: int | None,
    line_index_by_para: dict[tuple[int, int, _CellContextKey | None, str], int],
    line_bbox: dict[str, float] | None,
    char_offsets: dict[tuple[int, int, _CellContextKey | None], int],
) -> None:
    text = op.get("text")
    if not isinstance(text, str):
        return
    section = op.get("sectionIndex") if isinstance(op.get("sectionIndex"), int) else section_index
    paragraph = op.get("paraIndex") if isinstance(op.get("paraIndex"), int) else paragraph_index
    if section is None or paragraph is None:
        return
    cell_context = _cell_context_key(op.get("cellContext"))
    key = (section, paragraph, cell_context)
    start = (
        op.get("charStart")
        if isinstance(op.get("charStart"), int)
        else char_offsets.get(key, 0)
    )
    end = start + _utf16_len(text)
    char_offsets[key] = end
    bbox = op.get("bbox") if isinstance(op.get("bbox"), dict) else {}
    effective_line_bbox = line_bbox or bbox
    line_key = (section, paragraph, cell_context, repr(effective_line_bbox))
    if line_key not in line_index_by_para:
        line_index_by_para[line_key] = sum(
            1
            for existing_key in line_index_by_para
            if existing_key[:3] == key
        )
    overlays.append(
        _TextRunOverlay(
            page_index=page_index,
            section_index=section,
            paragraph_index=paragraph,
            line_index=line_index_by_para[line_key],
            text=text,
            text_range_utf16=[start, end],
            bbox=bbox,
            line_bbox=effective_line_bbox,
            positions=[
                float(item)
                for item in op.get("positions") or []
                if isinstance(item, int | float)
            ],
            cell_context=cell_context,
        )
    )


def _line_matches_target(line: Any, target: dict[str, Any]) -> bool:
    if (
        target.get("section_index") is not None
        and line.section_index != target.get("section_index")
    ):
        return False
    if (
        target.get("paragraph_index") is not None
        and line.paragraph_index != target.get("paragraph_index")
    ):
        return False
    if (
        target.get("paragraph_index") is not None
        and _cell_context_key(line.cell_context) is not None
    ):
        return False
    if target.get("json_path") is not None and line.json_path != target.get("json_path"):
        return False
    target_text = str(target.get("target_text") or "").strip()
    if target_text:
        line_text = str(line.text or "").strip()
        if not line_text or (line_text != target_text and line_text not in target_text):
            return False
    return True


def _measure_paragraph_from_text_run_group(
    text_runs: list[_TextRunOverlay],
    target: dict[str, Any],
    *,
    started_at: float,
) -> RhwpParagraphMeasurement | None:
    for runs in _text_run_groups_matching_target(text_runs, target):
        line_groups: dict[tuple[int | None, int, str], list[_TextRunOverlay]] = {}
        for run in runs:
            line_groups.setdefault(
                (run.page_index, run.line_index, repr(run.line_bbox)),
                [],
            ).append(run)
        if not line_groups:
            continue
        ordered_lines = []
        for key, line_runs in line_groups.items():
            line_runs.sort(
                key=lambda run: run.text_range_utf16[0] if run.text_range_utf16 else 10**9
            )
            line_bbox = line_runs[0].line_bbox
            line_width_px = sum(_bbox_width_px(run.bbox) for run in line_runs)
            line_ranges = [run.text_range_utf16 for run in line_runs if len(run.text_range_utf16) == 2]
            if not line_ranges:
                continue
            line_range = [
                min(line_range[0] for line_range in line_ranges),
                max(line_range[1] for line_range in line_ranges),
            ]
            ordered_lines.append((key, line_bbox, line_width_px, line_range))
        if not ordered_lines:
            continue
        ordered_lines.sort(
            key=lambda item: (
                item[0][0] if item[0][0] is not None else 10**9,
                float(item[1].get("y") or 0.0),
                item[0][1],
                item[3][0],
            )
        )
        line_widths_px = [line[2] for line in ordered_lines]
        return RhwpParagraphMeasurement(
            backend="rhwp_layer",
            status="ok",
            target=_normalize_target(target),
            line_count=len(ordered_lines),
            line_starts_utf16=[line[3][0] for line in ordered_lines],
            line_ranges_utf16=[line[3] for line in ordered_lines],
            line_widths_px=line_widths_px,
            line_widths_hwpunit=[_px_to_hwpunit(width) for width in line_widths_px],
            line_content_starts_hwpunit=None,
            line_bboxes_px=[line[1] for line in ordered_lines],
            page_index=ordered_lines[0][0][0],
            column_index=None,
            timing_ms=round((time.perf_counter() - started_at) * 1000.0, 3),
            diagnostics={
                "source": "render_context",
                "match_source": "text_run_group",
                "measurement_unit": "HWPUNIT",
                "raw_unit": "px",
            },
        )
    return None


def _text_run_groups_matching_target(
    text_runs: list[_TextRunOverlay],
    target: dict[str, Any],
) -> list[list[_TextRunOverlay]]:
    target_text = _normalize_match_text(str(target.get("target_text") or ""))
    if not target_text and target.get("paragraph_index") is None:
        return []

    grouped: dict[
        tuple[int | None, int | None, _CellContextKey | None],
        list[_TextRunOverlay],
    ] = {}
    for run in text_runs:
        if (
            target.get("section_index") is not None
            and run.section_index != target.get("section_index")
        ):
            continue
        if (
            target.get("paragraph_index") is not None
            and run.paragraph_index != target.get("paragraph_index")
        ):
            continue
        if target.get("paragraph_index") is not None and run.cell_context is not None:
            continue
        grouped.setdefault(
            (run.section_index, run.paragraph_index, run.cell_context), []
        ).append(run)

    groups = []
    for runs in grouped.values():
        runs.sort(key=lambda run: run.text_range_utf16[0] if run.text_range_utf16 else 10**9)
        if target_text:
            joined_text = _normalize_match_text("".join(run.text for run in runs))
            if joined_text != target_text:
                continue
        groups.append(runs)
    groups.sort(
        key=lambda runs: (
            runs[0].section_index if runs else 10**9,
            runs[0].paragraph_index if runs else 10**9,
        )
    )
    occurrence_index = target.get("occurrence_index")
    if isinstance(occurrence_index, int):
        if occurrence_index < 0 or occurrence_index >= len(groups):
            return []
        return [groups[occurrence_index]]
    return groups


def _normalize_match_text(value: str) -> str:
    return " ".join(str(value or "").split())


def _target_key(target: dict[str, Any]) -> str:
    normalized = _normalize_target(target)
    return "|".join(
        str(normalized.get(key))
        for key in ("section_index", "paragraph_index", "json_path", "target_text", "occurrence_index")
    )


def _normalize_target(target: dict[str, Any]) -> dict[str, Any]:
    return {
        "section_index": target.get("section_index"),
        "paragraph_index": target.get("paragraph_index"),
        "json_path": target.get("json_path"),
        "target_text": target.get("target_text"),
        "occurrence_index": target.get("occurrence_index"),
    }


def _ranges_overlap(left: list[int], right: list[int]) -> bool:
    return len(left) == 2 and len(right) == 2 and left[1] > right[0] and left[0] < right[1]


def _bbox_width_px(bbox: dict[str, float]) -> float:
    return float(bbox.get("width") or bbox.get("w") or 0.0)


def _same_bbox(left: dict[str, float], right: dict[str, float], *, tolerance: float = 0.01) -> bool:
    if not left or not right:
        return False
    for key in ("x", "y", "width", "height", "w", "h"):
        if key not in left and key not in right:
            continue
        if abs(float(left.get(key) or 0.0) - float(right.get(key) or 0.0)) > tolerance:
            return False
    return True


def _clipped_run_width_px(run: _TextRunOverlay, start: int, end: int) -> float:
    run_start, run_end = run.text_range_utf16
    local_start = max(start - run_start, 0)
    local_end = min(end, run_end) - run_start
    local_end = max(local_end, local_start)
    if len(run.positions) > local_end:
        return float(run.positions[local_end] - run.positions[local_start])
    total_units = max(run_end - run_start, 1)
    return _bbox_width_px(run.bbox) * ((local_end - local_start) / total_units)


def _merge_clipped_positions(runs: list[_TextRunOverlay], start: int, end: int) -> list[float]:
    positions: list[float] = []
    offset = 0.0
    for run in runs:
        run_start, run_end = run.text_range_utf16
        local_start = max(start - run_start, 0)
        local_end = min(end, run_end) - run_start
        local_end = max(local_end, local_start)
        if len(run.positions) > local_end:
            first = float(run.positions[local_start])
            for position in run.positions[local_start : local_end + 1]:
                normalized = offset + float(position) - first
                if not positions or abs(positions[-1] - normalized) >= 0.01:
                    positions.append(normalized)
            offset += float(run.positions[local_end]) - first
            continue
        if not positions:
            positions.append(offset)
        offset += _clipped_run_width_px(run, start, end)
        positions.append(offset)
    return positions


def _slice_joined_text(runs: list[_TextRunOverlay], start: int, end: int) -> str:
    text = ""
    for run in runs:
        run_start, run_end = run.text_range_utf16
        local_start = max(start - run_start, 0)
        local_end = min(end, run_end) - run_start
        if local_end <= local_start:
            continue
        text += _slice_utf16(run.text, local_start, local_end)
    return text


def _slice_utf16(text: str, start: int, end: int) -> str:
    units = text.encode("utf-16-le")
    return units[start * 2 : end * 2].decode("utf-16-le", errors="replace")


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _source_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
