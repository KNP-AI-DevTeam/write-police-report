"""rhwp-backed layout backend.

The real rhwp engine works on assembled HWPX documents. Text-only paragraph
measurement through the legacy Python predictor would be misleading here, so
this backend fails loudly for callers that have not migrated to the sidecar
document-level operations yet.
"""

from __future__ import annotations

from hwp_fit_mcp.domain import LineCountSpacingResult, ParagraphLayout, StyleProfile, TextRun
from hwp_fit_mcp.layout_backends.models import ParagraphLayoutMeasurement
from hwp_fit_mcp.rhwp_layer import RhwpSidecarError


class RhwpLayerLayoutBackend:
    """Document-level rhwp PageLayerTree backend placeholder for strict routing."""

    name = "rhwp_layer"

    def measure_paragraph(
        self,
        *,
        text: str,
        style_profile: StyleProfile,
        container_width_hwpunit: int,
        paragraph_layout: ParagraphLayout | None = None,
        runs: list[TextRun] | None = None,
        spacing_override: int | None = None,
        ratio_override: int | None = None,
    ) -> ParagraphLayoutMeasurement:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp_layer backend은 assembled HWPX 기반으로만 측정할 수 있습니다.",
        )

    def find_spacing_for_target_line_count(
        self,
        *,
        text: str,
        style_profile: StyleProfile,
        container_width_hwpunit: int,
        target_line_count: int,
        paragraph_layout: ParagraphLayout | None = None,
        runs: list[TextRun] | None = None,
        min_spacing: int,
    ) -> LineCountSpacingResult:
        raise RhwpSidecarError(
            "rhwp_autofit_failed",
            "rhwp_layer 자간 평가는 assembled HWPX sidecar 경로에서만 수행할 수 있습니다.",
        )
