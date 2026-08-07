"""Exact measured widths for general-report bullet prefixes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache

from hwp_fit_mcp.domain import PredictorCharMetric, StyleProfile
from hwp_fit_mcp.runtime_paths import project_path

DEFAULT_GENERAL_REPORT_BULLET_MEASUREMENTS_PATH = (
    project_path("corpora", "fixtures", "general_report_bullet_measurements.json")
)


@dataclass(frozen=True, slots=True)
class _MeasurementIndex:
    exact_text_widths_hwpunit: dict[tuple[str, float, int, int, str], int]
    exact_char_metrics: dict[tuple[str, float, int, int, str], PredictorCharMetric]
    leading_space_blocks_hwpunit: dict[tuple[str, float, int, int, int], int]


def lookup_exact_text_width_hwpunit(
    *,
    style_key: tuple[str, float, int, int] | None = None,
    style_profile: StyleProfile | None = None,
    text: str,
) -> int | None:
    resolved_style_key = _resolve_style_key(style_key=style_key, style_profile=style_profile)
    if resolved_style_key is None:
        return None
    return _measurement_index().exact_text_widths_hwpunit.get((*resolved_style_key, text))


def lookup_exact_char_metric(
    *,
    style_key: tuple[str, float, int, int] | None = None,
    style_profile: StyleProfile | None = None,
    char: str,
) -> PredictorCharMetric | None:
    resolved_style_key = _resolve_style_key(style_key=style_key, style_profile=style_profile)
    if resolved_style_key is None or len(char) != 1:
        return None
    return _measurement_index().exact_char_metrics.get((*resolved_style_key, char))


def lookup_leading_space_block_hwpunit(
    *,
    style_key: tuple[str, float, int, int] | None = None,
    style_profile: StyleProfile | None = None,
    leading_spaces: int,
) -> int | None:
    resolved_style_key = _resolve_style_key(style_key=style_key, style_profile=style_profile)
    if resolved_style_key is None or leading_spaces <= 0:
        return None
    return _measurement_index().leading_space_blocks_hwpunit.get(
        (*resolved_style_key, leading_spaces)
    )


def _resolve_style_key(
    *,
    style_key: tuple[str, float, int, int] | None,
    style_profile: StyleProfile | None,
) -> tuple[str, float, int, int] | None:
    if style_key is not None:
        return style_key
    if style_profile is None:
        return None
    return (
        style_profile.font,
        float(style_profile.size_pt),
        int(style_profile.spacing),
        int(style_profile.ratio),
    )


@lru_cache(maxsize=1)
def _measurement_index() -> _MeasurementIndex:
    items = _load_measurement_items()
    exact_text_widths_hwpunit: dict[tuple[str, float, int, int, str], int] = {}
    exact_char_metrics: dict[tuple[str, float, int, int, str], PredictorCharMetric] = {}
    leading_space_blocks_hwpunit: dict[tuple[str, float, int, int, int], int] = {}

    grouped_items: dict[tuple[str, float, int, int], dict[str, int]] = {}
    for item in items:
        style_key = (
            str(item["font"]),
            float(item["size_pt"]),
            int(item["spacing"]),
            int(item["ratio"]),
        )
        text = str(item["text"])
        width_hwpunit = int(item["width_hwpunit"])
        exact_text_widths_hwpunit[(*style_key, text)] = width_hwpunit
        grouped_items.setdefault(style_key, {})[text] = width_hwpunit
        if len(text) == 1:
            exact_char_metrics[(*style_key, text)] = PredictorCharMetric(
                first_hwpunit=float(width_hwpunit),
                delta_hwpunit=float(width_hwpunit),
            )

    for style_key, widths in grouped_items.items():
        if "◦ " in widths and "◦" in widths:
            circle_delta = widths["◦ "] - widths["◦"]
        else:
            circle_delta = None
        if "- " in widths and "-" in widths:
            hyphen_delta = widths["- "] - widths["-"]
        else:
            hyphen_delta = None

        first_space_candidates = []
        if " ◦ " in widths and "◦ " in widths:
            leading_space_blocks_hwpunit[(*style_key, 1)] = widths[" ◦ "] - widths["◦ "]
            first_space_candidates.append(widths[" ◦ "] - widths["◦ "])
        if "  - " in widths and "- " in widths:
            leading_space_blocks_hwpunit[(*style_key, 2)] = widths["  - "] - widths["- "]

        delta_space_candidates = [
            candidate for candidate in (circle_delta, hyphen_delta) if candidate is not None
        ]
        if first_space_candidates or delta_space_candidates:
            first_space_hwpunit = float(
                round(
                    sum(first_space_candidates or delta_space_candidates)
                    / len(first_space_candidates or delta_space_candidates),
                    3,
                )
            )
            delta_space_hwpunit = float(
                round(
                    sum(delta_space_candidates or first_space_candidates)
                    / len(delta_space_candidates or first_space_candidates),
                    3,
                )
            )
            exact_char_metrics[(*style_key, " ")] = PredictorCharMetric(
                first_hwpunit=first_space_hwpunit,
                delta_hwpunit=delta_space_hwpunit,
            )

    return _MeasurementIndex(
        exact_text_widths_hwpunit=exact_text_widths_hwpunit,
        exact_char_metrics=exact_char_metrics,
        leading_space_blocks_hwpunit=leading_space_blocks_hwpunit,
    )


@lru_cache(maxsize=1)
def _load_measurement_items() -> tuple[dict[str, object], ...]:
    payload = json.loads(
        DEFAULT_GENERAL_REPORT_BULLET_MEASUREMENTS_PATH.read_text(encoding="utf-8")
    )
    items = payload.get("items", [])
    return tuple(item for item in items if isinstance(item, dict))
