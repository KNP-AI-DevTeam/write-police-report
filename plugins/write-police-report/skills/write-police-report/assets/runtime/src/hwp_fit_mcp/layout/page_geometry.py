"""Helpers for normalizing page and paragraph widths into shared units."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from hwp_fit_mcp.domain import LineWidthMetrics, PageLayout, ParagraphLayout

DEFAULT_HWPUNIT_PER_MM = 7200.0 / 25.4
DEFAULT_MM_PER_HWPUNIT = 25.4 / 7200.0
DEFAULT_HWPUNIT_PER_POINT = 100
DEFAULT_MM_PER_POINT = 25.4 / 72.0
URC_TYPE_HWPUNIT = 0
URC_TYPE_RELATIVE_CHAR = 1


def hwpunit_to_mm(value_hwpunit: float, *, hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM) -> float:
    """Convert HWP internal units into millimeters."""

    return round(value_hwpunit / hwpunit_per_mm, 6)


def mm_to_hwpunit(value_mm: float, *, hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM) -> int:
    """Convert millimeters into HWP internal units."""

    return int(round(value_mm * hwpunit_per_mm))


def pt_to_hwpunit(value_pt: float) -> int:
    """Convert points into HWP internal units."""

    return int(round(value_pt * DEFAULT_HWPUNIT_PER_POINT))


def hwpunit_to_pt(value_hwpunit: float) -> float:
    """Convert HWP internal units into points."""

    return value_hwpunit / DEFAULT_HWPUNIT_PER_POINT


def pt_to_mm(value_pt: float) -> float:
    """Convert points into millimeters."""

    return round(value_pt * DEFAULT_MM_PER_POINT, 6)


def mm_to_pt(value_mm: float) -> float:
    """Convert millimeters into points."""

    return round(value_mm / DEFAULT_MM_PER_POINT, 6)


def urc_type(value: int) -> Literal["hwpunit", "relative_char"]:
    """Return the decoded URC storage type for a raw paragraph offset value."""

    return "relative_char" if value & 1 else "hwpunit"


def urc_value(value: int) -> int:
    """Return the payload stored inside a URC-encoded integer."""

    return value >> 1


def make_hwpunit_urc(value_hwpunit: int) -> int:
    """Encode a plain HWPUNIT value as a URC integer."""

    return int((int(value_hwpunit) << 1) | URC_TYPE_HWPUNIT)


def decode_hwpunit_urc(value: int) -> int:
    """Decode a URC integer that stores a plain HWPUNIT payload.

    Hancom stores some paragraph offsets in URC form. When the encoded type bit
    indicates plain HWPUNIT payloads, the effective UI-facing value is the
    right-shifted payload. Relative-character payloads are returned unchanged
    because they require separate interpretation.
    """

    raw_value = int(value)
    if raw_value == 0:
        return 0
    if urc_type(raw_value) != "hwpunit":
        return raw_value
    return urc_value(raw_value)


def _resolve_line_start_offsets(
    paragraph_layout: "ParagraphLayout",
) -> tuple[float, float]:
    """Return first/hanging line starts using HWP's signed indentation semantics.

    Positive indentation moves only the first line to the right.
    Negative indentation creates a hanging indent by moving continuation lines.
    """

    left_margin_hwpunit = float(paragraph_layout.left_margin_hwpunit)
    indentation_hwpunit = float(paragraph_layout.indentation_hwpunit)
    if indentation_hwpunit >= 0:
        first_line_start_hwpunit = left_margin_hwpunit + indentation_hwpunit
        hanging_line_start_hwpunit = left_margin_hwpunit
    else:
        first_line_start_hwpunit = left_margin_hwpunit
        hanging_line_start_hwpunit = left_margin_hwpunit - indentation_hwpunit
    return first_line_start_hwpunit, hanging_line_start_hwpunit


def calculate_line_width_metrics(
    *,
    page_layout: PageLayout,
    paragraph_layout: ParagraphLayout | None = None,
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM,
) -> LineWidthMetrics:
    """Return the usable line-width budget for the current layout inputs."""

    from hwp_fit_mcp.domain import LineWidthMetrics, ParagraphLayout

    paragraph_layout = paragraph_layout or ParagraphLayout()
    column_count = max(page_layout.column_count, 1)
    physical_page_width_hwpunit = float(page_layout.paper_width_hwpunit)
    text_body_width_hwpunit = max(
        physical_page_width_hwpunit
        - float(page_layout.left_margin_hwpunit)
        - float(page_layout.right_margin_hwpunit)
        - float(page_layout.gutter_length_hwpunit),
        0.0,
    )
    total_column_spacing_hwpunit = max(column_count - 1, 0) * float(page_layout.column_spacing_hwpunit)
    column_width_hwpunit = max(
        (text_body_width_hwpunit - total_column_spacing_hwpunit) / column_count,
        0.0,
    )
    first_line_start_hwpunit, hanging_line_start_hwpunit = _resolve_line_start_offsets(paragraph_layout)
    hanging_line_width_hwpunit = max(
        column_width_hwpunit
        - hanging_line_start_hwpunit
        - float(paragraph_layout.right_margin_hwpunit),
        0.0,
    )
    first_line_width_hwpunit = max(
        column_width_hwpunit
        - first_line_start_hwpunit
        - float(paragraph_layout.right_margin_hwpunit),
        0.0,
    )

    return LineWidthMetrics(
        hwpunit_per_mm=hwpunit_per_mm,
        physical_page_width_hwpunit=physical_page_width_hwpunit,
        text_body_width_hwpunit=text_body_width_hwpunit,
        total_column_spacing_hwpunit=total_column_spacing_hwpunit,
        column_width_hwpunit=column_width_hwpunit,
        line_width_hwpunit=hanging_line_width_hwpunit,
        first_line_width_hwpunit=first_line_width_hwpunit,
        hanging_line_width_hwpunit=hanging_line_width_hwpunit,
        hanging_line_start_hwpunit=hanging_line_start_hwpunit,
        first_line_start_hwpunit=first_line_start_hwpunit,
        physical_page_width_mm=hwpunit_to_mm(physical_page_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        text_body_width_mm=hwpunit_to_mm(text_body_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        total_column_spacing_mm=hwpunit_to_mm(
            total_column_spacing_hwpunit,
            hwpunit_per_mm=hwpunit_per_mm,
        ),
        column_width_mm=hwpunit_to_mm(column_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        line_width_mm=hwpunit_to_mm(hanging_line_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        first_line_width_mm=hwpunit_to_mm(first_line_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        hanging_line_width_mm=hwpunit_to_mm(
            hanging_line_width_hwpunit,
            hwpunit_per_mm=hwpunit_per_mm,
        ),
    )


def calculate_line_width_metrics_for_container(
    *,
    container_width_hwpunit: int,
    paragraph_layout: ParagraphLayout | None = None,
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM,
) -> LineWidthMetrics:
    """Return line-width metrics for an arbitrary paragraph container.

    This is used for contexts such as table cells where the outer container width
    is already known and only paragraph margins/indentation need to be applied.
    """

    from hwp_fit_mcp.domain import LineWidthMetrics, ParagraphLayout

    paragraph_layout = paragraph_layout or ParagraphLayout()
    column_width_hwpunit = max(float(container_width_hwpunit), 0.0)
    first_line_start_hwpunit, hanging_line_start_hwpunit = _resolve_line_start_offsets(paragraph_layout)
    hanging_line_width_hwpunit = max(
        column_width_hwpunit
        - hanging_line_start_hwpunit
        - float(paragraph_layout.right_margin_hwpunit),
        0.0,
    )
    first_line_width_hwpunit = max(
        column_width_hwpunit
        - first_line_start_hwpunit
        - float(paragraph_layout.right_margin_hwpunit),
        0.0,
    )

    return LineWidthMetrics(
        hwpunit_per_mm=hwpunit_per_mm,
        physical_page_width_hwpunit=column_width_hwpunit,
        text_body_width_hwpunit=column_width_hwpunit,
        total_column_spacing_hwpunit=0.0,
        column_width_hwpunit=column_width_hwpunit,
        line_width_hwpunit=hanging_line_width_hwpunit,
        first_line_width_hwpunit=first_line_width_hwpunit,
        hanging_line_width_hwpunit=hanging_line_width_hwpunit,
        hanging_line_start_hwpunit=hanging_line_start_hwpunit,
        first_line_start_hwpunit=first_line_start_hwpunit,
        physical_page_width_mm=hwpunit_to_mm(column_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        text_body_width_mm=hwpunit_to_mm(column_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        total_column_spacing_mm=0.0,
        column_width_mm=hwpunit_to_mm(column_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        line_width_mm=hwpunit_to_mm(hanging_line_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        first_line_width_mm=hwpunit_to_mm(first_line_width_hwpunit, hwpunit_per_mm=hwpunit_per_mm),
        hanging_line_width_mm=hwpunit_to_mm(
            hanging_line_width_hwpunit,
            hwpunit_per_mm=hwpunit_per_mm,
        ),
    )
