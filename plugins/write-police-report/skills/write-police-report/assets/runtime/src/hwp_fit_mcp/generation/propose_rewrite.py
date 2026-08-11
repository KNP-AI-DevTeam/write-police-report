"""Rewrite proposal orchestration."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.domain import RewriteProposal
from hwp_fit_mcp.generation.propose_ratio import propose_ratio_for_paragraph
from hwp_fit_mcp.generation.propose_spacing import propose_spacing_for_paragraph
from hwp_fit_mcp.layout.rewrite_rules import propose_rewrites


def propose_rewrite_fix(
    source: str | Path,
    paragraph_id: str,
    *,
    allow_ratio: bool = False,
    min_ratio: int = 90,
) -> list[RewriteProposal]:
    """Load *source* and return conservative rewrite candidates."""

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)

    spacing_proposal = propose_spacing_for_paragraph(paragraph)
    if spacing_proposal.fits_after_spacing:
        return []

    upstream_failure_reason = spacing_proposal.reason
    if allow_ratio:
        ratio_proposal = propose_ratio_for_paragraph(paragraph, min_ratio=min_ratio)
        if ratio_proposal.fits_after_ratio:
            return []
        upstream_failure_reason = f"{spacing_proposal.reason} {ratio_proposal.reason}".strip()

    return propose_rewrites(
        paragraph,
        upstream_failure_reason=upstream_failure_reason,
    )


def propose_llm_rewrite_fix(
    source: str | Path,
    paragraph_id: str,
    *,
    enabled: bool = False,
) -> list[RewriteProposal]:
    """Reserved LLM rewrite interface; live LLM calls are disabled by default."""

    if not enabled:
        return []
    document = load_document_from_source(source)
    get_paragraph_by_id(document, paragraph_id)
    raise NotImplementedError("Live LLM rewrite preview is reserved for a later phase.")
