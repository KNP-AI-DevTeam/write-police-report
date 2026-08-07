"""Text-width calculator with dataset-backed and inferred fallback modes."""

from __future__ import annotations

from typing import Final

from hwp_fit_mcp.domain import PredictorMetricsDataset
from hwp_fit_mcp.layout.inferred_style_metrics import build_inferred_style_metrics
from hwp_fit_mcp.layout.metrics_loader import (
    calculate_text_width_with_metrics,
    get_style_metrics,
    load_predictor_metrics,
)

_AUTO_PREDICTOR_DATASET: Final = object()


def calculate_text_width(
    text: str,
    font: str,
    size_pt: float,
    spacing: int,
    ratio: int = 100,
    predictor_dataset: PredictorMetricsDataset | None | object = _AUTO_PREDICTOR_DATASET,
) -> int:
    """Estimate text width in HWPUNIT using predictor metrics or inferred fallback."""

    resolved_predictor_dataset = (
        load_predictor_metrics()
        if predictor_dataset is _AUTO_PREDICTOR_DATASET
        else predictor_dataset
    )
    style_metrics = get_style_metrics(
        resolved_predictor_dataset,
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    metric_width_hwpunit = calculate_text_width_with_metrics(text, style_metrics)
    if metric_width_hwpunit is not None:
        return metric_width_hwpunit

    inferred_style_metrics = build_inferred_style_metrics(
        font=font,
        size_pt=size_pt,
        spacing=spacing,
        ratio=ratio,
    )
    inferred_width_hwpunit = calculate_text_width_with_metrics(text, inferred_style_metrics)
    return inferred_width_hwpunit or 0
