"""Build predictor-style fallback metrics from the current rendering hypothesis."""

from __future__ import annotations

from hwp_fit_mcp.domain import PredictorCharMetric, PredictorStyleMetrics

# Coefficients are expressed in "predicted HWPUNIT per point" before style scaling.
# They reflect the current benchmark-backed hypothesis, not renderer truth.
DEFAULT_CATEGORY_COEFFICIENTS: dict[str, tuple[float, float]] = {
    "hangul": (150.0, 149.9),
    "hanja": (150.0, 149.9),
    "latin_upper": (112.6, 112.3),
    "latin_lower": (56.0, 56.0),
    "digit": (87.5, 87.5),
    "space": (75.0, 75.0),
    "punctuation": (28.0, 28.0),
    "other": (60.0, 60.0),
}

DEFAULT_CHAR_COEFFICIENTS: dict[str, tuple[float, float]] = {
    " ": (75.0, 75.0),
    "A": (112.6, 112.3),
    "W": (143.9, 143.5),
    "i": (43.8, 43.8),
    "(": (31.0, 31.0),
    ")": (31.0, 31.0),
    "%": (54.0, 54.0),
    "/": (38.0, 38.0),
    ".": (24.0, 24.0),
    ",": (24.0, 24.0),
}

# Empirical fallback correction for fonts where template measurement checks showed the
# current hypothesis materially overestimates rendered width.
DEFAULT_FONT_CORRECTION_FACTORS: dict[str, float] = {
    "함초롬돋움": 2520.0 / (150.0 * 26.0),
    "바탕": 2520.0 / (150.0 * 26.0),
}


def build_inferred_style_metrics(
    *,
    font: str,
    size_pt: float,
    spacing: int,
    ratio: int = 100,
) -> PredictorStyleMetrics:
    """Return fallback metrics shaped like ``predictor_metrics.v1`` data."""

    correction_factor = _font_correction_factor(font)
    ratio_multiplier = ratio / 100.0
    spacing_multiplier = max((100 + spacing) / 100.0, 0.0)

    metrics = {
        char: PredictorCharMetric(
            first_hwpunit=_quantize_component(
                first_coeff * correction_factor * size_pt * ratio_multiplier
            ),
            delta_hwpunit=_quantize_component(
                delta_coeff
                * correction_factor
                * size_pt
                * ratio_multiplier
                * _delta_spacing_multiplier(char, spacing_multiplier)
            ),
        )
        for char, (first_coeff, delta_coeff) in DEFAULT_CHAR_COEFFICIENTS.items()
    }
    fallback = {
        category: PredictorCharMetric(
            first_hwpunit=_quantize_component(
                first_coeff * correction_factor * size_pt * ratio_multiplier
            ),
            delta_hwpunit=_quantize_component(
                delta_coeff
                * correction_factor
                * size_pt
                * ratio_multiplier
                * _delta_spacing_multiplier_for_category(category, spacing_multiplier)
            ),
        )
        for category, (first_coeff, delta_coeff) in DEFAULT_CATEGORY_COEFFICIENTS.items()
    }
    return PredictorStyleMetrics(
        metrics=metrics,
        fallback=fallback,
        pair_residuals_hwpunit={},
    )


def _delta_spacing_multiplier(char: str, spacing_multiplier: float) -> float:
    if char.isspace():
        return 1.0
    return spacing_multiplier


def _delta_spacing_multiplier_for_category(category: str, spacing_multiplier: float) -> float:
    if category == "space":
        return 1.0
    return spacing_multiplier


def _quantize_component(value_hwpunit: float) -> float:
    return float(10 * round(max(value_hwpunit, 0.0) / 10.0))


def _font_correction_factor(font: str) -> float:
    return DEFAULT_FONT_CORRECTION_FACTORS.get(font, 1.0)
