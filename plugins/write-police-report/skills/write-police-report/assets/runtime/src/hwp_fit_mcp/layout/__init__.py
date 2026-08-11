"""Layout prediction and fitting helpers."""

from hwp_fit_mcp.layout.base_calculator import calculate_text_width
from hwp_fit_mcp.layout.benchmark_loader import (
    load_char_measurement_export,
    load_char_metrics_benchmark,
    load_char_metrics_bundle,
    load_predictor_metrics_dataset,
    load_wrap_benchmark,
    load_wrap_benchmark_dataset,
)
from hwp_fit_mcp.layout.fit_solver import (
    find_min_spacing_to_fit,
    find_spacing_for_target_line_count,
    find_spacing_to_reduce_line_count,
)
from hwp_fit_mcp.layout.overset import detect_overset
from hwp_fit_mcp.layout.page_geometry import (
    DEFAULT_HWPUNIT_PER_MM,
    DEFAULT_HWPUNIT_PER_POINT,
    DEFAULT_MM_PER_HWPUNIT,
    DEFAULT_MM_PER_POINT,
    calculate_line_width_metrics,
    calculate_line_width_metrics_for_container,
    decode_hwpunit_urc,
    hwpunit_to_mm,
    hwpunit_to_pt,
    make_hwpunit_urc,
    mm_to_hwpunit,
    mm_to_pt,
    pt_to_hwpunit,
    pt_to_mm,
    urc_type,
    urc_value,
)
from hwp_fit_mcp.layout.ratio_solver import (
    find_min_ratio_to_fit,
    find_ratio_for_target_line_count,
)
from hwp_fit_mcp.layout.render_measurement import (
    RenderedHwpxMeasurement,
    measure_rendered_hwpx,
)
from hwp_fit_mcp.layout.ttf_metrics_probe import probe_ttf_metrics
from hwp_fit_mcp.layout.wrap_predictor import predict_wrap

__all__ = [
    "DEFAULT_HWPUNIT_PER_MM",
    "DEFAULT_HWPUNIT_PER_POINT",
    "DEFAULT_MM_PER_HWPUNIT",
    "DEFAULT_MM_PER_POINT",
    "calculate_line_width_metrics_for_container",
    "calculate_line_width_metrics",
    "calculate_text_width",
    "decode_hwpunit_urc",
    "detect_overset",
    "find_min_spacing_to_fit",
    "find_min_ratio_to_fit",
    "find_ratio_for_target_line_count",
    "find_spacing_for_target_line_count",
    "find_spacing_to_reduce_line_count",
    "hwpunit_to_mm",
    "hwpunit_to_pt",
    "load_char_measurement_export",
    "load_char_metrics_benchmark",
    "load_char_metrics_bundle",
    "load_predictor_metrics_dataset",
    "load_wrap_benchmark",
    "load_wrap_benchmark_dataset",
    "make_hwpunit_urc",
    "measure_rendered_hwpx",
    "mm_to_hwpunit",
    "mm_to_pt",
    "predict_wrap",
    "probe_ttf_metrics",
    "pt_to_hwpunit",
    "pt_to_mm",
    "RenderedHwpxMeasurement",
    "urc_type",
    "urc_value",
]
