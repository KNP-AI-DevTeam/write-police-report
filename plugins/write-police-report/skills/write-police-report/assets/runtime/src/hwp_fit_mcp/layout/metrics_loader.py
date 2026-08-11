"""Metric loading helpers for the predictor hot path and heuristic fallback."""

from __future__ import annotations

import json
import unicodedata
from functools import lru_cache
from pathlib import Path

from hwp_fit_mcp.domain import (
    CharMetricsBundle,
    PredictorCharMetric,
    PredictorMetricsDataset,
    PredictorStyleMetrics,
)
from hwp_fit_mcp.runtime_paths import project_path

DEFAULT_FACTORS = {
    "hangul": 1.0,
    "hanja": 1.0,
    "latin_upper": 0.62,
    "latin_lower": 0.56,
    "digit": 0.55,
    "space": 0.33,
    "punctuation": 0.28,
    "other": 0.60,
}

DEFAULT_OVERRIDES = {
    "(": 0.31,
    ")": 0.31,
    "%": 0.54,
    "/": 0.38,
    ".": 0.24,
    ",": 0.24,
}

DEFAULT_PUNCTUATION = set(".,:;()[]'\"%/-!?")
DEFAULT_PREDICTOR_ANCHOR_SIZE_PT = 11.0
DEFAULT_PREDICTOR_ANCHOR_RATIO = 100
DEFAULT_PREDICTOR_ANCHOR_SPACING = 0
DEFAULT_PREDICTOR_BENCHMARK_BUNDLE_PATH = (
    project_path("corpora", "benchmarks", "bundle.json")
)
DEFAULT_STYLE_METRIC_CALIBRATION_FACTORS = {
    ("HY견고딕", 10.0, 0, 90): 0.82,
    ("돋움체", 10.0, -10, 100): 0.88,
    ("돋움체", 10.0, 0, 100): 0.78,
    ("\ub9d1\uc740 \uace0\ub515", 10.0, 0, 100): 1.22,
    ("\ub9d1\uc740 \uace0\ub515", 12.0, 0, 95): 1.18,
    ("\ub9d1\uc740 \uace0\ub515", 12.0, 0, 100): 1.22,
    ("\ub9d1\uc740 \uace0\ub515", 13.0, 0, 95): 1.18,
    ("\ud55c\uc591\uc911\uace0\ub515", 12.0, -7, 100): 1.15,
    ("\ud55c\uc591\uc911\uace0\ub515", 12.0, -1, 100): 1.25,
    ("\ud55c\uc591\uc911\uace0\ub515", 15.0, -7, 100): 1.15,
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 15.0, 0, 100): 1.20,
    ("\ud55c\uc591\uc911\uace0\ub515", 12.0, 0, 100): 1.25,
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 15.0): 1.14,
}
DEFAULT_STYLE_METRIC_NEGATIVE_SPACING_CALIBRATION_FACTORS = {
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 14.0, -3, 100): 1.15,
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 14.0, -2, 100): 1.15,
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 15.0, -2, 100): 1.15,
    ("\ubb38\uccb4\ubd80 \ubc14\ud0d5\uccb4", 15.0): 1.052,
}
FONT_NAME_ALIASES = {
    "한양중고딕": "중고딕",
    "한컴고딕": "Hancom Gothic",
    "한컴 고딕": "Hancom Gothic",
    "HancomGothic": "Hancom Gothic",
}


def categorize_char(char: str) -> str:
    """Return the heuristic category for *char*."""

    if char.isspace():
        return "space"
    if _is_hangul(char):
        return "hangul"
    if _is_hanja(char):
        return "hanja"
    if char.isdigit():
        return "digit"
    if "A" <= char <= "Z":
        return "latin_upper"
    if "a" <= char <= "z":
        return "latin_lower"
    if char in DEFAULT_PUNCTUATION or unicodedata.category(char).startswith("P"):
        return "punctuation"
    return "other"


def get_width_factor(char: str) -> float:
    """Return a width factor for *char* based on the fallback table."""

    return DEFAULT_OVERRIDES.get(char, DEFAULT_FACTORS[categorize_char(char)])


def load_char_metrics(path: str | Path | None = None) -> dict[str, dict[str, float]]:
    """Load the legacy char-metrics fixture when present, otherwise return an empty mapping."""

    if path is None:
        return {}

    metrics_path = Path(path)
    if not metrics_path.exists():
        return {}

    payload = json.loads(metrics_path.read_text(encoding="utf-8"))
    return payload.get("spacing", {})


def load_predictor_metrics(path: str | Path | None = None) -> PredictorMetricsDataset | None:
    """Load a predictor dataset when present, otherwise return ``None``."""

    bundle_path = _resolve_predictor_metrics_path(path)
    if bundle_path is None or not bundle_path.exists():
        return None

    return _load_predictor_metrics_cached(str(bundle_path.resolve()))


def get_style_metrics(
    dataset: PredictorMetricsDataset | None,
    *,
    font: str,
    size_pt: float,
    spacing: int,
    ratio: int = 100,
) -> PredictorStyleMetrics | None:
    """Return predictor metrics for the requested style or a synthesized equivalent."""

    if dataset is None:
        return None

    font_styles = _resolve_font_styles(dataset, font)
    if font_styles is None:
        return None

    exact_style = _get_exact_style_metrics(
        font_styles,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    if exact_style is not None:
        return _calibrate_style_metrics(
            exact_style,
            font=font,
            size_pt=size_pt,
            spacing=spacing,
            ratio=ratio,
        )

    synthesized_style = _synthesize_style_metrics(
        font_styles,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    if synthesized_style is None:
        return None
    return _calibrate_style_metrics(
        synthesized_style,
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )


def calculate_text_width_with_metrics(
    text: str,
    style_metrics: PredictorStyleMetrics | None,
) -> int | None:
    """Calculate width with predictor metrics, returning ``None`` when coverage is missing."""

    if style_metrics is None:
        return None

    total_width_hwpunit = 0.0
    previous_char: str | None = None
    for index, char in enumerate(text):
        metric = _resolve_char_metric(style_metrics, char)
        if metric is None:
            return None
        total_width_hwpunit += metric.first_hwpunit if index == 0 else metric.delta_hwpunit
        if previous_char is not None:
            total_width_hwpunit += (
                style_metrics.pair_residuals_hwpunit.get(previous_char, {}).get(char, 0.0)
            )
        previous_char = char
    return int(round(max(total_width_hwpunit, 0.0)))


def _resolve_char_metric(
    style_metrics: PredictorStyleMetrics,
    char: str,
) -> PredictorCharMetric | None:
    direct_metric = style_metrics.metrics.get(char)
    if direct_metric is not None:
        return direct_metric

    category = categorize_char(char)
    fallback_metric = style_metrics.fallback.get(category)
    if fallback_metric is not None:
        return fallback_metric
    if category == "punctuation":
        return style_metrics.fallback.get("other")
    return None


def _get_exact_style_metrics(
    font_styles: dict[str, dict[str, dict[str, PredictorStyleMetrics]]],
    *,
    size_pt: float,
    spacing: int,
    ratio: int,
) -> PredictorStyleMetrics | None:
    size_key = _normalize_number(size_pt)
    ratio_key = str(ratio)
    spacing_key = str(spacing)
    return font_styles.get(size_key, {}).get(ratio_key, {}).get(spacing_key)


def _synthesize_style_metrics(
    font_styles: dict[str, dict[str, dict[str, PredictorStyleMetrics]]],
    *,
    size_pt: float,
    spacing: int,
    ratio: int,
) -> PredictorStyleMetrics | None:
    anchor_style = _get_exact_style_metrics(
        font_styles,
        size_pt=DEFAULT_PREDICTOR_ANCHOR_SIZE_PT,
        spacing=DEFAULT_PREDICTOR_ANCHOR_SPACING,
        ratio=DEFAULT_PREDICTOR_ANCHOR_RATIO,
    )
    if anchor_style is None:
        return None

    ratio_style = _get_exact_style_metrics(
        font_styles,
        size_pt=DEFAULT_PREDICTOR_ANCHOR_SIZE_PT,
        spacing=DEFAULT_PREDICTOR_ANCHOR_SPACING,
        ratio=ratio,
    )
    if ratio_style is None:
        ratio_style = _scale_style_metrics(
            anchor_style,
            size_multiplier=ratio / DEFAULT_PREDICTOR_ANCHOR_RATIO,
            metric_spacing_multipliers={},
            fallback_spacing_multipliers={},
            include_pairs=False,
        )

    spacing_style = _get_exact_style_metrics(
        font_styles,
        size_pt=DEFAULT_PREDICTOR_ANCHOR_SIZE_PT,
        spacing=spacing,
        ratio=DEFAULT_PREDICTOR_ANCHOR_RATIO,
    )
    metric_spacing_multipliers, fallback_spacing_multipliers = _build_spacing_multiplier_maps(
        anchor_style=anchor_style,
        spacing_style=spacing_style,
        spacing=spacing,
    )
    return _scale_style_metrics(
        ratio_style,
        size_multiplier=size_pt / DEFAULT_PREDICTOR_ANCHOR_SIZE_PT,
        metric_spacing_multipliers=metric_spacing_multipliers,
        fallback_spacing_multipliers=fallback_spacing_multipliers,
        include_pairs=False,
    )


def _build_spacing_multiplier_maps(
    *,
    anchor_style: PredictorStyleMetrics,
    spacing_style: PredictorStyleMetrics | None,
    spacing: int,
) -> tuple[dict[str, float], dict[str, float]]:
    generic_delta_multiplier = _generic_spacing_multiplier(spacing)

    metric_multipliers = {
        key: (1.0 if key.isspace() else generic_delta_multiplier)
        for key in anchor_style.metrics
    }
    fallback_multipliers = {
        category: (1.0 if category == "space" else generic_delta_multiplier)
        for category in anchor_style.fallback
    }
    if spacing_style is None:
        return metric_multipliers, fallback_multipliers

    for key, anchor_metric in anchor_style.metrics.items():
        spacing_metric = spacing_style.metrics.get(key)
        if spacing_metric is None or anchor_metric.delta_hwpunit <= 0:
            continue
        metric_multipliers[key] = spacing_metric.delta_hwpunit / anchor_metric.delta_hwpunit

    for category, anchor_metric in anchor_style.fallback.items():
        spacing_metric = spacing_style.fallback.get(category)
        if spacing_metric is None or anchor_metric.delta_hwpunit <= 0:
            continue
        fallback_multipliers[category] = (
            spacing_metric.delta_hwpunit / anchor_metric.delta_hwpunit
        )

    return metric_multipliers, fallback_multipliers


def _scale_style_metrics(
    style_metrics: PredictorStyleMetrics,
    *,
    size_multiplier: float,
    metric_spacing_multipliers: dict[str, float],
    fallback_spacing_multipliers: dict[str, float],
    include_pairs: bool,
) -> PredictorStyleMetrics:
    scaled_metrics = {
        key: PredictorCharMetric(
            first_hwpunit=round(metric.first_hwpunit * size_multiplier, 6),
            delta_hwpunit=round(
                metric.delta_hwpunit * size_multiplier * metric_spacing_multipliers.get(key, 1.0),
                6,
            ),
        )
        for key, metric in style_metrics.metrics.items()
    }
    scaled_fallback = {
        category: PredictorCharMetric(
            first_hwpunit=round(metric.first_hwpunit * size_multiplier, 6),
            delta_hwpunit=round(
                metric.delta_hwpunit
                * size_multiplier
                * fallback_spacing_multipliers.get(category, 1.0),
                6,
            ),
        )
        for category, metric in style_metrics.fallback.items()
    }
    pair_residuals = style_metrics.pair_residuals_hwpunit if include_pairs else {}
    return PredictorStyleMetrics(
        metrics=scaled_metrics,
        fallback=scaled_fallback,
        pair_residuals_hwpunit=pair_residuals,
    )


def _calibrate_style_metrics(
    style_metrics: PredictorStyleMetrics,
    *,
    font: str,
    size_pt: float,
    spacing: int,
    ratio: int,
) -> PredictorStyleMetrics:
    factor = _resolve_style_calibration_factor(
        DEFAULT_STYLE_METRIC_CALIBRATION_FACTORS,
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    if -8 <= int(spacing) <= -1:
        factor *= _resolve_style_calibration_factor(
            DEFAULT_STYLE_METRIC_NEGATIVE_SPACING_CALIBRATION_FACTORS,
            font=font,
            size_pt=size_pt,
            spacing=spacing,
            ratio=ratio,
        )
    if factor == 1.0:
        return style_metrics
    return _scale_style_metrics(
        style_metrics,
        size_multiplier=factor,
        metric_spacing_multipliers={},
        fallback_spacing_multipliers={},
        include_pairs=True,
    )


def _resolve_style_calibration_factor(
    calibration_map: dict[tuple[object, ...], float],
    *,
    font: str,
    size_pt: float,
    spacing: int,
    ratio: int,
) -> float:
    return calibration_map.get(
        (font, float(size_pt), int(spacing), int(ratio)),
        calibration_map.get((font, float(size_pt)), 1.0),
    )


def _resolve_predictor_metrics_path(path: str | Path | None) -> Path | None:
    if path is not None:
        return Path(path)
    return _canonical_bundle_path()


@lru_cache(maxsize=1)
def _canonical_bundle_path() -> Path | None:
    benchmark_path = DEFAULT_PREDICTOR_BENCHMARK_BUNDLE_PATH
    if not benchmark_path.exists():
        return None
    return benchmark_path


@lru_cache(maxsize=8)
def _load_predictor_metrics_cached(metrics_path: str) -> PredictorMetricsDataset:
    payload = json.loads(Path(metrics_path).read_text(encoding="utf-8"))
    bundle = CharMetricsBundle.model_validate(payload)
    return bundle.predictor


def _resolve_font_styles(
    dataset: PredictorMetricsDataset,
    font: str,
) -> dict[str, dict[str, dict[str, PredictorStyleMetrics]]] | None:
    candidate_names = _candidate_font_names(font)
    for candidate in candidate_names:
        styles = dataset.styles.get(candidate)
        if styles is not None:
            return styles
    return None


def _candidate_font_names(font: str) -> list[str]:
    candidates = [font]
    canonical_font = FONT_NAME_ALIASES.get(font)
    if canonical_font is not None and canonical_font not in candidates:
        candidates.append(canonical_font)
    for alias, target in FONT_NAME_ALIASES.items():
        if target == font and alias not in candidates:
            candidates.append(alias)
    return candidates


def _generic_spacing_multiplier(spacing: int) -> float:
    return max((100.0 + float(spacing)) / 100.0, 0.0)


def _is_hangul(char: str) -> bool:
    codepoint = ord(char)
    return (
        0xAC00 <= codepoint <= 0xD7A3
        or 0x1100 <= codepoint <= 0x11FF
        or 0x3130 <= codepoint <= 0x318F
    )


def _is_hanja(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
    )


def _normalize_number(value: float | int) -> str:
    if float(value).is_integer():
        return str(int(value))
    return str(value)
