"""Typesetting backend protocol."""

from __future__ import annotations

from typing import Protocol

from hwp_fit_mcp.domain import LineCountSpacingResult, ParagraphLayout, StyleProfile, TextRun
from hwp_fit_mcp.layout_backends.models import LayoutBackendName, ParagraphLayoutMeasurement


class LayoutBackend(Protocol):
    """Minimal contract shared by assembly, preview, and fit solvers."""

    name: LayoutBackendName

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
        """Return line layout for a paragraph."""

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
        """Return the least spacing adjustment that reaches the target line count."""
