"""Spacing proposal orchestration."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.domain import ParagraphIR, SpacingProposal
from hwp_fit_mcp.layout.fit_solver import find_min_spacing_to_fit
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source


def propose_spacing_for_paragraph(
    paragraph: ParagraphIR,
    *,
    backend: LayoutBackendName | str | None = "heuristic",
) -> SpacingProposal:
    """Return a spacing proposal for *paragraph*."""

    suggested_spacing = find_min_spacing_to_fit(
        text=paragraph.text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
        backend=backend,
    )
    if suggested_spacing is None:
        return SpacingProposal(
            paragraph_id=paragraph.paragraph_id,
            current_spacing=paragraph.style_profile.spacing,
            suggested_spacing=None,
            fits_after_spacing=False,
            reason="자간만으로는 선택한 문단을 안정적으로 맞추기 어려워요.",
        )

    if suggested_spacing == paragraph.style_profile.spacing:
        return SpacingProposal(
            paragraph_id=paragraph.paragraph_id,
            current_spacing=paragraph.style_profile.spacing,
            suggested_spacing=suggested_spacing,
            fits_after_spacing=True,
            reason="선택한 문단은 현재 폭 안에 이미 들어와 있어요.",
        )

    return SpacingProposal(
        paragraph_id=paragraph.paragraph_id,
        current_spacing=paragraph.style_profile.spacing,
        suggested_spacing=suggested_spacing,
        fits_after_spacing=True,
        reason="자간을 조금 줄이면 선택한 문단을 폭 안에 맞출 수 있어요.",
    )


def propose_spacing_fix(source: str | Path, paragraph_id: str) -> SpacingProposal:
    """Load *source* and return a spacing proposal for *paragraph_id*."""

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    return propose_spacing_for_paragraph(paragraph)
