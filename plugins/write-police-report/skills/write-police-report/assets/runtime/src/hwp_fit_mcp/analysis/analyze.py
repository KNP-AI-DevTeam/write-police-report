"""Document loading and analysis entrypoints."""

from __future__ import annotations

import json
from pathlib import Path

from hwp_fit_mcp.domain import AnalysisResult, DocumentIR, ParagraphIR
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.layout.overset import detect_overset
from hwp_fit_mcp.parser import parse_hwpx_document


def load_document_from_source(source: str | Path) -> DocumentIR:
    """Load either a fixture JSON file or a real HWPX file into the IR."""

    path = Path(source)
    if not path.exists():
        raise DocumentReadError(f"Source file does not exist: {path}")

    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        return DocumentIR.model_validate(payload)

    return parse_hwpx_document(path)


def analyze_document(document: DocumentIR) -> AnalysisResult:
    """Analyze a :class:`DocumentIR` and collect overset results."""

    overset_results = [detect_overset(paragraph) for paragraph in document.paragraphs]
    overflow_paragraph_ids = [
        result.paragraph_id for result in overset_results if result.overflow_hwpunit > 0
    ]
    warnings = list(document.warnings)
    return AnalysisResult(
        status="ok",
        document=document,
        overflow_paragraph_ids=overflow_paragraph_ids,
        overset_results=overset_results,
        warnings=warnings,
    )


def analyze_hwpx(source: str | Path) -> AnalysisResult:
    """Load *source* and analyze it, returning a structured result on failure too."""

    document = load_document_from_source(source)
    return analyze_document(document)


def get_paragraph_by_id(document: DocumentIR, paragraph_id: str) -> ParagraphIR:
    """Return the paragraph with the requested identifier."""

    for paragraph in document.paragraphs:
        if paragraph.paragraph_id == paragraph_id:
            return paragraph
    raise DocumentReadError(
        f"Paragraph `{paragraph_id}` was not found in `{document.document_id}`."
    )
