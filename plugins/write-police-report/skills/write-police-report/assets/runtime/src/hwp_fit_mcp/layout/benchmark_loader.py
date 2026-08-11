"""Load layout benchmark fixtures into typed models."""

from __future__ import annotations

import json
from pathlib import Path

from hwp_fit_mcp.domain import (
    CharMeasurementExport,
    CharMetricsBenchmark,
    CharMetricsBundle,
    PredictorMetricsDataset,
    WrapBenchmarkCase,
    WrapBenchmarkDataset,
)


def load_char_metrics_benchmark(path: str | Path) -> CharMetricsBenchmark:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return CharMetricsBenchmark.model_validate(payload)


def load_char_metrics_bundle(path: str | Path) -> CharMetricsBundle:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return CharMetricsBundle.model_validate(payload)


def load_wrap_benchmark(path: str | Path) -> WrapBenchmarkCase:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return WrapBenchmarkCase.model_validate(payload)


def load_wrap_benchmark_dataset(path: str | Path) -> WrapBenchmarkDataset:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return WrapBenchmarkDataset.model_validate(payload)


def load_char_measurement_export(path: str | Path) -> CharMeasurementExport:
    return load_char_metrics_bundle(path).raw


def load_predictor_metrics_dataset(path: str | Path) -> PredictorMetricsDataset:
    return load_char_metrics_bundle(path).predictor
