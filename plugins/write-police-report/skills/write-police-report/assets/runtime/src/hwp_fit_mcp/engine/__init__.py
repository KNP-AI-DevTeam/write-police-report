"""Placeholder layout engine components."""

from hwp_fit_mcp.layout.base_calculator import calculate_text_width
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
from hwp_fit_mcp.layout.ttf_metrics_probe import probe_ttf_metrics
from hwp_fit_mcp.layout.wrap_predictor import predict_wrap

__all__ = [
    "DEFAULT_HWPUNIT_PER_MM",
    "DEFAULT_HWPUNIT_PER_POINT",
    "DEFAULT_MM_PER_HWPUNIT",
    "DEFAULT_MM_PER_POINT",
    "calculate_line_width_metrics",
    "calculate_text_width",
    "find_min_spacing_to_fit",
    "find_spacing_for_target_line_count",
    "find_spacing_to_reduce_line_count",
    "detect_overset",
    "hwpunit_to_pt",
    "hwpunit_to_mm",
    "make_hwpunit_urc",
    "mm_to_hwpunit",
    "mm_to_pt",
    "pt_to_hwpunit",
    "pt_to_mm",
    "probe_ttf_metrics",
    "predict_wrap",
    "urc_type",
    "urc_value",
]
