"""Major-work assembly feature rules."""

from __future__ import annotations

import re

from hwp_fit_mcp.template_engine.models import AssemblyBlock, AssemblyOccurrence


def normalize_major_work_item_label_replacements(
    *,
    block: AssemblyBlock,
    replacements: dict[str, str],
    occurrences_by_token: dict[str, AssemblyOccurrence],
) -> None:
    if block.spec.block_id != "과목록__계목록__업무목록__항목":
        return
    for raw_token, occurrence in occurrences_by_token.items():
        if raw_token not in replacements:
            continue
        field_names = {
            _normalize_identifier(occurrence.field_key),
            _normalize_identifier(occurrence.field_label),
        }
        if not {"항목명", "항목명칭"} & field_names:
            continue
        replacements[raw_token] = strip_wrapping_label_parentheses(replacements[raw_token])


def strip_wrapping_label_parentheses(value: str) -> str:
    text = str(value or "").strip()
    pairs = {
        "(": ")",
        "（": "）",
        "[": "]",
        "［": "］",
        "{": "}",
        "｛": "｝",
        "<": ">",
        "〈": "〉",
        "《": "》",
    }
    changed = True
    while changed and len(text) >= 2:
        changed = False
        closing = pairs.get(text[0])
        if closing and text.endswith(closing):
            inner = text[1:-1].strip()
            if inner:
                text = inner
                changed = True
    return text


def _normalize_identifier(value: str) -> str:
    normalized = re.sub(r"[^\w]+", "_", value.strip(), flags=re.UNICODE)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized.lower()
