"""Shared layout backend models.

The backend contract is intentionally small: callers ask for paragraph line
measurement in HWPUNIT, and fitting code can keep its existing patch schema.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

LayoutBackendName = Literal["heuristic", "rhwp_layer"]


class ParagraphLayoutMeasurement(BaseModel):
    """Paragraph line layout measured by the selected typesetting backend."""

    backend: LayoutBackendName
    predicted_width_hwpunit: int
    fits_single_line: bool
    predicted_line_count: int
    line_start_indices: list[int] = Field(default_factory=list)
    line_widths_hwpunit: list[int] = Field(default_factory=list)
    first_line_width_hwpunit: int | None = None
    hanging_line_width_hwpunit: int | None = None
    diagnostics: list[str] = Field(default_factory=list)


class SpacingCandidateAttempt(BaseModel):
    """One spacing candidate evaluated during automatic line fitting."""

    backend: LayoutBackendName
    spacing: int
    predicted_width_hwpunit: int
    predicted_line_count: int
    fits_target_line_count: bool = False
