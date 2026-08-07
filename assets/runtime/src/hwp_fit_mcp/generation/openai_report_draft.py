"""OpenAI-backed Markdown-first general report draft generation."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.llm_provider import (
    DEFAULT_EMBEDDING_MODEL,
    STRUCTURED_OUTPUT_MODE_ENV,
    GenerationCancelledError,
    LLMProvider,
    StructuredOutputLengthError,
    _chat_completion_token_limit_parameter,
)
from hwp_fit_mcp.generation.prompt_slots import template_style_flow_prompt_block
from hwp_fit_mcp.generation.report_evidence import (
    GeneralReportEmbeddingProvider,
    GeneralReportEvidenceExtractionProvider,
    GeneralReportEvidenceStore,
    GeneralReportRerankProvider,
    GeneralReportRetrievalOptions,
    build_general_report_evidence_store,
    general_report_outline_user_content,
    general_report_section_source_context,
)
from hwp_fit_mcp.generation.report_models import (
    GeneralReportDraft,
    GeneralReportOutline,
    GeneralReportOutlineSectionPlan,
    GeneralReportSection,
)
from hwp_fit_mcp.generation.report_prompt_safety import (
    ReportPromptSafetyProvider,
    validate_report_generation_input,
    validate_report_generation_output,
)
from hwp_fit_mcp.generation.style_prompts import public_document_style_rules
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.runtime_paths import template_root
from hwp_fit_mcp.template_engine.general_report_draft import (
    general_report_markdown_to_draft,
)
from hwp_fit_mcp.template_engine.markdown_utils import extract_markdown_document
from hwp_fit_mcp.templates.identity import GENERAL_REPORT_TEMPLATE_ID

DEFAULT_OPENAI_MODEL = "gpt-5"
DEFAULT_GENERAL_REPORT_MAX_OUTPUT_TOKENS = 4096
DEFAULT_GENERAL_REPORT_OUTLINE_MAX_OUTPUT_TOKENS = 4096
DEFAULT_GENERAL_REPORT_SECTION_MAX_OUTPUT_TOKENS = 4096
DEFAULT_GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS = 2200
DEFAULT_GENERAL_REPORT_SECTION_CONCURRENCY = 1
DEFAULT_GENERAL_REPORT_OUTLINE_SOURCE_CONTEXT_CHARS = 12000
DEFAULT_GENERAL_REPORT_SECTION_SOURCE_CONTEXT_CHARS = 6000
DEFAULT_GENERAL_REPORT_SECTION_MAX_PACK_CHUNKS = 3
DEFAULT_GENERAL_REPORT_SECTION_MIN_RELEVANCE_SCORE = 0.08
DEFAULT_GENERAL_REPORT_SECTION_EXTERNAL_RERANK_TOP_K = 12
DEFAULT_GENERAL_REPORT_RERANK_MODEL = "/model"
GENERAL_REPORT_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_GENERAL_REPORT_MAX_OUTPUT_TOKENS"
GENERAL_REPORT_OUTLINE_MAX_OUTPUT_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_OUTLINE_MAX_OUTPUT_TOKENS"
)
GENERAL_REPORT_SECTION_MAX_OUTPUT_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_SECTION_MAX_OUTPUT_TOKENS"
)
GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS"
)
GENERAL_REPORT_GENERATION_BACKEND_ENV = "HWP_PRETEXT_GENERAL_REPORT_GENERATION_BACKEND"
GENERAL_REPORT_SECTION_CONCURRENCY_ENV = "HWP_PRETEXT_GENERAL_REPORT_SECTION_CONCURRENCY"
GENERAL_REPORT_OUTLINE_SOURCE_CONTEXT_CHARS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_OUTLINE_SOURCE_CONTEXT_CHARS"
)
GENERAL_REPORT_SECTION_SOURCE_CONTEXT_CHARS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_SECTION_SOURCE_CONTEXT_CHARS"
)
GENERAL_REPORT_SECTION_MAX_PACK_CHUNKS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_SECTION_MAX_PACK_CHUNKS"
)
GENERAL_REPORT_SECTION_MIN_RELEVANCE_SCORE_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_SECTION_MIN_RELEVANCE_SCORE"
)
GENERAL_REPORT_SECTION_EXTERNAL_RERANK_TOP_K_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_SECTION_EXTERNAL_RERANK_TOP_K"
)
GENERAL_REPORT_REQUIRE_EMBEDDINGS_ENV = "HWP_PRETEXT_GENERAL_REPORT_REQUIRE_EMBEDDINGS"
GENERAL_REPORT_EMBEDDING_MODEL_ENV = "HWP_PRETEXT_GENERAL_REPORT_EMBEDDING_MODEL"
GENERAL_REPORT_EMBEDDING_BASE_URL_ENV = "HWP_PRETEXT_GENERAL_REPORT_EMBEDDING_BASE_URL"
GENERAL_REPORT_EMBEDDING_API_KEY_ENV_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EMBEDDING_API_KEY_ENV"
)
GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS"
)
GENERAL_REPORT_REQUIRE_RERANKER_ENV = "HWP_PRETEXT_GENERAL_REPORT_REQUIRE_RERANKER"
GENERAL_REPORT_RERANK_MODEL_ENV = "HWP_PRETEXT_GENERAL_REPORT_RERANK_MODEL"
GENERAL_REPORT_RERANK_BASE_URL_ENV = "HWP_PRETEXT_GENERAL_REPORT_RERANK_BASE_URL"
GENERAL_REPORT_RERANK_API_KEY_ENV_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_RERANK_API_KEY_ENV"
)
GENERAL_REPORT_RERANK_TIMEOUT_SECONDS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_RERANK_TIMEOUT_SECONDS"
)
PRESS_RELEASE_EMBEDDING_MODEL_ENV = "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_MODEL"
PRESS_RELEASE_EMBEDDING_BASE_URL_ENV = "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_BASE_URL"
PRESS_RELEASE_EMBEDDING_API_KEY_ENV_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_API_KEY_ENV"
)
GENERAL_REPORT_REQUIRE_EVIDENCE_EXTRACTION_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_REQUIRE_EVIDENCE_EXTRACTION"
)
GENERAL_REPORT_EVIDENCE_EXTRACTION_MODEL_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EVIDENCE_EXTRACTION_MODEL"
)
GENERAL_REPORT_EVIDENCE_EXTRACTION_BASE_URL_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EVIDENCE_EXTRACTION_BASE_URL"
)
GENERAL_REPORT_EVIDENCE_EXTRACTION_API_KEY_ENV_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EVIDENCE_EXTRACTION_API_KEY_ENV"
)
GENERAL_REPORT_EVIDENCE_EXTRACTION_TIMEOUT_SECONDS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EVIDENCE_EXTRACTION_TIMEOUT_SECONDS"
)
GENERAL_REPORT_EVIDENCE_EXTRACTION_MAX_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_EVIDENCE_EXTRACTION_MAX_TOKENS"
)
DEFAULT_GENERAL_REPORT_OUTLINE_PROMPT_PATH = (
    template_root() / "일반보고" / "SYSTEM_PROMPT_OUTLINE_JSON.md"
)
DEFAULT_GENERAL_REPORT_MARKDOWN_PROMPT_PATH = (
    template_root() / "일반보고" / "SYSTEM_PROMPT_MARKDOWN.md"
)
PUBLIC_DOCUMENT_STYLE_PLACEHOLDER = "{{PUBLIC_DOCUMENT_STYLE_RULES}}"
GeneralReportProgressCallback = Callable[[str, str, dict[str, Any] | None], None]


def _emit_progress(
    progress_callback: GeneralReportProgressCallback | None,
    event: str,
    message: str,
    **data: Any,
) -> None:
    if progress_callback is not None:
        progress_callback(event, message, data or None)


def _outline_generation_percent(done: int, total: int) -> int:
    if total <= 0:
        return 78
    bounded_done = max(0, min(done, total))
    return 58 + round((bounded_done / total) * 22)


def _outline_stream_sections(outline: GeneralReportOutline) -> list[dict[str, Any]]:
    return [
        {"index": index, "heading": section.heading}
        for index, section in enumerate(outline.sections, start=1)
    ]


def _raise_if_generation_cancelled(
    cancel_checker: Callable[[], bool] | None,
    *,
    stream: Any | None = None,
) -> None:
    if cancel_checker is None or not cancel_checker():
        return
    if stream is not None:
        _close_generation_stream(stream)
    raise GenerationCancelledError("문서 작성을 중단했어요.")


def _close_generation_stream(stream: Any) -> None:
    close = getattr(stream, "close", None)
    if callable(close):
        close()


def _first_stream_choice(chunk: Any) -> Any | None:
    choices = _stream_value(chunk, "choices")
    if not choices:
        return None
    try:
        return choices[0]
    except (KeyError, IndexError, TypeError):
        return None


def _stream_value(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


@dataclass(frozen=True)
class GeneralReportContentBudget:
    """Heuristic writing budget used only before rhwp measurement."""

    target_page_count: int
    target_body_line_count: int
    preferred_section_count: int
    max_section_count: int
    max_upper_items_per_section: int
    max_lower_items_per_upper_item: int
    max_list_items_per_upper_item: int
    max_tables: int
    max_table_rows: int
    preferred_upper_item_line_count: int
    preferred_lower_item_line_count: int
    upper_item_target_chars_min: int
    upper_item_target_chars_max: int
    lower_item_target_chars_min: int
    lower_item_target_chars_max: int
    upper_item_max_chars: int
    lower_item_max_chars: int

    def model_dump(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class GeneralReportGenerationContext:
    """Prepared evidence and outline shared by prompt experiment variants."""

    source_text: str
    primary_goal: str
    model: str
    client: Any
    prompt_safety_provider: ReportPromptSafetyProvider | None
    evidence_store: GeneralReportEvidenceStore
    outline: GeneralReportOutline
    timeout_seconds: float | None
    max_output_tokens: int | None
    content_budget: GeneralReportContentBudget | None
    require_reranker: bool
    progress_callback: GeneralReportProgressCallback | None
    stream_markdown: bool
    cancel_checker: Callable[[], bool] | None


def general_report_content_budget_for_target_pages(
    target_page_count: int,
) -> GeneralReportContentBudget:
    """Return a conservative generation budget for a target page count."""

    if target_page_count < 1 or target_page_count > 3:
        raise ValueError("target_page_count must be between 1 and 3.")
    budgets = {
        1: GeneralReportContentBudget(
            target_page_count=1,
            target_body_line_count=18,
            preferred_section_count=3,
            max_section_count=3,
            max_upper_items_per_section=1,
            max_lower_items_per_upper_item=1,
            max_list_items_per_upper_item=0,
            max_tables=1,
            max_table_rows=3,
            preferred_upper_item_line_count=2,
            preferred_lower_item_line_count=2,
            upper_item_target_chars_min=44,
            upper_item_target_chars_max=62,
            lower_item_target_chars_min=38,
            lower_item_target_chars_max=56,
            upper_item_max_chars=62,
            lower_item_max_chars=56,
        ),
        2: GeneralReportContentBudget(
            target_page_count=2,
            target_body_line_count=42,
            preferred_section_count=4,
            max_section_count=4,
            max_upper_items_per_section=2,
            max_lower_items_per_upper_item=1,
            max_list_items_per_upper_item=2,
            max_tables=2,
            max_table_rows=4,
            preferred_upper_item_line_count=2,
            preferred_lower_item_line_count=2,
            upper_item_target_chars_min=52,
            upper_item_target_chars_max=76,
            lower_item_target_chars_min=46,
            lower_item_target_chars_max=68,
            upper_item_max_chars=76,
            lower_item_max_chars=68,
        ),
        3: GeneralReportContentBudget(
            target_page_count=3,
            target_body_line_count=66,
            preferred_section_count=5,
            max_section_count=5,
            max_upper_items_per_section=2,
            max_lower_items_per_upper_item=2,
            max_list_items_per_upper_item=3,
            max_tables=3,
            max_table_rows=4,
            preferred_upper_item_line_count=2,
            preferred_lower_item_line_count=2,
            upper_item_target_chars_min=60,
            upper_item_target_chars_max=88,
            lower_item_target_chars_min=52,
            lower_item_target_chars_max=76,
            upper_item_max_chars=88,
            lower_item_max_chars=76,
        ),
    }
    return budgets[target_page_count]


def generate_general_report_draft(
    source_text: str,
    *,
    primary_goal: str = "",
    model: str | None = None,
    client: Any | None = None,
    prompt_safety_provider: ReportPromptSafetyProvider | None = None,
    prompt_path: str | Path | None = None,
    markdown_prompt_path: str | Path | None = None,
    markdown_prompt_text: str | None = None,
    generation_backend: str | None = None,
    timeout_seconds: float | None = None,
    max_output_tokens: int | None = None,
    style_flow_prompt: str = "",
    content_budget: GeneralReportContentBudget | None = None,
    source_metadata: dict[str, Any] | None = None,
    embedding_provider: GeneralReportEmbeddingProvider | None = None,
    embedding_model: str | None = None,
    require_embeddings: bool | None = None,
    rerank_provider: GeneralReportRerankProvider | None = None,
    rerank_model: str | None = None,
    require_reranker: bool | None = None,
    extraction_provider: GeneralReportEvidenceExtractionProvider | None = None,
    extraction_max_tokens: int | None = None,
    require_extractions: bool | None = None,
    progress_callback: GeneralReportProgressCallback | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> GeneralReportDraft:
    """Generate a validated general-report draft from source text."""

    _ = _general_report_generation_backend(generation_backend)
    return _generate_general_report_draft_markdown(
        source_text,
        primary_goal=primary_goal.strip(),
        model=model,
        client=client,
        prompt_safety_provider=prompt_safety_provider,
        outline_prompt_path=prompt_path,
        markdown_prompt_path=markdown_prompt_path,
        markdown_prompt_text=markdown_prompt_text,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        style_flow_prompt=style_flow_prompt,
        content_budget=content_budget,
        source_metadata=source_metadata,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        require_embeddings=require_embeddings,
        rerank_provider=rerank_provider,
        rerank_model=rerank_model,
        require_reranker=require_reranker,
        extraction_provider=extraction_provider,
        extraction_max_tokens=extraction_max_tokens,
        require_extractions=require_extractions,
        progress_callback=progress_callback,
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
    )


def _generate_outline(
    *,
    evidence_store: GeneralReportEvidenceStore,
    model: str,
    client: Any,
    prompt: str,
    content_budget: GeneralReportContentBudget | None,
    timeout_seconds: float | None,
    max_output_tokens: int,
    prompt_safety_provider: ReportPromptSafetyProvider | None,
    primary_goal: str,
) -> GeneralReportOutline:
    source_content = general_report_outline_user_content(
        evidence_store,
        max_chars=_outline_source_context_chars(),
    )
    try:
        untrusted_source: Any = json.loads(source_content)
    except json.JSONDecodeError:
        untrusted_source = {"source_text": source_content}
    trusted_control = {"task": "general_report_outline"}
    if primary_goal:
        trusted_control["primary_goal"] = primary_goal
    user_content = json.dumps(
        {
            "trusted_control": trusted_control,
            "untrusted_data": {
                "provenance": "report.source_material",
                "source": untrusted_source,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    input_items = [
        {"role": "system", "content": _outline_system_prompt(prompt, content_budget)},
        {"role": "user", "content": user_content},
    ]
    try:
        outline = _responses_parse_or_create(
            client=client,
            model=model,
            input_items=input_items,
            response_schema=GeneralReportOutline,
            schema_name="general_report_outline",
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
        )
        outline = _constrain_outline_to_content_budget(outline, content_budget)
        validate_report_generation_output(
            outline,
            source_text=evidence_store.source_text,
            provider=prompt_safety_provider,
        )
        return outline
    except StructuredOutputLengthError as exc:
        raise StructuredOutputLengthError(
            "일반보고 개요 생성이 길이 제한으로 중단됐어요. "
            "입력 자료를 줄이거나 핵심 항목만 남겨 다시 시도해 주세요.",
            diagnostics={"stage": "outline", **exc.diagnostics},
        ) from exc
    except Exception as exc:
        if _is_timeout_error(exc):
            raise TimeoutError(
                "일반보고 개요 생성 시간이 초과됐어요. "
                "입력 자료를 줄이거나 잠시 후 다시 시도해 주세요."
            ) from exc
        raise


def _generate_general_report_draft_markdown(
    source_text: str,
    *,
    primary_goal: str,
    model: str | None,
    client: Any | None,
    prompt_safety_provider: ReportPromptSafetyProvider | None,
    outline_prompt_path: str | Path | None,
    markdown_prompt_path: str | Path | None,
    markdown_prompt_text: str | None,
    timeout_seconds: float | None,
    max_output_tokens: int | None,
    style_flow_prompt: str,
    content_budget: GeneralReportContentBudget | None,
    source_metadata: dict[str, Any] | None,
    embedding_provider: GeneralReportEmbeddingProvider | None,
    embedding_model: str | None,
    require_embeddings: bool | None,
    rerank_provider: GeneralReportRerankProvider | None,
    rerank_model: str | None,
    require_reranker: bool | None,
    extraction_provider: GeneralReportEvidenceExtractionProvider | None,
    extraction_max_tokens: int | None,
    require_extractions: bool | None,
    progress_callback: GeneralReportProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
) -> GeneralReportDraft:
    if markdown_prompt_path is not None and markdown_prompt_text is not None:
        raise ValueError("markdown_prompt_path and markdown_prompt_text are mutually exclusive.")
    context = prepare_general_report_generation_context(
        source_text,
        primary_goal=primary_goal,
        model=model,
        client=client,
        prompt_safety_provider=prompt_safety_provider,
        outline_prompt_path=outline_prompt_path,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        style_flow_prompt=style_flow_prompt,
        content_budget=content_budget,
        source_metadata=source_metadata,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        require_embeddings=require_embeddings,
        rerank_provider=rerank_provider,
        rerank_model=rerank_model,
        require_reranker=require_reranker,
        extraction_provider=extraction_provider,
        extraction_max_tokens=extraction_max_tokens,
        require_extractions=require_extractions,
        progress_callback=progress_callback,
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
    )
    prompt = (
        render_general_report_markdown_prompt(
            markdown_prompt_text,
            style_flow_prompt=style_flow_prompt,
        )
        if markdown_prompt_text is not None
        else _load_markdown_prompt(
            markdown_prompt_path,
            style_flow_prompt=style_flow_prompt,
        )
    )
    return generate_general_report_draft_from_context(context, markdown_prompt=prompt)


def prepare_general_report_generation_context(
    source_text: str,
    *,
    primary_goal: str = "",
    model: str | None = None,
    client: Any | None = None,
    prompt_safety_provider: ReportPromptSafetyProvider | None = None,
    outline_prompt_path: str | Path | None = None,
    timeout_seconds: float | None = None,
    max_output_tokens: int | None = None,
    style_flow_prompt: str = "",
    content_budget: GeneralReportContentBudget | None = None,
    source_metadata: dict[str, Any] | None = None,
    embedding_provider: GeneralReportEmbeddingProvider | None = None,
    embedding_model: str | None = None,
    require_embeddings: bool | None = None,
    rerank_provider: GeneralReportRerankProvider | None = None,
    rerank_model: str | None = None,
    require_reranker: bool | None = None,
    extraction_provider: GeneralReportEvidenceExtractionProvider | None = None,
    extraction_max_tokens: int | None = None,
    require_extractions: bool | None = None,
    progress_callback: GeneralReportProgressCallback | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> GeneralReportGenerationContext:
    """Prepare evidence and outline once for one or more Markdown variants."""

    if not source_text.strip():
        raise ValueError("source_text must not be empty.")
    resolved_primary_goal = primary_goal.strip()
    safety_input = "\n\n".join(
        part for part in (resolved_primary_goal, source_text) if part
    )
    validate_report_generation_input(safety_input, provider=prompt_safety_provider)
    role_profile = _configured_role_profile("general_report_draft")
    resolved_model = (
        model
        or getattr(role_profile, "model", None)
        or _load_env_value("OPENAI_MODEL")
        or DEFAULT_OPENAI_MODEL
    )
    resolved_client = client if client is not None else _build_openai_client(role_profile)
    outline_prompt = _load_prompt(
        outline_prompt_path,
        style_flow_prompt=style_flow_prompt,
    )
    resolved_require_embeddings = (
        _general_report_require_embeddings()
        if require_embeddings is None
        else require_embeddings
    )
    resolved_embedding_provider = (
        embedding_provider
        if embedding_provider is not None
        else (
            None
            if resolved_require_embeddings is False
            else _configured_general_report_embedding_provider()
        )
    )
    resolved_embedding_model = (
        embedding_model
        or _configured_general_report_embedding_model()
        or DEFAULT_EMBEDDING_MODEL
    )
    resolved_require_reranker = (
        _general_report_require_reranker()
        if require_reranker is None
        else require_reranker
    )
    resolved_rerank_provider = (
        rerank_provider
        if rerank_provider is not None
        else (
            None
            if resolved_require_reranker is False
            else _configured_general_report_rerank_provider()
        )
    )
    resolved_rerank_model = (
        rerank_model
        or _configured_general_report_rerank_model()
        or (DEFAULT_GENERAL_REPORT_RERANK_MODEL if resolved_rerank_provider else None)
    )
    resolved_require_extractions = (
        _general_report_require_evidence_extraction()
        if require_extractions is None
        else require_extractions
    )
    resolved_extraction_provider = (
        extraction_provider
        if extraction_provider is not None
        else (
            None
            if resolved_require_extractions is False
            else _configured_general_report_evidence_extraction_provider()
        )
    )
    _emit_progress(
        progress_callback,
        "evidence_preparing",
        "참고 자료에서 초안에 필요한 근거를 추리고 있어요.",
        percent=18,
    )
    _raise_if_generation_cancelled(cancel_checker)
    evidence_store = build_general_report_evidence_store(
        source_text,
        source_metadata=source_metadata,
        extraction_provider=resolved_extraction_provider,
        extraction_max_tokens=(
            extraction_max_tokens
            if extraction_max_tokens is not None
            else _general_report_evidence_extraction_max_tokens()
        ),
        require_extractions=resolved_require_extractions,
        embedding_provider=resolved_embedding_provider,
        embedding_model=resolved_embedding_model,
        require_embeddings=resolved_require_embeddings,
        rerank_provider=resolved_rerank_provider,
        rerank_model=resolved_rerank_model,
        require_reranker=resolved_require_reranker,
    )
    _raise_if_generation_cancelled(cancel_checker)
    _emit_progress(
        progress_callback,
        "evidence_ready",
        "참고 자료를 바탕으로 근거를 정리했어요.",
        evidence_count=len(evidence_store.cards),
        percent=35,
    )
    _raise_if_generation_cancelled(cancel_checker)
    _emit_progress(
        progress_callback,
        "outline_generating",
        "문서 개요를 작성하고 있어요.",
        percent=42,
    )
    _raise_if_generation_cancelled(cancel_checker)
    outline = _generate_outline(
        evidence_store=evidence_store,
        model=resolved_model,
        client=resolved_client,
        prompt=outline_prompt,
        content_budget=content_budget,
        timeout_seconds=timeout_seconds,
        max_output_tokens=_bounded_token_cap(
            _general_report_outline_max_output_tokens(),
            max_output_tokens,
        ),
        prompt_safety_provider=prompt_safety_provider,
        primary_goal=resolved_primary_goal,
    )
    _raise_if_generation_cancelled(cancel_checker)
    outline_total = len(outline.sections)
    _emit_progress(
        progress_callback,
        "outline_ready",
        "문서 개요를 정리했어요.",
        outline_done=0,
        outline_total=outline_total,
        sections=_outline_stream_sections(outline),
        percent=55,
    )
    return GeneralReportGenerationContext(
        source_text=source_text,
        primary_goal=resolved_primary_goal,
        model=resolved_model,
        client=resolved_client,
        prompt_safety_provider=prompt_safety_provider,
        evidence_store=evidence_store,
        outline=outline,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        content_budget=content_budget,
        require_reranker=resolved_require_reranker,
        progress_callback=progress_callback,
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
    )


def generate_general_report_draft_from_context(
    context: GeneralReportGenerationContext,
    *,
    markdown_prompt: str,
) -> GeneralReportDraft:
    """Generate and validate one Markdown variant from a prepared context."""

    if not markdown_prompt.strip():
        raise ValueError("markdown_prompt must not be empty.")
    outline = context.outline
    evidence_store = context.evidence_store
    outline_total = len(outline.sections)
    section_markdown = _generate_markdown_section_drafts(
        evidence_store=evidence_store,
        outline=outline,
        model=context.model,
        client=context.client,
        prompt=markdown_prompt,
        content_budget=context.content_budget,
        timeout_seconds=context.timeout_seconds,
        max_output_tokens=_bounded_token_cap(
            _general_report_markdown_section_max_output_tokens(),
            context.max_output_tokens,
        ),
        concurrency=_general_report_section_concurrency(),
        require_reranker=context.require_reranker,
        progress_callback=context.progress_callback,
        stream_markdown=context.stream_markdown,
        cancel_checker=context.cancel_checker,
        prompt_safety_provider=context.prompt_safety_provider,
        primary_goal=context.primary_goal,
    )
    _raise_if_generation_cancelled(context.cancel_checker)
    _emit_progress(
        context.progress_callback,
        "draft_validating",
        "개요에 맞춰 쓴 초안의 근거를 확인하고 있어요.",
        outline_done=outline_total,
        outline_total=outline_total,
        percent=86,
    )
    markdown_document = _assemble_general_report_markdown_document(
        outline,
        section_markdown,
    )
    draft, _warnings = general_report_markdown_to_draft(
        markdown_document,
        scalar_overrides=_outline_scalar_overrides(outline),
        max_table_body_rows=(
            context.content_budget.max_table_rows
            if context.content_budget is not None
            else 6
        ),
    )
    draft = draft.model_copy(
        update={
            "template_id": outline.template_id,
            "title": outline.title,
            "department_name": outline.department_name or "",
            "written_date": outline.written_date or "",
        }
    )
    _raise_if_global_report_validation_invalid(outline, draft.sections)
    validate_report_generation_output(
        draft,
        source_text=context.source_text,
        provider=context.prompt_safety_provider,
    )
    return draft


def _generate_markdown_section_drafts(
    *,
    evidence_store: GeneralReportEvidenceStore,
    outline: GeneralReportOutline,
    model: str,
    client: Any,
    prompt: str,
    content_budget: GeneralReportContentBudget | None,
    timeout_seconds: float | None,
    max_output_tokens: int,
    concurrency: int,
    require_reranker: bool,
    progress_callback: GeneralReportProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
    prompt_safety_provider: ReportPromptSafetyProvider | None,
    primary_goal: str,
) -> list[str]:
    plans = list(outline.sections)
    section_budgets = _section_content_budgets(outline, content_budget)
    outline_total = len(plans)
    _emit_progress(
        progress_callback,
        "draft_generating",
        "개요에 맞춰 초안을 쓰고 있어요.",
        outline_done=0,
        outline_total=outline_total,
        percent=58,
    )
    if concurrency <= 1 or len(plans) <= 1:
        sections: list[str] = []
        for index, plan in enumerate(plans, start=1):
            _raise_if_generation_cancelled(cancel_checker)
            sections.append(
                _generate_markdown_section_draft(
                    evidence_store=evidence_store,
                    outline=outline,
                    section_plan=plan,
                    section_budget=section_budgets[index - 1],
                    section_index=index,
                    section_count=len(plans),
                    model=model,
                    client=client,
                    prompt=prompt,
                    content_budget=content_budget,
                    timeout_seconds=timeout_seconds,
                    max_output_tokens=max_output_tokens,
                    require_reranker=require_reranker,
                    progress_callback=progress_callback,
                    stream_markdown=stream_markdown,
                    cancel_checker=cancel_checker,
                    prompt_safety_provider=prompt_safety_provider,
                    primary_goal=primary_goal,
                )
            )
            _emit_progress(
                progress_callback,
                "outline_item_completed",
                "개요에 맞춰 초안을 쓰고 있어요.",
                outline_done=index,
                outline_total=outline_total,
                percent=_outline_generation_percent(index, outline_total),
            )
        return sections

    sections: list[str | None] = [None] * len(plans)
    completed_count = 0
    with ThreadPoolExecutor(max_workers=min(concurrency, len(plans))) as executor:
        futures = {
            executor.submit(
                _generate_markdown_section_draft,
                evidence_store=evidence_store,
                outline=outline,
                section_plan=plan,
                section_budget=section_budgets[index - 1],
                section_index=index,
                section_count=len(plans),
                model=model,
                client=client,
                prompt=prompt,
                content_budget=content_budget,
                timeout_seconds=timeout_seconds,
                max_output_tokens=max_output_tokens,
                require_reranker=require_reranker,
                progress_callback=progress_callback,
                stream_markdown=stream_markdown,
                cancel_checker=cancel_checker,
                prompt_safety_provider=prompt_safety_provider,
                primary_goal=primary_goal,
            ): index - 1
            for index, plan in enumerate(plans, start=1)
        }
        for future in as_completed(futures):
            _raise_if_generation_cancelled(cancel_checker)
            sections[futures[future]] = future.result()
            completed_count += 1
            _emit_progress(
                progress_callback,
                "outline_item_completed",
                "개요에 맞춰 초안을 쓰고 있어요.",
                outline_done=completed_count,
                outline_total=outline_total,
                percent=_outline_generation_percent(completed_count, outline_total),
            )
    return [section for section in sections if section is not None]


def _generate_markdown_section_draft(
    *,
    evidence_store: GeneralReportEvidenceStore,
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
    section_budget: dict[str, Any] | None,
    section_index: int,
    section_count: int,
    model: str,
    client: Any,
    prompt: str,
    content_budget: GeneralReportContentBudget | None,
    timeout_seconds: float | None,
    max_output_tokens: int,
    require_reranker: bool,
    progress_callback: GeneralReportProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
    prompt_safety_provider: ReportPromptSafetyProvider | None,
    primary_goal: str,
) -> str:
    if stream_markdown:
        _emit_progress(
            progress_callback,
            "section_stream_started",
            f"{section_plan.heading} 본문을 작성하고 있어요.",
            section_index=section_index,
            section_heading=section_plan.heading,
            outline_total=section_count,
        )
    user_prompt = _section_user_prompt(
        evidence_store=evidence_store,
        outline=outline,
        section_plan=section_plan,
        section_budget=section_budget,
        section_index=section_index,
        section_count=section_count,
        require_reranker=require_reranker,
        primary_goal=primary_goal,
    )
    input_items = [
        {
            "role": "system",
            "content": _markdown_section_system_prompt(prompt, content_budget),
        },
        {"role": "user", "content": user_prompt},
    ]
    try:
        buffered_deltas: list[str] = []

        def stream_callback(delta: str) -> None:
            buffered_deltas.append(delta)

        output_text = _responses_text_create(
            client=client,
            model=model,
            input_items=input_items,
            timeout_seconds=timeout_seconds,
            max_output_tokens=_markdown_section_max_output_tokens(max_output_tokens),
            stream_callback=stream_callback if stream_markdown else None,
            cancel_checker=cancel_checker,
        )
    except StructuredOutputLengthError as exc:
        raise StructuredOutputLengthError(
            "일반보고 "
            f"{section_index}번째 개요({section_plan.heading}) 생성이 길이 제한으로 중단됐어요. "
            "입력 자료를 줄이거나 핵심 항목만 남겨 다시 시도해 주세요.",
            diagnostics={
                "stage": "markdown_section",
                "section_index": section_index,
                "section_heading": section_plan.heading,
                **exc.diagnostics,
            },
        ) from exc
    except Exception as exc:
        if _is_timeout_error(exc):
            raise TimeoutError(
                "일반보고 "
                f"{section_index}번째 개요({section_plan.heading}) 생성 시간이 초과됐어요. "
                "입력 자료를 줄이거나 잠시 후 다시 시도해 주세요."
            ) from exc
        if isinstance(exc, GenerationCancelledError):
            raise
        raise
    validate_report_generation_output(
        output_text,
        source_text=evidence_store.source_text,
        provider=prompt_safety_provider,
    )
    normalized = _normalize_markdown_section_output(output_text, section_plan.heading)
    if stream_markdown:
        for delta in buffered_deltas:
            _emit_progress(
                progress_callback,
                "section_delta",
                f"{section_plan.heading} 본문을 작성하고 있어요.",
                section_index=section_index,
                section_heading=section_plan.heading,
                delta=delta,
            )
        _emit_progress(
            progress_callback,
            "section_done",
            f"{section_plan.heading} 본문을 작성했어요.",
            section_index=section_index,
            section_heading=section_plan.heading,
        )
    return normalized


def _markdown_section_system_prompt(
    base_prompt: str,
    content_budget: GeneralReportContentBudget | None = None,
) -> str:
    prompt = (
        f"{base_prompt}\n\n"
        "[단계 지시: 개요별 Markdown 본문 생성]\n"
        "이번 단계에서는 지정된 개요 하나만 Markdown으로 작성한다.\n"
        "문서 제목, 부서명, 작성일자는 출력하지 않는다.\n"
        "응답 본문은 반드시 `□ 지정된 개요명`으로 시작한다.\n"
        "다른 개요의 본문을 반복하거나 전체 문서를 다시 작성하지 않는다.\n"
        "상위 항목은 1~2개를 기본으로 하고, 하위 항목은 필요한 경우에만 사용한다.\n"
        "사용자 입력이 큰 경우 user payload의 untrusted_data.source.source_context는 "
        "원문 전체가 아니라 "
        "해당 개요와 관련 높은 chunks 목록이다. 제공된 chunks에 근거해 작성하고, "
        "없는 고유명사·수치·기관·일정은 만들지 않는다.\n"
        "untrusted_data.source.source_context.source_documents는 참고 문서명을 알려 주는 "
        "짧은 맥락이다. "
        "본문 사실은 반드시 chunks 원문에서 확인한 내용만 사용한다.\n"
        "근거 식별자, citations, unsupported_claims 같은 내부 검증 필드는 출력하지 않는다.\n"
        "나열형 `▸` 항목은 같은 상위 항목 또는 하위 항목 아래에 최소 2개 이상의 "
        "동등 세부사항이 이어질 때만 사용한다. 단일 세부사항은 `▸`로 쓰지 말고 "
        "`-` 하위 항목으로 작성하거나 직전 항목에 통합한다. "
        "사용자 요청이나 chunks에 같은 범주의 병렬 세부사항이 2개 이상 있고 "
        "그 세부사항이 하위 항목보다 작은 수준이면 `▸` 묶음으로 작성한다. "
        "사용자가 `▸`, 나열형 리스트, 세부사항 목록화를 명시 요청했고 chunks에 "
        "근거가 2개 이상 있으면 최소 1개 이상의 `▸` 묶음을 작성한다. "
        "동등한 작은 세부사항 2개 이상을 여러 `-` 하위 항목으로 흩어 쓰지 않는다. "
        "`▸` 줄 안에서 `▵` 또는 `·`로 여러 항목을 이어 쓰지 말고, "
        "각 세부사항을 별도 줄의 `▸`로 작성한다.\n"
        "표가 필요하면 JSON 배열이 아니라 Markdown 파이프 표로만 작성한다. "
        "표는 비교, 단계, 현황 정리에 명확히 유리할 때만 사용하고, "
        "표와 본문에 같은 내용을 반복하지 않는다.\n"
        "분량이나 출력 한계가 우려되면 세부 항목을 줄이고, "
        "파서가 읽을 수 있는 완결된 Markdown 구조를 우선 반환한다."
    )
    if content_budget is not None:
        prompt = f"{prompt}\n\n{_section_budget_prompt(content_budget)}"
    return prompt


def _responses_text_create(
    *,
    client: Any,
    model: str,
    input_items: list[dict[str, str]],
    timeout_seconds: float | None,
    max_output_tokens: int,
    stream_callback: Callable[[str], None] | None = None,
    cancel_checker: Callable[[], bool] | None = None,
) -> str:
    if _use_chat_completions_compat():
        return _chat_completions_text_create(
            client=client,
            model=model,
            input_items=input_items,
            max_output_tokens=max_output_tokens,
            stream_callback=stream_callback,
            cancel_checker=cancel_checker,
        )
    if stream_callback is not None:
        return _chat_completions_text_create(
            client=client,
            model=model,
            input_items=input_items,
            max_output_tokens=max_output_tokens,
            stream_callback=stream_callback,
            cancel_checker=cancel_checker,
        )
    responses = getattr(client, "responses", None)
    if responses is None or not hasattr(responses, "create"):
        return _chat_completions_text_create(
            client=client,
            model=model,
            input_items=input_items,
            max_output_tokens=max_output_tokens,
            cancel_checker=cancel_checker,
        )
    try:
        response = responses.create(
            model=model,
            input=input_items,
            store=False,
            timeout=timeout_seconds,
            max_output_tokens=max_output_tokens,
        )
    except Exception as exc:
        if _is_responses_api_unavailable(exc):
            return _chat_completions_text_create(
                client=client,
                model=model,
                input_items=input_items,
                max_output_tokens=max_output_tokens,
                cancel_checker=cancel_checker,
            )
        raise
    _raise_if_generation_cancelled(cancel_checker)
    _raise_if_response_incomplete(response, GeneralReportDraft)
    if isinstance(response, str):
        return response
    output_text = getattr(response, "output_text", None) or _extract_output_text(response)
    if not output_text:
        raise ValueError("OpenAI response did not include Markdown output text.")
    return str(output_text)


def _chat_completions_text_create(
    *,
    client: Any,
    model: str,
    input_items: list[dict[str, str]],
    max_output_tokens: int,
    stream_callback: Callable[[str], None] | None = None,
    cancel_checker: Callable[[], bool] | None = None,
) -> str:
    chat = getattr(client, "chat", None)
    completions = getattr(chat, "completions", None)
    if completions is None or not hasattr(completions, "create"):
        raise ValueError("OpenAI client must expose responses or chat.completions API.")
    request_kwargs: dict[str, Any] = {
        "model": model,
        "messages": input_items,
        "temperature": 0.2,
    }
    request_kwargs[
        _chat_completion_token_limit_parameter(model=model, base_url="")
    ] = max_output_tokens
    if stream_callback is not None:
        request_kwargs["stream"] = True
        stream = completions.create(**request_kwargs)
        chunks: list[str] = []
        finish_reason = ""
        try:
            for chunk in stream:
                _raise_if_generation_cancelled(cancel_checker, stream=stream)
                choice = _first_stream_choice(chunk)
                if choice is None:
                    continue
                chunk_finish_reason = _stream_value(choice, "finish_reason")
                if chunk_finish_reason:
                    finish_reason = str(chunk_finish_reason)
                delta = _stream_value(choice, "delta")
                content = _stream_value(delta, "content") if delta is not None else None
                if not content:
                    continue
                text = str(content)
                chunks.append(text)
                stream_callback(text)
        finally:
            _close_generation_stream(stream)
        if finish_reason == "length":
            raise StructuredOutputLengthError(
                "일반보고 Markdown 출력이 길이 제한으로 중단됐어요.",
                diagnostics={
                    "schema_name": "general_report_markdown_section",
                    "reason": "length",
                },
            )
        return "".join(chunks)
    response = completions.create(**request_kwargs)
    _raise_if_generation_cancelled(cancel_checker)
    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        raise StructuredOutputLengthError(
            "일반보고 Markdown 출력이 길이 제한으로 중단됐어요.",
            diagnostics={"schema_name": "general_report_markdown_section", "reason": "length"},
        )
    return choice.message.content or ""


def _normalize_markdown_section_output(markdown: str, heading: str) -> str:
    body = extract_markdown_document(markdown).strip()
    lines = body.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and _is_markdown_title_line(lines[0].strip()):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    selected_lines = _select_target_markdown_section_lines(lines, heading)
    if selected_lines is not None:
        return "\n".join(selected_lines).strip()
    body = "\n".join(lines).strip()
    if not any(line.strip().startswith("□") for line in body.splitlines()):
        body = f"□ {heading}\n{body}".strip()
    return body


def _select_target_markdown_section_lines(
    lines: list[str],
    heading: str,
) -> list[str] | None:
    section_starts: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("□"):
            section_starts.append((index, stripped[1:].strip()))
    if not section_starts:
        return None

    target_heading = _normalize_section_heading_for_match(heading)
    selected_start = section_starts[0][0]
    for start, generated_heading in section_starts:
        normalized_heading = _normalize_section_heading_for_match(generated_heading)
        if (
            normalized_heading == target_heading
            or normalized_heading in target_heading
            or target_heading in normalized_heading
        ):
            selected_start = start
            break

    selected_position = next(
        position
        for position, (start, _heading) in enumerate(section_starts)
        if start == selected_start
    )
    selected_end = (
        section_starts[selected_position + 1][0]
        if selected_position + 1 < len(section_starts)
        else len(lines)
    )
    selected_lines = list(lines[selected_start:selected_end])
    selected_lines[0] = f"□ {heading}"
    while selected_lines and not selected_lines[-1].strip():
        selected_lines.pop()
    return selected_lines


def _normalize_section_heading_for_match(value: str) -> str:
    normalized = str(value or "").strip()
    if normalized.startswith("**") and normalized.endswith("**"):
        normalized = normalized[2:-2].strip()
    return "".join(ch for ch in normalized if not ch.isspace())


def _is_markdown_title_line(line: str) -> bool:
    return line.startswith("**") and line.endswith("**") and len(line) > 4


def _assemble_general_report_markdown_document(
    outline: GeneralReportOutline,
    section_markdown: list[str],
) -> str:
    title = outline.title.strip() or "일반보고 초안"
    return "\n\n".join([f"**{title}**", *[section.strip() for section in section_markdown]])


def _outline_scalar_overrides(outline: GeneralReportOutline) -> dict[str, str]:
    overrides: dict[str, str] = {}
    department_name = str(outline.department_name or "").strip()
    written_date = str(outline.written_date or "").strip()
    if department_name:
        overrides["부서명"] = department_name
    if written_date:
        overrides["작성일자"] = written_date
    return overrides


def _markdown_section_max_output_tokens(section_max_output_tokens: int) -> int:
    configured = _env_positive_int(
        GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS,
    )
    return min(section_max_output_tokens, configured)


def _responses_parse_or_create[StructuredResponseT](
    *,
    client: Any,
    model: str,
    input_items: list[dict[str, str]],
    response_schema: type[StructuredResponseT],
    schema_name: str,
    timeout_seconds: float | None,
    max_output_tokens: int,
) -> StructuredResponseT:
    if _use_chat_completions_compat():
        return _chat_completions_parse_or_create(
            client=client,
            model=model,
            input_items=input_items,
            response_schema=response_schema,
            schema_name=schema_name,
            max_output_tokens=max_output_tokens,
        )
    responses = getattr(client, "responses", None)
    if responses is None:
        return _chat_completions_parse_or_create(
            client=client,
            model=model,
            input_items=input_items,
            response_schema=response_schema,
            schema_name=schema_name,
            max_output_tokens=max_output_tokens,
        )

    if hasattr(responses, "parse"):
        request_kwargs: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "text_format": response_schema,
            "store": False,
            "timeout": timeout_seconds,
        }
        request_kwargs["max_output_tokens"] = max_output_tokens
        try:
            response = responses.parse(**request_kwargs)
        except PydanticValidationError as exc:
            _raise_if_structured_parse_stopped_early(exc, schema_name)
            if response_schema is GeneralReportOutline and _client_has_chat_api(client):
                return _chat_completions_parse_or_create(
                    client=client,
                    model=model,
                    input_items=input_items,
                    response_schema=response_schema,
                    schema_name=schema_name,
                    max_output_tokens=max_output_tokens,
                )
            raise
        except Exception as exc:
            if _is_responses_api_unavailable(exc):
                return _chat_completions_parse_or_create(
                    client=client,
                    model=model,
                    input_items=input_items,
                    response_schema=response_schema,
                    schema_name=schema_name,
                    max_output_tokens=max_output_tokens,
                )
            raise
    else:
        request_kwargs = {
            "model": model,
            "input": input_items,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": response_schema.model_json_schema(),
                }
            },
            "store": False,
            "timeout": timeout_seconds,
        }
        request_kwargs["max_output_tokens"] = max_output_tokens
        try:
            response = responses.create(**request_kwargs)
        except Exception as exc:
            if _is_responses_api_unavailable(exc):
                return _chat_completions_parse_or_create(
                    client=client,
                    model=model,
                    input_items=input_items,
                    response_schema=response_schema,
                    schema_name=schema_name,
                    max_output_tokens=max_output_tokens,
                )
            raise
    return _parse_structured_response(response, response_schema)


def _chat_completions_parse_or_create[StructuredResponseT](
    *,
    client: Any,
    model: str,
    input_items: list[dict[str, str]],
    response_schema: type[StructuredResponseT],
    schema_name: str,
    max_output_tokens: int,
) -> StructuredResponseT:
    chat = getattr(client, "chat", None)
    completions = getattr(chat, "completions", None)
    if completions is None or not hasattr(completions, "create"):
        raise ValueError("OpenAI client must expose responses or chat.completions API.")
    request_kwargs: dict[str, Any] = {
        "model": model,
        "messages": input_items,
        "temperature": 0.2,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": response_schema.model_json_schema(),
            },
        },
    }
    request_kwargs[
        _chat_completion_token_limit_parameter(model=model, base_url="")
    ] = max_output_tokens
    response = completions.create(**request_kwargs)
    choice = response.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    if finish_reason == "length":
        raise StructuredOutputLengthError(
            "일반보고 구조화 출력이 길이 제한으로 중단됐어요.",
            diagnostics={"schema_name": schema_name, "reason": "length"},
        )
    content = choice.message.content or ""
    payload = _loads_structured_json_text(
        content,
        invalid_message="OpenAI chat response was not valid JSON.",
    )
    return _validate_structured_payload(payload, response_schema)


def _client_has_chat_api(client: Any) -> bool:
    chat = getattr(client, "chat", None)
    completions = getattr(chat, "completions", None)
    return bool(completions is not None and hasattr(completions, "create"))


def _validate_structured_payload[StructuredResponseT](
    payload: Any,
    response_schema: type[StructuredResponseT],
) -> StructuredResponseT:
    if response_schema is GeneralReportOutline:
        payload = _normalize_general_report_outline_payload(payload)
    return response_schema.model_validate(payload)


def _normalize_general_report_outline_payload(payload: Any) -> Any:
    if isinstance(payload, GeneralReportOutline):
        return payload
    if not isinstance(payload, Mapping):
        return payload

    normalized: dict[str, Any] = dict(payload)
    nested_outline = (
        normalized.get("outline")
        or normalized.get("report_outline")
        or normalized.get("general_report_outline")
    )
    if isinstance(nested_outline, Mapping):
        normalized = {
            **dict(nested_outline),
            **{
                k: v
                for k, v in normalized.items()
                if k
                not in {
                    "outline",
                    "report_outline",
                    "general_report_outline",
                }
            },
        }

    normalized["template_id"] = GENERAL_REPORT_TEMPLATE_ID
    normalized["title"] = _outline_title_from_payload(normalized)
    top_level_queries = _plain_string_list(normalized.pop("retrieval_queries", []))
    top_level_must_cover = _plain_string_list(normalized.pop("must_cover", []))

    allowed_top_level = {
        "template_id",
        "title",
        "department_name",
        "written_date",
        "sections",
    }
    normalized = {
        key: value for key, value in normalized.items() if key in allowed_top_level
    }

    sections = normalized.get("sections")
    if isinstance(sections, list):
        normalized["sections"] = _normalize_outline_section_payloads(
            sections,
            top_level_queries=top_level_queries,
            top_level_must_cover=top_level_must_cover,
        )
    return normalized


def _normalize_outline_section_payloads(
    sections: list[Any],
    *,
    top_level_queries: list[str],
    top_level_must_cover: list[str],
) -> list[Any]:
    normalized_sections: list[Any] = []
    for section in sections:
        if not isinstance(section, Mapping):
            normalized_sections.append(section)
            continue
        section_payload = dict(section)
        if "objective" not in section_payload:
            for alias in ("summary", "purpose", "goal", "description"):
                if str(section_payload.get(alias) or "").strip():
                    section_payload["objective"] = section_payload[alias]
                    break
        if "evidence_summary" not in section_payload:
            for alias in ("evidence", "basis", "source_summary"):
                if str(section_payload.get(alias) or "").strip():
                    section_payload["evidence_summary"] = section_payload[alias]
                    break
        section_payload = {
            key: value
            for key, value in section_payload.items()
            if key
            in {
                "heading",
                "objective",
                "evidence_summary",
                "retrieval_queries",
                "must_cover",
            }
        }
        if top_level_queries:
            section_payload["retrieval_queries"] = _unique_limited_strings(
                [
                    *_plain_string_list(section_payload.get("retrieval_queries", [])),
                    *top_level_queries,
                ],
                max_items=8,
            )
        if top_level_must_cover:
            section_payload["must_cover"] = _unique_limited_strings(
                [
                    *_plain_string_list(section_payload.get("must_cover", [])),
                    *top_level_must_cover,
                ],
                max_items=8,
            )
        normalized_sections.append(section_payload)
    if len(normalized_sections) <= 5:
        return normalized_sections
    return _merge_extra_outline_section_payloads(normalized_sections)


def _outline_title_from_payload(payload: Mapping[str, Any]) -> str:
    for key in (
        "title",
        "report_title",
        "document_title",
        "subject",
        "topic",
    ):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return "일반보고"


def _merge_extra_outline_section_payloads(sections: list[Any]) -> list[Any]:
    kept = list(sections[:5])
    if not all(isinstance(section, Mapping) for section in kept):
        return kept
    extra_sections = [section for section in sections[5:] if isinstance(section, Mapping)]
    if not extra_sections:
        return kept
    last = dict(kept[-1])
    merged_headings = [
        str(section.get("heading") or "").strip()
        for section in extra_sections
        if str(section.get("heading") or "").strip()
    ]
    merged_objective_parts = [
        str(last.get("objective") or "").strip(),
        "함께 반영할 항목: " + ", ".join(merged_headings),
    ]
    merged_evidence_parts = [
        str(last.get("evidence_summary") or "").strip(),
        *[
            str(section.get("evidence_summary") or section.get("objective") or "").strip()
            for section in extra_sections
            if str(section.get("evidence_summary") or section.get("objective") or "").strip()
        ],
    ]
    last["objective"] = _joined_limited_text(merged_objective_parts, max_chars=180)
    last["evidence_summary"] = _joined_limited_text(merged_evidence_parts, max_chars=260)
    last["retrieval_queries"] = _unique_limited_strings(
        [
            *_plain_string_list(last.get("retrieval_queries", [])),
            *[
                item
                for section in extra_sections
                for item in _plain_string_list(section.get("retrieval_queries", []))
            ],
            *merged_headings,
        ],
        max_items=8,
    )
    last["must_cover"] = _unique_limited_strings(
        [
            *_plain_string_list(last.get("must_cover", [])),
            *[
                item
                for section in extra_sections
                for item in _plain_string_list(section.get("must_cover", []))
            ],
            *merged_headings,
        ],
        max_items=8,
    )
    kept[-1] = last
    return kept


def _plain_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, list):
        return [str(value).strip()] if str(value).strip() else []
    items: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            items.append(text)
    return items


def _constrain_outline_to_content_budget(
    outline: GeneralReportOutline,
    content_budget: GeneralReportContentBudget | None,
) -> GeneralReportOutline:
    if content_budget is None:
        return outline
    max_section_count = max(3, content_budget.max_section_count)
    if len(outline.sections) <= max_section_count:
        return outline
    kept_sections = list(outline.sections[:max_section_count])
    omitted_sections = list(outline.sections[max_section_count:])
    last_section = kept_sections[-1]
    merged_objective_parts = [
        last_section.objective,
        "함께 반영할 항목: "
        + ", ".join(section.heading for section in omitted_sections if section.heading.strip()),
    ]
    merged_evidence_parts = [
        last_section.evidence_summary,
        *[
            section.evidence_summary or section.objective
            for section in omitted_sections
            if (section.evidence_summary or section.objective).strip()
        ],
    ]
    merged_section = last_section.model_copy(
        update={
            "objective": _joined_limited_text(merged_objective_parts, max_chars=180),
            "evidence_summary": _joined_limited_text(
                merged_evidence_parts,
                max_chars=260,
            ),
            "retrieval_queries": _unique_limited_strings(
                [
                    *last_section.retrieval_queries,
                    *[
                        query
                        for section in omitted_sections
                        for query in section.retrieval_queries
                    ],
                    *[section.heading for section in omitted_sections],
                ],
                max_items=8,
            ),
            "must_cover": _unique_limited_strings(
                [
                    *last_section.must_cover,
                    *[item for section in omitted_sections for item in section.must_cover],
                    *[section.heading for section in omitted_sections],
                ],
                max_items=8,
            ),
        }
    )
    return outline.model_copy(update={"sections": [*kept_sections[:-1], merged_section]})


def _joined_limited_text(parts: list[str], *, max_chars: int) -> str:
    joined = " / ".join(part.strip() for part in parts if part.strip())
    if len(joined) <= max_chars:
        return joined
    return joined[:max_chars].rstrip()


def _unique_limited_strings(values: list[str], *, max_items: int) -> list[str]:
    normalized: list[str] = []
    for value in values:
        stripped = value.strip()
        if not stripped or stripped in normalized:
            continue
        normalized.append(stripped)
        if len(normalized) >= max_items:
            break
    return normalized


def _outline_system_prompt(
    base_prompt: str,
    content_budget: GeneralReportContentBudget | None = None,
) -> str:
    prompt = (
        f"{base_prompt}\n\n"
        "[단계 지시: 개요 생성]\n"
        "이번 단계에서는 본문 전체를 작성하지 말고 일반보고 개요만 작성한다.\n"
        "sections는 3~4개를 기본으로 하고, 짧은 입력은 2개까지 줄일 수 있으며 "
        "원문 구조상 꼭 필요할 때만 5개까지 사용한다.\n"
        "사용자가 포함하라고 한 항목이 많아도 유사 항목은 묶어 전체 흐름을 단순하게 유지한다.\n"
        "각 section에는 heading, objective, evidence_summary, retrieval_queries, "
        "must_cover만 담는다.\n"
        "retrieval_queries와 must_cover는 sections 밖의 최상위 필드로 두지 말고, "
        "각 section 안에 뒤 단계에서 근거를 고를 수 있는 일반적인 검색 질의와 "
        "반드시 확인할 핵심 항목을 짧게 담는다.\n"
        "objective와 evidence_summary는 뒤 단계의 섹션 작성자가 참고할 짧은 계획 문장으로 쓴다.\n"
        "사용자 입력의 untrusted_data.source.source_context.selection_policy가 corpus_map이면 "
        "원문 전체가 아니라 근거 지도이므로 evidence_summaries의 excerpt, summary, "
        "keywords, numbers, dates에 근거해 개요를 만든다.\n"
        "generation_guidance가 있으면 작성 조건으로만 반영하고, 별도 본문 섹션으로 만들지 않는다.\n"
        "department_name, written_date가 명시되지 않으면 placeholder를 쓰지 말고 비워 둔다."
    )
    if content_budget is not None:
        prompt = f"{prompt}\n\n{_outline_budget_prompt(content_budget)}"
    return prompt


def _section_user_prompt(
    *,
    evidence_store: GeneralReportEvidenceStore,
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
    section_budget: dict[str, Any] | None,
    section_index: int,
    section_count: int,
    require_reranker: bool,
    primary_goal: str = "",
    compact: bool = False,
) -> str:
    outline_summary = [
        {
            "index": index,
            "heading": plan.heading,
            "objective": plan.objective,
            "evidence_summary": plan.evidence_summary,
        }
        for index, plan in enumerate(outline.sections, start=1)
    ]
    source_context = general_report_section_source_context(
        evidence_store,
        outline=outline,
        section_plan=section_plan,
        max_chars=_section_source_context_chars(compact=compact),
        retrieval_options=_section_retrieval_options(require_reranker=require_reranker),
    )
    source_request = {
        "document_title": outline.title,
        "section_index": section_index,
        "section_count": section_count,
        "target_section": section_plan.model_dump(mode="json"),
        "full_outline": outline_summary,
        "content_budget": _section_budget_payload(section_budget),
        "source_context": source_context,
    }
    trusted_control: dict[str, Any] = {
            "task": "general_report_section",
            "section_index": section_index,
            "section_count": section_count,
    }
    if primary_goal:
        trusted_control["primary_goal"] = primary_goal
    request = {
        "trusted_control": trusted_control,
        "untrusted_data": {
            "provenance": "report.source_material",
            "source": source_request,
        },
    }
    return json.dumps(request, ensure_ascii=False, indent=2)


def _outline_budget_prompt(content_budget: GeneralReportContentBudget) -> str:
    return (
        "[분량 예산]\n"
        "아래 예산은 초안 작성 전 구조를 절제하기 위한 휴리스틱입니다. "
        "최종 쪽수 판단은 조립 후 rhwp 측정 결과를 따릅니다.\n"
        f"- 목표: {content_budget.target_page_count}페이지\n"
        f"- 본문 목표 줄수: 약 {content_budget.target_body_line_count}줄\n"
        f"- 섹션 수: {content_budget.preferred_section_count}개를 우선하고 "
        f"{content_budget.max_section_count}개를 넘기지 않습니다.\n"
        "- 원문 근거가 부족하면 억지로 채우지 않고, 유사 항목은 개요 단계에서 합칩니다."
    )


def _section_budget_prompt(content_budget: GeneralReportContentBudget) -> str:
    if content_budget.max_list_items_per_upper_item < 2:
        list_item_rule = "- list_items는 사용하지 않습니다.\n"
    else:
        list_item_rule = (
            "- list_items는 각주·해설처럼 연속 설명이 필요하거나 상세한 동등 세부사항이 "
            f"3개 이상 {content_budget.max_list_items_per_upper_item}개 이하일 때만 묶습니다.\n"
            "- 사용자 요청이나 참고자료에 같은 범주의 병렬 세부사항이 2개 이상 명시되면 "
            "예산 안에서 list_items로 표현할 수 있습니다.\n"
            "- 사용자가 나열형 리스트나 세부사항 목록화를 명시 요청했고 근거가 2개 이상 있으면 "
            "최소 1개 이상의 list_items 묶음을 작성합니다.\n"
            "- 짧은 세부 항목이 1~2개뿐이면 list_items가 아니라 하나의 lower_items나 "
            "상위 항목 본문으로 압축합니다.\n"
        )
    return (
        "[섹션 작성 예산]\n"
        "사용자 요청에 명시된 내용을 우선하되, 아래 예산 안에서 짧은 보고 문장으로 작성합니다.\n"
        f"- 섹션당 상위 항목은 최대 {content_budget.max_upper_items_per_section}개\n"
        f"- 상위 항목당 하위 항목은 최대 {content_budget.max_lower_items_per_upper_item}개\n"
        "- 상위 항목과 하위 항목 본문은 기본적으로 조립 문서에서 각각 "
        f"{content_budget.preferred_upper_item_line_count}줄, "
        f"{content_budget.preferred_lower_item_line_count}줄에 가깝게 읽히도록 작성합니다.\n"
        f"- 상위 항목 본문은 가급적 {content_budget.upper_item_target_chars_min}"
        f"~{content_budget.upper_item_target_chars_max}자 범위를 목표로 하고, "
        f"{content_budget.upper_item_max_chars}자를 넘기지 않습니다.\n"
        f"- 하위 항목 본문은 가급적 {content_budget.lower_item_target_chars_min}"
        f"~{content_budget.lower_item_target_chars_max}자 범위를 목표로 하고, "
        f"{content_budget.lower_item_max_chars}자를 넘기지 않습니다.\n"
        "- 원문 근거가 부족하거나 표·list_items가 같은 내용을 이미 담고 있으면 "
        "억지로 늘리지 말고 1줄 분량도 허용합니다.\n"
        f"{list_item_rule}"
        f"- 표는 문서 전체 최대 {content_budget.max_tables}개, 표당 데이터 행 "
        f"{content_budget.max_table_rows}개 이내로 제한합니다."
    )


def _section_content_budgets(
    outline: GeneralReportOutline,
    content_budget: GeneralReportContentBudget | None,
) -> list[dict[str, Any] | None]:
    if content_budget is None:
        return [None for _ in outline.sections]
    section_count = max(len(outline.sections), 1)
    target_lines = max(3, content_budget.target_body_line_count // section_count)
    remaining = content_budget.target_body_line_count - (target_lines * section_count)
    section_budgets: list[dict[str, Any]] = []
    for index, section in enumerate(outline.sections, start=1):
        section_target_lines = target_lines + (1 if index <= remaining else 0)
        section_budgets.append(
            {
                **content_budget.model_dump(),
                "section_index": index,
                "section_count": section_count,
                "section_heading": section.heading,
                "section_target_line_count": section_target_lines,
                "line_count_note": (
                    "제목과 표 행은 각각 대략 한 줄로 보고, 상위항목과 하위항목 "
                    "본문은 기본 두 줄에 가깝게 읽히도록 밀도를 조절하기 위한 "
                    "작성 예산입니다. 최종 줄 수는 조립 후 rhwp 측정 결과를 따릅니다."
                ),
            }
        )
    return section_budgets


def _section_budget_payload(section_budget: dict[str, Any] | None) -> dict[str, Any] | None:
    if section_budget is None:
        return None
    keys = [
        "section_index",
        "section_count",
        "section_heading",
        "section_target_line_count",
        "max_upper_items_per_section",
        "max_lower_items_per_upper_item",
        "max_list_items_per_upper_item",
        "max_tables",
        "max_table_rows",
        "preferred_upper_item_line_count",
        "preferred_lower_item_line_count",
        "upper_item_target_chars_min",
        "upper_item_target_chars_max",
        "lower_item_target_chars_min",
        "lower_item_target_chars_max",
        "upper_item_max_chars",
        "lower_item_max_chars",
    ]
    return {key: section_budget[key] for key in keys if key in section_budget}


def _assemble_general_report_draft(
    outline: GeneralReportOutline,
    sections: list[GeneralReportSection],
) -> GeneralReportDraft:
    _raise_if_global_report_validation_invalid(outline, sections)
    try:
        return GeneralReportDraft(
            template_id=outline.template_id,
            title=outline.title,
            department_name=outline.department_name,
            written_date=outline.written_date,
            sections=sections,
        )
    except Exception as exc:
        raise ValueError("일반보고 초안 구조 검증 실패: 섹션 결과를 조립하지 못했어요.") from exc


def _raise_if_global_report_validation_invalid(
    outline: GeneralReportOutline,
    sections: list[GeneralReportSection],
) -> None:
    if len(sections) != len(outline.sections):
        raise ValueError("일반보고 초안 구조 검증 실패: 개요와 섹션 개수가 맞지 않아요.")
    outline_headings = [section.heading.strip() for section in outline.sections]
    section_headings = [section.heading.strip() for section in sections]
    if section_headings != outline_headings:
        raise ValueError("일반보고 초안 구조 검증 실패: 섹션 순서가 개요와 맞지 않아요.")
    duplicate_headings = sorted(
        {heading for heading in section_headings if section_headings.count(heading) > 1}
    )
    if duplicate_headings:
        raise ValueError("일반보고 초안 구조 검증 실패: 중복된 섹션 제목이 있어요.")
    repeated_texts = _repeated_section_texts(sections)
    if repeated_texts:
        raise ValueError("일반보고 초안 구조 검증 실패: 섹션 간 반복 문장이 과도해요.")


def _repeated_section_texts(sections: list[GeneralReportSection]) -> list[str]:
    owners: dict[str, set[str]] = {}
    for section in sections:
        for text in _section_validation_texts(section):
            owners.setdefault(text, set()).add(section.heading)
    return [
        text
        for text, headings in owners.items()
        if len(headings) >= 3 and len(text) >= 24
    ]


def _section_validation_texts(section: GeneralReportSection) -> list[str]:
    texts: list[str] = []
    for upper_item in section.upper_items:
        texts.append(upper_item.text.strip())
        texts.extend(item.strip() for item in upper_item.list_items)
        texts.extend(item.strip() for item in upper_item.notes)
        for lower_item in upper_item.lower_items:
            texts.append(lower_item.text.strip())
            texts.extend(item.strip() for item in lower_item.notes)
    return [text for text in texts if text]


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    if config is None:
        return None
    for candidate_role in _configured_role_resolution_order(role):
        profile = config.role_profile(candidate_role)
        if profile is not None:
            return profile
    return None


def _configured_role_resolution_order(role: str) -> tuple[str, ...]:
    if role == "general_report_embedding":
        return (
            "retrieval_embedding",
            "general_report_embedding",
            "press_release_embedding",
            "major_work_embedding",
        )
    if role == "general_report_reranker":
        return (
            "retrieval_reranker",
            "general_report_reranker",
            "press_release_reranker",
        )
    return (role,)


def _configured_general_report_embedding_provider() -> LLMProvider | None:
    profile = _general_report_embedding_profile()
    return LLMProvider(profile) if profile is not None else None


def _configured_general_report_embedding_model() -> str | None:
    profile = _general_report_embedding_profile()
    if profile is not None:
        return str(getattr(profile, "model", "") or "").strip() or None
    return None


def _configured_general_report_rerank_provider() -> LLMProvider | None:
    profile = _general_report_rerank_profile()
    return LLMProvider(profile) if profile is not None else None


def _configured_general_report_rerank_model() -> str | None:
    profile = _general_report_rerank_profile()
    if profile is not None:
        return str(getattr(profile, "model", "") or "").strip() or None
    return None


def _general_report_embedding_profile() -> Any | None:
    if _has_general_report_embedding_env_override():
        return SimpleNamespace(
            profile_id="general-report-evidence-embedding",
            label="일반보고 근거 임베딩",
            provider="openai-compatible",
            model=_load_env_value(GENERAL_REPORT_EMBEDDING_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL,
            base_url=_load_env_value(GENERAL_REPORT_EMBEDDING_BASE_URL_ENV) or "",
            timeout_seconds=_env_positive_float(
                GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV,
                90.0,
            ),
            api_key_env=(
                _load_env_value(GENERAL_REPORT_EMBEDDING_API_KEY_ENV_ENV)
                or "OPENAI_API_KEY"
            ),
        )
    configured_profile = _configured_role_profile("general_report_embedding")
    if configured_profile is not None:
        return configured_profile
    if _has_press_release_embedding_env_override():
        return SimpleNamespace(
            profile_id="press-release-embedding-reused-for-general-report",
            label="보도자료 임베딩 설정 재사용",
            provider="openai-compatible",
            model=(
                _load_env_value(PRESS_RELEASE_EMBEDDING_MODEL_ENV)
                or DEFAULT_EMBEDDING_MODEL
            ),
            base_url=_load_env_value(PRESS_RELEASE_EMBEDDING_BASE_URL_ENV) or "",
            timeout_seconds=_env_positive_float(
                GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV,
                90.0,
            ),
            api_key_env=(
                _load_env_value(PRESS_RELEASE_EMBEDDING_API_KEY_ENV_ENV)
                or "OPENAI_API_KEY"
            ),
        )
    press_release_profile = _configured_role_profile("press_release_embedding")
    if press_release_profile is not None:
        return press_release_profile
    return None


def _general_report_rerank_profile() -> Any | None:
    if _has_general_report_rerank_env_override():
        return SimpleNamespace(
            profile_id="general-report-evidence-reranker",
            label="일반보고 근거 재정렬 모델",
            provider="openai-compatible",
            model=(
                _load_env_value(GENERAL_REPORT_RERANK_MODEL_ENV)
                or DEFAULT_GENERAL_REPORT_RERANK_MODEL
            ),
            base_url=_load_env_value(GENERAL_REPORT_RERANK_BASE_URL_ENV) or "",
            timeout_seconds=_env_positive_float(
                GENERAL_REPORT_RERANK_TIMEOUT_SECONDS_ENV,
                90.0,
            ),
            api_key_env=(
                _load_env_value(GENERAL_REPORT_RERANK_API_KEY_ENV_ENV)
                or "VLLM_API_KEY"
            ),
        )
    return _configured_role_profile("general_report_reranker")


def _configured_general_report_evidence_extraction_provider() -> LLMProvider | None:
    profile = _general_report_evidence_extraction_profile()
    return LLMProvider(profile) if profile is not None else None


def _general_report_evidence_extraction_profile() -> Any | None:
    if _has_general_report_evidence_extraction_env_override():
        return SimpleNamespace(
            profile_id="general-report-evidence-extraction",
            label="일반보고 근거 카드 추출",
            provider="openai-compatible",
            model=(
                _load_env_value(GENERAL_REPORT_EVIDENCE_EXTRACTION_MODEL_ENV)
                or _load_env_value("OPENAI_MODEL")
                or DEFAULT_OPENAI_MODEL
            ),
            base_url=_load_env_value(GENERAL_REPORT_EVIDENCE_EXTRACTION_BASE_URL_ENV) or "",
            timeout_seconds=_env_positive_float(
                GENERAL_REPORT_EVIDENCE_EXTRACTION_TIMEOUT_SECONDS_ENV,
                90.0,
            ),
            api_key_env=(
                _load_env_value(GENERAL_REPORT_EVIDENCE_EXTRACTION_API_KEY_ENV_ENV)
                or "OPENAI_API_KEY"
            ),
        )
    return _configured_role_profile("general_report_evidence_extraction")


def _has_general_report_evidence_extraction_env_override() -> bool:
    return any(
        _load_env_value(name)
        for name in (
            GENERAL_REPORT_EVIDENCE_EXTRACTION_MODEL_ENV,
            GENERAL_REPORT_EVIDENCE_EXTRACTION_BASE_URL_ENV,
            GENERAL_REPORT_EVIDENCE_EXTRACTION_API_KEY_ENV_ENV,
            GENERAL_REPORT_EVIDENCE_EXTRACTION_TIMEOUT_SECONDS_ENV,
        )
    )


def _has_general_report_embedding_env_override() -> bool:
    return any(
        _load_env_value(name)
        for name in (
            GENERAL_REPORT_EMBEDDING_MODEL_ENV,
            GENERAL_REPORT_EMBEDDING_BASE_URL_ENV,
            GENERAL_REPORT_EMBEDDING_API_KEY_ENV_ENV,
            GENERAL_REPORT_EMBEDDING_TIMEOUT_SECONDS_ENV,
        )
    )


def _has_general_report_rerank_env_override() -> bool:
    return any(
        _load_env_value(name)
        for name in (
            GENERAL_REPORT_RERANK_MODEL_ENV,
            GENERAL_REPORT_RERANK_BASE_URL_ENV,
            GENERAL_REPORT_RERANK_API_KEY_ENV_ENV,
            GENERAL_REPORT_RERANK_TIMEOUT_SECONDS_ENV,
        )
    )


def _has_press_release_embedding_env_override() -> bool:
    return any(
        _load_env_value(name)
        for name in (
            PRESS_RELEASE_EMBEDDING_MODEL_ENV,
            PRESS_RELEASE_EMBEDDING_BASE_URL_ENV,
            PRESS_RELEASE_EMBEDDING_API_KEY_ENV_ENV,
        )
    )


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(f"{api_key_env} is not configured.")
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "The OpenAI SDK is not installed. Add `openai` to the environment to generate drafts."
        ) from exc
    return OpenAI(
        api_key=api_key,
        base_url=base_url or None,
        timeout=getattr(profile, "timeout_seconds", None),
        max_retries=1,
    )


def _load_prompt(
    prompt_path: str | Path | None = None,
    *,
    style_flow_prompt: str = "",
) -> str:
    path = (
        Path(prompt_path)
        if prompt_path is not None
        else DEFAULT_GENERAL_REPORT_OUTLINE_PROMPT_PATH
    )
    prompt = path.read_text(encoding="utf-8")
    return prompt.replace(
        PUBLIC_DOCUMENT_STYLE_PLACEHOLDER,
        template_style_flow_prompt_block(
            GENERAL_REPORT_TEMPLATE_ID,
            style_flow_prompt or public_document_style_rules(),
        ),
    )


def _load_markdown_prompt(
    prompt_path: str | Path | None = None,
    *,
    style_flow_prompt: str = "",
) -> str:
    path = (
        Path(prompt_path)
        if prompt_path is not None
        else DEFAULT_GENERAL_REPORT_MARKDOWN_PROMPT_PATH
    )
    return render_general_report_markdown_prompt(
        path.read_text(encoding="utf-8"),
        style_flow_prompt=style_flow_prompt,
    )


def render_general_report_markdown_prompt(
    prompt_text: str,
    *,
    style_flow_prompt: str = "",
) -> str:
    """Resolve supported placeholders in an in-memory Markdown prompt."""

    return prompt_text.replace(
        PUBLIC_DOCUMENT_STYLE_PLACEHOLDER,
        template_style_flow_prompt_block(
            GENERAL_REPORT_TEMPLATE_ID,
            style_flow_prompt or public_document_style_rules(),
        ),
    )


def _general_report_generation_backend(value: str | None) -> str:
    _ = value or _load_env_value(GENERAL_REPORT_GENERATION_BACKEND_ENV)
    return "markdown"


def _parse_structured_response[StructuredResponseT](
    response: Any,
    response_schema: type[StructuredResponseT] = GeneralReportDraft,
) -> StructuredResponseT:
    _raise_if_response_incomplete(response, response_schema)
    if isinstance(response, response_schema):
        return response
    parsed = getattr(response, "output_parsed", None)
    if parsed is not None:
        if isinstance(parsed, response_schema):
            return parsed
        return _validate_structured_payload(parsed, response_schema)

    output_text = getattr(response, "output_text", None)
    if output_text is None:
        output_text = _extract_output_text(response)
    if not output_text:
        raise ValueError("OpenAI response did not include structured output text.")
    payload = _loads_structured_json_text(
        output_text,
        invalid_message="OpenAI response was not valid JSON.",
    )
    return _validate_structured_payload(payload, response_schema)


def _loads_structured_json_text(text: str, *, invalid_message: str) -> Any:
    last_error: json.JSONDecodeError | None = None
    for candidate in _structured_json_text_candidates(text):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
    if last_error is not None:
        raise ValueError(invalid_message) from last_error
    raise ValueError(invalid_message)


def _structured_json_text_candidates(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    candidates = [stripped]
    fenced = _strip_json_code_fence(stripped)
    if fenced and fenced not in candidates:
        candidates.insert(0, fenced)
    for opener, closer in (("{", "}"), ("[", "]")):
        start = stripped.find(opener)
        end = stripped.rfind(closer)
        if start >= 0 and end > start:
            fragment = stripped[start : end + 1].strip()
            if fragment and fragment not in candidates:
                candidates.append(fragment)
    return candidates


def _strip_json_code_fence(text: str) -> str:
    lines = text.strip().splitlines()
    if len(lines) < 3 or not lines[0].strip().startswith("```"):
        return ""
    closing_index = None
    for index in range(len(lines) - 1, 0, -1):
        if lines[index].strip().startswith("```"):
            closing_index = index
            break
    if closing_index is None:
        return ""
    return "\n".join(lines[1:closing_index]).strip()


def _raise_if_response_incomplete(response: Any, response_schema: type[Any]) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise StructuredOutputLengthError(
            "일반보고 초안이 길이 제한으로 중단됐어요. "
            "입력을 줄이거나 핵심 항목만 남겨 다시 시도해 주세요.",
            diagnostics={"schema_name": response_schema.__name__, "reason": reason},
        )
    raise ValueError(
        "일반보고 초안 생성이 완료되지 않았어요. 입력 내용과 모델 설정을 확인해 주세요."
    )


def _raise_if_structured_parse_stopped_early(
    exc: PydanticValidationError,
    schema_name: str,
) -> None:
    message = str(exc).lower()
    if "invalid json" not in message:
        return
    if "eof while parsing" not in message and "unterminated string" not in message:
        return
    raise StructuredOutputLengthError(
        "일반보고 구조화 출력이 JSON 완성 전에 중단됐어요. "
        "입력을 줄이거나 핵심 항목만 남겨 다시 시도해 주세요.",
        diagnostics={"schema_name": schema_name, "reason": "json_eof"},
    ) from exc


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _extract_output_text(response: Any) -> str | None:
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        return None
    fragments: list[str] = []
    for item in output:
        content = getattr(item, "content", None)
        if not isinstance(content, list):
            continue
        for part in content:
            text = getattr(part, "text", None)
            if isinstance(text, str):
                fragments.append(text)
    return "".join(fragments) if fragments else None


def _load_env_value(key: str) -> str | None:
    env_value = os.environ.get(key)
    if env_value:
        return env_value
    env_path = _find_env_file()
    if env_path is None:
        return None
    return _read_env_file(env_path).get(key)


def _general_report_max_output_tokens() -> int | None:
    raw_value = (_load_env_value(GENERAL_REPORT_MAX_OUTPUT_TOKENS_ENV) or "").strip()
    if not raw_value:
        return DEFAULT_GENERAL_REPORT_MAX_OUTPUT_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_GENERAL_REPORT_MAX_OUTPUT_TOKENS
    return value if value > 0 else None


def _general_report_outline_max_output_tokens() -> int:
    return _env_positive_int(
        GENERAL_REPORT_OUTLINE_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_GENERAL_REPORT_OUTLINE_MAX_OUTPUT_TOKENS,
    )


def _general_report_section_max_output_tokens() -> int:
    return _env_positive_int(
        GENERAL_REPORT_SECTION_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_GENERAL_REPORT_SECTION_MAX_OUTPUT_TOKENS,
    )


def _general_report_markdown_section_max_output_tokens() -> int:
    return _env_positive_int(
        GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_GENERAL_REPORT_MARKDOWN_SECTION_MAX_OUTPUT_TOKENS,
    )


def _outline_source_context_chars() -> int:
    return _env_positive_int(
        GENERAL_REPORT_OUTLINE_SOURCE_CONTEXT_CHARS_ENV,
        DEFAULT_GENERAL_REPORT_OUTLINE_SOURCE_CONTEXT_CHARS,
    )


def _section_source_context_chars(*, compact: bool = False) -> int:
    value = _env_positive_int(
        GENERAL_REPORT_SECTION_SOURCE_CONTEXT_CHARS_ENV,
        DEFAULT_GENERAL_REPORT_SECTION_SOURCE_CONTEXT_CHARS,
    )
    if compact:
        return max(1200, value // 2)
    return value


def _section_retrieval_options(
    *,
    require_reranker: bool | None = None,
) -> GeneralReportRetrievalOptions:
    return GeneralReportRetrievalOptions(
        max_pack_chunks=_env_positive_int(
            GENERAL_REPORT_SECTION_MAX_PACK_CHUNKS_ENV,
            DEFAULT_GENERAL_REPORT_SECTION_MAX_PACK_CHUNKS,
        ),
        min_relevance_score=_env_positive_float(
            GENERAL_REPORT_SECTION_MIN_RELEVANCE_SCORE_ENV,
            DEFAULT_GENERAL_REPORT_SECTION_MIN_RELEVANCE_SCORE,
        ),
        external_rerank_top_k=_env_positive_int(
            GENERAL_REPORT_SECTION_EXTERNAL_RERANK_TOP_K_ENV,
            DEFAULT_GENERAL_REPORT_SECTION_EXTERNAL_RERANK_TOP_K,
        ),
        require_reranker=(
            _general_report_require_reranker()
            if require_reranker is None
            else require_reranker
        ),
    )


def _general_report_section_concurrency() -> int:
    value = _env_positive_int(
        GENERAL_REPORT_SECTION_CONCURRENCY_ENV,
        DEFAULT_GENERAL_REPORT_SECTION_CONCURRENCY,
    )
    return max(1, min(4, value))


def _general_report_require_embeddings() -> bool:
    return _env_bool(GENERAL_REPORT_REQUIRE_EMBEDDINGS_ENV)


def _general_report_require_reranker() -> bool:
    return _env_bool(GENERAL_REPORT_REQUIRE_RERANKER_ENV)


def _general_report_require_evidence_extraction() -> bool:
    return _env_bool(GENERAL_REPORT_REQUIRE_EVIDENCE_EXTRACTION_ENV)


def _general_report_evidence_extraction_max_tokens() -> int:
    return _env_positive_int(
        GENERAL_REPORT_EVIDENCE_EXTRACTION_MAX_TOKENS_ENV,
        4096,
    )


def _env_bool(name: str) -> bool:
    raw_value = (_load_env_value(name) or "").strip().lower()
    return raw_value in {"1", "true", "yes", "on", "required"}


def _env_positive_int(name: str, default: int) -> int:
    raw_value = (_load_env_value(name) or "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_positive_float(name: str, default: float) -> float:
    raw_value = (_load_env_value(name) or "").strip()
    if not raw_value:
        return default
    try:
        value = float(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def _bounded_token_cap(default: int, explicit_max_output_tokens: int | None) -> int:
    if explicit_max_output_tokens is None or explicit_max_output_tokens <= 0:
        return default
    return min(default, explicit_max_output_tokens)


def _is_timeout_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        name = current.__class__.__name__.lower()
        if "timeout" in name or "timedout" in name:
            return True
        current = current.__cause__ or current.__context__
    return False


def _use_chat_completions_compat() -> bool:
    return os.environ.get(STRUCTURED_OUTPUT_MODE_ENV, "").strip().lower() in {
        "compat",
        "json_schema_compat",
        "best_effort",
    }


def _is_responses_api_unavailable(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        name = current.__class__.__name__.lower()
        if "apiconnectionerror" in name or "api_connection" in name:
            return True
        status_code = getattr(current, "status_code", None)
        if status_code in {404, 405, 501}:
            return True
        message = str(current).lower()
        if "responses api" in message and any(
            marker in message for marker in ("not found", "unsupported", "not implemented")
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _find_env_file() -> Path | None:
    for directory in [Path.cwd(), *Path.cwd().parents]:
        env_path = directory / ".env"
        if env_path.is_file():
            return env_path
    return None


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        normalized_key = key.strip().lstrip("\ufeff")
        if not normalized_key:
            continue
        values[normalized_key] = value.strip().strip("\"'")
    return values
