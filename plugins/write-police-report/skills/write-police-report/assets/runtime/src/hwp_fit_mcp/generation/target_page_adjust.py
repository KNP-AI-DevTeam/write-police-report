"""Schema-level general-report draft adjustment for target page generation."""

from __future__ import annotations

from typing import Any

from hwp_fit_mcp.generation.report_models import (
    GeneralReportDraft,
)


def adjust_general_report_draft_for_target_pages(
    draft: GeneralReportDraft,
    *,
    measurement: Any,
    target_page_count: int,
    source_text: str,
    reference_snippets: list[str] | None = None,
) -> GeneralReportDraft:
    """Return a schema-valid draft adjusted toward an exact rendered page target."""

    if target_page_count < 1:
        raise ValueError("target_page_count must be >= 1.")
    current_page_count = int(getattr(measurement, "page_count", 1))
    if current_page_count > target_page_count:
        return _compress_draft(
            draft,
            current_page_count=current_page_count,
            target_page_count=target_page_count,
        )
    if current_page_count < target_page_count:
        return draft
    return draft


def _compress_draft(
    draft: GeneralReportDraft,
    *,
    current_page_count: int,
    target_page_count: int,
) -> GeneralReportDraft:
    payload = draft.model_dump(mode="python")
    page_gap = max(current_page_count - target_page_count, 1)
    keep_ratio = 0.62 if page_gap == 1 else 0.45
    for section in payload.get("sections", []):
        for upper in section.get("upper_items", []):
            upper["text"] = _shorten_text(str(upper.get("text", "")), keep_ratio=keep_ratio)
            upper["notes"] = []
            upper["footnotes"] = []
            if page_gap >= 1:
                upper["list_items"] = list(upper.get("list_items", []))[:2]
                upper["lower_items"] = [
                    {
                        **item,
                        "text": _shorten_text(str(item.get("text", "")), keep_ratio=0.55),
                        "notes": [],
                        "footnotes": [],
                    }
                    for item in list(upper.get("lower_items", []))[:1]
                ]
            if page_gap > 1:
                upper["tables"] = []
                upper["list_items"] = list(upper.get("list_items", []))[:1]
    if len(payload.get("sections", [])) > max(target_page_count + 2, 3):
        payload["sections"] = _merge_tail_sections(
            payload["sections"],
            keep_count=max(target_page_count + 2, 3),
        )
    return GeneralReportDraft.model_validate(payload)


def _shorten_text(text: str, *, keep_ratio: float) -> str:
    normalized = " ".join(text.split())
    if len(normalized) < 42:
        return normalized
    target_len = max(28, int(len(normalized) * keep_ratio))
    sentence_parts = [
        part.strip()
        for part in normalized.replace("다.", "다.|").split("|")
        if part.strip()
    ]
    if sentence_parts and len(sentence_parts[0]) <= target_len:
        return sentence_parts[0]
    shortened = normalized[:target_len].rstrip(" ,·")
    return shortened or normalized[:target_len].strip()


def _merge_tail_sections(
    sections: list[dict[str, Any]],
    *,
    keep_count: int,
) -> list[dict[str, Any]]:
    head = sections[: keep_count - 1]
    tail = sections[keep_count - 1 :]
    merged_upper_items: list[dict[str, Any]] = []
    for section in tail:
        merged_upper_items.extend(section.get("upper_items", [])[:1])
    if merged_upper_items:
        heading = str(tail[0].get("heading") or "").strip() if tail else ""
        head.append({"heading": heading, "upper_items": merged_upper_items[:2]})
    return head
