"""XML editing helpers for HWPX patch and table materialization."""

from hwp_fit_mcp.editor.hwpx_patch_editor import materialize_patch_to_hwpx
from hwp_fit_mcp.editor.hwpx_table_editor import (
    estimate_table_content_width_hwpunit,
    materialize_table_from_spec,
    render_table_host_paragraph_from_spec,
)
from hwp_fit_mcp.editor.markdown_table import parse_markdown_table, parse_markdown_table_ir
from hwp_fit_mcp.editor.table_models import MarkdownTableIR, MarkdownTableRequest, TableSpec
from hwp_fit_mcp.editor.table_style_extractor import (
    ExtractedTableStyleProfile,
    extract_table_style_profile,
)
from hwp_fit_mcp.editor.table_width_demo import generate_dynamic_table_width_demo

__all__ = [
    "ExtractedTableStyleProfile",
    "MarkdownTableIR",
    "MarkdownTableRequest",
    "TableSpec",
    "extract_table_style_profile",
    "estimate_table_content_width_hwpunit",
    "generate_dynamic_table_width_demo",
    "materialize_patch_to_hwpx",
    "materialize_table_from_spec",
    "parse_markdown_table",
    "parse_markdown_table_ir",
    "render_table_host_paragraph_from_spec",
]
