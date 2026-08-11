"""Helpers that focus only on overflow results."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.domain import OversetResult
from hwp_fit_mcp.analysis.analyze import analyze_hwpx


def list_overflow(source: str | Path) -> list[OversetResult]:
    """Return only overflowing paragraphs for *source*."""

    analysis = analyze_hwpx(source)
    return [result for result in analysis.overset_results if result.overflow_hwpunit > 0]


