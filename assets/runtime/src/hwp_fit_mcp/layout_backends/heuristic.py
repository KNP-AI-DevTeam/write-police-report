"""Compatibility backend backed by the legacy wrap predictor."""

from __future__ import annotations

from hwp_fit_mcp.domain import LineCountSpacingResult, ParagraphLayout, StyleProfile, TextRun
from hwp_fit_mcp.layout.wrap_predictor import predict_wrap
from hwp_fit_mcp.layout_backends.models import ParagraphLayoutMeasurement


class HeuristicLayoutBackend:
    """Legacy predictor exposed through the layout backend contract."""

    name = "heuristic"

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
        prediction = predict_wrap(
            text=text,
            style_profile=style_profile,
            container_width_hwpunit=container_width_hwpunit,
            paragraph_layout=paragraph_layout,
            runs=runs,
            spacing_override=spacing_override,
            ratio_override=ratio_override,
        )
        return ParagraphLayoutMeasurement(
            backend=self.name,
            predicted_width_hwpunit=prediction.predicted_width_hwpunit,
            fits_single_line=prediction.fits_single_line,
            predicted_line_count=prediction.predicted_line_count,
            diagnostics=["legacy wrap_predictor backend"],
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
        if target_line_count < 1:
            raise ValueError("target_line_count must be >= 1.")

        current_measurement = self.measure_paragraph(
            text=text,
            style_profile=style_profile,
            container_width_hwpunit=container_width_hwpunit,
            paragraph_layout=paragraph_layout,
            runs=runs,
            spacing_override=style_profile.spacing,
        )
        current_width_hwpunit = current_measurement.predicted_width_hwpunit
        current_line_count = current_measurement.predicted_line_count
        if target_line_count >= current_line_count:
            return LineCountSpacingResult(
                current_spacing=style_profile.spacing,
                target_spacing=style_profile.spacing,
                spacing_delta=0,
                current_predicted_width_hwpunit=current_width_hwpunit,
                target_predicted_width_hwpunit=current_width_hwpunit,
                container_width_hwpunit=container_width_hwpunit,
                current_line_count=current_line_count,
                target_line_count=target_line_count,
                resulting_line_count=current_line_count,
                fits_target_line_count=True,
                reason="Current legacy prediction already satisfies the requested line count.",
            )

        best_spacing = style_profile.spacing
        best_width_hwpunit = current_width_hwpunit
        best_line_count = current_line_count
        search_start = min(style_profile.spacing, 0)
        effective_min_spacing = min(min_spacing, search_start)
        for spacing in range(search_start, effective_min_spacing - 1, -1):
            measurement = self.measure_paragraph(
                text=text,
                style_profile=style_profile,
                container_width_hwpunit=container_width_hwpunit,
                paragraph_layout=paragraph_layout,
                runs=runs,
                spacing_override=spacing,
            )
            width_hwpunit = measurement.predicted_width_hwpunit
            line_count = measurement.predicted_line_count
            if line_count < best_line_count or (
                line_count == best_line_count and width_hwpunit < best_width_hwpunit
            ):
                best_spacing = spacing
                best_width_hwpunit = width_hwpunit
                best_line_count = line_count
            if line_count <= target_line_count:
                return LineCountSpacingResult(
                    current_spacing=style_profile.spacing,
                    target_spacing=spacing,
                    spacing_delta=spacing - style_profile.spacing,
                    current_predicted_width_hwpunit=current_width_hwpunit,
                    target_predicted_width_hwpunit=width_hwpunit,
                    container_width_hwpunit=container_width_hwpunit,
                    current_line_count=current_line_count,
                    target_line_count=target_line_count,
                    resulting_line_count=line_count,
                    fits_target_line_count=True,
                    reason="Legacy spacing search reaches the requested line count.",
                )

        return LineCountSpacingResult(
            current_spacing=style_profile.spacing,
            target_spacing=best_spacing if best_line_count < current_line_count else None,
            spacing_delta=(
                best_spacing - style_profile.spacing
                if best_line_count < current_line_count
                else None
            ),
            current_predicted_width_hwpunit=current_width_hwpunit,
            target_predicted_width_hwpunit=(
                best_width_hwpunit if best_line_count < current_line_count else None
            ),
            container_width_hwpunit=container_width_hwpunit,
            current_line_count=current_line_count,
            target_line_count=target_line_count,
            resulting_line_count=best_line_count,
            fits_target_line_count=False,
            reason=(
                f"Even {effective_min_spacing}% spacing does not reduce the legacy predicted "
                "line count to the requested target."
            ),
        )
