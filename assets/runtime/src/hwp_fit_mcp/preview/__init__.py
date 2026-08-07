"""HTML-preview adapter models and builders for the interactive editor."""

from hwp_fit_mcp.preview.builder import build_preview_document, trim_trailing_empty_preview_pages
from hwp_fit_mcp.preview.json_path import get_value_by_json_path, set_value_by_json_path
from hwp_fit_mcp.preview.models import (
    PreviewBlock,
    PreviewDocument,
    PreviewLineOverlay,
    PreviewPage,
    PreviewTable,
    PreviewTableCell,
    PreviewTableRow,
)
from hwp_fit_mcp.preview.units import hwpunit_to_pt, pt_to_hwpunit

__all__ = [
    "PreviewBlock",
    "PreviewDocument",
    "PreviewLineOverlay",
    "PreviewPage",
    "PreviewTable",
    "PreviewTableCell",
    "PreviewTableRow",
    "build_preview_document",
    "get_value_by_json_path",
    "hwpunit_to_pt",
    "pt_to_hwpunit",
    "set_value_by_json_path",
    "trim_trailing_empty_preview_pages",
]
