"""General-report assembly compatibility rules."""

from __future__ import annotations

from typing import Any

from hwp_fit_mcp.templates.identity import GENERAL_REPORT_TEMPLATE_ID, is_template_id
from hwp_fit_mcp.templates.models import TemplateCatalog


def normalize_general_report_payload_for_catalog(
    payload: dict[str, Any],
    catalog: TemplateCatalog,
) -> dict[str, Any]:
    if not is_template_id(catalog.manifest.template_id, GENERAL_REPORT_TEMPLATE_ID):
        return payload
    has_body_block = any(block.block_id == "본문" for block in catalog.content_schema.repeat_blocks)
    body = payload.get("본문")
    body_headlines = (
        body[0].get("헤드라인목록")
        if (
            isinstance(body, list)
            and body
            and isinstance(body[0], dict)
            and isinstance(body[0].get("헤드라인목록"), list)
        )
        else None
    )
    if not has_body_block:
        if body_headlines is None or "헤드라인목록" in payload:
            return payload
        normalized = dict(payload)
        normalized["헤드라인목록"] = body_headlines
        return normalized
    if body_headlines is not None:
        if "헤드라인목록" not in payload:
            return payload
        normalized = dict(payload)
        normalized.pop("헤드라인목록", None)
        return normalized
    headlines = payload.get("헤드라인목록")
    if not isinstance(headlines, list):
        return payload
    normalized = dict(payload)
    normalized["본문"] = [{"헤드라인목록": headlines}]
    normalized.pop("헤드라인목록", None)
    return normalized

