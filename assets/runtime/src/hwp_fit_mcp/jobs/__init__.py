"""Backward-compatible orchestration exports."""

from hwp_fit_mcp.analysis import analyze_document, analyze_hwpx, list_overflow, load_document_from_source
from hwp_fit_mcp.generation import apply_patch, preview_patch, propose_rewrite_fix, propose_spacing_fix
from hwp_fit_mcp.template_engine import assemble_template
from hwp_fit_mcp.templates import extract_template_package_from_hwpx

__all__ = [
    "analyze_document",
    "analyze_hwpx",
    "apply_patch",
    "assemble_template",
    "extract_template_package_from_hwpx",
    "list_overflow",
    "load_document_from_source",
    "preview_patch",
    "propose_rewrite_fix",
    "propose_spacing_fix",
]

