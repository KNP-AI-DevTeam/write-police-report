"""Prototype hanging-indent predictor tuned for issue-analysis bullet prefixes."""

from __future__ import annotations

from hwp_fit_mcp.domain import StyleProfile, TextRun
from hwp_fit_mcp.layout.measured_bullet_overrides import (
    lookup_exact_char_metric,
    lookup_exact_text_width_hwpunit,
    lookup_leading_space_block_hwpunit,
)
from hwp_fit_mcp.layout_backends.registry import get_layout_backend
from hwp_fit_mcp.layout.page_geometry import pt_to_hwpunit

_MAX_CONTAINER_WIDTH_HWPUNIT = 10**9

_LEGACY_GLYPH_WIDTH_OVERRIDES_PT: dict[str, float] = {
    "\ub9d1\uc740 \uace0\ub515|10.0|0|100|\u25b8": 9.80,
    "\ud55c\uc591\uc911\uace0\ub515|12.0|0|100|\u203b": 12.00,
    "\ud55c\uc591\uc911\uace0\ub515|12.0|0|100|\u25b8": 12.00,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-4|100|\u25e6": 14.00,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-2|100|-": 12.27,
}

_LEGACY_LEADING_SPACE_BLOCK_OVERRIDES_PT: dict[str, float] = {
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|0|100|spaces:3": 22.47,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|0|100|spaces:4": 30.00,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-2|100|spaces:1": 7.40,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-2|100|spaces:2": 14.67,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-2|100|spaces:3": 22.00,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-2|100|spaces:4": 29.27,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-4|100|spaces:1": 7.20,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-4|100|spaces:2": 14.40,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-4|100|spaces:3": 21.60,
    "\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4|15.0|-4|100|spaces:4": 28.80,
    "\ud55c\uc591\uc911\uace0\ub515|15.0|0|100|spaces:1": 7.47,
    "\ud55c\uc591\uc911\uace0\ub515|15.0|0|100|spaces:2": 15.00,
    "\ud55c\uc591\uc911\uace0\ub515|15.0|0|100|spaces:3": 22.47,
    "\ud55c\uc591\uc911\uace0\ub515|15.0|0|100|spaces:4": 30.00,
}


def predict_bullet_hanging_indent_hwpunit(
    *,
    prefix_text: str,
    paragraph_style_profile: StyleProfile,
    runs: list[TextRun] | None = None,
) -> int | None:
    """Return an improved bullet-prefix width estimate when override coverage exists."""

    if not prefix_text:
        return None

    leading_spaces = len(prefix_text) - len(prefix_text.lstrip(" "))
    trailing_spaces = len(prefix_text) - len(prefix_text.rstrip(" "))
    glyph_text = prefix_text[leading_spaces : len(prefix_text) - trailing_spaces]
    if len(glyph_text) != 1:
        return None

    prefix_runs = _normalize_runs(
        text=prefix_text,
        paragraph_style_profile=paragraph_style_profile,
        runs=runs,
    )
    exact_prefix_width_hwpunit = _lookup_exact_prefix_width_hwpunit(prefix_text, prefix_runs)
    if exact_prefix_width_hwpunit is not None:
        return exact_prefix_width_hwpunit

    leading_runs = _slice_runs(prefix_runs, 0, leading_spaces)
    glyph_runs = _slice_runs(prefix_runs, leading_spaces, leading_spaces + 1)
    trailing_runs = _slice_runs(prefix_runs, leading_spaces + 1, len(prefix_text))

    if not glyph_runs:
        return None

    glyph_style = glyph_runs[0].style_profile or paragraph_style_profile
    glyph_width_pt = _lookup_exact_glyph_width_pt(glyph_style, glyph_text)
    if glyph_width_pt is None:
        glyph_key = _glyph_key(glyph_style, glyph_text)
        glyph_width_pt = _LEGACY_GLYPH_WIDTH_OVERRIDES_PT.get(glyph_key)
        if glyph_width_pt is None:
            glyph_width_pt = _measure_runs_pt(glyph_runs, paragraph_style_profile)

    if leading_spaces > 0 and leading_runs:
        leading_style = leading_runs[0].style_profile or paragraph_style_profile
        leading_width_pt = _lookup_exact_leading_space_block_pt(leading_style, leading_spaces)
        if leading_width_pt is None:
            leading_key = _space_key(leading_style, leading_spaces)
            leading_width_pt = _LEGACY_LEADING_SPACE_BLOCK_OVERRIDES_PT.get(leading_key)
            if leading_width_pt is None:
                leading_width_pt = _measure_runs_pt(leading_runs, paragraph_style_profile)
    else:
        leading_width_pt = 0.0

    trailing_width_pt = _measure_runs_pt(trailing_runs, paragraph_style_profile)
    total_pt = round(float(leading_width_pt) + float(glyph_width_pt) + float(trailing_width_pt), 2)
    return pt_to_hwpunit(total_pt)


def _normalize_runs(
    *,
    text: str,
    paragraph_style_profile: StyleProfile,
    runs: list[TextRun] | None,
) -> list[TextRun]:
    visible_runs = [run for run in runs or [] if run.text]
    if visible_runs and "".join(run.text for run in visible_runs) == text:
        return visible_runs
    return [TextRun(text=text, style_profile=paragraph_style_profile)]


def _slice_runs(runs: list[TextRun], start: int, end: int) -> list[TextRun]:
    if end <= start:
        return []
    offset = 0
    sliced: list[TextRun] = []
    for run in runs:
        run_start = offset
        run_end = offset + len(run.text)
        offset = run_end
        if run_end <= start or run_start >= end:
            continue
        local_start = max(start - run_start, 0)
        local_end = min(end - run_start, len(run.text))
        text_part = run.text[local_start:local_end]
        if text_part:
            sliced.append(
                TextRun(
                    text=text_part,
                    char_pr_id_ref=run.char_pr_id_ref,
                    style_ref=run.style_ref,
                    style_profile=run.style_profile,
                )
            )
    return sliced


def _measure_runs_pt(runs: list[TextRun], paragraph_style_profile: StyleProfile) -> float:
    if not runs:
        return 0.0
    text = "".join(run.text for run in runs)
    base_style = runs[0].style_profile or paragraph_style_profile
    width_hwpunit = get_layout_backend("heuristic").measure_paragraph(
        text=text,
        style_profile=base_style,
        container_width_hwpunit=_MAX_CONTAINER_WIDTH_HWPUNIT,
        runs=runs,
    ).predicted_width_hwpunit
    return round(width_hwpunit / 100.0, 2)


def _lookup_exact_prefix_width_hwpunit(prefix_text: str, prefix_runs: list[TextRun]) -> int | None:
    if not prefix_runs:
        return None
    styles = {
        _style_key(run.style_profile)
        for run in prefix_runs
        if run.style_profile is not None and run.text
    }
    if len(styles) != 1:
        return None
    (style_key,) = tuple(styles)
    return lookup_exact_text_width_hwpunit(style_key=style_key, text=prefix_text)


def _lookup_exact_glyph_width_pt(style_profile: StyleProfile, glyph_text: str) -> float | None:
    metric = lookup_exact_char_metric(style_profile=style_profile, char=glyph_text)
    if metric is None:
        return None
    return round(metric.delta_hwpunit / 100.0, 2)


def _lookup_exact_leading_space_block_pt(
    style_profile: StyleProfile,
    leading_spaces: int,
) -> float | None:
    width_hwpunit = lookup_leading_space_block_hwpunit(
        style_profile=style_profile,
        leading_spaces=leading_spaces,
    )
    if width_hwpunit is None:
        return None
    return round(width_hwpunit / 100.0, 2)


def _style_key(style_profile: StyleProfile | None) -> tuple[str, float, int, int] | None:
    if style_profile is None:
        return None
    return (
        style_profile.font,
        float(style_profile.size_pt),
        int(style_profile.spacing),
        int(style_profile.ratio),
    )


def _glyph_key(style_profile: StyleProfile, glyph_text: str) -> str:
    return (
        f"{style_profile.font}|{float(style_profile.size_pt):.1f}|"
        f"{int(style_profile.spacing)}|{int(style_profile.ratio)}|{glyph_text}"
    )


def _space_key(style_profile: StyleProfile, leading_spaces: int) -> str:
    return (
        f"{style_profile.font}|{float(style_profile.size_pt):.1f}|"
        f"{int(style_profile.spacing)}|{int(style_profile.ratio)}|spaces:{leading_spaces}"
    )
