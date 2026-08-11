"""Ratio search helpers for conservative line-count reduction."""

from __future__ import annotations

from hwp_fit_mcp.domain import LineCountSpacingResult, ParagraphLayout, StyleProfile, TextRun
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.layout_backends.registry import get_layout_backend

MAX_EFFECTIVE_RATIO = 100
MIN_EFFECTIVE_RATIO = 90


def find_ratio_for_target_line_count(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    target_line_count: int,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    min_ratio: int = MIN_EFFECTIVE_RATIO,
    backend: LayoutBackendName | str | None = None,
) -> LineCountSpacingResult:
    """Return the least ratio reduction that reaches *target_line_count*."""

    if target_line_count < 1:
        raise ValueError("target_line_count must be >= 1.")

    layout_backend = get_layout_backend(backend)
    current_prediction = layout_backend.measure_paragraph(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        paragraph_layout=paragraph_layout,
        runs=runs,
        ratio_override=style_profile.ratio,
    )
    current_width_hwpunit = current_prediction.predicted_width_hwpunit
    current_line_count = current_prediction.predicted_line_count
    if target_line_count >= current_line_count:
        return LineCountSpacingResult(
            current_spacing=style_profile.ratio,
            target_spacing=style_profile.ratio,
            spacing_delta=0,
            current_predicted_width_hwpunit=current_width_hwpunit,
            target_predicted_width_hwpunit=current_width_hwpunit,
            container_width_hwpunit=container_width_hwpunit,
            current_line_count=current_line_count,
            target_line_count=target_line_count,
            resulting_line_count=current_line_count,
            fits_target_line_count=True,
            reason="Current ratio already satisfies the requested predicted line count.",
        )

    best_ratio = style_profile.ratio
    best_width_hwpunit = current_width_hwpunit
    best_line_count = current_line_count
    search_start = min(style_profile.ratio, MAX_EFFECTIVE_RATIO)
    effective_min_ratio = min(min_ratio, search_start)

    for ratio in range(search_start, effective_min_ratio - 1, -1):
        prediction = layout_backend.measure_paragraph(
            text=text,
            style_profile=style_profile,
            container_width_hwpunit=container_width_hwpunit,
            paragraph_layout=paragraph_layout,
            runs=runs,
            ratio_override=ratio,
        )
        width_hwpunit = prediction.predicted_width_hwpunit
        line_count = prediction.predicted_line_count

        if line_count < best_line_count or (
            line_count == best_line_count and width_hwpunit < best_width_hwpunit
        ):
            best_ratio = ratio
            best_width_hwpunit = width_hwpunit
            best_line_count = line_count

        if line_count <= target_line_count:
            return LineCountSpacingResult(
                current_spacing=style_profile.ratio,
                target_spacing=ratio,
                spacing_delta=ratio - style_profile.ratio,
                current_predicted_width_hwpunit=current_width_hwpunit,
                target_predicted_width_hwpunit=width_hwpunit,
                container_width_hwpunit=container_width_hwpunit,
                current_line_count=current_line_count,
                target_line_count=target_line_count,
                resulting_line_count=line_count,
                fits_target_line_count=True,
                reason="Reduced ratio reaches the requested predicted line count.",
            )

    return LineCountSpacingResult(
        current_spacing=style_profile.ratio,
        target_spacing=best_ratio if best_line_count < current_line_count else None,
        spacing_delta=(
            best_ratio - style_profile.ratio if best_line_count < current_line_count else None
        ),
        current_predicted_width_hwpunit=current_width_hwpunit,
        target_predicted_width_hwpunit=(
            best_width_hwpunit if best_line_count < current_line_count else None
        ),
        container_width_hwpunit=container_width_hwpunit,
        current_line_count=current_line_count,
        target_line_count=target_line_count,
        resulting_line_count=best_line_count,
        fits_target_line_count=False,
        reason=(
            f"Even {effective_min_ratio}% ratio does not reduce the predicted line count "
            "to the requested target."
        ),
    )


def find_min_ratio_to_fit(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    min_ratio: int = MIN_EFFECTIVE_RATIO,
    backend: LayoutBackendName | str | None = None,
) -> int | None:
    """Return the least ratio reduction that makes *text* fit, if any."""

    result = find_ratio_for_target_line_count(
        text=text,
        style_profile=style_profile,
        container_width_hwpunit=container_width_hwpunit,
        target_line_count=1,
        paragraph_layout=paragraph_layout,
        runs=runs,
        min_ratio=min_ratio,
        backend=backend,
    )
    target_ratio = result.target_spacing
    if target_ratio is None:
        return None
    if target_ratio < min_ratio:
        return None
    return target_ratio
