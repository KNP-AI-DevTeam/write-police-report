"""Overset detection built on top of the placeholder width engine."""

from __future__ import annotations

from hwp_fit_mcp.domain import OversetResult, ParagraphIR
from hwp_fit_mcp.layout.fit_solver import find_min_spacing_to_fit
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.layout_backends.registry import get_layout_backend


def detect_overset(
    paragraph: ParagraphIR,
    *,
    backend: LayoutBackendName | str | None = None,
) -> OversetResult:
    """Determine whether *paragraph* overflows its container."""

    resolved_backend = backend or "heuristic"
    prediction = get_layout_backend(resolved_backend).measure_paragraph(
        text=paragraph.text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
    )
    overflow_hwpunit = max(
        prediction.predicted_width_hwpunit - paragraph.container_width_hwpunit,
        0,
    )
    suggested_spacing = None
    fits_after_spacing = False
    if overflow_hwpunit > 0:
        suggested_spacing = find_min_spacing_to_fit(
            text=paragraph.text,
            style_profile=paragraph.style_profile,
            container_width_hwpunit=paragraph.container_width_hwpunit,
            paragraph_layout=paragraph.paragraph_layout,
            runs=paragraph.runs,
            backend=resolved_backend,
        )
        fits_after_spacing = suggested_spacing is not None

    return OversetResult(
        paragraph_id=paragraph.paragraph_id,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        predicted_width_hwpunit=prediction.predicted_width_hwpunit,
        overflow_hwpunit=overflow_hwpunit,
        fits_single_line=prediction.fits_single_line,
        suggested_spacing=suggested_spacing,
        fits_after_spacing=fits_after_spacing,
    )
