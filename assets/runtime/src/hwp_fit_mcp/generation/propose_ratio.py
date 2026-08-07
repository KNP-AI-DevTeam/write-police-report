"""Ratio proposal orchestration."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.domain import ParagraphIR, RatioProposal
from hwp_fit_mcp.layout.ratio_solver import find_min_ratio_to_fit
from hwp_fit_mcp.layout_backends.models import LayoutBackendName


def propose_ratio_for_paragraph(
    paragraph: ParagraphIR,
    *,
    min_ratio: int = 90,
    backend: LayoutBackendName | str | None = "heuristic",
) -> RatioProposal:
    """Return a ratio proposal for *paragraph*."""

    suggested_ratio = find_min_ratio_to_fit(
        text=paragraph.text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
        min_ratio=min_ratio,
        backend=backend,
    )
    if suggested_ratio is None:
        return RatioProposal(
            paragraph_id=paragraph.paragraph_id,
            current_ratio=paragraph.style_profile.ratio,
            suggested_ratio=None,
            fits_after_ratio=False,
            reason="장평만으로는 선택한 문단을 안정적으로 맞추기 어려워요.",
        )

    if suggested_ratio == paragraph.style_profile.ratio:
        return RatioProposal(
            paragraph_id=paragraph.paragraph_id,
            current_ratio=paragraph.style_profile.ratio,
            suggested_ratio=suggested_ratio,
            fits_after_ratio=True,
            reason="선택한 문단은 현재 장평으로 이미 맞아 있어요.",
        )

    return RatioProposal(
        paragraph_id=paragraph.paragraph_id,
        current_ratio=paragraph.style_profile.ratio,
        suggested_ratio=suggested_ratio,
        fits_after_ratio=True,
        reason="허용된 범위 안에서 장평을 줄이면 선택한 문단을 맞출 수 있어요.",
    )


def propose_ratio_fix(source: str | Path, paragraph_id: str, *, min_ratio: int = 90) -> RatioProposal:
    """Load *source* and return a ratio proposal for *paragraph_id*."""

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    return propose_ratio_for_paragraph(paragraph, min_ratio=min_ratio)
