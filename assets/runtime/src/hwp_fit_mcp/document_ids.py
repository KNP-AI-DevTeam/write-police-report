"""Stable synthetic identifiers for parsed HWPX structures."""

from __future__ import annotations


def make_paragraph_id(source_index: int) -> str:
    """Return a deterministic paragraph id for one parsed paragraph."""

    return f"p-{source_index + 1:03d}"
