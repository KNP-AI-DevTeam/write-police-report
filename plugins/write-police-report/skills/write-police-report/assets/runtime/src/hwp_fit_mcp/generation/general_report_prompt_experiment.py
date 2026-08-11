"""In-memory prompt experiments for the general-report Markdown writer."""

from __future__ import annotations

import hashlib
import json
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from hwp_fit_mcp.generation.openai_report_draft import (
    DEFAULT_GENERAL_REPORT_MARKDOWN_PROMPT_PATH,
    PUBLIC_DOCUMENT_STYLE_PLACEHOLDER,
    GeneralReportGenerationContext,
    generate_general_report_draft_from_context,
    prepare_general_report_generation_context,
    render_general_report_markdown_prompt,
)
from hwp_fit_mcp.generation.report_models import GeneralReportDraft
from hwp_fit_mcp.template_engine.general_report_draft import (
    general_report_draft_to_payload,
)

GENERAL_REPORT_MARKDOWN_PROMPT_KEY = "report.general_report.system_prompt_markdown"
GENERAL_REPORT_MARKDOWN_PROMPT_LOGICAL_PATH = (
    "templates/일반보고/SYSTEM_PROMPT_MARKDOWN.md"
)
MAX_PROMPT_BYTES = 64 * 1024


class BaselinePromptChangedError(ValueError):
    """Raised when a candidate targets a baseline that is no longer current."""


@dataclass(frozen=True)
class GeneralReportBaselinePrompt:
    prompt_key: str
    logical_path: str
    body: str
    sha256: str
    byte_count: int
    line_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_key": self.prompt_key,
            "logical_path": self.logical_path,
            "body": self.body,
            "sha256": self.sha256,
            "byte_count": self.byte_count,
            "line_count": self.line_count,
        }


def load_general_report_baseline_prompt() -> GeneralReportBaselinePrompt:
    """Read the allowlisted production prompt without accepting a caller path."""

    body = DEFAULT_GENERAL_REPORT_MARKDOWN_PROMPT_PATH.read_text(encoding="utf-8")
    encoded = body.encode("utf-8")
    return GeneralReportBaselinePrompt(
        prompt_key=GENERAL_REPORT_MARKDOWN_PROMPT_KEY,
        logical_path=GENERAL_REPORT_MARKDOWN_PROMPT_LOGICAL_PATH,
        body=body,
        sha256=hashlib.sha256(encoded).hexdigest(),
        byte_count=len(encoded),
        line_count=len(body.splitlines()),
    )


def validate_general_report_candidate_prompt(prompt_text: str) -> None:
    """Reject malformed or unexpectedly large candidate prompt snapshots."""

    _validate_general_report_prompt_body(prompt_text, field_name="candidate_prompt")


def validate_general_report_prompt_snapshot(
    prompt_text: str,
    digest: str,
    *,
    field_name: str,
) -> None:
    """Reject mutable or malformed prompt snapshots."""

    _validate_general_report_prompt_body(prompt_text, field_name=field_name)
    if not _is_sha256_digest(digest):
        raise ValueError(f"{field_name}_digest must be a 64-character sha256 digest.")
    if _sha256_text(prompt_text) != digest:
        raise ValueError(f"{field_name}_digest does not match {field_name}.")


def _validate_general_report_prompt_body(prompt_text: str, *, field_name: str) -> None:
    if not prompt_text.strip():
        raise ValueError(f"{field_name} must not be empty.")
    try:
        encoded = prompt_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} must be valid UTF-8 text.") from exc
    if len(encoded) > MAX_PROMPT_BYTES:
        raise ValueError(f"{field_name} must not exceed {MAX_PROMPT_BYTES} bytes.")
    if "\x00" in prompt_text:
        raise ValueError(f"{field_name} must not contain null bytes.")
    if prompt_text.count(PUBLIC_DOCUMENT_STYLE_PLACEHOLDER) != 1:
        raise ValueError(
            f"{field_name} must contain exactly one public document style placeholder."
        )


def run_general_report_prompt_experiment(
    *,
    source_text: str,
    candidate_prompt: str,
    baseline_digest: str,
    primary_goal: str = "",
    model: str | None = None,
    timeout_seconds: float | None = None,
    max_output_tokens: int | None = None,
    style_flow_prompt: str = "",
    forbidden_expressions: Sequence[str] = (),
    prepare_context: Callable[..., GeneralReportGenerationContext] = (
        prepare_general_report_generation_context
    ),
    generate_variant: Callable[..., GeneralReportDraft] = (
        generate_general_report_draft_from_context
    ),
    variant_order: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run baseline and candidate sequentially from one prepared context."""

    baseline = load_general_report_baseline_prompt()
    if baseline.sha256 != baseline_digest:
        raise BaselinePromptChangedError(
            "The production prompt changed after the candidate was based on it."
        )
    validate_general_report_candidate_prompt(candidate_prompt)
    context = prepare_context(
        source_text,
        primary_goal=primary_goal,
        model=model,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        style_flow_prompt=style_flow_prompt,
    )
    prompts = {
        "baseline": render_general_report_markdown_prompt(
            baseline.body,
            style_flow_prompt=style_flow_prompt,
        ),
        "candidate": render_general_report_markdown_prompt(
            candidate_prompt,
            style_flow_prompt=style_flow_prompt,
        ),
    }
    order = _resolve_variant_order(variant_order)
    variants: dict[str, dict[str, Any]] = {}
    for variant in order:
        started_at = time.perf_counter()
        try:
            draft = generate_variant(context, markdown_prompt=prompts[variant])
            variants[variant] = {
                "status": "completed",
                "output": draft.model_dump(mode="json"),
                "payload": general_report_draft_to_payload(draft),
                "metrics": _draft_metrics(
                    draft,
                    latency_ms=round((time.perf_counter() - started_at) * 1000, 2),
                    forbidden_expressions=forbidden_expressions,
                ),
            }
        except Exception as exc:
            variants[variant] = {
                "status": "failed",
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                "metrics": {
                    "latency_ms": round(
                        (time.perf_counter() - started_at) * 1000,
                        2,
                    ),
                    "schema_valid": False,
                },
            }
    return {
        "prompt_key": GENERAL_REPORT_MARKDOWN_PROMPT_KEY,
        "baseline_digest": baseline.sha256,
        "candidate_digest": _sha256_text(candidate_prompt),
        "context_digest": _context_digest(context),
        "variant_order": order,
        "variants": variants,
    }


def run_general_report_prompt_pair_experiment(
    *,
    source_text: str,
    version_a_prompt: str,
    version_a_digest: str,
    version_b_prompt: str,
    version_b_digest: str,
    primary_goal: str = "",
    model: str | None = None,
    timeout_seconds: float | None = None,
    max_output_tokens: int | None = None,
    style_flow_prompt: str = "",
    forbidden_expressions: Sequence[str] = (),
    prepare_context: Callable[..., GeneralReportGenerationContext] = (
        prepare_general_report_generation_context
    ),
    generate_variant: Callable[..., GeneralReportDraft] = (
        generate_general_report_draft_from_context
    ),
    variant_order: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run two immutable arbitrary prompt snapshots from one prepared context."""

    validate_general_report_prompt_snapshot(
        version_a_prompt,
        version_a_digest,
        field_name="version_a_prompt",
    )
    validate_general_report_prompt_snapshot(
        version_b_prompt,
        version_b_digest,
        field_name="version_b_prompt",
    )
    context = prepare_context(
        source_text,
        primary_goal=primary_goal,
        model=model,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        style_flow_prompt=style_flow_prompt,
    )
    prompts = {
        "version_a": render_general_report_markdown_prompt(
            version_a_prompt,
            style_flow_prompt=style_flow_prompt,
        ),
        "version_b": render_general_report_markdown_prompt(
            version_b_prompt,
            style_flow_prompt=style_flow_prompt,
        ),
    }
    order = _resolve_pair_variant_order(variant_order)
    variants: dict[str, dict[str, Any]] = {}
    for variant in order:
        started_at = time.perf_counter()
        try:
            draft = generate_variant(context, markdown_prompt=prompts[variant])
            variants[variant] = {
                "status": "completed",
                "output": draft.model_dump(mode="json"),
                "payload": general_report_draft_to_payload(draft),
                "metrics": _draft_metrics(
                    draft,
                    latency_ms=round((time.perf_counter() - started_at) * 1000, 2),
                    forbidden_expressions=forbidden_expressions,
                ),
            }
        except Exception as exc:
            variants[variant] = {
                "status": "failed",
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                "metrics": {
                    "latency_ms": round(
                        (time.perf_counter() - started_at) * 1000,
                        2,
                    ),
                    "schema_valid": False,
                },
            }
    return {
        "prompt_key": GENERAL_REPORT_MARKDOWN_PROMPT_KEY,
        "version_a_digest": version_a_digest,
        "version_b_digest": version_b_digest,
        "context_digest": _context_digest(context),
        "variant_order": order,
        "variants": variants,
    }


def _resolve_variant_order(variant_order: Sequence[str] | None) -> list[str]:
    if variant_order is None:
        order = ["baseline", "candidate"]
        random.SystemRandom().shuffle(order)
        return order
    order = list(variant_order)
    if sorted(order) != ["baseline", "candidate"]:
        raise ValueError("variant_order must contain baseline and candidate exactly once.")
    return order


def _resolve_pair_variant_order(variant_order: Sequence[str] | None) -> list[str]:
    if variant_order is None:
        order = ["version_a", "version_b"]
        random.SystemRandom().shuffle(order)
        return order
    order = list(variant_order)
    if sorted(order) != ["version_a", "version_b"]:
        raise ValueError("variant_order must contain version_a and version_b exactly once.")
    return order


def _context_digest(context: GeneralReportGenerationContext) -> str:
    snapshot = {
        "source_sha256": _sha256_text(context.source_text),
        "primary_goal": context.primary_goal,
        "outline": context.outline.model_dump(mode="json"),
        "evidence_ids": [card.evidence_id for card in context.evidence_store.cards],
        "model": context.model,
        "content_budget": (
            context.content_budget.model_dump()
            if context.content_budget is not None
            else None
        ),
    }
    serialized = json.dumps(
        snapshot,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sha256_text(serialized)


def _draft_metrics(
    draft: GeneralReportDraft,
    *,
    latency_ms: float,
    forbidden_expressions: Sequence[str],
) -> dict[str, Any]:
    output = draft.model_dump(mode="json")
    serialized = json.dumps(output, ensure_ascii=False, sort_keys=True)
    upper_items = [
        item
        for section in draft.sections
        for item in section.upper_items
    ]
    lower_items = [
        item
        for upper_item in upper_items
        for item in upper_item.lower_items
    ]
    tables = [
        table
        for upper_item in upper_items
        for table in upper_item.tables
    ] + [
        table
        for lower_item in lower_items
        for table in lower_item.tables
    ]
    normalized_forbidden = [
        expression.strip()
        for expression in forbidden_expressions
        if expression.strip()
    ]
    return {
        "schema_valid": True,
        "payload_valid": True,
        "latency_ms": latency_ms,
        "output_sha256": _sha256_text(serialized),
        "character_count": len(serialized),
        "section_count": len(draft.sections),
        "upper_item_count": len(upper_items),
        "lower_item_count": len(lower_items),
        "list_item_count": sum(len(item.list_items) for item in upper_items),
        "table_count": len(tables),
        "forbidden_expression_hits": {
            expression: serialized.count(expression)
            for expression in normalized_forbidden
            if expression in serialized
        },
    }


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_sha256_digest(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)
