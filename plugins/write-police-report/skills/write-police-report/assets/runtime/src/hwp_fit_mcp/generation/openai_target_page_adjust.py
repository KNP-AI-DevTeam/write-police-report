"""OpenAI-backed Markdown target-page adjustment for general report drafts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hwp_fit_mcp.generation.document_rewrite import payload_to_markdown
from hwp_fit_mcp.generation.openai_report_draft import (
    DEFAULT_OPENAI_MODEL,
    PUBLIC_DOCUMENT_STYLE_PLACEHOLDER,
    _build_openai_client,
    _configured_role_profile,
    _load_env_value,
    _responses_text_create,
)
from hwp_fit_mcp.generation.report_models import GeneralReportDraft
from hwp_fit_mcp.generation.style_prompts import public_document_style_rules
from hwp_fit_mcp.runtime_paths import template_root
from hwp_fit_mcp.template_engine.general_report_draft import (
    general_report_draft_to_payload,
    general_report_markdown_to_draft,
)

DEFAULT_TARGET_PAGE_ADJUST_PROMPT_PATH = (
    template_root() / "일반보고" / "SYSTEM_PROMPT_TARGET_PAGE_ADJUST_MARKDOWN.md"
)
DEFAULT_TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS = 8000
TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS"


def adjust_general_report_draft_with_openai(
    draft: GeneralReportDraft,
    *,
    measurement: Any,
    target_page_count: int,
    source_text: str,
    reference_snippets: list[str] | None = None,
    model: str | None = None,
    client: Any | None = None,
    prompt_path: str | Path | None = None,
    timeout_seconds: float | None = None,
    max_output_tokens: int | None = None,
) -> GeneralReportDraft:
    """Ask OpenAI to return Markdown adjusted toward exact target pages."""

    if target_page_count < 1:
        raise ValueError("target_page_count must be >= 1.")
    role_profile = _configured_role_profile("target_page_adjust")
    resolved_model = (
        model
        or getattr(role_profile, "model", None)
        or _load_env_value("OPENAI_MODEL")
        or DEFAULT_OPENAI_MODEL
    )
    resolved_client = client if client is not None else _build_openai_client(role_profile)
    responses = getattr(resolved_client, "responses", None)
    if responses is None:
        raise ValueError("OpenAI client must expose a responses API.")

    current_payload = general_report_draft_to_payload(draft)
    current_markdown = payload_to_markdown(current_payload, "general-report")
    input_items = [
        {"role": "system", "content": _load_prompt(prompt_path)},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "source_text": source_text,
                    "reference_snippets": reference_snippets or [],
                    "target_page_count": target_page_count,
                    "current_page_count": getattr(measurement, "page_count", None),
                    "page_delta": getattr(measurement, "page_delta", None),
                    "measurement_summary": _measurement_summary(measurement),
                    "current_draft_markdown": current_markdown,
                },
                ensure_ascii=False,
                indent=2,
            ),
        },
    ]

    resolved_max_output_tokens = _effective_max_output_tokens(max_output_tokens)
    output_markdown = _responses_text_create(
        client=resolved_client,
        model=resolved_model,
        input_items=input_items,
        timeout_seconds=timeout_seconds,
        max_output_tokens=resolved_max_output_tokens
        or DEFAULT_TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS,
    )
    adjusted_draft, _warnings = general_report_markdown_to_draft(
        output_markdown,
        scalar_overrides={
            "보고서_제목": draft.title,
            "부서명": draft.department_name or "",
            "작성일자": draft.written_date or "",
        },
    )
    return adjusted_draft


def _load_prompt(prompt_path: str | Path | None = None) -> str:
    path = Path(prompt_path) if prompt_path is not None else DEFAULT_TARGET_PAGE_ADJUST_PROMPT_PATH
    prompt = path.read_text(encoding="utf-8")
    return prompt.replace(PUBLIC_DOCUMENT_STYLE_PLACEHOLDER, public_document_style_rules())


def _measurement_summary(measurement: Any) -> dict[str, Any]:
    paragraph_measurements = getattr(measurement, "paragraph_measurements", []) or []
    return {
        "basis": getattr(measurement, "basis", None),
        "page_count": getattr(measurement, "page_count", None),
        "target_page_count": getattr(measurement, "target_page_count", None),
        "target_met": getattr(measurement, "target_met", None),
        "page_delta": getattr(measurement, "page_delta", None),
        "page_overflows_target": getattr(measurement, "page_overflows_target", None),
        "paragraph_measurements": [
            {
                "page_indices": getattr(item, "page_indices", []),
                "line_count": getattr(item, "line_count", None),
                "text_preview": getattr(item, "text_preview", ""),
            }
            for item in paragraph_measurements[:24]
        ],
        "warnings": list(getattr(measurement, "warnings", []) or []),
    }


def _effective_max_output_tokens(explicit_max_output_tokens: int | None) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    raw_value = (_load_env_value(TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS_ENV) or "").strip()
    if not raw_value:
        return DEFAULT_TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_TARGET_PAGE_ADJUST_MAX_OUTPUT_TOKENS
    return value if value > 0 else None
