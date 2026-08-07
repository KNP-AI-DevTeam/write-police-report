"""Spacing search helpers for line-count reduction."""

from __future__ import annotations

from hwp_fit_mcp.domain import LineCountSpacingResult, ParagraphLayout, StyleProfile, TextRun
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.layout_backends.registry import get_layout_backend

MIN_EFFECTIVE_SPACING = -100


def find_spacing_for_target_line_count(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    target_line_count: int,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    min_spacing: int = MIN_EFFECTIVE_SPACING,
    backend: LayoutBackendName | str | None = None,
) -> LineCountSpacingResult:
    """Return the least spacing adjustment that reaches *target_line_count*."""

    return get_layout_backend(backend).find_spacing_for_target_line_count(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        target_line_count=target_line_count,
        paragraph_layout=paragraph_layout,
        runs=runs,
        min_spacing=min_spacing,
    )


def find_spacing_to_reduce_line_count(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    lines_to_reduce: int = 1,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    min_spacing: int = MIN_EFFECTIVE_SPACING,
    backend: LayoutBackendName | str | None = None,
) -> LineCountSpacingResult:
    """Return the least spacing adjustment that reduces predicted line count."""

    if lines_to_reduce < 1:
        raise ValueError("lines_to_reduce must be >= 1.")

    current_prediction = get_layout_backend(backend).measure_paragraph(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        paragraph_layout=paragraph_layout,
        runs=runs,
        spacing_override=style_profile.spacing,
    )
    current_line_count = current_prediction.predicted_line_count
    target_line_count = max(1, current_line_count - lines_to_reduce)
    return find_spacing_for_target_line_count(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        target_line_count=target_line_count,
        paragraph_layout=paragraph_layout,
        runs=runs,
        min_spacing=min_spacing,
        backend=backend,
    )


def find_min_spacing_to_fit(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    min_spacing: int = -10,
    backend: LayoutBackendName | str | None = None,
) -> int | None:
    """Return the least negative spacing that makes *text* fit, if any."""

    result = find_spacing_for_target_line_count(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        target_line_count=1,
        paragraph_layout=paragraph_layout,
        runs=runs,
        min_spacing=min_spacing,
        backend=backend,
    )
    target_spacing = result.target_spacing
    if target_spacing is None:
        return None
    if target_spacing < min_spacing:
        return None
    return target_spacing
