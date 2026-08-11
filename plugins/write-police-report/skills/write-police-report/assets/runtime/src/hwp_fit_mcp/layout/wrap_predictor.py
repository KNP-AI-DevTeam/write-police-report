"""Wrap prediction with paragraph-layout-aware line simulation."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from hwp_fit_mcp.domain import (
    ParagraphLayout,
    PredictorCharMetric,
    StyleProfile,
    TextRun,
    WrapPrediction,
)
from hwp_fit_mcp.layout.inferred_style_metrics import build_inferred_style_metrics
from hwp_fit_mcp.layout.measured_bullet_overrides import (
    lookup_exact_char_metric,
    lookup_exact_text_width_hwpunit,
)
from hwp_fit_mcp.layout.metrics_loader import (
    _calibrate_style_metrics,
    categorize_char,
    get_style_metrics,
    load_predictor_metrics,
)
from hwp_fit_mcp.layout.page_geometry import calculate_line_width_metrics_for_container


@dataclass(frozen=True, slots=True)
class _StyledCharacter:
    """One visible character paired with its effective style."""

    char: str
    style_profile: StyleProfile


def predict_wrap(
    text: str,
    style_profile: StyleProfile,
    container_width_hwpunit: int,
    *,
    paragraph_layout: ParagraphLayout | None = None,
    runs: list[TextRun] | None = None,
    spacing_override: int | None = None,
    ratio_override: int | None = None,
) -> WrapPrediction:
    """Predict wrap count while respecting paragraph margins and indentation."""

    styled_characters = tuple(
        _iter_styled_characters(
            text=text,
            style_profile=style_profile,
            runs=runs,
            spacing_override=spacing_override,
            ratio_override=ratio_override,
        )
    )
    predicted_width_hwpunit = _measure_unwrapped_width_hwpunit(styled_characters)

    if container_width_hwpunit <= 0:
        predicted_line_count = max(1, text.count("\n") + 1)
    else:
        line_width_metrics = calculate_line_width_metrics_for_container(
            container_width_hwpunit=container_width_hwpunit,
            paragraph_layout=paragraph_layout,
        )
        predicted_line_count = _simulate_line_count(
            styled_characters,
            first_line_width_hwpunit=int(round(line_width_metrics.first_line_width_hwpunit)),
            hanging_line_width_hwpunit=int(round(line_width_metrics.hanging_line_width_hwpunit)),
        )

    return WrapPrediction(
        predicted_width_hwpunit=predicted_width_hwpunit,
        fits_single_line=predicted_line_count == 1,
        predicted_line_count=predicted_line_count,
    )


def _iter_styled_characters(
    *,
    text: str,
    style_profile: StyleProfile,
    runs: list[TextRun] | None,
    spacing_override: int | None,
    ratio_override: int | None,
):
    visible_runs = [run for run in runs or [] if run.text]
    if visible_runs and "".join(run.text for run in visible_runs) == text:
        for run in visible_runs:
            resolved_style = _effective_style_profile(
                base_style_profile=run.style_profile or style_profile,
                spacing_override=spacing_override,
                ratio_override=ratio_override,
            )
            for char in run.text:
                yield _StyledCharacter(char=char, style_profile=resolved_style)
        return

    resolved_style = _effective_style_profile(
        base_style_profile=style_profile,
        spacing_override=spacing_override,
        ratio_override=ratio_override,
    )
    for char in text:
        yield _StyledCharacter(char=char, style_profile=resolved_style)


def _effective_style_profile(
    *,
    base_style_profile: StyleProfile,
    spacing_override: int | None,
    ratio_override: int | None,
) -> StyleProfile:
    if (
        (spacing_override is None or spacing_override == base_style_profile.spacing)
        and (ratio_override is None or ratio_override == base_style_profile.ratio)
    ):
        return base_style_profile
    update: dict[str, int] = {}
    if spacing_override is not None:
        update["spacing"] = spacing_override
    if ratio_override is not None:
        update["ratio"] = ratio_override
    return base_style_profile.model_copy(update=update)


def _measure_unwrapped_width_hwpunit(styled_characters: tuple[_StyledCharacter, ...]) -> int:
    exact_text_width_hwpunit = _lookup_exact_uniform_text_width_hwpunit(styled_characters)
    if exact_text_width_hwpunit is not None:
        return exact_text_width_hwpunit

    current_line_width = 0.0
    max_line_width = 0.0
    previous_char: str | None = None
    previous_style_key: tuple[str, float, int, int] | None = None

    for styled_character in styled_characters:
        if styled_character.char == "\n":
            max_line_width = max(max_line_width, current_line_width)
            current_line_width = 0.0
            previous_char = None
            previous_style_key = None
            continue

        current_style_key = _style_key(styled_character.style_profile)
        contribution_hwpunit = _character_contribution_hwpunit(
            styled_character=styled_character,
            line_is_empty=previous_char is None,
            previous_char=previous_char,
            previous_style_key=previous_style_key,
        )
        current_line_width += contribution_hwpunit
        previous_char = styled_character.char
        previous_style_key = current_style_key

    return int(round(max(max_line_width, current_line_width, 0.0)))


def _lookup_exact_uniform_text_width_hwpunit(
    styled_characters: tuple[_StyledCharacter, ...],
) -> int | None:
    if not styled_characters or any(character.char == "\n" for character in styled_characters):
        return None

    first_style_key = _style_key(styled_characters[0].style_profile)
    if any(_style_key(character.style_profile) != first_style_key for character in styled_characters[1:]):
        return None

    return lookup_exact_text_width_hwpunit(
        style_key=first_style_key,
        text="".join(character.char for character in styled_characters),
    )


def _simulate_line_count(
    styled_characters: tuple[_StyledCharacter, ...],
    *,
    first_line_width_hwpunit: int,
    hanging_line_width_hwpunit: int,
) -> int:
    if not styled_characters:
        return 1

    line_count = 1
    line_width_limit = max(first_line_width_hwpunit, 0)
    current_line_width = 0.0
    current_line_length = 0
    line_start_index = 0
    last_break_index: int | None = None
    previous_char: str | None = None
    previous_style_key: tuple[str, float, int, int] | None = None
    index = 0

    while index < len(styled_characters):
        styled_character = styled_characters[index]
        if styled_character.char == "\n":
            line_count += 1
            line_width_limit = max(hanging_line_width_hwpunit, 0)
            current_line_width = 0.0
            current_line_length = 0
            line_start_index = index + 1
            last_break_index = None
            previous_char = None
            previous_style_key = None
            index += 1
            continue

        contribution_hwpunit = _character_contribution_hwpunit(
            styled_character=styled_character,
            line_is_empty=current_line_length == 0,
            previous_char=previous_char,
            previous_style_key=previous_style_key,
        )

        if current_line_length > 0 and current_line_width + contribution_hwpunit > line_width_limit:
            if styled_character.char.isspace():
                next_index = index + 1
                while next_index < len(styled_characters):
                    next_char = styled_characters[next_index].char
                    if next_char == "\n":
                        index = next_index
                        break
                    if not next_char.isspace():
                        line_count += 1
                        line_width_limit = max(hanging_line_width_hwpunit, 0)
                        current_line_width = 0.0
                        current_line_length = 0
                        line_start_index = next_index
                        last_break_index = None
                        previous_char = None
                        previous_style_key = None
                        index = next_index
                        break
                    next_index += 1
                else:
                    break
                continue

            if last_break_index is not None and last_break_index > line_start_index:
                line_count += 1
                line_width_limit = max(hanging_line_width_hwpunit, 0)
                current_line_width = 0.0
                current_line_length = 0
                line_start_index = last_break_index
                last_break_index = None
                previous_char = None
                previous_style_key = None
                index = line_start_index
                continue

            line_count += 1
            line_width_limit = max(hanging_line_width_hwpunit, 0)
            current_line_width = 0.0
            current_line_length = 0
            line_start_index = index
            last_break_index = None
            previous_char = None
            previous_style_key = None
            continue

        current_line_width += contribution_hwpunit
        current_line_length += 1
        if styled_character.char.isspace():
            last_break_index = index + 1
        previous_char = styled_character.char
        previous_style_key = _style_key(styled_character.style_profile)
        index += 1

    return line_count


def _character_contribution_hwpunit(
    *,
    styled_character: _StyledCharacter,
    line_is_empty: bool,
    previous_char: str | None,
    previous_style_key: tuple[str, float, int, int] | None,
) -> float:
    style_key = _style_key(styled_character.style_profile)
    style_metrics = _style_metrics_for(style_key)
    char_metric = _resolve_char_metric(style_key, style_metrics, styled_character.char)
    contribution_hwpunit = (
        char_metric.first_hwpunit if line_is_empty else char_metric.delta_hwpunit
    )
    if not line_is_empty and previous_char is not None and previous_style_key == style_key:
        contribution_hwpunit += style_metrics.pair_residuals_hwpunit.get(previous_char, {}).get(
            styled_character.char,
            0.0,
        )
    return contribution_hwpunit


def _style_key(style_profile: StyleProfile) -> tuple[str, float, int, int]:
    return (
        style_profile.font,
        float(style_profile.size_pt),
        int(style_profile.spacing),
        int(style_profile.ratio),
    )


@lru_cache(maxsize=256)
def _style_metrics_for(style_key: tuple[str, float, int, int]):
    font, size_pt, spacing, ratio = style_key
    predictor_dataset = load_predictor_metrics()
    dataset_style_metrics = get_style_metrics(
        predictor_dataset,
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    if dataset_style_metrics is not None:
        return dataset_style_metrics
    return _calibrate_style_metrics(
        build_inferred_style_metrics(
            font=font,
            size_pt=size_pt,
            spacing=spacing,
            ratio=ratio,
        ),
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )


@lru_cache(maxsize=256)
def _inferred_style_metrics_for(style_key: tuple[str, float, int, int]):
    font, size_pt, spacing, ratio = style_key
    return build_inferred_style_metrics(
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )


def _resolve_char_metric(style_key, style_metrics, char: str):
    exact_metric = lookup_exact_char_metric(style_key=style_key, char=char)
    if exact_metric is not None:
        return exact_metric

    direct_metric = style_metrics.metrics.get(char)
    if direct_metric is not None:
        return direct_metric

    category = categorize_char(char)
    fallback_metric = style_metrics.fallback.get(category)
    if fallback_metric is not None:
        return fallback_metric
    if category == "punctuation":
        fallback_metric = style_metrics.fallback.get("other")
        if fallback_metric is not None:
            return fallback_metric

    inferred_style_metrics = _inferred_style_metrics_for(style_key)
    inferred_metric = inferred_style_metrics.metrics.get(char)
    if inferred_metric is not None:
        return inferred_metric

    inferred_fallback = inferred_style_metrics.fallback.get(category)
    if inferred_fallback is not None:
        return inferred_fallback
    return inferred_style_metrics.fallback["other"]
