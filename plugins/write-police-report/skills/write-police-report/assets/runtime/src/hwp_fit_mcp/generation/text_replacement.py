"""Preview-only paragraph and sentence replacement helpers."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.generation.preview_patch import build_patch, preview_for_patch


def replace_paragraph_text(
    source: str | Path,
    paragraph_id: str,
    replacement_text: str,
) -> dict:
    """Preview replacing one paragraph without writing the source document."""

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    patch = build_patch(paragraph, replacement_text=replacement_text)
    preview = preview_for_patch(paragraph, patch)
    return {
        "patch": patch.model_dump(mode="json", by_alias=True),
        "preview": preview.model_dump(mode="json", by_alias=True),
    }


def replace_sentence_text(
    source: str | Path,
    paragraph_id: str,
    sentence_text: str,
    replacement_text: str,
    *,
    occurrence_index: int = 0,
) -> dict:
    """Preview replacing one exact sentence occurrence inside a paragraph."""

    if occurrence_index < 0:
        raise ValueError("occurrence_index must be >= 0.")

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    if not sentence_text:
        raise ValueError("sentence_text must not be empty.")

    start_index = _find_occurrence(
        paragraph.text,
        sentence_text,
        occurrence_index=occurrence_index,
    )
    if start_index < 0:
        raise ValueError("sentence_text was not found in the target paragraph.")

    end_index = start_index + len(sentence_text)
    updated_text = f"{paragraph.text[:start_index]}{replacement_text}{paragraph.text[end_index:]}"
    patch = build_patch(paragraph, replacement_text=updated_text)
    preview = preview_for_patch(paragraph, patch)
    return {
        "patch": patch.model_dump(mode="json", by_alias=True),
        "preview": preview.model_dump(mode="json", by_alias=True),
        "match": {
            "paragraph_id": paragraph_id,
            "sentence_text": sentence_text,
            "occurrence_index": occurrence_index,
            "start_index": start_index,
            "end_index": end_index,
        },
    }


def _find_occurrence(text: str, needle: str, *, occurrence_index: int) -> int:
    start = 0
    for _ in range(occurrence_index + 1):
        found = text.find(needle, start)
        if found < 0:
            return -1
        start = found + len(needle)
    return found
