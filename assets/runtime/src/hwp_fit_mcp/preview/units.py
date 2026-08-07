"""Unit conversion helpers for editor-facing preview data."""

from __future__ import annotations

from hwp_fit_mcp.domain.models import DEFAULT_HWPUNIT_PER_MM

HWPUNIT_PER_INCH = DEFAULT_HWPUNIT_PER_MM * 25.4
HWPUNIT_PER_PT = HWPUNIT_PER_INCH / 72.0


def hwpunit_to_pt(value_hwpunit: float | int | None) -> float | None:
    """Convert HWP internal units to points for user-facing editor surfaces."""

    if value_hwpunit is None:
        return None
    return round(float(value_hwpunit) / HWPUNIT_PER_PT, 3)


def pt_to_hwpunit(value_pt: float | int | None) -> int | None:
    """Convert points to HWP internal units."""

    if value_pt is None:
        return None
    return int(round(float(value_pt) * HWPUNIT_PER_PT))


def spacing_to_letter_spacing_pt(spacing: int, font_size_pt: float) -> float:
    """Approximate HWP character spacing as CSS letter spacing in pt."""

    return round(float(font_size_pt) * float(spacing) / 100.0, 3)
