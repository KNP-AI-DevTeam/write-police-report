"""Press-release draft generation lowered to the HWPX template payload."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from pydantic import TypeAdapter

from hwp_fit_mcp.api.document_index import list_press_release_reference_embeddings
from hwp_fit_mcp.editor import parse_markdown_table
from hwp_fit_mcp.generation.llm_provider import (
    DEFAULT_EMBEDDING_MODEL,
    GenerationCancelledError,
    LLMProvider,
    StructuredOutputLengthError,
)
from hwp_fit_mcp.generation.press_release_models import (
    EventPressReleaseDocument,
    GeneratedPressReleaseDraft,
    InvestigationPressReleaseDocument,
    PolicyPressReleaseDocument,
    PressReleaseCategoryMajor,
    PressReleaseClassification,
    PressReleaseDocument,
    PressReleaseDraftRequest,
    PressReleaseDynamicDraft,
    PressReleaseDynamicTableSpec,
    PressReleaseEvidenceAudit,
    PressReleaseEvidenceCompactAudit,
    PressReleaseEvidenceFinding,
    PressReleaseGenerationMode,
    PressReleaseGroundingMode,
    PressReleasePublicationAudit,
    PressReleasePublicationCompactAudit,
    PressReleasePublicationFinding,
    PressReleasePublicationRule,
    PressReleaseReferenceItem,
    PressReleaseStructureRequirement,
    PressReleaseStructureSample,
    PressReleaseTitleRecommendation,
    PromotionPressReleaseDocument,
)
from hwp_fit_mcp.generation.prompt_slots import template_style_flow_prompt_block
from hwp_fit_mcp.generation.report_evidence import (
    DEFAULT_GENERAL_REPORT_CHUNK_OVERLAP_CHARS,
    GeneralReportChunkingOptions,
    GeneralReportEvidenceCard,
    GeneralReportEvidenceStore,
    GeneralReportRetrievalOptions,
    build_general_report_evidence_store,
    build_general_report_section_evidence_pack,
    general_report_section_source_context,
    general_report_source_document_titles,
)
from hwp_fit_mcp.generation.report_models import GeneralReportOutline
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.runtime_paths import package_asset_path, project_path, project_root
from hwp_fit_mcp.template_engine.date_normalizer import (
    normalize_press_release_dates_in_text_with_diagnostics,
)
from hwp_fit_mcp.template_engine.markdown_utils import extract_markdown_document
from hwp_fit_mcp.templates.identity import PRESS_RELEASE_TEMPLATE_ID

LOGGER = logging.getLogger(__name__)

REPO_ROOT = project_root()
ASSET_ROOT = package_asset_path("press_release")
STRUCTURE_CATALOG_PATH = ASSET_ROOT / "press_release_structure_catalog.v2.json"
FEWSHOT_CATALOG_PATH = ASSET_ROOT / "press_release_fewshot_catalog.json"
STRUCTURE_REQUIREMENTS_PATH = ASSET_ROOT / "press_release_structure_requirements.v1.json"
PUBLICATION_RULES_PATH = ASSET_ROOT / "press_release_publication_rules.v1.json"
SMPA_INVESTIGATION_PATTERN_CARDS_PATH = (
    project_path(
        "corpora",
        "press_release_sources",
        "smpa_go_kr_arrest_v1",
        "investigation_pattern_cards.json",
    )
)
KOREAN_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
PRESS_RELEASE_CONTACT_FIELDS = (
    "담당부서1",
    "담당부서2",
    "책임자명",
    "책임자직급",
    "담당자명",
    "담당자직급",
    "연락처",
)
PRESS_RELEASE_TEMPLATE_CONTACT_FIELDS = (
    "부서1",
    "부서2",
    "부서3",
    "담당자명",
)
_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}")
_HTML_COMMENT_RE = re.compile(r"<!--(?P<comment>.*?)-->", re.DOTALL)
_DYNAMIC_ROLE_OPENERS = {"hook", "lead"}
_DYNAMIC_ROLE_CLOSERS = {"closing", "plan", "statement"}
_STRUCTURE_TOKEN_WEIGHT = 10
_STRUCTURE_RISK_PENALTY = 3
_DEFAULT_REFERENCE_LIMIT = 2
_CATEGORY_SIGNAL_TOP_N = 8
_HYBRID_RANKER_ALGORITHM = "press_release_reference_hybrid_v1"
_PRESS_RELEASE_EMBEDDING_MODEL_ENV = "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_MODEL"
_PRESS_RELEASE_EMBEDDING_BASE_URL_ENV = "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_BASE_URL"
_PRESS_RELEASE_EMBEDDING_API_KEY_ENV = "HWP_PRETEXT_PRESS_RELEASE_EMBEDDING_API_KEY_ENV"
_PRESS_RELEASE_REQUIRE_RERANKER_ENV = "HWP_PRETEXT_PRESS_RELEASE_REQUIRE_RERANKER"
_PRESS_RELEASE_RERANK_MODEL_ENV = "HWP_PRETEXT_PRESS_RELEASE_RERANK_MODEL"
_PRESS_RELEASE_RERANK_BASE_URL_ENV = "HWP_PRETEXT_PRESS_RELEASE_RERANK_BASE_URL"
_PRESS_RELEASE_RERANK_API_KEY_ENV = "HWP_PRETEXT_PRESS_RELEASE_RERANK_API_KEY_ENV"
_PRESS_RELEASE_RERANK_TIMEOUT_SECONDS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_RERANK_TIMEOUT_SECONDS"
)
_PRESS_RELEASE_EVIDENCE_AUDIT_ENV = "HWP_PRETEXT_PRESS_RELEASE_EVIDENCE_AUDIT"
_PRESS_RELEASE_EVIDENCE_AUDIT_MAX_TOKENS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_EVIDENCE_AUDIT_MAX_TOKENS"
)
_PRESS_RELEASE_PUBLICATION_AUDIT_MAX_TOKENS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_PUBLICATION_AUDIT_MAX_TOKENS"
)
_PRESS_RELEASE_DRAFT_MAX_TOKENS_ENV = "HWP_PRETEXT_PRESS_RELEASE_DRAFT_MAX_TOKENS"
_PRESS_RELEASE_TITLE_MAX_TOKENS_ENV = "HWP_PRETEXT_PRESS_RELEASE_TITLE_MAX_TOKENS"
_PRESS_RELEASE_GROUNDING_MODE_ENV = "HWP_PRETEXT_PRESS_RELEASE_GROUNDING_MODE"
_PRESS_RELEASE_GENERATION_BACKEND_ENV = "HWP_PRETEXT_PRESS_RELEASE_GENERATION_BACKEND"
_PRESS_RELEASE_BLOCK_SOURCE_CONTEXT_CHARS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_BLOCK_SOURCE_CONTEXT_CHARS"
)
_PRESS_RELEASE_BLOCK_REFERENCE_CONTEXT_CHARS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_BLOCK_REFERENCE_CONTEXT_CHARS"
)
_PRESS_RELEASE_REFERENCE_EMBEDDING_QUERY_MAX_CHARS_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_REFERENCE_EMBEDDING_QUERY_MAX_CHARS"
)
_PRESS_RELEASE_BLOCK_EXTERNAL_RERANK_TOP_K_ENV = (
    "HWP_PRETEXT_PRESS_RELEASE_BLOCK_EXTERNAL_RERANK_TOP_K"
)
_DEFAULT_PRESS_RELEASE_EMBEDDING_BASE_URL = "http://127.0.0.1:1234/v1"
_DEFAULT_PRESS_RELEASE_RERANK_MODEL = "/model"
_DEFAULT_AUDIT_MAX_TOKENS = 1500
_DEFAULT_PRESS_RELEASE_DRAFT_MAX_TOKENS = 3000
_DEFAULT_PRESS_RELEASE_TITLE_MAX_TOKENS = 800
_DEFAULT_PRESS_RELEASE_BLOCK_SOURCE_CONTEXT_CHARS = 3600
_DEFAULT_PRESS_RELEASE_BLOCK_REFERENCE_CONTEXT_CHARS = 900
_DEFAULT_PRESS_RELEASE_REFERENCE_EMBEDDING_QUERY_MAX_CHARS = 16000
_DEFAULT_PRESS_RELEASE_BLOCK_EXTERNAL_RERANK_TOP_K = 12
_DEFAULT_PRESS_RELEASE_CHUNK_OVERLAP_CHARS = DEFAULT_GENERAL_REPORT_CHUNK_OVERLAP_CHARS
_PRESS_RELEASE_SOURCE_HEADING_ALIASES = {
    "opening": ("추진 배경", "배경", "개요", "목적"),
    "main_body": ("주요 내용", "주요내용", "핵심 내용", "세부 내용", "대상", "운영 방식"),
    "plan": ("향후 계획", "추진 일정", "일정", "계획", "후속 조치"),
    "statement": ("기대 효과", "기관 입장", "당부", "방침", "효과"),
}
_AUDIT_LENGTH_ERROR_MESSAGE = (
    "검증을 완료하지 못했어요. 잠시 후 다시 시도해 주세요."
)
_INVESTIGATION_OUTCOME_RE = re.compile(r"검거|구속|송치|압수|적발|수배")
_INVESTIGATION_SCALE_RE = re.compile(r"\d+\s*(명|건|억|만원|개|곳|대|회|%)")
_CONTACT_PHONE_RE = re.compile(r"(?:책임자|담당자|담당부서|문의)[^\n]{0,80}\d{2,4}-\d{3,4}-\d{4}")
_PHONE_RE = re.compile(r"\d{2,4}-\d{3,4}-\d{4}")
_TABLE_REQUEST_RE = re.compile(
    r"(?:표\s*(?:로|형식|형태|작성|정리|포함|추가|만들|생성)|"
    r"(?:비교|현황|일람|요약)\s*표|테이블|table)",
    re.IGNORECASE,
)
PressReleaseProgressCallback = Callable[[str, str, dict[str, Any] | None], None]


def _emit_progress(
    progress_callback: PressReleaseProgressCallback | None,
    event: str,
    message: str,
    **data: Any,
) -> None:
    if progress_callback is not None:
        progress_callback(event, message, data or None)


@dataclass(frozen=True)
class PressReleasePayloadResult:
    payload: dict[str, Any]
    draft: GeneratedPressReleaseDraft
    section_labels: dict[str, str]


@dataclass(frozen=True)
class PressReleaseReferenceRanking:
    references: list[PressReleaseReferenceItem]
    category_major: PressReleaseCategoryMajor
    category_scores: dict[str, float]
    category_counts: dict[str, int]
    ranker_model: str
    ranker_algorithm: str = _HYBRID_RANKER_ALGORITHM
    category_prior: PressReleaseCategoryMajor | None = None
    category_conflict: bool = False
    confidence_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RankedReference:
    item: PressReleaseReferenceItem
    score: float


def generate_press_release_payload(
    *,
    source_text: str,
    source_title: str = "",
    user_prompt: str = "",
    style_flow_prompt: str = "",
    source_metadata: dict[str, Any] | None = None,
    evidence_audit_during_generation: bool | None = None,
    agency_name: str = "경찰청",
    live_llm: bool = False,
    provider: LLMProvider | None = None,
    generation_mode: PressReleaseGenerationMode = "dynamic",
    generation_backend: str | None = None,
    grounding_mode: PressReleaseGroundingMode | str | None = None,
    reference_limit: int = _DEFAULT_REFERENCE_LIMIT,
    base_payload: dict[str, Any] | None = None,
    reference_index_db_path: Path | None = None,
    reference_date: date | datetime | str | None = None,
    progress_callback: PressReleaseProgressCallback | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> PressReleasePayloadResult:
    resolved_reference_date = _coerce_reference_date(reference_date)
    request = PressReleaseDraftRequest(
        source_title=source_title,
        source_text=source_text,
        user_prompt=user_prompt,
        style_flow_prompt=style_flow_prompt,
        agency_name=agency_name or "경찰청",
        generation_mode=generation_mode,
        reference_limit=reference_limit,
        reference_date=resolved_reference_date.isoformat()
        if resolved_reference_date is not None
        else "",
    )
    draft = generate_press_release_draft(
        request,
        live_llm=live_llm,
        provider=provider,
        reference_index_db_path=reference_index_db_path,
        evidence_audit_during_generation=evidence_audit_during_generation,
        source_metadata=source_metadata,
        generation_backend=generation_backend,
        grounding_mode=grounding_mode,
        progress_callback=progress_callback,
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
    )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    payload, section_labels = press_release_draft_to_template_payload(
        draft,
        base_payload=base_payload,
        reference_date=resolved_reference_date,
    )
    return PressReleasePayloadResult(payload=payload, draft=draft, section_labels=section_labels)


def normalize_press_release_sample_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a runtime 보도자료 sample payload with generated metadata."""

    normalized = dict(payload)
    normalized["보도시점"] = _default_release_time()
    normalized["온라인방송보도시점"] = _default_online_release_time()
    for field_name in (*PRESS_RELEASE_CONTACT_FIELDS, *PRESS_RELEASE_TEMPLATE_CONTACT_FIELDS):
        normalized[field_name] = ""
    return normalized


def _coerce_reference_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    normalized = str(value or "").strip()
    if not normalized:
        return None
    try:
        return date.fromisoformat(normalized)
    except ValueError:
        return None


def generate_press_release_draft(
    request: PressReleaseDraftRequest,
    *,
    live_llm: bool = False,
    provider: LLMProvider | None = None,
    reference_index_db_path: Path | None = None,
    evidence_audit_during_generation: bool | None = None,
    source_metadata: dict[str, Any] | None = None,
    generation_backend: str | None = None,
    grounding_mode: PressReleaseGroundingMode | str | None = None,
    progress_callback: PressReleaseProgressCallback | None = None,
    stream_markdown: bool = False,
    cancel_checker: Callable[[], bool] | None = None,
) -> GeneratedPressReleaseDraft:
    table_generation_requested = _press_release_table_generation_requested(request)
    _emit_progress(
        progress_callback,
        "evidence_preparing",
        "입력한 내부 문건과 작성 요청을 확인하고 있어요.",
        percent=18,
    )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    reference_ranking_provider = None if request.generation_mode == "baseline" else provider
    reference_ranking_live_llm = live_llm and request.generation_mode != "baseline"
    ranking = select_ranked_reference_items(
        source_text=_reference_query_text(request),
        provider=reference_ranking_provider,
        category_hint=request.category_major_hint,
        live_llm=reference_ranking_live_llm,
        limit=request.reference_limit,
        reference_index_db_path=reference_index_db_path,
    )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    classification = PressReleaseClassification(category_major=ranking.category_major)
    references = ranking.references
    confidence_warnings = list(ranking.confidence_warnings)
    resolved_grounding_mode = _coerce_press_release_grounding_mode(grounding_mode)
    source_subtitle = _source_subtitle_fallback(request)
    _emit_progress(
        progress_callback,
        "evidence_ready",
        "유사 보도자료를 찾아 작성 흐름을 준비했어요.",
        reference_count=len(references),
        percent=35,
    )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    if live_llm:
        if provider is None:
            raise RuntimeError("보도자료 AI 초안 생성 provider가 연결되지 않았어요.")
        if not references:
            raise RuntimeError("보도자료 맞춤 초안 생성에 필요한 유사 보도자료를 찾지 못했어요.")
        if request.generation_mode == "baseline":
            _emit_progress(
                progress_callback,
                "outline_generating",
                "비슷한 보도자료의 전개 흐름을 확인하고 있어요.",
                percent=42,
            )
            _emit_progress(
                progress_callback,
                "outline_ready",
                "보도자료 작성 흐름을 준비했어요.",
                percent=55,
            )
            _emit_progress(
                progress_callback,
                "draft_generating",
                "보도자료 초안을 작성하고 있어요.",
                percent=58,
            )
            baseline_dynamic_draft = _generate_dynamic_markdown_draft_legacy(
                provider,
                request,
                references,
                classification.category_major,
                progress_callback=progress_callback,
                stream_markdown=stream_markdown,
                cancel_checker=cancel_checker,
            )
            document = _normalize_dynamic_draft(
                baseline_dynamic_draft,
                classification.category_major,
                fallback_subtitle=source_subtitle,
            )
            _raise_if_press_release_generation_cancelled(cancel_checker)
            _emit_progress(
                progress_callback,
                "outline_item_completed",
                "보도자료 초안을 작성했어요.",
                percent=80,
            )
            _emit_progress(
                progress_callback,
                "draft_validating",
                "초안에 쓴 사실이 원문 근거와 맞는지 확인하고 있어요.",
                percent=82,
            )
            evidence_audit = _evaluate_press_release_evidence(
                provider=provider,
                request=request,
                document=document,
                category_major=classification.category_major,
                during_generation=True,
                enabled_during_generation=evidence_audit_during_generation,
            )
            _raise_if_press_release_generation_cancelled(cancel_checker)
            return GeneratedPressReleaseDraft(
                classification=classification,
                document=document,
                generation_mode="baseline",
                grounding_mode="legacy_full_reference",
                table_generation_requested=table_generation_requested,
                reference_items=references,
                warnings=confidence_warnings,
                category_scores=ranking.category_scores,
                category_counts=ranking.category_counts,
                ranker_model=ranking.ranker_model,
                ranker_algorithm=ranking.ranker_algorithm,
                category_prior=ranking.category_prior,
                category_conflict=ranking.category_conflict,
                dynamic_document=baseline_dynamic_draft,
                evidence_audit=evidence_audit,
            )
        try:
            dynamic_draft, grounding_metadata = _generate_dynamic_draft(
                provider=provider,
                request=request,
                references=references,
                category_major=classification.category_major,
                source_metadata=source_metadata,
                grounding_mode=resolved_grounding_mode,
                generation_backend=generation_backend,
                progress_callback=progress_callback,
                stream_markdown=stream_markdown,
                cancel_checker=cancel_checker,
            )
            _raise_if_press_release_generation_cancelled(cancel_checker)
        except ValueError:
            raise
        except GenerationCancelledError:
            raise
        except Exception as exc:
            raise RuntimeError(
                "보도자료 맞춤 초안 생성에 실패했어요. 모델 연결이나 레퍼런스 구조를 확인한 뒤 "
                "다시 시도해 주세요. 표준 방식으로 작성하려면 생성 방식을 '표준'으로 바꿔 주세요."
            ) from exc
        validation_errors = _validate_dynamic_press_release_draft(dynamic_draft)
        if validation_errors:
            LOGGER.warning(
                "press_release_dynamic_validation_failed follow_up_required=true "
                "errors=%s block_count=%s",
                ",".join(validation_errors),
                len(dynamic_draft.blocks),
            )
        _raise_if_press_release_generation_cancelled(cancel_checker)
        document = _normalize_dynamic_draft(
            dynamic_draft,
            classification.category_major,
            fallback_subtitle=source_subtitle,
        )
        _emit_progress(
            progress_callback,
            "draft_validating",
            "초안에 쓴 사실이 원문 근거와 맞는지 확인하고 있어요.",
            block_count=len(dynamic_draft.blocks),
            percent=82,
        )
        evidence_audit = _evaluate_press_release_evidence(
            provider=provider,
            request=request,
            document=document,
            category_major=classification.category_major,
            during_generation=True,
            enabled_during_generation=evidence_audit_during_generation,
        )
        _raise_if_press_release_generation_cancelled(cancel_checker)
        return GeneratedPressReleaseDraft(
            classification=classification,
            document=document,
            generation_mode="dynamic",
            grounding_mode=resolved_grounding_mode,
            grounding_metadata=grounding_metadata,
            table_generation_requested=table_generation_requested,
            reference_items=references,
            dynamic_document=dynamic_draft,
            warnings=confidence_warnings,
            category_scores=ranking.category_scores,
            category_counts=ranking.category_counts,
            ranker_model=ranking.ranker_model,
            ranker_algorithm=ranking.ranker_algorithm,
            category_prior=ranking.category_prior,
            category_conflict=ranking.category_conflict,
            evidence_audit=evidence_audit,
        )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    document = _offline_document(request, classification.category_major)
    return GeneratedPressReleaseDraft(
        classification=classification,
        document=document,
        generation_mode="baseline",
        grounding_mode="legacy_full_reference",
        table_generation_requested=table_generation_requested,
        reference_items=references,
        warnings=[
            *confidence_warnings,
            *([] if live_llm else ["로컬 샘플 규칙으로 보도자료 초안을 만들었어요."]),
        ],
        category_scores=ranking.category_scores,
        category_counts=ranking.category_counts,
        ranker_model=ranking.ranker_model,
        ranker_algorithm=ranking.ranker_algorithm,
        category_prior=ranking.category_prior,
        category_conflict=ranking.category_conflict,
        evidence_audit=_skipped_evidence_audit(),
    )


def _document_schema_for_category(category_major: PressReleaseCategoryMajor):
    if category_major == "행사":
        return EventPressReleaseDocument
    if category_major == "수사":
        return InvestigationPressReleaseDocument
    if category_major == "홍보":
        return PromotionPressReleaseDocument
    return PolicyPressReleaseDocument


def press_release_draft_to_template_payload(
    draft: GeneratedPressReleaseDraft,
    *,
    base_payload: dict[str, Any] | None = None,
    reference_date: date | datetime | str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    payload = dict(base_payload or {})
    resolved_reference_date = _coerce_reference_date(reference_date)
    document = draft.document
    body_parts, section_labels = _document_body_parts(document)
    body_parts, date_normalization = _normalize_press_release_body_parts(
        body_parts,
        reference_date=resolved_reference_date,
    )
    payload["제목"] = document.title.strip() or payload.get("제목") or "보도자료 초안"
    payload["부제"] = _clean_press_release_subtitle(document.subtitle)
    payload["본문"] = "\n\n".join(part for part in body_parts if part.strip())
    body_items: list[dict[str, Any]] = []
    for index, part in enumerate(body_parts):
        if not part.strip():
            continue
        item: dict[str, Any] = {
            "문단명": section_labels.get(f"본문#{index}", ""),
            "내용": part,
        }
        tables = _dynamic_tables_for_body_part(
            part,
            dynamic_document=draft.dynamic_document,
            enabled=draft.table_generation_requested,
        )
        if tables:
            item["tables"] = tables
        body_items.append(item)
    payload["문단목록"] = body_items
    payload["_press_release_body_sections"] = [
        {
            "label": section_labels.get(f"본문#{index}", ""),
            "text": part,
        }
        for index, part in enumerate(body_parts)
        if part.strip()
    ]
    payload["보도시점"] = _default_release_time(resolved_reference_date)
    payload["온라인방송보도시점"] = _default_online_release_time(resolved_reference_date)
    for field_name in (*PRESS_RELEASE_CONTACT_FIELDS, *PRESS_RELEASE_TEMPLATE_CONTACT_FIELDS):
        payload[field_name] = ""
    payload["_preview_section_labels"] = section_labels
    payload["_press_release_generation"] = {
        "classification": draft.classification.model_dump(mode="json"),
        "generation_mode": draft.generation_mode,
        "reference_items": [item.model_dump(mode="json") for item in draft.reference_items],
        "warnings": list(draft.warnings),
        "category_scores": dict(draft.category_scores),
        "category_counts": dict(draft.category_counts),
        "ranker_model": draft.ranker_model,
        "ranker_algorithm": draft.ranker_algorithm,
        "reference_limit": len(draft.reference_items),
        "grounding_mode": draft.grounding_mode,
        "grounding": dict(draft.grounding_metadata),
        "table_generation_requested": draft.table_generation_requested,
        "table_count": sum(len(item.get("tables") or []) for item in body_items),
        "category_prior": draft.category_prior or "",
        "category_conflict": draft.category_conflict,
        "evidence_audit": draft.evidence_audit.model_dump(mode="json"),
        "reference_date": resolved_reference_date.isoformat()
        if resolved_reference_date is not None
        else "",
        "date_normalization": date_normalization,
    }
    return payload, section_labels


def _normalize_press_release_body_parts(
    body_parts: list[str],
    *,
    reference_date: date | None,
) -> tuple[list[str], dict[str, Any]]:
    if reference_date is None:
        return body_parts, {"changed": False, "warnings": [], "replacements": []}
    normalized_parts: list[str] = []
    warnings: list[str] = []
    replacements: list[dict[str, str]] = []
    changed = False
    for part in body_parts:
        result = normalize_press_release_dates_in_text_with_diagnostics(
            part,
            reference_date=reference_date,
        )
        normalized_parts.append(result.text)
        changed = changed or result.changed
        warnings.extend(result.warnings)
        replacements.extend(result.replacements)
    return normalized_parts, {
        "changed": changed,
        "warnings": list(dict.fromkeys(warnings)),
        "replacements": replacements,
    }


def _dynamic_tables_for_body_part(
    body_part: str,
    *,
    dynamic_document: PressReleaseDynamicDraft | None,
    enabled: bool,
) -> list[dict[str, Any]]:
    if not enabled or dynamic_document is None:
        return []
    normalized_body_part = body_part.strip()
    tables: list[dict[str, Any]] = []
    for block in dynamic_document.blocks:
        block_text = block.text.strip()
        if not block_text or not block.tables:
            continue
        if block_text != normalized_body_part and block_text not in normalized_body_part:
            continue
        for table in block.tables:
            tables.append(table.model_dump(mode="json"))
    return tables


def select_ranked_reference_items(
    *,
    source_text: str,
    provider: LLMProvider | None = None,
    category_hint: PressReleaseCategoryMajor | None = None,
    live_llm: bool = False,
    limit: int = 2,
    reference_index_db_path: Path | None = None,
) -> PressReleaseReferenceRanking:
    catalog = _load_structure_catalog()
    candidate_items = [item for item in catalog if _resolve_structure_sample_path(item).exists()]
    if not candidate_items:
        category_major = category_hint or "정책"
        category_prior = _category_prior_from_source_text(source_text)
        category_conflict = bool(category_prior and category_prior != category_major)
        return PressReleaseReferenceRanking(
            references=_fallback_fewshot_references(category_major, limit=limit),
            category_major=category_major,
            category_scores={category: 0.0 for category in ("행사", "수사", "정책", "홍보")},
            category_counts={},
            ranker_model="none",
            category_prior=category_prior,
            category_conflict=category_conflict,
            confidence_warnings=_category_confidence_warnings(
                category_prior=category_prior,
                category_major=category_major,
                category_conflict=category_conflict,
            ),
        )
    if live_llm and provider is None:
        raise RuntimeError("보도자료 AI 초안 생성 provider가 연결되지 않았어요.")
    ranker_model = _press_release_embedding_model(provider)
    ranked = _rank_reference_catalog(
        query=source_text,
        embedding_query=_press_release_reference_embedding_query(source_text),
        catalog=candidate_items,
        provider=provider,
        embedding_model=ranker_model,
        category_hint=category_hint,
        reference_index_db_path=reference_index_db_path,
    )
    top_signal = ranked[:_CATEGORY_SIGNAL_TOP_N]
    category_major, category_scores, category_counts = _category_signal_from_ranked(top_signal)
    category_prior = _category_prior_from_source_text(source_text)
    category_conflict = bool(category_prior and category_prior != category_major)
    references = [_reference_item_with_sample_metadata(row.item) for row in ranked[:limit]]
    return PressReleaseReferenceRanking(
        references=references,
        category_major=category_major,
        category_scores=category_scores,
        category_counts=category_counts,
        ranker_model=ranker_model,
        category_prior=category_prior,
        category_conflict=category_conflict,
        confidence_warnings=_category_confidence_warnings(
            category_prior=category_prior,
            category_major=category_major,
            category_conflict=category_conflict,
        ),
    )


def select_reference_items(
    *,
    category_major: PressReleaseCategoryMajor,
    source_text: str,
    limit: int = 2,
) -> list[PressReleaseReferenceItem]:
    """Legacy category-scoped selector retained for callers outside generation."""

    catalog = _load_structure_catalog()
    tokens = _tokenize(source_text)
    ranked: list[tuple[float, PressReleaseReferenceItem]] = []
    for item in catalog:
        if item.category != category_major:
            continue
        if not _resolve_structure_sample_path(item).exists():
            continue
        score = (
            len(tokens & _tokenize(_reference_search_text(item))) * _STRUCTURE_TOKEN_WEIGHT
            + item.quality_score
            - len(item.risk_flags) * _STRUCTURE_RISK_PENALTY
        )
        ranked.append((score, item))
    ranked.sort(key=lambda pair: (pair[0], pair[1].title), reverse=True)
    if ranked:
        return [_reference_item_with_sample_metadata(item) for _, item in ranked[:limit]]
    return _fallback_fewshot_references(category_major, limit=limit)


def _reference_query_text(request: PressReleaseDraftRequest) -> str:
    return "\n\n".join(
        part
        for part in [
            request.source_title,
            request.user_prompt,
            request.source_text,
        ]
        if str(part or "").strip()
    )


def _press_release_reference_embedding_query(query: str) -> str:
    """Keep dense-reference search under embedding server input limits."""

    normalized = str(query or "").strip()
    max_chars = _press_release_reference_embedding_query_max_chars()
    if len(normalized) <= max_chars:
        return normalized
    sections = _press_release_reference_query_sections(normalized)
    if len(sections) <= 1:
        return _balanced_clip_text(normalized, max_chars=max_chars)
    return _balanced_clip_sections(sections, max_chars=max_chars)


def _press_release_reference_query_sections(query: str) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n{2,}", query) if part.strip()]
    if not paragraphs:
        return []
    sections: list[str] = []
    current: list[str] = []
    for paragraph in paragraphs:
        if paragraph.startswith("[참고파일:") and current:
            sections.append("\n\n".join(current).strip())
            current = [paragraph]
        else:
            current.append(paragraph)
    if current:
        sections.append("\n\n".join(current).strip())
    return sections


def _balanced_clip_sections(sections: list[str], *, max_chars: int) -> str:
    cleaned = [section.strip() for section in sections if section.strip()]
    if not cleaned:
        return ""
    separator = "\n\n"
    separator_budget = len(separator) * max(0, len(cleaned) - 1)
    if max_chars <= separator_budget:
        return _balanced_clip_text(separator.join(cleaned), max_chars=max_chars)
    text_budget = max_chars - separator_budget
    allocations = _fair_char_allocations([len(section) for section in cleaned], text_budget)
    clipped = [
        _balanced_clip_text(section, max_chars=allocation)
        for section, allocation in zip(cleaned, allocations, strict=True)
        if allocation > 0
    ]
    result = separator.join(clipped)
    if len(result) > max_chars:
        return _balanced_clip_text(result, max_chars=max_chars)
    return result


def _fair_char_allocations(lengths: list[int], budget: int) -> list[int]:
    allocations = [0 for _length in lengths]
    remaining = max(0, budget)
    active = {index for index, length in enumerate(lengths) if length > 0}
    while active and remaining > 0:
        share = max(1, remaining // len(active))
        progressed = False
        for index in list(active):
            needed = lengths[index] - allocations[index]
            grant = min(share, needed, remaining)
            if grant <= 0:
                active.discard(index)
                continue
            allocations[index] += grant
            remaining -= grant
            progressed = True
            if allocations[index] >= lengths[index]:
                active.discard(index)
            if remaining <= 0:
                break
        if not progressed:
            break
    return allocations


def _balanced_clip_text(text: str, *, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    omission = "\n\n[중략]\n\n"
    if max_chars <= len(omission) + 2:
        return text[:max_chars]
    available = max_chars - len(omission)
    head_chars = (available + 1) // 2
    tail_chars = available - head_chars
    return f"{text[:head_chars].rstrip()}{omission}{text[-tail_chars:].lstrip()}"


def _press_release_table_generation_requested(request: PressReleaseDraftRequest) -> bool:
    """Return whether the user explicitly asked the draft to include a table."""

    return bool(_TABLE_REQUEST_RE.search(request.user_prompt or ""))


def _rank_reference_catalog(
    *,
    query: str,
    embedding_query: str,
    catalog: list[PressReleaseReferenceItem],
    provider: LLMProvider | None,
    embedding_model: str,
    category_hint: PressReleaseCategoryMajor | None,
    reference_index_db_path: Path | None,
) -> list[_RankedReference]:
    query_tokens = _token_list(query)
    document_texts = [_reference_search_text(item) for item in catalog]
    bm25_scores = _bm25_query_scores(query_tokens, [_token_list(text) for text in document_texts])
    dense_scores = _dense_reference_scores(
        query=embedding_query,
        catalog=catalog,
        provider=provider,
        embedding_model=embedding_model,
        reference_index_db_path=reference_index_db_path,
    )
    rows: list[_RankedReference] = []
    for item, document_text, bm25_score, dense_score in zip(
        catalog, document_texts, bm25_scores, dense_scores, strict=True
    ):
        lexical_score = _token_overlap_score(query, document_text)
        quality_score = max(0.0, min(1.0, item.quality_score / 100.0))
        review_bonus = 0.02 if item.review_status == "reviewed_ok" else 0.0
        risk_penalty = min(0.20, len(item.risk_flags) * 0.03)
        hint_bonus = 0.12 if category_hint and item.category == category_hint else 0.0
        score = (
            dense_score * 0.55
            + bm25_score * 0.25
            + lexical_score * 0.10
            + quality_score * 0.10
            + review_bonus
            + hint_bonus
            - risk_penalty
        )
        rows.append(_RankedReference(item=item, score=score))
    return sorted(rows, key=lambda row: (row.score, row.item.title), reverse=True)


def _dense_reference_scores(
    *,
    query: str,
    catalog: list[PressReleaseReferenceItem],
    provider: LLMProvider | None,
    embedding_model: str,
    reference_index_db_path: Path | None,
) -> list[float]:
    document_texts = [_reference_search_text(item) for item in catalog]
    if provider is None:
        return [0.0 for _ in document_texts]
    embedding_provider = _press_release_embedding_provider(provider)
    if reference_index_db_path is not None:
        indexed = _ready_reference_embeddings(
            db_path=reference_index_db_path,
            catalog=catalog,
            embedding_model=embedding_model,
        )
        try:
            query_embedding = embedding_provider.embed_texts([query], model=embedding_model)[0]
        except Exception as exc:
            endpoint = _press_release_embedding_endpoint_label(embedding_provider)
            raise RuntimeError(
                "보도자료 맞춤 초안 생성에 필요한 검색어 임베딩 호출에 실패했어요. "
                f"임베딩 endpoint({endpoint})와 임베딩 모델({embedding_model}) 설정을 확인해 주세요."
            ) from exc
        return [_cosine(query_embedding, indexed[str(item.sample_id)]) for item in catalog]
    try:
        embeddings = embedding_provider.embed_texts([query, *document_texts], model=embedding_model)
    except Exception as exc:
        endpoint = _press_release_embedding_endpoint_label(embedding_provider)
        raise RuntimeError(
            "보도자료 맞춤 초안 생성에 필요한 임베딩 호출에 실패했어요. "
            f"임베딩 endpoint({endpoint})와 임베딩 모델({embedding_model}) 설정을 확인해 주세요."
        ) from exc
    query_embedding = embeddings[0]
    return [_cosine(query_embedding, embedding) for embedding in embeddings[1:]]


def _press_release_embedding_provider(provider: LLMProvider) -> LLMProvider:
    if not isinstance(provider, LLMProvider):
        return provider
    profile = provider.profile
    profile_embedding_model = str(getattr(profile, "embedding_model", "") or "").strip()
    profile_embedding_base_url = str(getattr(profile, "embedding_base_url", "") or "").strip()
    if profile_embedding_model or profile_embedding_base_url:
        embedding_profile = SimpleNamespace(
            api_key_env=(
                str(getattr(profile, "embedding_api_key_env", "") or "").strip()
                or str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY").strip()
            ),
            base_url=profile_embedding_base_url,
            timeout_seconds=float(getattr(profile, "timeout_seconds", 90.0) or 90.0),
            model=profile_embedding_model,
        )
        return LLMProvider(embedding_profile)
    profile_base_url = str(getattr(profile, "base_url", "") or "").strip()
    if _has_press_release_embedding_env_override():
        embedding_profile = SimpleNamespace(
            api_key_env=(
                os.environ.get(_PRESS_RELEASE_EMBEDDING_API_KEY_ENV, "").strip()
                or str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY").strip()
            ),
            base_url=(
                os.environ.get(_PRESS_RELEASE_EMBEDDING_BASE_URL_ENV, "").strip()
                or (profile_base_url if _is_local_llm_base_url(profile_base_url) else "")
                or _DEFAULT_PRESS_RELEASE_EMBEDDING_BASE_URL
            ),
            timeout_seconds=float(getattr(profile, "timeout_seconds", 90.0) or 90.0),
            model=os.environ.get(_PRESS_RELEASE_EMBEDDING_MODEL_ENV, "").strip(),
        )
        return LLMProvider(embedding_profile)
    configured_profile = _configured_embedding_profile("press_release_embedding")
    if configured_profile is not None:
        return LLMProvider(configured_profile)
    configured_base_url = os.environ.get(_PRESS_RELEASE_EMBEDDING_BASE_URL_ENV, "").strip()
    embedding_base_url = (
        configured_base_url
        or str(getattr(profile, "embedding_base_url", "") or "").strip()
        or (profile_base_url if _is_local_llm_base_url(profile_base_url) else "")
        or _DEFAULT_PRESS_RELEASE_EMBEDDING_BASE_URL
    )
    if embedding_base_url == profile_base_url:
        return provider
    embedding_api_key_env = (
        os.environ.get(_PRESS_RELEASE_EMBEDDING_API_KEY_ENV, "").strip()
        or str(getattr(profile, "embedding_api_key_env", "") or "").strip()
        or str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY").strip()
    )
    embedding_profile = SimpleNamespace(
        api_key_env=embedding_api_key_env,
        base_url=embedding_base_url,
        timeout_seconds=float(getattr(profile, "timeout_seconds", 90.0) or 90.0),
        model="",
    )
    return LLMProvider(embedding_profile)


def _press_release_rerank_provider(provider: LLMProvider) -> Any | None:
    if not isinstance(provider, LLMProvider):
        return provider if hasattr(provider, "rerank_texts") else None
    profile = provider.profile
    profile_rerank_model = str(getattr(profile, "rerank_model", "") or "").strip()
    profile_rerank_base_url = str(getattr(profile, "rerank_base_url", "") or "").strip()
    profile_rerank_api_key_env = str(
        getattr(profile, "rerank_api_key_env", "") or ""
    ).strip()
    if profile_rerank_model or profile_rerank_base_url:
        rerank_profile = SimpleNamespace(
            api_key_env=(
                profile_rerank_api_key_env
                or str(getattr(profile, "api_key_env", "") or "VLLM_API_KEY").strip()
            ),
            base_url=profile_rerank_base_url,
            timeout_seconds=float(
                getattr(
                    profile,
                    "rerank_timeout_seconds",
                    getattr(profile, "timeout_seconds", 90.0),
                )
                or 90.0
            ),
            model=(
                profile_rerank_model
                or str(getattr(profile, "model", "") or "").strip()
                or _DEFAULT_PRESS_RELEASE_RERANK_MODEL
            ),
        )
        return LLMProvider(rerank_profile)
    profile_base_url = str(getattr(profile, "base_url", "") or "").strip()
    if _has_press_release_rerank_env_override():
        rerank_profile = SimpleNamespace(
            api_key_env=(
                os.environ.get(_PRESS_RELEASE_RERANK_API_KEY_ENV, "").strip()
                or str(getattr(profile, "api_key_env", "") or "VLLM_API_KEY").strip()
            ),
            base_url=(
                os.environ.get(_PRESS_RELEASE_RERANK_BASE_URL_ENV, "").strip()
                or (profile_base_url if _is_local_llm_base_url(profile_base_url) else "")
            ),
            timeout_seconds=_env_positive_float(
                _PRESS_RELEASE_RERANK_TIMEOUT_SECONDS_ENV,
                float(getattr(profile, "timeout_seconds", 90.0) or 90.0),
            ),
            model=(
                os.environ.get(_PRESS_RELEASE_RERANK_MODEL_ENV, "").strip()
                or str(getattr(profile, "model", "") or "").strip()
                or _DEFAULT_PRESS_RELEASE_RERANK_MODEL
            ),
        )
        return LLMProvider(rerank_profile)
    configured_profile = _configured_embedding_profile("press_release_reranker")
    if configured_profile is not None:
        return LLMProvider(configured_profile)
    return None


def _press_release_rerank_model(provider: Any | None) -> str | None:
    if provider is None:
        return None
    configured = os.environ.get(_PRESS_RELEASE_RERANK_MODEL_ENV, "").strip()
    if configured:
        return configured
    profile = getattr(provider, "profile", None)
    profile_model = str(getattr(profile, "model", "") or "").strip()
    if profile_model:
        return profile_model
    configured_profile = _configured_embedding_profile("press_release_reranker")
    if configured_profile is not None:
        configured_model = str(getattr(configured_profile, "model", "") or "").strip()
        if configured_model:
            return configured_model
    return _DEFAULT_PRESS_RELEASE_RERANK_MODEL


def _configured_embedding_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    if config is None:
        return None
    for candidate_role in _configured_embedding_role_resolution_order(role):
        profile = config.role_profile(candidate_role)
        if profile is not None:
            return profile
    return None


def _configured_embedding_role_resolution_order(role: str) -> tuple[str, ...]:
    if role == "press_release_embedding":
        return ("retrieval_embedding", "press_release_embedding")
    if role == "press_release_reranker":
        return (
            "retrieval_reranker",
            "press_release_reranker",
            "general_report_reranker",
        )
    return (role,)


def _has_press_release_embedding_env_override() -> bool:
    return any(
        os.environ.get(name, "").strip()
        for name in (
            _PRESS_RELEASE_EMBEDDING_MODEL_ENV,
            _PRESS_RELEASE_EMBEDDING_BASE_URL_ENV,
            _PRESS_RELEASE_EMBEDDING_API_KEY_ENV,
        )
    )


def _has_press_release_rerank_env_override() -> bool:
    return any(
        os.environ.get(name, "").strip()
        for name in (
            _PRESS_RELEASE_RERANK_MODEL_ENV,
            _PRESS_RELEASE_RERANK_BASE_URL_ENV,
            _PRESS_RELEASE_RERANK_API_KEY_ENV,
            _PRESS_RELEASE_RERANK_TIMEOUT_SECONDS_ENV,
        )
    )


def _press_release_embedding_endpoint_label(provider: LLMProvider) -> str:
    profile = getattr(provider, "profile", None)
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    return base_url or "provider default"


def _is_local_llm_base_url(base_url: str) -> bool:
    return (
        base_url.startswith("http://127.0.0.1")
        or base_url.startswith("http://localhost")
        or base_url.startswith("http://[::1]")
    )


def _category_signal_from_ranked(
    ranked: list[_RankedReference],
) -> tuple[PressReleaseCategoryMajor, dict[str, float], dict[str, int]]:
    categories: tuple[PressReleaseCategoryMajor, ...] = ("행사", "수사", "정책", "홍보")
    scores: dict[str, float] = {category: 0.0 for category in categories}
    counts: Counter[str] = Counter()
    for rank, row in enumerate(ranked, start=1):
        category = row.item.category
        if category is None:
            continue
        decay = 1.0 / math.sqrt(rank)
        scores[category] += row.score * decay
        counts[category] += 1
    category_major = max(categories, key=lambda category: (scores[category], counts[category]))
    return (
        category_major,
        {key: round(value, 6) for key, value in scores.items()},
        dict(counts),
    )


def _category_prior_from_source_text(source_text: str) -> PressReleaseCategoryMajor | None:
    text = source_text or ""
    signals: dict[PressReleaseCategoryMajor, tuple[str, ...]] = {
        "행사": (
            r"회의",
            r"토론회",
            r"심포지엄",
            r"협약",
            r"방문",
            r"간담회",
            r"국제공조\s*논의",
        ),
        "수사": (
            r"검거",
            r"구속",
            r"송치",
            r"압수",
            r"피의자",
            r"수사",
            r"단속",
            r"적발",
        ),
        "정책": (
            r"시스템",
            r"서비스",
            r"제도",
            r"정책",
            r"시범",
            r"운영",
            r"개통",
            r"확대",
            r"현장\s*점검",
        ),
        "홍보": (
            r"홍보",
            r"캠페인",
            r"주의보",
            r"예방\s*수칙",
            r"피해\s*예방",
            r"안내문",
        ),
    }
    scores: dict[PressReleaseCategoryMajor, int] = {}
    for category, patterns in signals.items():
        score = 0
        for pattern in patterns:
            if re.search(pattern, text):
                score += 2 if category in {"수사", "정책"} else 1
        scores[category] = score
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if not ranked or ranked[0][1] < 3:
        return None
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if ranked[0][1] - runner_up < 2:
        return None
    return ranked[0][0]


def _category_confidence_warnings(
    *,
    category_prior: PressReleaseCategoryMajor | None,
    category_major: PressReleaseCategoryMajor,
    category_conflict: bool,
) -> tuple[str, ...]:
    if not category_conflict or category_prior is None:
        return ()
    return (
        "카테고리 판단이 엇갈렸어요. 원문 신호는 "
        f"'{category_prior}'에 가깝지만 참고자료 랭커는 '{category_major}'로 분류했어요. "
        "생성된 초안의 문단 구성과 참고자료가 의도와 맞는지 확인해 주세요.",
    )


def _press_release_embedding_model(provider: LLMProvider | None) -> str:
    configured = os.environ.get(_PRESS_RELEASE_EMBEDDING_MODEL_ENV, "").strip()
    if configured:
        return configured
    profile = getattr(provider, "profile", None)
    profile_embedding_model = str(getattr(profile, "embedding_model", "") or "").strip()
    if profile_embedding_model:
        return profile_embedding_model
    configured_profile = _configured_embedding_profile("press_release_embedding")
    if configured_profile is not None:
        configured_model = str(getattr(configured_profile, "model", "") or "").strip()
        if configured_model:
            return configured_model
    return DEFAULT_EMBEDDING_MODEL


def press_release_reference_content_hash(item: PressReleaseReferenceItem) -> str:
    payload = {
        "sample_id": item.sample_id,
        "title": item.title,
        "category": item.category,
        "sub_category": item.sub_category,
        "reference_excerpt": item.reference_excerpt,
        "structure_flow": list(item.structure_flow),
        "keywords": list(item.keywords),
        "risk_flags": list(item.risk_flags),
        "quality_score": item.quality_score,
        "review_status": item.review_status,
        "structure_path": item.structure_path,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _ready_reference_embeddings(
    *,
    db_path: Path,
    catalog: list[PressReleaseReferenceItem],
    embedding_model: str,
) -> dict[str, list[float]]:
    existing = {
        str(row.get("sample_id") or ""): row
        for row in list_press_release_reference_embeddings(db_path, embedding_model=embedding_model)
    }
    ready: dict[str, list[float]] = {}
    stale_sample_ids: list[str] = []
    for item in catalog:
        sample_id = str(item.sample_id or "")
        row = existing.get(sample_id)
        embedding = list(row.get("embedding") or []) if row else []
        if (
            not row
            or not embedding
            or int(row.get("embedding_dim") or 0) != len(embedding)
            or str(row.get("content_hash") or "") != press_release_reference_content_hash(item)
        ):
            stale_sample_ids.append(sample_id)
            continue
        ready[sample_id] = [float(value) for value in embedding]
    if stale_sample_ids:
        raise RuntimeError(
            "보도자료 참고자료 추천 색인이 준비되지 않았어요. "
            "보도자료 참고자료 색인을 다시 만든 뒤 초안을 생성해 주세요."
        )
    return ready


def _reference_search_text(item: PressReleaseReferenceItem) -> str:
    return " ".join(
        part
        for part in [
            item.title,
            item.sub_category,
            item.reference_excerpt,
            " ".join(item.structure_flow),
            " ".join(item.style_rules),
            " ".join(item.keywords),
        ]
        if str(part or "").strip()
    )


def _token_list(value: str) -> list[str]:
    return [match.group(0).lower() for match in _TOKEN_RE.finditer(value or "")]


def _token_overlap_score(left: str, right: str) -> float:
    left_tokens = set(_token_list(left))
    right_tokens = set(_token_list(right))
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def _bm25_query_scores(query_tokens: list[str], documents: list[list[str]]) -> list[float]:
    if not documents:
        return []
    doc_count = len(documents)
    avgdl = sum(len(doc) for doc in documents) / max(doc_count, 1)
    doc_freq: Counter[str] = Counter()
    for doc in documents:
        doc_freq.update(set(doc))
    raw_scores: list[float] = []
    k1 = 1.5
    b = 0.75
    for doc in documents:
        term_freq = Counter(doc)
        doc_len = len(doc) or 1
        score = 0.0
        for token in query_tokens:
            if token not in term_freq:
                continue
            idf = math.log(1 + (doc_count - doc_freq[token] + 0.5) / (doc_freq[token] + 0.5))
            denom = term_freq[token] + k1 * (1 - b + b * doc_len / max(avgdl, 1e-9))
            score += idf * (term_freq[token] * (k1 + 1)) / denom
        raw_scores.append(score)
    max_score = max(raw_scores) if raw_scores else 0.0
    if max_score <= 0:
        return [0.0 for _ in raw_scores]
    return [score / max_score for score in raw_scores]


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or not right:
        return 0.0
    return max(0.0, min(1.0, sum(a * b for a, b in zip(left, right, strict=True))))


def evaluate_investigation_press_release_quality(*, title: str, body: str) -> dict[str, Any]:
    """Return deterministic QA signals for investigation/arrest press-release drafts."""

    text = f"{title}\n{body}"
    passed_checks: list[str] = []
    warnings: list[str] = []
    risk_flags = _investigation_risk_flags_for_text(text)

    if _INVESTIGATION_OUTCOME_RE.search(title):
        passed_checks.append("title_has_investigation_outcome")
    else:
        warnings.append("제목에 검거·구속·송치 등 수사 결과가 분명히 드러나지 않아요.")

    if _INVESTIGATION_SCALE_RE.search(title):
        passed_checks.append("title_has_scale_signal")
    else:
        warnings.append("제목에 피해 규모, 검거 인원, 압수량 같은 규모 정보가 부족해요.")

    first_paragraph = next((part.strip() for part in body.split("\n\n") if part.strip()), "")
    if re.search(r"서울경찰청|경찰청|수사대|수사과|형사기동대|마약범죄수사대", first_paragraph):
        passed_checks.append("lead_has_investigation_unit")
    else:
        warnings.append("첫 문단에 담당 수사부서나 발표 주체가 잘 보이지 않아요.")

    if _INVESTIGATION_OUTCOME_RE.search(first_paragraph):
        passed_checks.append("lead_has_outcome")
    else:
        warnings.append("첫 문단에 검거·구속·송치 결과가 먼저 정리되지 않았어요.")

    flow_terms = {
        "case_overview": r"사건\s*개요|혐의\s*사실|피해\s*규모",
        "method_or_feature": r"범행\s*수법|범행\s*특징|사건의\s*특징|유통\s*구조|알선|위조",
        "investigation_progress": r"수사\s*경과|수사\s*착수|추적|압수|송치",
        "next_action": r"향후|앞으로|당부|예방|공조|단속",
    }
    matched_flow = [
        name for name, pattern in flow_terms.items() if re.search(pattern, body, flags=re.IGNORECASE)
    ]
    if len(matched_flow) >= 3:
        passed_checks.append("body_matches_investigation_flow")
    else:
        warnings.append("본문에 사건 개요, 범행 수법, 수사 경과, 향후 조치 흐름이 충분히 분리되지 않았어요.")

    if "body_phone_present" not in risk_flags:
        passed_checks.append("no_body_phone_number")
    else:
        warnings.append("본문에 담당자 연락처가 아닌 전화번호가 포함됐을 수 있어요.")

    if "guilt_assertion_review" not in risk_flags:
        passed_checks.append("no_guilt_assertion_signal")
    else:
        warnings.append("유죄 확정처럼 읽힐 수 있는 단정 표현을 검토해야 해요.")

    score = max(0, min(100, len(passed_checks) * 12 - len(risk_flags) * 6))
    return {
        "schema_version": "press-release-investigation-quality/v1",
        "score": score,
        "passed_checks": passed_checks,
        "warnings": warnings,
        "risk_flags": risk_flags,
        "matched_pattern_source": str(SMPA_INVESTIGATION_PATTERN_CARDS_PATH),
    }


def _generate_dynamic_draft(
    *,
    provider: LLMProvider,
    request: PressReleaseDraftRequest,
    references: list[PressReleaseReferenceItem],
    category_major: PressReleaseCategoryMajor,
    source_metadata: dict[str, Any] | None,
    grounding_mode: PressReleaseGroundingMode,
    generation_backend: str | None,
    progress_callback: PressReleaseProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
) -> tuple[PressReleaseDynamicDraft, dict[str, Any]]:
    _ = generation_backend
    if grounding_mode == "legacy_full_reference":
        _emit_progress(
            progress_callback,
            "outline_generating",
            "비슷한 보도자료의 전개 흐름을 확인하고 있어요.",
            percent=42,
        )
        _emit_progress(
            progress_callback,
            "outline_ready",
            "보도자료 작성 흐름을 준비했어요.",
            percent=55,
        )
        _emit_progress(
            progress_callback,
            "draft_generating",
            "보도자료 초안을 작성하고 있어요.",
            percent=58,
        )
        draft = _generate_dynamic_markdown_draft_legacy(
            provider,
            request,
            references,
            category_major,
            progress_callback=progress_callback,
            stream_markdown=stream_markdown,
            cancel_checker=cancel_checker,
        )
        _raise_if_press_release_generation_cancelled(cancel_checker)
        _emit_progress(
            progress_callback,
            "outline_item_completed",
            "보도자료 초안을 작성했어요.",
            percent=80,
        )
        return draft, {"mode": "legacy_full_reference"}
    return _generate_dynamic_markdown_draft_with_grounded_blocks(
        provider=provider,
        request=request,
        references=references,
        category_major=category_major,
        source_metadata=source_metadata,
        progress_callback=progress_callback,
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
    )


def _generate_dynamic_markdown_draft_legacy(
    provider: LLMProvider,
    request: PressReleaseDraftRequest,
    references: list[PressReleaseReferenceItem],
    category_major: PressReleaseCategoryMajor,
    *,
    progress_callback: PressReleaseProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
) -> PressReleaseDynamicDraft:
    reference_samples = _load_reference_samples(references)
    if not reference_samples:
        raise ValueError("dynamic_reference_samples_unavailable")
    reference_text = _build_dynamic_reference_text(reference_samples)
    pattern_text = _build_investigation_pattern_text(category_major)
    requirements_text = _build_structure_requirements_prompt(category_major)
    messages = [
            {
                "role": "system",
                "content": _press_release_markdown_system_prompt(
                    request=request,
                    category_major=category_major,
                    requirements_text=requirements_text,
                    pattern_text=pattern_text,
                    grounded=False,
                )
                + "\n\n"
                + reference_text,
            },
            {
                "role": "user",
                "content": "\n\n".join(
                    [
                        f"[작성 기준]\n기준일자: {request.reference_date or '미지정'}\n연도가 없는 일시·날짜는 기준일자의 연도로 해석한다.",
                        f"[발표 주체]\n{request.agency_name}",
                        f"[문건 제목]\n{request.source_title or '미입력'}",
                        f"[카테고리 힌트]\n{request.category_major_hint or '미지정'}",
                        f"[추가 사용자 지시]\n{request.user_prompt.strip() or '없음'}",
                        f"[원문(Source Text)]\n{request.source_text}",
                    ]
                ),
            },
        ]
    markdown = _generate_press_release_markdown_text(
        provider=provider,
        messages=messages,
        temperature=0.2,
        max_tokens=_press_release_draft_max_tokens(),
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
        progress_callback=progress_callback,
    )
    return _parse_press_release_markdown_dynamic_draft(
        markdown,
        request=request,
        block_contexts=[],
        table_generation_requested=_press_release_table_generation_requested(request),
    )


def _generate_press_release_markdown_text(
    *,
    provider: LLMProvider,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
    progress_callback: PressReleaseProgressCallback | None,
) -> str:
    _raise_if_press_release_generation_cancelled(cancel_checker)
    if not stream_markdown:
        text = provider.generate_text(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        _raise_if_press_release_generation_cancelled(cancel_checker)
        return text
    chunks: list[str] = []
    for delta in provider.stream_text(
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        cancel_checker=cancel_checker,
    ):
        _raise_if_press_release_generation_cancelled(cancel_checker)
        chunks.append(delta)
        _emit_progress(
            progress_callback,
            "draft_delta",
            "보도자료 초안을 작성하고 있어요.",
            delta=delta,
        )
    _raise_if_press_release_generation_cancelled(cancel_checker)
    markdown = "".join(chunks)
    _emit_progress(
        progress_callback,
        "draft_done",
        "보도자료 초안을 작성했어요.",
    )
    return markdown


def _raise_if_press_release_generation_cancelled(
    cancel_checker: Callable[[], bool] | None,
) -> None:
    if cancel_checker is not None and cancel_checker():
        raise GenerationCancelledError("문서 작성을 중단했어요.")


def _generate_dynamic_markdown_draft_with_grounded_blocks(
    *,
    provider: LLMProvider,
    request: PressReleaseDraftRequest,
    references: list[PressReleaseReferenceItem],
    category_major: PressReleaseCategoryMajor,
    source_metadata: dict[str, Any] | None,
    progress_callback: PressReleaseProgressCallback | None,
    stream_markdown: bool,
    cancel_checker: Callable[[], bool] | None,
) -> tuple[PressReleaseDynamicDraft, dict[str, Any]]:
    reference_samples = _load_reference_samples(references)
    if not reference_samples:
        raise ValueError("dynamic_reference_samples_unavailable")
    _emit_progress(
        progress_callback,
        "outline_generating",
        "비슷한 보도자료의 전개 흐름을 확인하고 있어요.",
        percent=42,
    )
    evidence_store = _build_press_release_evidence_store(
        request,
        provider=provider,
        source_metadata=source_metadata,
    )
    block_contexts = _build_press_release_block_contexts(
        request=request,
        category_major=category_major,
        reference_samples=reference_samples,
        evidence_store=evidence_store,
    )
    block_context_count = len(block_contexts)
    _emit_progress(
        progress_callback,
        "outline_ready",
        "보도자료 작성 흐름을 준비했어요.",
        block_context_count=block_context_count,
        percent=55,
    )
    requirements_text = _build_structure_requirements_prompt(category_major)
    pattern_text = _build_investigation_pattern_text(category_major)
    _emit_progress(
        progress_callback,
        "draft_generating",
        "보도자료 초안을 작성하고 있어요.",
        block_context_count=block_context_count,
        percent=58,
    )
    messages = [
            {
                "role": "system",
                "content": _press_release_markdown_system_prompt(
                    request=request,
                    category_major=category_major,
                    requirements_text=requirements_text,
                    pattern_text=pattern_text,
                    grounded=True,
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "writing_basis": {
                            "reference_date": request.reference_date or "미지정",
                            "basis_text": f"기준일자: {request.reference_date or '미지정'}",
                            "date_rule": "연도가 없는 일시·날짜는 기준일자의 연도로 해석한다.",
                            "agency_name": request.agency_name,
                            "source_title": request.source_title or "미입력",
                            "category_hint": request.category_major_hint or "미지정",
                            "user_prompt": request.user_prompt.strip() or "없음",
                        },
                        "generation_contract": {
                            "reference_context_purpose": "structure_and_style_only",
                            "source_context_purpose": "facts_only",
                            "table_generation_requested": _press_release_table_generation_requested(
                                request
                            ),
                            "citation_comment_format": "<!-- citations: 1,2 -->",
                        },
                        "block_contexts": block_contexts,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            },
        ]
    markdown = _generate_press_release_markdown_text(
        provider=provider,
        messages=messages,
        temperature=0.2,
        max_tokens=_press_release_draft_max_tokens(),
        stream_markdown=stream_markdown,
        cancel_checker=cancel_checker,
        progress_callback=progress_callback,
    )
    draft = _parse_press_release_markdown_dynamic_draft(
        markdown,
        request=request,
        block_contexts=block_contexts,
        table_generation_requested=_press_release_table_generation_requested(request),
    )
    grounding_validation_errors = _dynamic_grounding_validation_errors(
        draft,
        block_contexts=block_contexts,
    )
    if grounding_validation_errors:
        LOGGER.warning(
            "press_release_dynamic_grounding_validation_failed "
            "follow_up_required=true errors=%s block_count=%s",
            ",".join(grounding_validation_errors),
            len(draft.blocks),
        )
    _normalize_dynamic_grounding_citations(draft, block_contexts=block_contexts)
    _emit_progress(
        progress_callback,
        "outline_item_completed",
        "보도자료 초안을 작성했어요.",
        block_count=len(draft.blocks),
        percent=80,
    )
    return draft, _press_release_grounding_metadata(evidence_store, block_contexts)


def _press_release_markdown_system_prompt(
    *,
    request: PressReleaseDraftRequest,
    category_major: PressReleaseCategoryMajor,
    requirements_text: str,
    pattern_text: str,
    grounded: bool,
) -> str:
    output_contract = (
        "[파싱 필수 출력 계약]\n"
        "다음 형식은 권고가 아니라 기계 파싱을 위한 필수 계약이다. "
        "내용 작성보다 형식 준수를 우선한다.\n"
        "1. 응답 전체는 정확히 하나의 `md` fenced code block으로만 구성한다. "
        "코드블록 밖의 설명, 인사말, 주석, JSON, XML은 절대 출력하지 않는다.\n"
        "2. 코드블록의 첫 번째 non-empty 줄은 반드시 `**제목**`, "
        "두 번째 non-empty 줄은 반드시 `- 부제` 형식으로 쓴다. 둘 중 하나도 생략하지 않는다.\n"
        "3. 부제 다음에는 본문 섹션을 최소 3개 작성하고, "
        "서로 다른 섹션을 한 문단으로 합치지 않는다.\n"
        "4. 모든 섹션 표식은 반드시 새 줄 맨 앞에 `□ 문단명 [role]` 형식으로 쓴다. "
        "`#`·`##` 제목, 번호 목록, role 없는 `□ 문단명`으로 대체하지 않는다.\n"
        "5. 첫 섹션 role은 `hook` 또는 `lead`, 중간에는 최소 하나의 `body`, "
        "마지막 섹션 role은 `plan`, `statement`, `closing` 중 하나여야 한다.\n"
        "6. 각 섹션 표식 바로 다음 줄부터 해당 본문을 쓰고, "
        "각 섹션에 최소 한 개의 완결된 문장을 넣는다.\n"
        "7. 내용을 충분히 작성하기 어렵더라도 위 제목·부제·최소 3개 섹션 구조는 그대로 유지한다. "
        "형식 대신 사유나 설명문을 출력하지 않는다.\n\n"
    )
    grounding_rules = (
        "block_contexts의 source_context는 사실 작성에 사용할 유일한 원문 근거다. "
        "각 `□` 문단 아래에는 사용한 source_context.chunks 번호를 "
        "`<!-- citations: 1,2 -->` 형식의 HTML comment로 적는다. "
        "각 문단의 comment에는 해당 문단 role에 연결된 "
        "block_context.source_context.citation_chunk_indexes 안의 번호만 적고, "
        "다른 문단의 번호를 합쳐 쓰지 않는다. "
        "이 comment는 내부 검증용이며 본문 문장으로 쓰지 않는다. "
        "근거가 부족한 주장은 본문에 쓰지 말고 `<!-- unsupported: 사유 -->` comment로만 적는다.\n"
        if grounded
        else ""
    )
    return (
        "당신은 경찰청 보도자료 전문 에디터다.\n\n"
        "사용자가 제공한 내부 보고 원문을 레퍼런스 구조와 규칙에 맞는 대외 배포용 보도자료로 재작성하라.\n"
        f"{output_contract}"
        "출력은 JSON이 아니라 파서 친화적 Markdown이다.\n"
        "응답은 하나의 `md` fenced code block 안에만 작성하고, 코드블록 밖 설명은 쓰지 않는다.\n"
        "첫 번째 non-empty 줄은 반드시 `**제목**` 형식의 보도자료 제목이다.\n"
        "두 번째 non-empty 줄은 반드시 `- `로 시작하는 부제 문장이다.\n"
        "부제 본문은 실제 경찰 보도자료 예시처럼 `경찰, ...`로 시작하는 흐름을 우선 사용한다.\n"
        "예: `- 경찰, 성탄절 인파 관리 총력 대응 나서`, "
        "`- 경찰, 제9회 전국동시지방선거 선거사범 단속체제 본격 가동`, "
        "`- 경찰, 지역 밀착형 부패 근절을 위한 토착 비리 특별단속 추진`.\n"
        "원문 근거가 있는 제목의 핵심 조치만 한 문장으로 요약한다.\n"
        "본문 문단은 `□ 도입 [lead]`, `□ 본문 [body]`, `□ 향후 계획 [plan]`, "
        "`□ 기관 입장 [statement]`처럼 `□` 섹션으로 나눈다.\n"
        "허용 role은 hook, lead, body, plan, statement, closing이며 대괄호 안에 표시할 수 있다.\n"
        "첫 문단은 hook 또는 lead, 마지막 문단은 plan, statement, closing 중 하나로 끝낸다.\n"
        "본문은 보도자료 문단처럼 자연스러운 문장으로 쓰되, bullet을 사용해야 하면 `- `만 사용한다.\n"
        "원문에 없는 사실, 수치, 기관명, 일정, 인용을 추가하지 않는다.\n"
        "reference_context와 레퍼런스 few-shot은 구조와 문체 참고용이며 사실을 가져오지 않는다.\n"
        f"{grounding_rules}"
        "사용자가 추가 지시에서 표 작성을 명시적으로 요청한 경우에만 Markdown 파이프 표를 넣을 수 있다. "
        "표는 직전 `□` 문단 아래에 두고, 표 rows의 모든 행은 같은 열 수로 작성한다.\n\n"
        f"{template_style_flow_prompt_block(PRESS_RELEASE_TEMPLATE_ID, request.style_flow_prompt)}\n\n"
        f"{requirements_text}"
        f"{pattern_text}"
        f"[카테고리]\n{category_major}\n"
    )


def _parse_press_release_markdown_dynamic_draft(
    markdown: str,
    *,
    request: PressReleaseDraftRequest,
    block_contexts: list[dict[str, Any]],
    table_generation_requested: bool,
) -> PressReleaseDynamicDraft:
    try:
        return _parse_press_release_markdown_dynamic_draft_strict(
            markdown,
            request=request,
            block_contexts=block_contexts,
            table_generation_requested=table_generation_requested,
        )
    except Exception as exc:
        LOGGER.warning(
            "press_release_markdown_parse_failed follow_up_required=true "
            "error_type=%s",
            type(exc).__name__,
        )
        return _recover_press_release_markdown_dynamic_draft(
            markdown,
            request=request,
            block_contexts=block_contexts,
        )


def _parse_press_release_markdown_dynamic_draft_strict(
    markdown: str,
    *,
    request: PressReleaseDraftRequest,
    block_contexts: list[dict[str, Any]],
    table_generation_requested: bool,
) -> PressReleaseDynamicDraft:
    document = extract_markdown_document(markdown).lstrip("\ufeff")
    title, subtitle, body_lines = _press_release_markdown_title_subtitle_and_body(
        document,
        fallback_title=request.source_title or "보도자료 초안",
    )
    raw_sections = _press_release_markdown_sections(body_lines)
    if not raw_sections:
        raw_sections = [
            {
                "label": "도입",
                "role": "lead",
                "lines": [line for line in body_lines if line.strip()],
            }
        ]
    context_by_role = _press_release_context_by_role(block_contexts)
    blocks: list[dict[str, Any]] = []
    for section_index, raw_section in enumerate(raw_sections):
        role = _press_release_role_for_section(
            str(raw_section.get("label") or ""),
            str(raw_section.get("role") or ""),
            section_index=section_index,
            section_count=len(raw_sections),
        )
        text, tables, citations, unsupported_claims = _press_release_section_markdown_parts(
            raw_section.get("lines") if isinstance(raw_section.get("lines"), list) else [],
            role=role,
            context=context_by_role.get(role),
            table_generation_requested=table_generation_requested,
            table_index=len(blocks),
        )
        if not text and not tables:
            continue
        blocks.append(
            {
                "role": role,
                "text": text,
                "tables": tables,
                "citations": citations,
                "unsupported_claims": unsupported_claims,
            }
        )
    blocks = _normalize_press_release_markdown_blocks(blocks)
    return PressReleaseDynamicDraft.model_validate(
        {"title": title, "subtitle": subtitle, "blocks": blocks}
    )


def _recover_press_release_markdown_dynamic_draft(
    markdown: str,
    *,
    request: PressReleaseDraftRequest,
    block_contexts: list[dict[str, Any]],
) -> PressReleaseDynamicDraft:
    document = extract_markdown_document(markdown).lstrip("\ufeff")
    fallback_title = request.source_title.strip() or "보도자료 초안"
    title, subtitle, body_lines = _press_release_markdown_title_subtitle_and_body(
        document,
        fallback_title=fallback_title,
    )
    recovered_lines: list[str] = []
    for line in body_lines:
        stripped = line.strip()
        if _press_release_section_marker(stripped) is not None:
            continue
        stripped, _comments = _press_release_strip_inline_html_comments(stripped)
        if stripped:
            recovered_lines.append(_press_release_text_line(stripped))
        elif recovered_lines and recovered_lines[-1]:
            recovered_lines.append("")
    recovered_text = _join_press_release_markdown_text(recovered_lines)
    if not recovered_text:
        recovered_text = document.strip() or request.source_text.strip() or fallback_title

    lead_context = _press_release_context_by_role(block_contexts).get("lead")
    citations = [
        {
            "chunk_index": index,
            "used_for": _press_release_citation_label("lead", lead_context),
        }
        for index in sorted(_valid_press_release_context_citation_indexes(lead_context))
    ]
    return PressReleaseDynamicDraft.model_validate(
        {
            "title": title or fallback_title,
            "subtitle": subtitle,
            "blocks": [
                {
                    "role": "lead",
                    "text": recovered_text,
                    "citations": citations,
                }
            ],
        }
    )


def press_release_markdown_to_template_payload(
    markdown: str,
    *,
    base_payload: dict[str, Any] | None = None,
    source_title: str = "",
    category_major: PressReleaseCategoryMajor | str | None = None,
    reference_date: date | datetime | str | None = None,
    table_generation_requested: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """Convert parser-friendly press-release Markdown into template payload."""

    resolved_category: PressReleaseCategoryMajor = (
        category_major if category_major in {"행사", "수사", "정책", "홍보"} else "정책"
    )  # type: ignore[assignment]
    request = PressReleaseDraftRequest(
        source_title=source_title,
        reference_date=str(reference_date or ""),
        category_major_hint=resolved_category,
    )
    dynamic_draft = _parse_press_release_markdown_dynamic_draft(
        markdown,
        request=request,
        block_contexts=[],
        table_generation_requested=table_generation_requested,
    )
    document = _normalize_dynamic_draft(dynamic_draft, resolved_category)
    generated = GeneratedPressReleaseDraft(
        classification=PressReleaseClassification(category_major=resolved_category),
        document=document,
        generation_mode="dynamic",
        table_generation_requested=table_generation_requested,
        dynamic_document=dynamic_draft,
        warnings=[],
        grounding_mode="legacy_full_reference",
        evidence_audit=_skipped_evidence_audit(),
    )
    payload, _section_labels = press_release_draft_to_template_payload(
        generated,
        base_payload=base_payload,
        reference_date=reference_date,
    )
    return payload, []


def _press_release_markdown_title_subtitle_and_body(
    document: str,
    *,
    fallback_title: str,
) -> tuple[str, str, list[str]]:
    lines = document.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty_index = next((index for index, line in enumerate(lines) if line.strip()), None)
    if nonempty_index is None:
        return fallback_title, "", []
    first = lines[nonempty_index].strip()
    title = _strip_press_release_title_markup(first) or fallback_title
    body_start = nonempty_index + 1
    if first.startswith("□"):
        title = fallback_title
        body_start = nonempty_index
    subtitle = ""
    body_lines = lines[body_start:]
    subtitle_index = next((index for index, line in enumerate(body_lines) if line.strip()), None)
    if subtitle_index is not None:
        subtitle_candidate = body_lines[subtitle_index].strip()
        subtitle_text = _strip_press_release_subtitle_markup(subtitle_candidate)
        if subtitle_text:
            subtitle = subtitle_text
            body_lines = body_lines[:subtitle_index] + body_lines[subtitle_index + 1 :]
    return title, subtitle, body_lines


def _strip_press_release_title_markup(value: str) -> str:
    stripped = value.strip().lstrip("#").strip()
    if stripped.startswith("**") and stripped.endswith("**") and len(stripped) > 4:
        stripped = stripped[2:-2].strip()
    return stripped


def _strip_press_release_subtitle_markup(value: str) -> str:
    stripped = _strip_press_release_title_markup(value)
    if stripped.startswith("□"):
        return ""
    if stripped.startswith(("부제:", "부제：")):
        return _clean_press_release_subtitle(re.sub(r"^부제[:：]\s*", "", stripped))
    if re.match(r"^[-–—]\s+", stripped):
        return _clean_press_release_subtitle(stripped)
    return ""


def _clean_press_release_subtitle(value: str) -> str:
    cleaned = " ".join(str(value or "").split()).strip()
    cleaned = re.sub(r"^[-–—]\s*", "", cleaned).strip()
    return cleaned


def _press_release_markdown_sections(lines: list[str]) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current is not None:
                current.setdefault("lines", []).append(line)
            continue
        marker = _press_release_section_marker(stripped)
        if marker is not None:
            current = {"label": marker[0], "role": marker[1], "lines": []}
            sections.append(current)
            continue
        if current is None:
            current = {"label": "도입", "role": "", "lines": []}
            sections.append(current)
        current.setdefault("lines", []).append(line)
    return sections


def _press_release_section_marker(value: str) -> tuple[str, str] | None:
    stripped = value.strip()
    if stripped.startswith("□"):
        normalized = stripped[1:].strip()
    else:
        heading = re.match(r"^#{1,6}\s+(?P<label>.+?)\s*#*$", stripped)
        normalized = str(heading.group("label") or "").strip() if heading else ""
    if not normalized:
        return None
    role = ""
    match = re.search(r"\[(?P<role>[A-Za-z_]+)\]\s*$", normalized)
    if match is not None:
        role = match.group("role").strip().lower()
        normalized = normalized[: match.start()].strip()
    return normalized, role


def _press_release_role_for_section(
    label: str,
    explicit_role: str,
    *,
    section_index: int,
    section_count: int,
) -> str:
    if explicit_role in {"hook", "lead", "body", "plan", "statement", "closing"}:
        return explicit_role
    compact = re.sub(r"\s+", "", label)
    if any(keyword in compact for keyword in ("도입", "개요", "핵심", "발표")):
        return "lead"
    if any(keyword in compact for keyword in ("향후", "계획", "후속", "일정")):
        return "plan"
    if any(keyword in compact for keyword in ("입장", "당부", "마무리", "기대효과")):
        return "statement"
    if section_index == 0:
        return "lead"
    if section_index == section_count - 1:
        return "statement"
    return "body"


def _press_release_section_markdown_parts(
    lines: list[Any],
    *,
    role: str,
    context: dict[str, Any] | None,
    table_generation_requested: bool,
    table_index: int,
) -> tuple[
    str,
    list[PressReleaseDynamicTableSpec],
    list[dict[str, Any]],
    list[str],
]:
    text_lines: list[str] = []
    tables: list[PressReleaseDynamicTableSpec] = []
    explicit_citations: list[int] = []
    unsupported_claims: list[str] = []
    cursor = 0
    while cursor < len(lines):
        raw_line = str(lines[cursor] or "")
        stripped = raw_line.strip()
        if not stripped:
            cursor += 1
            continue
        comment = _press_release_html_comment(stripped)
        if comment is not None:
            explicit_citations.extend(_press_release_citation_indexes_from_comment(comment))
            unsupported_claims.extend(_press_release_unsupported_from_comment(comment))
            cursor += 1
            continue
        stripped, inline_comments = _press_release_strip_inline_html_comments(stripped)
        for inline_comment in inline_comments:
            explicit_citations.extend(
                _press_release_citation_indexes_from_comment(inline_comment)
            )
            unsupported_claims.extend(_press_release_unsupported_from_comment(inline_comment))
        if not stripped:
            cursor += 1
            continue
        table_capture = _press_release_capture_table(lines, start_index=cursor)
        if table_capture is not None:
            table_lines, next_index = table_capture
            if table_generation_requested:
                table = _press_release_table_from_markdown(
                    "\n".join(table_lines),
                    table_id=f"press-release-markdown-table-{table_index}-{len(tables)}",
                )
                if table is not None:
                    tables.append(table)
            cursor = next_index
            continue
        normalized_line = _press_release_text_line(stripped)
        if normalized_line:
            text_lines.append(normalized_line)
        cursor += 1
    citations = _press_release_citations_for_context(
        explicit_citations,
        role=role,
        context=context,
    )
    return (
        _join_press_release_markdown_text(text_lines),
        tables,
        citations,
        unsupported_claims,
    )


def _press_release_capture_table(
    lines: list[Any],
    *,
    start_index: int,
) -> tuple[list[str], int] | None:
    table_lines: list[str] = []
    cursor = start_index
    while cursor < len(lines):
        stripped = str(lines[cursor] or "").strip()
        if not stripped.startswith("|"):
            break
        table_lines.append(stripped)
        cursor += 1
    if len(table_lines) < 2:
        return None
    return table_lines, cursor


def _press_release_table_from_markdown(
    markdown: str,
    *,
    table_id: str,
) -> PressReleaseDynamicTableSpec | None:
    try:
        table_spec = parse_markdown_table(
            markdown,
            table_id=table_id,
            width_policy="measured_text_width",
            repair=True,
            max_body_rows=4,
        )
    except ValueError:
        return None
    return PressReleaseDynamicTableSpec.model_validate(
        {
            "table_id": table_spec.table_id,
            "rows": table_spec.rows,
            "header_row_count": table_spec.header_row_count,
            "header_col_count": table_spec.header_col_count,
            "width_policy": table_spec.width_policy,
            "treat_as_char": table_spec.treat_as_char,
        }
    )


def _press_release_html_comment(value: str) -> str | None:
    if not value.startswith("<!--") or not value.endswith("-->"):
        return None
    return value[4:-3].strip()


def _press_release_strip_inline_html_comments(value: str) -> tuple[str, list[str]]:
    comments = [
        str(match.group("comment") or "").strip()
        for match in _HTML_COMMENT_RE.finditer(value)
    ]
    if not comments:
        return value, []
    return _HTML_COMMENT_RE.sub("", value).strip(), comments


def _press_release_citation_indexes_from_comment(comment: str) -> list[int]:
    lowered = comment.lower()
    if "citation" not in lowered and "cite" not in lowered:
        return []
    return [int(match.group(0)) for match in re.finditer(r"\d+", comment)]


def _press_release_unsupported_from_comment(comment: str) -> list[str]:
    lowered = comment.lower()
    if "unsupported" not in lowered:
        return []
    _, _, reason = comment.partition(":")
    reason = reason.strip()
    return [reason] if reason else ["근거 부족"]


def _press_release_text_line(value: str) -> str:
    stripped = value.strip()
    for marker in ("- ", "◦ ", "▸ ", "* "):
        if stripped.startswith(marker):
            return stripped[len(marker) :].strip()
    return stripped


def _join_press_release_markdown_text(lines: list[str]) -> str:
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line:
            if current:
                paragraphs.append(" ".join(current).strip())
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(" ".join(current).strip())
    return "\n\n".join(paragraph for paragraph in paragraphs if paragraph)


def _press_release_context_by_role(
    block_contexts: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    context_by_role: dict[str, dict[str, Any]] = {}
    for context in block_contexts:
        for role in context.get("roles") or []:
            context_by_role[str(role)] = context
    return context_by_role


def _press_release_citations_for_context(
    indexes: list[int],
    *,
    role: str,
    context: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    return [
        {"chunk_index": index, "used_for": _press_release_citation_label(role, context)}
        for index in dict.fromkeys(indexes)
    ]


def _press_release_citation_label(role: str, context: dict[str, Any] | None) -> str:
    label = str((context or {}).get("label") or "").strip()
    return label or role or "보도자료 문단"


def _normalize_press_release_markdown_blocks(
    blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not blocks:
        raise ValueError("보도자료 Markdown 초안에서 본문 문단을 찾지 못했어요.")
    normalized = [dict(block) for block in blocks]
    if normalized[0].get("role") not in _DYNAMIC_ROLE_OPENERS:
        normalized[0]["role"] = "lead"
    if normalized[-1].get("role") not in _DYNAMIC_ROLE_CLOSERS:
        normalized[-1]["role"] = "closing"
    return normalized


def _normalize_dynamic_draft(
    draft: PressReleaseDynamicDraft,
    category_major: PressReleaseCategoryMajor,
    *,
    fallback_subtitle: str = "",
) -> PressReleaseDocument:
    blocks = [(block.role, block.text.strip()) for block in draft.blocks if block.text.strip()]
    lead = next((text for role, text in blocks if role in _DYNAMIC_ROLE_OPENERS), "")
    body = [text for role, text in blocks if role == "body"]
    plan = "\n\n".join(text for role, text in blocks if role == "plan")
    statement = "\n\n".join(text for role, text in blocks if role in {"statement", "closing"})
    return _document_for_parts(
        category_major=category_major,
        title=draft.title,
        subtitle=draft.subtitle or fallback_subtitle,
        lead=lead,
        body_parts=body,
        plan=plan,
        statement=statement,
    )


def _build_press_release_evidence_store(
    request: PressReleaseDraftRequest,
    *,
    provider: LLMProvider,
    source_metadata: dict[str, Any] | None,
) -> GeneralReportEvidenceStore:
    embedding_provider = _press_release_embedding_provider(provider)
    rerank_provider = _press_release_rerank_provider(provider)
    source_metadata = _press_release_source_metadata(request, source_metadata)
    return build_general_report_evidence_store(
        request.source_text,
        source_metadata=source_metadata,
        chunking_options=GeneralReportChunkingOptions(
            target_chars=900,
            overlap_chars=_DEFAULT_PRESS_RELEASE_CHUNK_OVERLAP_CHARS,
            min_chunk_chars=180,
            prefer_page_boundaries=True,
            prefer_report_structure=True,
            prefer_semantic_boundaries=True,
        ),
        embedding_provider=embedding_provider,
        embedding_model=_press_release_embedding_model(provider),
        require_embeddings=False,
        rerank_provider=rerank_provider,
        rerank_model=_press_release_rerank_model(rerank_provider),
        require_reranker=_press_release_require_reranker(),
    )


def _press_release_source_metadata(
    request: PressReleaseDraftRequest,
    source_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    metadata = dict(source_metadata or {})
    source_title = request.source_title.strip()
    if not source_title:
        return metadata

    metadata.setdefault("source_title", source_title)
    raw_documents = metadata.get("documents")
    documents = [
        dict(document)
        for document in raw_documents
        if isinstance(document, dict)
    ] if isinstance(raw_documents, list) else []
    document_titles = {
        str(
            document.get("title")
            or document.get("source_title")
            or document.get("filename")
            or document.get("attachment_id")
            or document.get("source_id")
            or ""
        ).strip()
        for document in documents
    }
    if source_title not in document_titles:
        documents.insert(0, {"source_id": "source_text", "title": source_title})
    metadata["documents"] = documents
    return metadata


def _build_press_release_block_contexts(
    *,
    request: PressReleaseDraftRequest,
    category_major: PressReleaseCategoryMajor,
    reference_samples: list[PressReleaseStructureSample],
    evidence_store: GeneralReportEvidenceStore,
) -> list[dict[str, Any]]:
    plans = _press_release_block_plans(request, category_major)
    outline = GeneralReportOutline(
        title=request.source_title or "보도자료 초안",
        sections=[
            {
                "heading": plan["context_id"],
                "objective": plan["objective"],
                "evidence_summary": plan["evidence_summary"],
                "retrieval_queries": plan["retrieval_queries"],
                "must_cover": plan["must_cover"],
            }
            for plan in plans
        ],
    )
    source_context_chars = _press_release_block_source_context_chars()
    retrieval_options = GeneralReportRetrievalOptions(
        max_pack_chunks=3,
        min_relevance_score=0.08,
        include_adjacent_chunks=True,
        external_rerank_top_k=_press_release_block_external_rerank_top_k(),
        require_reranker=_press_release_require_reranker(),
    )
    shared_source_cards = _build_press_release_shared_source_cards(
        evidence_store,
        outline=outline,
        plans=plans,
        max_chars=source_context_chars,
        retrieval_options=retrieval_options,
    )
    contexts: list[dict[str, Any]] = []
    for index, plan in enumerate(plans):
        section_plan = outline.sections[index]
        source_context = _press_release_section_source_context(
            evidence_store,
            outline=outline,
            section_plan=section_plan,
            context_id=str(plan["context_id"]),
            max_chars=source_context_chars,
            retrieval_options=retrieval_options,
            retrieved_cards=shared_source_cards,
        )
        contexts.append(
            {
                "context_id": plan["context_id"],
                "roles": plan["roles"],
                "label": plan["label"],
                "objective": plan["objective"],
                "source_context": source_context,
                "reference_context": _press_release_reference_context_for_plan(
                    reference_samples,
                    plan=plan,
                    max_chars=_press_release_block_reference_context_chars(),
                ),
            }
        )
    return contexts


def _build_press_release_shared_source_cards(
    evidence_store: GeneralReportEvidenceStore,
    *,
    outline: GeneralReportOutline,
    plans: list[dict[str, Any]],
    max_chars: int,
    retrieval_options: GeneralReportRetrievalOptions,
) -> list[GeneralReportEvidenceCard] | None:
    if not evidence_store.cards:
        return []
    if len(evidence_store.cards) <= 1:
        if evidence_store.source_text_chars <= max_chars:
            return None
        return list(evidence_store.cards)

    shared_section_plan = _press_release_shared_source_section_plan(plans=plans)
    plan_count = max(1, len(plans))
    return build_general_report_section_evidence_pack(
        evidence_store,
        outline=outline,
        section_plan=shared_section_plan,
        max_chars=max_chars * plan_count,
        retrieval_options=_press_release_shared_retrieval_options(
            retrieval_options,
            plan_count=plan_count,
        ),
    )


def _press_release_shared_source_section_plan(
    *,
    plans: list[dict[str, Any]],
) -> Any:
    retrieval_queries: list[str] = []
    must_cover: list[str] = []
    objectives: list[str] = []
    evidence_summaries: list[str] = []
    for plan in plans:
        objectives.append(str(plan.get("objective") or ""))
        evidence_summaries.append(str(plan.get("evidence_summary") or ""))
        retrieval_queries.extend(str(value) for value in plan.get("retrieval_queries") or [])
        must_cover.extend(str(value) for value in plan.get("must_cover") or [])
    return SimpleNamespace(
        heading="보도자료 전체",
        objective="\n".join(_unique_press_release_strings(objectives)),
        evidence_summary="\n".join(_unique_press_release_strings(evidence_summaries)),
        retrieval_queries=_unique_press_release_strings(retrieval_queries),
        must_cover=_unique_press_release_strings(must_cover),
    )


def _press_release_shared_retrieval_options(
    retrieval_options: GeneralReportRetrievalOptions,
    *,
    plan_count: int,
) -> GeneralReportRetrievalOptions:
    options = retrieval_options.normalized()
    shared_max_pack_chunks = max(
        options.max_pack_chunks,
        options.max_pack_chunks * max(1, plan_count),
    )
    return GeneralReportRetrievalOptions(
        bm25_top_k=options.bm25_top_k,
        vector_top_k=options.vector_top_k,
        rerank_top_k=max(options.rerank_top_k, shared_max_pack_chunks),
        max_pack_chunks=shared_max_pack_chunks,
        diversity=options.diversity,
        min_relevance_score=options.min_relevance_score,
        include_adjacent_chunks=options.include_adjacent_chunks,
        require_embeddings=options.require_embeddings,
        external_rerank_top_k=options.external_rerank_top_k,
        require_reranker=options.require_reranker,
    )


def _unique_press_release_strings(values: list[str]) -> list[str]:
    unique: list[str] = []
    for value in values:
        normalized = " ".join(str(value or "").split()).strip()
        if normalized and normalized not in unique:
            unique.append(normalized)
    return unique


def _press_release_section_source_context(
    evidence_store: GeneralReportEvidenceStore,
    *,
    outline: GeneralReportOutline,
    section_plan: Any,
    context_id: str,
    max_chars: int,
    retrieval_options: GeneralReportRetrievalOptions,
    retrieved_cards: list[GeneralReportEvidenceCard] | None = None,
) -> dict[str, Any]:
    if retrieved_cards is None and len(evidence_store.cards) <= 1:
        return general_report_section_source_context(
            evidence_store,
            outline=outline,
            section_plan=section_plan,
            max_chars=max_chars,
            retrieval_options=retrieval_options,
        )

    if retrieved_cards is None:
        retrieved_cards = build_general_report_section_evidence_pack(
            evidence_store,
            outline=outline,
            section_plan=section_plan,
            max_chars=max_chars,
            retrieval_options=retrieval_options,
        )
    selected_cards = _merge_press_release_source_cards(
        _preferred_press_release_source_cards(evidence_store, context_id),
        retrieved_cards,
        max_cards=retrieval_options.normalized().max_pack_chunks,
    )
    if not selected_cards and evidence_store.cards:
        selected_cards = [evidence_store.cards[0]]
    chunks: list[str] = []
    selected_text_chars = 0
    for card in selected_cards:
        remaining_chars = max_chars - selected_text_chars
        if remaining_chars <= 0:
            break
        text = _press_release_limited_text(card.text, remaining_chars)
        if not text:
            continue
        selected_text_chars += len(text)
        chunks.append(text)
    if not chunks:
        fallback_cards = list(evidence_store.cards[:1])
        for card in fallback_cards:
            text = _press_release_limited_text(card.text, max_chars)
            if text:
                selected_cards = [card]
                selected_text_chars = len(text)
                chunks = [text]
                break
    return {
        "selection_policy": "evidence_pack",
        "source_id": evidence_store.source_id,
        "source_documents": general_report_source_document_titles(
            evidence_store,
            selected_cards,
        ),
        "source_text_chars": evidence_store.source_text_chars,
        "evidence_count": len(evidence_store.cards),
        "selected_text_chars": selected_text_chars,
        "max_selected_text_chars": max_chars,
        "citation_chunk_indexes": list(range(1, len(chunks) + 1)),
        "chunks": chunks,
    }


def _preferred_press_release_source_cards(
    evidence_store: GeneralReportEvidenceStore,
    context_id: str,
) -> list[GeneralReportEvidenceCard]:
    aliases = _PRESS_RELEASE_SOURCE_HEADING_ALIASES.get(context_id, ())
    if not aliases:
        return []
    preferred: list[GeneralReportEvidenceCard] = []
    for card in evidence_store.cards:
        text = f"{card.heading_context or ''}\n{card.text[:160]}"
        compact = re.sub(r"\s+", "", text)
        if any(alias in text or re.sub(r"\s+", "", alias) in compact for alias in aliases):
            preferred.append(card)
    return preferred


def _merge_press_release_source_cards(
    preferred_cards: list[GeneralReportEvidenceCard],
    retrieved_cards: list[GeneralReportEvidenceCard],
    *,
    max_cards: int,
) -> list[GeneralReportEvidenceCard]:
    merged: list[GeneralReportEvidenceCard] = []
    seen: set[str] = set()
    for card in [*preferred_cards, *retrieved_cards]:
        card_key = str(getattr(card, "chunk_id", "") or id(card))
        if card_key in seen:
            continue
        seen.add(card_key)
        merged.append(card)
        if len(merged) >= max_cards:
            break
    return merged


def _press_release_block_plans(
    request: PressReleaseDraftRequest,
    category_major: PressReleaseCategoryMajor,
) -> list[dict[str, Any]]:
    title = request.source_title.strip()
    user_prompt = request.user_prompt.strip()
    if category_major == "수사":
        body_objective = "사건 개요, 혐의 사실, 수사 경과, 피해 규모 등 핵심 수사 사실을 정리"
        body_queries = ["검거 구속 송치 혐의 피해 규모 수사 경과", title, user_prompt]
        plan_objective = "향후 수사, 추가 공범 확인, 피해 예방 또는 단속 계획 정리"
    elif category_major == "행사":
        body_objective = "행사 배경, 참석자, 논의 내용, 협력 의미를 정리"
        body_queries = ["행사 회의 협약 간담회 논의 참석 배경", title, user_prompt]
        plan_objective = "후속 협력, 제도 개선, 현장 적용 계획 정리"
    elif category_major == "홍보":
        body_objective = "예방 안내, 캠페인 내용, 국민에게 필요한 행동 정보를 정리"
        body_queries = ["홍보 캠페인 예방 수칙 안내 피해 예방", title, user_prompt]
        plan_objective = "국민 안내, 추가 홍보, 현장 지원 계획 정리"
    else:
        body_objective = "정책 개요, 주요 변화, 현장 적용 내용과 기대 효과를 정리"
        body_queries = [
            "정책 제도 시스템 서비스 운영 확대 현장 효과",
            "주요 내용 대상 운영 방식 핵심 내용 수치",
            title,
            user_prompt,
        ]
        plan_objective = "시행 일정, 확대 계획, 현장 지원 또는 보완 계획 정리"
    return [
        {
            "context_id": "opening",
            "roles": ["hook", "lead"],
            "label": "도입",
            "objective": "발표 주체와 핵심 조치 또는 결과를 첫 문단에 압축",
            "evidence_summary": "제목, 발표 주체, 핵심 결과와 날짜를 확인",
            "retrieval_queries": [title, user_prompt, "발표 주체 핵심 결과 목적"],
            "must_cover": [item for item in [title, request.agency_name] if item],
        },
        {
            "context_id": "main_body",
            "roles": ["body"],
            "label": "본문",
            "objective": body_objective,
            "evidence_summary": "보도자료 본문에 들어갈 핵심 사실과 수치를 확인",
            "retrieval_queries": [query for query in body_queries if query],
            "must_cover": [item for item in [title, "주요 내용"] if item],
        },
        {
            "context_id": "plan",
            "roles": ["plan"],
            "label": "향후 계획",
            "objective": plan_objective,
            "evidence_summary": "앞으로의 조치, 확대 일정, 수사 또는 지원 계획을 확인",
            "retrieval_queries": [title, user_prompt, "향후 계획 확대 추진 예정 방침"],
            "must_cover": ["향후", "계획"],
        },
        {
            "context_id": "statement",
            "roles": ["statement", "closing"],
            "label": "기관 입장",
            "objective": "기관 입장, 당부, 기대 효과를 원문 근거 안에서 마무리",
            "evidence_summary": "기관 방침, 국민 당부, 현장 기대 효과를 확인",
            "retrieval_queries": [title, user_prompt, "방침 당부 기대 효과 국민 현장"],
            "must_cover": [],
        },
    ]


def _press_release_reference_context_for_plan(
    reference_samples: list[PressReleaseStructureSample],
    *,
    plan: dict[str, Any],
    max_chars: int,
) -> dict[str, Any]:
    snippets: list[dict[str, str]] = []
    used_chars = 0
    for sample in reference_samples:
        for block in sample.block_structure:
            if not _reference_block_matches_plan(block, plan):
                continue
            text = _normalize_few_shot_block_text(block.text)
            if not text:
                continue
            remaining = max_chars - used_chars
            if remaining <= 0:
                break
            text = _press_release_limited_text(text, remaining)
            if not text:
                continue
            snippets.append(
                {
                    "sample_id": sample.sample_id,
                    "title": sample.title,
                    "block_label": block.label,
                    "summary_role": block.summary_role,
                    "text": text,
                }
            )
            used_chars += len(text)
        if used_chars >= max_chars:
            break
    if not snippets:
        snippets = _fallback_reference_snippets_for_plan(
            reference_samples,
            plan=plan,
            max_chars=max_chars,
        )
    return {
        "purpose": "structure_and_style_only",
        "selection_policy": "matched_reference_blocks",
        "snippets": snippets,
    }


def _reference_block_matches_plan(
    block: Any,
    plan: dict[str, Any],
) -> bool:
    label = str(getattr(block, "label", "") or "").lower()
    summary_role = str(getattr(block, "summary_role", "") or "").lower()
    roles = {str(role).lower() for role in plan["roles"]}
    if "hook" in roles and ("hook" in label or "title" in label or "제목" in summary_role):
        return True
    if "lead" in roles and ("lead" in label or "핵심" in summary_role or "도입" in summary_role):
        return True
    if "body" in roles and ("body" in label or "내용" in summary_role or "본문" in summary_role):
        return True
    if "plan" in roles and ("plan" in label or "향후" in summary_role or "계획" in summary_role):
        return True
    if roles & {"statement", "closing"} and (
        "closing" in label
        or "statement" in label
        or "맺음" in summary_role
        or "입장" in summary_role
        or "당부" in summary_role
    ):
        return True
    return False


def _normalize_dynamic_grounding_citations(
    draft: PressReleaseDynamicDraft,
    *,
    block_contexts: list[dict[str, Any]],
) -> None:
    context_by_role = _press_release_context_by_role(block_contexts)
    for block in draft.blocks:
        context = context_by_role.get(block.role)
        valid_indexes = _valid_press_release_context_citation_indexes(context)
        if not valid_indexes:
            continue
        filtered = []
        seen: set[int] = set()
        for citation in block.citations:
            if citation.chunk_index not in valid_indexes or citation.chunk_index in seen:
                continue
            filtered.append(citation)
            seen.add(citation.chunk_index)
        if len(filtered) != len(block.citations):
            block.citations = filtered


def _valid_press_release_context_citation_indexes(
    context: dict[str, Any] | None,
) -> set[int]:
    source_context = (context or {}).get("source_context") or {}
    if source_context.get("selection_policy") != "evidence_pack":
        return set()
    chunks = source_context.get("chunks") or []
    chunk_count = len(chunks) if isinstance(chunks, list) else 0
    if chunk_count <= 0:
        return set()
    raw_indexes = source_context.get("citation_chunk_indexes") or range(1, chunk_count + 1)
    valid_indexes: set[int] = set()
    for value in raw_indexes:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= index <= chunk_count:
            valid_indexes.add(index)
    return valid_indexes


def _fallback_reference_snippets_for_plan(
    reference_samples: list[PressReleaseStructureSample],
    *,
    plan: dict[str, Any],
    max_chars: int,
) -> list[dict[str, str]]:
    snippets: list[dict[str, str]] = []
    preferred_index = 0
    if plan["context_id"] in {"plan", "statement"}:
        preferred_index = -1
    for sample in reference_samples:
        blocks = [block for block in sample.block_structure if str(block.text or "").strip()]
        if not blocks:
            continue
        block = blocks[preferred_index]
        text = _press_release_limited_text(
            _normalize_few_shot_block_text(block.text),
            max_chars,
        )
        if not text:
            continue
        snippets.append(
            {
                "sample_id": sample.sample_id,
                "title": sample.title,
                "block_label": block.label,
                "summary_role": block.summary_role,
                "text": text,
            }
        )
        break
    return snippets


def _dynamic_grounding_validation_errors(
    draft: PressReleaseDynamicDraft,
    *,
    block_contexts: list[dict[str, Any]],
) -> list[str]:
    errors: list[str] = []
    context_by_role: dict[str, dict[str, Any]] = {}
    for context in block_contexts:
        for role in context.get("roles") or []:
            context_by_role[str(role)] = context
    for block in draft.blocks:
        context = context_by_role.get(block.role)
        if not context:
            continue
        source_context = context.get("source_context") or {}
        if source_context.get("selection_policy") != "evidence_pack":
            continue
        unsupported_claims = [claim for claim in block.unsupported_claims if claim.strip()]
        if unsupported_claims:
            errors.append("unsupported_claims")
        chunk_count = len(source_context.get("chunks") or [])
        valid_chunk_indexes = set(source_context.get("citation_chunk_indexes") or [])
        citation_indexes = [citation.chunk_index for citation in block.citations]
        if not citation_indexes:
            errors.append("missing_citations")
            continue
        invalid_indexes = sorted(
            {
                chunk_index
                for chunk_index in citation_indexes
                if (
                    chunk_index < 1
                    or chunk_index > chunk_count
                    or (valid_chunk_indexes and chunk_index not in valid_chunk_indexes)
                )
            }
        )
        if invalid_indexes:
            errors.append("invalid_citations")
    return list(dict.fromkeys(errors))

def _press_release_grounding_metadata(
    evidence_store: GeneralReportEvidenceStore,
    block_contexts: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "mode": "grounded_block_context",
        "source_text_chars": evidence_store.source_text_chars,
        "evidence_count": len(evidence_store.cards),
        "source_documents": general_report_source_document_titles(evidence_store),
        "chunking": dict(evidence_store.chunking),
        "embedding_model": evidence_store.embedding_model or "",
        "reranker_enabled": evidence_store.rerank_provider is not None,
        "rerank_model": evidence_store.rerank_model or "",
        "block_contexts": [
            {
                "context_id": context.get("context_id"),
                "roles": list(context.get("roles") or []),
                "label": context.get("label"),
                "source_selection_policy": (context.get("source_context") or {}).get(
                    "selection_policy"
                ),
                "selected_text_chars": (context.get("source_context") or {}).get(
                    "selected_text_chars"
                ),
                "reference_snippet_count": len(
                    (context.get("reference_context") or {}).get("snippets") or []
                ),
            }
            for context in block_contexts
        ],
    }


def _press_release_limited_text(value: str, max_chars: int) -> str:
    text = " ".join(str(value or "").split()).strip()
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip()


def _validate_dynamic_press_release_draft(draft: PressReleaseDynamicDraft) -> list[str]:
    errors: list[str] = []
    if not draft.title.strip():
        errors.append("missing_title")
    if len([block for block in draft.blocks if block.text.strip()]) < 3:
        errors.append("blocks_too_short")
    normalized_roles = [block.role for block in draft.blocks if block.text.strip()]
    if normalized_roles and normalized_roles[0] not in _DYNAMIC_ROLE_OPENERS:
        errors.append("invalid_opening_role")
    if normalized_roles and normalized_roles[-1] not in _DYNAMIC_ROLE_CLOSERS:
        errors.append("invalid_closing_role")
    return errors


def load_press_release_structure_requirements(
    category_major: PressReleaseCategoryMajor | None = None,
) -> list[PressReleaseStructureRequirement]:
    if not STRUCTURE_REQUIREMENTS_PATH.exists():
        return []
    payload = json.loads(STRUCTURE_REQUIREMENTS_PATH.read_text(encoding="utf-8"))
    requirements = [
        PressReleaseStructureRequirement.model_validate(item)
        for item in payload.get("items") or []
    ]
    if category_major is None:
        return requirements
    return [
        requirement
        for requirement in requirements
        if requirement.category_major == category_major
    ]


def load_press_release_publication_rules(
    category_major: PressReleaseCategoryMajor | None = None,
) -> list[PressReleasePublicationRule]:
    if not PUBLICATION_RULES_PATH.exists():
        return []
    payload = json.loads(PUBLICATION_RULES_PATH.read_text(encoding="utf-8"))
    rules = [
        PressReleasePublicationRule.model_validate(item)
        for item in payload.get("items") or []
    ]
    if category_major is None:
        return rules
    return [
        rule
        for rule in rules
        if rule.category_major in {"all", category_major}
    ]


def load_press_release_reference_detail(sample_id: str) -> dict[str, Any]:
    """Return the full local reference text for a cataloged press-release sample."""

    normalized_sample_id = str(sample_id or "").strip()
    if not normalized_sample_id:
        raise ValueError("sample_id가 필요해요.")
    reference = next(
        (item for item in _load_structure_catalog() if item.sample_id == normalized_sample_id),
        None,
    )
    if reference is None:
        raise FileNotFoundError("참고 보도자료를 찾지 못했어요.")
    path = _resolve_structure_sample_path(reference)
    if not path.exists():
        raise FileNotFoundError("참고 보도자료 원문 자산을 찾지 못했어요.")
    payload = json.loads(path.read_text(encoding="utf-8"))
    full_text = str(payload.get("cleaned_text") or payload.get("original_text") or "").strip()
    if not full_text:
        raise FileNotFoundError("참고 보도자료 원문이 비어 있어요.")
    return {
        "sample_id": normalized_sample_id,
        "title": str(payload.get("title") or reference.title or ""),
        "category": str(payload.get("category") or reference.category or ""),
        "sub_category": str(payload.get("sub_category") or reference.sub_category or ""),
        "posted_at": str(payload.get("posted_at") or reference.posted_at or ""),
        "department_name": str(payload.get("department_name") or ""),
        "detail_url": str(payload.get("detail_url") or reference.detail_url or ""),
        "full_text": full_text,
    }


def _build_structure_requirements_prompt(category_major: PressReleaseCategoryMajor) -> str:
    requirements = load_press_release_structure_requirements(category_major)
    if not requirements:
        return ""
    lines = [
        "[카테고리별 작성 구조 기준]",
        "아래 항목은 이번 보도자료에서 원문 근거가 있을 때 우선 반영해야 하는 문단별 구조 기준이다.",
    ]
    for requirement in requirements:
        severity = "필수" if requirement.severity == "required" else "권장"
        lines.append(
            f"- {severity} / {requirement.section_label}: {requirement.description}"
        )
    return "\n".join(lines) + "\n\n"


_AUDIT_SCHEMA_TERM_RE = re.compile(
    r"\b(required|recommended|satisfied|missing|weak|status|severity|finding|findings)\b",
    re.IGNORECASE,
)


def _format_evidence_section_list(findings: list[Any]) -> str:
    labels: list[str] = []
    for finding in findings:
        label = str(getattr(finding, "section_label", "") or "").strip()
        if label and label not in labels:
            labels.append(label)
    if not labels:
        return "일부 항목"
    if len(labels) == 1:
        return f"{labels[0]} 부분"
    if len(labels) == 2:
        return f"{labels[0]}와 {labels[1]} 부분"
    return f"{', '.join(labels[:2])} 등 {len(labels)}개 부분"


def _press_release_evidence_summary_for_user(audit: PressReleaseEvidenceAudit) -> str:
    actionable = [
        finding
        for finding in audit.findings
        if getattr(finding, "status", "") in {"missing", "weak"}
    ]
    if not actionable:
        summary = str(audit.summary or "").strip()
        if summary and not _AUDIT_SCHEMA_TERM_RE.search(summary):
            return summary
        return "원문 근거 검토를 마쳤어요. 보도자료 구성에 필요한 주요 근거를 확인했어요."

    required = [
        finding
        for finding in actionable
        if getattr(finding, "severity", "") == "required"
    ]
    section_list = _format_evidence_section_list(actionable)
    has_missing = any(getattr(finding, "status", "") == "missing" for finding in actionable)
    if required:
        if has_missing:
            return (
                f"{section_list}은 보도자료에 꼭 필요한 근거가 원문에서 충분히 확인되지 않아요. "
                "초안에 반영할 사실을 조금 더 알려 주세요."
            )
        return (
            f"{section_list}은 큰 흐름은 보이지만 원문 근거가 더 분명해야 해요. "
            "확인 가능한 사실을 조금 더 보완해 주세요."
        )
    if has_missing:
        return (
            f"필수 구조는 갖췄어요. 다만 {section_list}은 원문에서 확인할 내용이 부족해요. "
            "관련 사실을 알려 주시면 초안을 더 탄탄하게 다듬을 수 있어요."
        )
    return (
        f"필수 구조는 갖췄어요. 다만 {section_list}은 원문 안에서 조금 더 구체화되면 좋아요. "
        "현장이나 독자가 체감할 변화를 보완해 주세요."
    )


def _press_release_evidence_finding_for_user(finding: Any) -> Any:
    prompt = str(getattr(finding, "user_prompt", "") or "").strip()
    if prompt and not _AUDIT_SCHEMA_TERM_RE.search(prompt):
        return finding
    section_label = str(getattr(finding, "section_label", "") or "해당 문단").strip()
    requirement = str(getattr(finding, "requirement", "") or "필요한 원문 근거").strip()
    if getattr(finding, "status", "") == "missing":
        prompt = (
            f"{section_label}에 반영할 '{requirement}' 내용을 원문에서 더 확인해야 해요. "
            "관련 사실을 알려 주세요."
        )
    else:
        prompt = (
            f"{section_label}의 '{requirement}' 내용은 근거가 조금 더 구체적이면 좋아요. "
            "확인 가능한 사실을 보완해 주세요."
        )
    return finding.model_copy(update={"user_prompt": prompt})


def _press_release_evidence_audit_for_user(
    audit: PressReleaseEvidenceAudit,
) -> PressReleaseEvidenceAudit:
    if audit.status != "completed":
        return audit
    findings = [_press_release_evidence_finding_for_user(finding) for finding in audit.findings]
    normalized = audit.model_copy(update={"findings": findings})
    return normalized.model_copy(
        update={
            "summary": _press_release_evidence_summary_for_user(normalized),
            "error_message": "",
        }
    )


_EVIDENCE_AUDIT_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}#{2,6}\s+(?P<title>.+?)\s*$")
_EVIDENCE_AUDIT_MARKDOWN_FIELD_RE = re.compile(
    r"^\s*(?P<label>요약|summary|상태|status|근거\s*요약|근거|evidence_summary|"
    r"보완\s*요청|사용자\s*안내|user_prompt)\s*[:：]\s*(?P<value>.*)$",
    re.IGNORECASE,
)
_EVIDENCE_AUDIT_FINDING_STATUSES = {"satisfied", "missing", "weak"}
_EVIDENCE_AUDIT_EMPTY_VALUES = {
    "",
    "-",
    "없음",
    "없습니다",
    "없어요",
    "해당 없음",
    "none",
    "n/a",
}


def _press_release_evidence_markdown_system_prompt(*, section_only: bool) -> str:
    marker = (
        "[보도자료 보완 원문 재검증 Markdown]"
        if section_only
        else "[보도자료 원문 근거 검증 Markdown]"
    )
    scope = (
        "사용자가 보완한 원문까지 포함해 선택된 문단이 작성 구조 기준을 충족하는지 다시 검토한다."
        if section_only
        else "생성된 보도자료 초안이 원문에 근거해 카테고리별 작성 구조 기준을 충족하는지 검토한다."
    )
    return (
        f"{marker}\n"
        f"당신은 경찰청 보도자료 검토자다. {scope}\n"
        "새로운 사실을 만들지 말고, 원문에서 확인 가능한 근거만 근거 항목에 요약한다.\n"
        "출력은 JSON이나 구조화 출력이 아니라 아래 Markdown 형식만 사용한다. "
        "코드블록, 표, 앞뒤 설명은 쓰지 않는다.\n"
        "상태 값은 반드시 satisfied, missing, weak 중 하나를 그대로 쓴다. "
        "원문 근거가 부족하면 상태를 missing 또는 weak로 표시한다.\n"
        "요약과 보완 요청은 최종 사용자에게 그대로 보여도 자연스러운 한국어 문장으로 작성한다. "
        "required, recommended, satisfied, missing, weak, status, severity, finding 같은 "
        "schema 용어나 영어 판정값을 요약과 보완 요청에 쓰지 않는다.\n"
        "모든 requirement_id에 대해 항목을 하나씩 작성한다. 항목을 반복하지 않는다.\n\n"
        "# 원문 근거 검증\n"
        "요약: 검토 결과를 한 문장으로 작성\n\n"
        "## requirement_id\n"
        "상태: satisfied|missing|weak\n"
        "근거: 원문에서 확인한 근거 요약\n"
        "보완 요청: 사용자가 추가로 제공해야 할 원문 정보. 없으면 없음"
    )


def _generate_press_release_evidence_markdown_audit(
    provider: LLMProvider,
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
) -> PressReleaseEvidenceCompactAudit:
    markdown = provider.generate_text(
        messages,
        temperature=0.0,
        max_tokens=max_tokens,
    )
    return _parse_press_release_evidence_markdown(markdown)


def _parse_press_release_evidence_markdown(markdown: str) -> PressReleaseEvidenceCompactAudit:
    document = extract_markdown_document(markdown).lstrip("\ufeff")
    summary = ""
    findings: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    current_field = ""

    def append_value(existing: str, value: str) -> str:
        value = value.strip()
        if not value:
            return existing
        return f"{existing}\n{value}".strip() if existing else value

    def finish_current() -> None:
        nonlocal current
        if current is None:
            return
        findings.append(_finalize_evidence_markdown_finding(current))
        current = None

    for raw_line in document.splitlines():
        line = raw_line.rstrip()
        heading_match = _EVIDENCE_AUDIT_MARKDOWN_HEADING_RE.match(line)
        if heading_match is not None:
            requirement_id = _requirement_id_from_markdown_heading(heading_match.group("title"))
            if not requirement_id:
                current_field = ""
                continue
            finish_current()
            current = {"requirement_id": requirement_id}
            current_field = ""
            continue

        field_match = _EVIDENCE_AUDIT_MARKDOWN_FIELD_RE.match(line)
        if field_match is not None:
            field_name = _evidence_markdown_field_name(field_match.group("label"))
            field_value = field_match.group("value").strip()
            if field_name == "summary" and current is None:
                summary = append_value(summary, field_value)
                current_field = "summary"
                continue
            if current is not None and field_name in {
                "status",
                "evidence_summary",
                "user_prompt",
            }:
                current[field_name] = append_value(current.get(field_name, ""), field_value)
                current_field = field_name
                continue
            current_field = ""
            continue

        stripped = line.strip()
        if not stripped:
            continue
        if current is None and current_field == "summary":
            summary = append_value(summary, stripped)
        elif current is not None and current_field in {"evidence_summary", "user_prompt"}:
            current[current_field] = append_value(current.get(current_field, ""), stripped)

    finish_current()
    if not findings:
        raise ValueError(
            "보도자료 원문 근거 검증 Markdown에서 항목을 찾지 못했어요."
        )
    requirement_ids = [item["requirement_id"] for item in findings]
    if len(set(requirement_ids)) != len(requirement_ids):
        raise ValueError(
            "보도자료 원문 근거 검증 Markdown에 중복 항목이 있어요."
        )
    return PressReleaseEvidenceCompactAudit(
        status="completed",
        summary=summary or "원문 근거 검증을 완료했어요.",
        findings=findings,
    )


def _finalize_evidence_markdown_finding(raw: dict[str, str]) -> dict[str, str]:
    requirement_id = str(raw.get("requirement_id") or "").strip()
    status = str(raw.get("status") or "").strip().lower()
    if not requirement_id:
        raise ValueError(
            "보도자료 원문 근거 검증 Markdown에 requirement_id가 비어 있어요."
        )
    if status not in _EVIDENCE_AUDIT_FINDING_STATUSES:
        raise ValueError(
            "보도자료 원문 근거 검증 Markdown의 상태 값이 올바르지 않아요."
        )
    return {
        "requirement_id": requirement_id,
        "status": status,
        "evidence_summary": _normalize_evidence_markdown_text(raw.get("evidence_summary", "")),
        "user_prompt": _normalize_evidence_markdown_text(raw.get("user_prompt", "")),
    }


def _requirement_id_from_markdown_heading(value: str) -> str:
    text = str(value or "").strip().strip("`")
    match = re.search(r"[A-Za-z][A-Za-z0-9_-]*", text)
    return match.group(0) if match is not None else ""


def _evidence_markdown_field_name(label: str) -> str:
    normalized = re.sub(r"\s+", "", str(label or "").strip().lower())
    if normalized in {"요약", "summary"}:
        return "summary"
    if normalized in {"상태", "status"}:
        return "status"
    if normalized in {"근거", "근거요약", "evidence_summary"}:
        return "evidence_summary"
    if normalized in {"보완요청", "사용자안내", "user_prompt"}:
        return "user_prompt"
    return ""


def _normalize_evidence_markdown_text(value: str) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in _EVIDENCE_AUDIT_EMPTY_VALUES else text


def _press_release_audit_enabled_during_generation() -> bool:
    return os.environ.get(_PRESS_RELEASE_EVIDENCE_AUDIT_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _audit_max_tokens(env_name: str) -> int:
    raw_value = os.environ.get(env_name, "").strip()
    if not raw_value:
        return _DEFAULT_AUDIT_MAX_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return _DEFAULT_AUDIT_MAX_TOKENS
    return value if value > 0 else _DEFAULT_AUDIT_MAX_TOKENS


def _press_release_draft_max_tokens() -> int:
    raw_value = os.environ.get(_PRESS_RELEASE_DRAFT_MAX_TOKENS_ENV, "").strip()
    if not raw_value:
        return _DEFAULT_PRESS_RELEASE_DRAFT_MAX_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return _DEFAULT_PRESS_RELEASE_DRAFT_MAX_TOKENS
    return value if value > 0 else _DEFAULT_PRESS_RELEASE_DRAFT_MAX_TOKENS


def _coerce_press_release_grounding_mode(
    value: PressReleaseGroundingMode | str | None,
) -> PressReleaseGroundingMode:
    raw_value = str(value or os.environ.get(_PRESS_RELEASE_GROUNDING_MODE_ENV, "") or "").strip()
    if not raw_value:
        return "grounded_block_context"
    normalized = raw_value.lower().replace("-", "_")
    if normalized in {"legacy", "legacy_full", "legacy_full_reference", "full_reference"}:
        return "legacy_full_reference"
    if normalized in {"grounded", "grounded_block", "grounded_block_context"}:
        return "grounded_block_context"
    raise ValueError(
        "보도자료 생성 방식은 legacy_full_reference 또는 grounded_block_context 중 하나여야 해요."
    )


def _press_release_generation_backend(value: str | None) -> str:
    _ = value or os.environ.get(_PRESS_RELEASE_GENERATION_BACKEND_ENV, "")
    return "markdown"


def _press_release_block_source_context_chars() -> int:
    return _env_positive_int(
        _PRESS_RELEASE_BLOCK_SOURCE_CONTEXT_CHARS_ENV,
        _DEFAULT_PRESS_RELEASE_BLOCK_SOURCE_CONTEXT_CHARS,
    )


def _press_release_block_reference_context_chars() -> int:
    return _env_positive_int(
        _PRESS_RELEASE_BLOCK_REFERENCE_CONTEXT_CHARS_ENV,
        _DEFAULT_PRESS_RELEASE_BLOCK_REFERENCE_CONTEXT_CHARS,
    )


def _press_release_reference_embedding_query_max_chars() -> int:
    return _env_positive_int(
        _PRESS_RELEASE_REFERENCE_EMBEDDING_QUERY_MAX_CHARS_ENV,
        _DEFAULT_PRESS_RELEASE_REFERENCE_EMBEDDING_QUERY_MAX_CHARS,
    )


def _press_release_block_external_rerank_top_k() -> int:
    return _env_positive_int(
        _PRESS_RELEASE_BLOCK_EXTERNAL_RERANK_TOP_K_ENV,
        _DEFAULT_PRESS_RELEASE_BLOCK_EXTERNAL_RERANK_TOP_K,
    )


def _press_release_require_reranker() -> bool:
    return _env_bool(_PRESS_RELEASE_REQUIRE_RERANKER_ENV)


def _env_positive_int(name: str, default: int) -> int:
    raw_value = os.environ.get(name, "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_positive_float(name: str, default: float) -> float:
    raw_value = os.environ.get(name, "").strip()
    if not raw_value:
        return default
    try:
        value = float(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_bool(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _press_release_title_max_tokens() -> int:
    raw_value = os.environ.get(_PRESS_RELEASE_TITLE_MAX_TOKENS_ENV, "").strip()
    if not raw_value:
        return _DEFAULT_PRESS_RELEASE_TITLE_MAX_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return _DEFAULT_PRESS_RELEASE_TITLE_MAX_TOKENS
    return value if value > 0 else _DEFAULT_PRESS_RELEASE_TITLE_MAX_TOKENS


def _skipped_generation_evidence_audit() -> PressReleaseEvidenceAudit:
    return PressReleaseEvidenceAudit(
        status="skipped",
        summary="문서 생성을 빠르게 완료하기 위해 원문 근거 검증은 별도 실행이 필요해요.",
    )


def _length_limited_evidence_audit() -> PressReleaseEvidenceAudit:
    return PressReleaseEvidenceAudit(
        status="failed",
        findings=[],
        summary="검증을 완료하지 못했어요.",
        error_message=_AUDIT_LENGTH_ERROR_MESSAGE,
    )


def _length_limited_publication_audit() -> PressReleasePublicationAudit:
    return PressReleasePublicationAudit(
        status="failed",
        findings=[],
        summary="검증을 완료하지 못했어요.",
        error_message=_AUDIT_LENGTH_ERROR_MESSAGE,
    )


def _hydrate_evidence_audit(
    audit: PressReleaseEvidenceCompactAudit,
    requirements: list[PressReleaseStructureRequirement],
) -> PressReleaseEvidenceAudit:
    if audit.status != "completed":
        return PressReleaseEvidenceAudit(
            status=audit.status,
            findings=[],
            summary=audit.summary,
            error_message=audit.summary if audit.status == "failed" else "",
        )
    requirement_by_id = {item.requirement_id: item for item in requirements}
    findings_by_id = {item.requirement_id: item for item in audit.findings}
    missing_ids = [item.requirement_id for item in requirements if item.requirement_id not in findings_by_id]
    unknown_ids = [item.requirement_id for item in audit.findings if item.requirement_id not in requirement_by_id]
    if missing_ids or unknown_ids:
        return PressReleaseEvidenceAudit(
            status="failed",
            findings=[],
            summary="검증을 완료하지 못했어요.",
            error_message="원문 근거 검증 결과가 기준 항목과 맞지 않아요. 다시 시도해 주세요.",
        )
    return PressReleaseEvidenceAudit(
        status="completed",
        findings=[
            PressReleaseEvidenceFinding(
                section_label=requirement_by_id[finding.requirement_id].section_label,
                requirement_id=finding.requirement_id,
                severity=requirement_by_id[finding.requirement_id].severity,
                status=finding.status,
                requirement=requirement_by_id[finding.requirement_id].description,
                evidence_summary=finding.evidence_summary,
                user_prompt=finding.user_prompt,
            )
            for finding in audit.findings
        ],
        summary=audit.summary,
        error_message="",
    )


def _hydrate_publication_audit(
    audit: PressReleasePublicationCompactAudit,
    rules: list[PressReleasePublicationRule],
) -> PressReleasePublicationAudit:
    if audit.status != "completed":
        return PressReleasePublicationAudit(
            status=audit.status,
            findings=[],
            summary=audit.summary,
            error_message=audit.summary if audit.status == "failed" else "",
        )
    rule_by_id = {rule.rule_id: rule for rule in rules}
    unknown_ids = [finding.rule_id for finding in audit.findings if finding.rule_id not in rule_by_id]
    if unknown_ids:
        return PressReleasePublicationAudit(
            status="failed",
            findings=[],
            summary="검증을 완료하지 못했어요.",
            error_message="공보 규칙 검증 결과가 기준 항목과 맞지 않아요. 다시 시도해 주세요.",
        )
    findings = []
    for finding in audit.findings:
        rule = rule_by_id[finding.rule_id]
        findings.append(
            PressReleasePublicationFinding(
                rule_id=finding.rule_id,
                domain=rule.domain,
                risk_level=rule.severity,
                status=finding.status,
                summary=finding.summary,
                evidence_excerpt=finding.evidence_excerpt,
                recommendation=finding.recommendation,
                json_path="",
            )
        )
    return PressReleasePublicationAudit(
        status="completed",
        findings=findings,
        summary=audit.summary,
        error_message="",
    )


_PUBLICATION_FACT_CHECK_DATE_TERM_RE = re.compile(
    r"(날짜|일자|연도|기간|타임라인|순서)"
)
_PUBLICATION_FACT_CHECK_CORRECTION_TERM_RE = re.compile(
    r"(사실관계|불일치|오류|오기|오탈자|착오|대조|재확인|팩트체크|교정)"
)


def _publication_finding_is_fact_check_only(
    finding: PressReleasePublicationFinding,
) -> bool:
    text = " ".join(
        [
            finding.summary,
            finding.evidence_excerpt,
            finding.recommendation,
            finding.domain,
        ]
    )
    return bool(
        _PUBLICATION_FACT_CHECK_DATE_TERM_RE.search(text)
        and _PUBLICATION_FACT_CHECK_CORRECTION_TERM_RE.search(text)
    )


def normalize_press_release_publication_audit(
    audit: PressReleasePublicationAudit,
) -> PressReleasePublicationAudit:
    if audit.status != "completed":
        return audit
    findings = [
        finding
        for finding in audit.findings
        if finding.status in {"risk", "needs_review"}
        and not _publication_finding_is_fact_check_only(finding)
    ]
    summary = (
        audit.summary
        if findings and audit.summary
        else (
            "공보 규칙 검토가 완료되었습니다. 배포 전 아래 내용을 확인해 주세요."
            if findings
            else "공보 규칙 검토를 마쳤습니다. 배포 전 추가로 확인할 항목은 보이지 않습니다."
        )
    )
    return audit.model_copy(
        update={
            "findings": findings,
            "summary": summary,
            "error_message": "",
        }
    )


def _evaluate_press_release_evidence(
    *,
    provider: LLMProvider,
    request: PressReleaseDraftRequest,
    document: PressReleaseDocument,
    category_major: PressReleaseCategoryMajor,
    during_generation: bool = False,
    enabled_during_generation: bool | None = None,
) -> PressReleaseEvidenceAudit:
    if during_generation:
        enabled = (
            _press_release_audit_enabled_during_generation()
            if enabled_during_generation is None
            else enabled_during_generation
        )
        if not enabled:
            return _skipped_generation_evidence_audit()
    requirements = load_press_release_structure_requirements(category_major)
    if not requirements:
        return PressReleaseEvidenceAudit(
            status="skipped",
            summary="검증 기준을 찾지 못해 AI 검증은 실행되지 않았어요.",
        )
    try:
        audit = _generate_press_release_evidence_markdown_audit(
            provider,
            [
                {
                    "role": "system",
                    "content": _press_release_evidence_markdown_system_prompt(
                        section_only=False,
                    ),
                },
                {
                    "role": "user",
                    "content": "\n\n".join(
                        [
                            f"[카테고리]\n{category_major}",
                            f"[원문 제목]\n{request.source_title or '미입력'}",
                            f"[원문]\n{request.source_text}",
                            "[구조 기준]\n"
                            + json.dumps(
                                [item.model_dump(mode="json") for item in requirements],
                                ensure_ascii=False,
                                indent=2,
                            ),
                            "[생성된 보도자료 초안]\n"
                            + json.dumps(
                                document.model_dump(mode="json"),
                                ensure_ascii=False,
                                indent=2,
                            ),
                        ]
                    ),
                },
            ],
            max_tokens=_audit_max_tokens(_PRESS_RELEASE_EVIDENCE_AUDIT_MAX_TOKENS_ENV),
        )
        hydrated_audit = _hydrate_evidence_audit(audit, requirements)
    except StructuredOutputLengthError:
        return _length_limited_evidence_audit()
    except Exception:
        return PressReleaseEvidenceAudit(
            status="failed",
            summary="검증을 완료하지 못했어요.",
            error_message=(
                "보도자료 초안은 생성됐지만 원문 근거 검증을 완료하지 못했어요. "
                "모델 연결이나 검증 응답 형식을 확인한 뒤 다시 생성해 주세요."
            ),
        )
    if hydrated_audit.status == "completed":
        return _press_release_evidence_audit_for_user(
            PressReleaseEvidenceAudit(
                status="completed",
                findings=hydrated_audit.findings,
                summary=hydrated_audit.summary or "보도자료 원문 근거 검증을 완료했어요.",
                error_message="",
            )
        )
    if hydrated_audit.status == "failed":
        return PressReleaseEvidenceAudit(
            status="failed",
            findings=[],
            summary=hydrated_audit.summary or "검증을 완료하지 못했어요.",
            error_message=hydrated_audit.error_message
            or "보도자료 초안은 생성됐지만 원문 근거 검증을 완료하지 못했어요.",
        )
    return PressReleaseEvidenceAudit(
        status="skipped",
        findings=[],
        summary=hydrated_audit.summary or "AI 검증은 실행되지 않았어요.",
        error_message="",
    )


def evaluate_press_release_section_evidence(
    *,
    provider: LLMProvider,
    source_title: str,
    source_text: str,
    category_major: PressReleaseCategoryMajor,
    section_label: str,
    section_text: str,
) -> PressReleaseEvidenceAudit:
    requirements = [
        requirement
        for requirement in load_press_release_structure_requirements(category_major)
        if requirement.section_label == section_label
    ]
    if not requirements:
        return PressReleaseEvidenceAudit(
            status="skipped",
            summary="해당 문단의 검증 기준을 찾지 못해 AI 검증은 실행되지 않았어요.",
        )
    try:
        audit = _generate_press_release_evidence_markdown_audit(
            provider,
            [
                {
                    "role": "system",
                    "content": _press_release_evidence_markdown_system_prompt(
                        section_only=True,
                    ),
                },
                {
                    "role": "user",
                    "content": "\n\n".join(
                        [
                            f"[카테고리]\n{category_major}",
                            f"[원문 제목]\n{source_title or '미입력'}",
                            f"[원문 및 보완 원문]\n{source_text}",
                            "[검증 대상 문단]\n"
                            + json.dumps(
                                {
                                    "section_label": section_label,
                                    "text": section_text,
                                },
                                ensure_ascii=False,
                                indent=2,
                            ),
                            "[구조 기준]\n"
                            + json.dumps(
                                [item.model_dump(mode="json") for item in requirements],
                                ensure_ascii=False,
                                indent=2,
                            ),
                        ]
                    ),
                },
            ],
            max_tokens=_audit_max_tokens(_PRESS_RELEASE_EVIDENCE_AUDIT_MAX_TOKENS_ENV),
        )
        audit = _hydrate_evidence_audit(audit, requirements)
    except StructuredOutputLengthError:
        audit = _length_limited_evidence_audit()
    except Exception:
        audit = PressReleaseEvidenceAudit(
            status="failed",
            findings=[],
            summary="검증을 완료하지 못했어요.",
            error_message=(
                "보완 원문 기준 재검증을 완료하지 못했어요. "
                "모델 연결이나 검증 응답 형식을 확인한 뒤 다시 시도해 주세요."
            ),
        )
    return _press_release_evidence_audit_for_user(
        PressReleaseEvidenceAudit(
            status=audit.status,
            findings=audit.findings if audit.status == "completed" else [],
            summary=audit.summary or "보완 원문 기준으로 해당 문단을 다시 검토했어요.",
            error_message=audit.error_message if audit.status == "failed" else "",
        )
    )


def evaluate_press_release_publication_rules(
    *,
    provider: LLMProvider | None,
    category_major: PressReleaseCategoryMajor,
    payload: dict[str, Any],
    source_title: str = "",
    source_text: str = "",
    reference_date: date | datetime | str | None = None,
    date_normalization: dict[str, Any] | None = None,
) -> PressReleasePublicationAudit:
    title = str(payload.get("제목") or "").strip()
    body_parts = _publication_body_parts(payload)
    body_text = "\n\n".join(body_parts)
    if not body_text.strip():
        return PressReleasePublicationAudit(
            status="skipped",
            summary="검증에 필요한 보도자료 본문을 찾지 못했어요.",
        )
    rules = load_press_release_publication_rules(category_major)
    if not rules:
        return PressReleasePublicationAudit(
            status="skipped",
            summary="적용할 공보 규칙을 찾지 못했어요.",
        )
    if provider is None:
        return PressReleasePublicationAudit(
            status="failed",
            summary="검증을 완료하지 못했어요.",
            error_message="공보 규칙 검증 provider가 연결되지 않았어요.",
        )
    try:
        audit = provider.generate_structured(
            [
                {
                    "role": "system",
                    "content": (
                        "당신은 경찰청 보도자료 공보 전 검토자다. 제공된 공보 규칙 JSON에 근거해 "
                        "현재 초안에서 배포 전 확인이 필요한 항목만 검토한다. 초안을 수정하지 말고 확인 항목과 다음 행동만 제시한다. "
                        "초안에 실제 배포상 문제가 있거나 별도 확인이 필요한 경우만 status를 risk 또는 needs_review로 둔다. "
                        "작성 근거 원문, 내부 보고서, 참고자료에 있었던 정보는 검토 대상이 아니다. "
                        "오직 draft.title, draft.body, draft.paragraphs에 실제로 포함된 문구만 근거로 판단한다. "
                        "초안에 없는 사실, 기관명, 수치, 일정, 인용, 담당자 정보는 만들거나 확인 근거로 쓰지 않는다. "
                        "개인정보, 신원 유추 정보, 수사기법·범행수법 노출, 유죄 단정 표현은 엄격히 본다. "
                        "기준일 대비 미래 일정이나 행사 예정일 자체는 보도자료에서 정상일 수 있으므로 공보 위험으로 보지 않는다. "
                        "날짜 오기, 내부 사실관계 불일치, 원문 대조 필요성처럼 공보 규칙 자체의 배포 위험이 아닌 "
                        "교정·팩트체크 항목은 compact finding에 넣지 않고 date_normalization 진단만 참고한다. "
                        "사용자에게 보이는 summary, domain, recommendation은 내부 판정 용어 대신 자연스러운 한국어로 쓴다. "
                        "summary는 검토 완료 사실과 배포 전 확인할 내용을 짧게 알려준다. "
                        "finding의 summary는 본문 표현이 어떤 점검으로 이어져야 하는지 설명하고, recommendation은 사용자가 바로 할 수 있는 점검 또는 비식별화 조치를 제안한다. "
                        "risk 또는 needs_review인 rule만 compact finding에 작성하고, clear 항목은 생략한다. "
                        "'위험', '위험 항목', '문제 없습니다' 같은 건조한 판정 표현은 꼭 필요한 경우가 아니면 피한다."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "category_major": category_major,
                            "draft": {
                                "title": title,
                                "body": body_text,
                                "paragraphs": _publication_paragraph_items(payload),
                                "release_datetime": str(payload.get("보도시점") or ""),
                                "online_release_datetime": str(
                                    payload.get("온라인방송보도시점") or ""
                                ),
                            },
                            "reference_date": _coerce_reference_date(reference_date).isoformat()
                            if _coerce_reference_date(reference_date) is not None
                            else "",
                            "date_normalization": date_normalization or {},
                            "rules": [rule.model_dump(mode="json") for rule in rules],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                },
            ],
            response_schema=PressReleasePublicationCompactAudit,
            temperature=0.0,
            max_tokens=_audit_max_tokens(_PRESS_RELEASE_PUBLICATION_AUDIT_MAX_TOKENS_ENV),
        )
        audit = _hydrate_publication_audit(audit, rules)
    except StructuredOutputLengthError:
        return _length_limited_publication_audit()
    except Exception:
        return PressReleasePublicationAudit(
            status="failed",
            summary="검증을 완료하지 못했어요.",
            error_message=(
                "공보 규칙 검증을 완료하지 못했어요. 모델 연결이나 검증 응답 형식을 확인한 뒤 다시 시도해 주세요."
            ),
        )
    if audit.status == "completed":
        return normalize_press_release_publication_audit(audit)
    if audit.status == "skipped":
        return PressReleasePublicationAudit(
            status="skipped",
            findings=[],
            summary=audit.summary or "검증에 필요한 보도자료 본문을 찾지 못했어요.",
            error_message="",
        )
    return PressReleasePublicationAudit(
        status="failed",
        findings=[],
        summary=audit.summary or "검증을 완료하지 못했어요.",
        error_message=audit.error_message
        or "공보 규칙 검증을 완료하지 못했어요. 모델 연결이나 검증 설정을 확인한 뒤 다시 시도해 주세요.",
    )


def _publication_body_parts(payload: dict[str, Any]) -> list[str]:
    return [
        item["text"]
        for item in _publication_paragraph_items(payload)
        if item["text"].strip()
    ] or [str(payload.get("본문") or "").strip()]


def _publication_paragraph_items(payload: dict[str, Any]) -> list[dict[str, str]]:
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list):
        items: list[dict[str, str]] = []
        for index, item in enumerate(paragraphs):
            if not isinstance(item, dict):
                continue
            text = str(item.get("내용") or "").strip()
            if text:
                items.append(
                    {
                        "label": str(item.get("문단명") or "").strip(),
                        "text": text,
                        "json_path": f"문단목록[{index}].내용",
                    }
                )
        if items:
            return items
    sections = payload.get("_press_release_body_sections")
    if isinstance(sections, list):
        items = []
        for index, item in enumerate(sections):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if text:
                items.append(
                    {
                        "label": str(item.get("label") or "").strip(),
                        "text": text,
                        "json_path": f"_press_release_body_sections[{index}].text",
                    }
                )
        if items:
            return items
    body_text = str(payload.get("본문") or "").strip()
    return [{"label": "본문", "text": body_text, "json_path": "본문"}] if body_text else []


def recommend_press_release_titles(
    *,
    provider: LLMProvider,
    source_title: str,
    source_text: str,
    current_title: str,
    body_text: str,
    instruction: str,
) -> PressReleaseTitleRecommendation:
    recommendation = provider.generate_structured(
        [
            {
                "role": "system",
                "content": (
                    "당신은 경찰청 보도자료 제목을 다듬는 에디터다. "
                    "원문과 현재 보도자료 본문에 있는 사실만 사용해 제목 후보 3개를 제안하라. "
                    "없는 수치, 기관명, 혐의, 성과, 일정은 만들지 말라. "
                    "각 후보는 보도자료 제목으로 바로 쓸 수 있는 한국어 문장이어야 한다. "
                    "summary는 정확히 '제목 후보 3개를 제안합니다'로 작성하라. "
                    "rationale은 마크다운 굵게 표시 없이 20자 안팎의 짧은 추천 이유로 작성하라."
                ),
            },
            {
                "role": "user",
                "content": "\n\n".join(
                    [
                        f"[원문 제목]\n{source_title or '미입력'}",
                        f"[원문]\n{source_text or '미입력'}",
                        f"[현재 제목]\n{current_title or '미입력'}",
                        f"[현재 본문]\n{body_text or '미입력'}",
                        f"[제목 수정 요청]\n{instruction or '보도자료 제목 후보를 추천해 주세요.'}",
                    ]
                ),
            },
        ],
        response_schema=PressReleaseTitleRecommendation,
        temperature=0.2,
        max_tokens=_press_release_title_max_tokens(),
    )
    return PressReleaseTitleRecommendation(
        candidates=[
            candidate.model_copy(update={"rationale": _clean_title_rationale(candidate.rationale)})
            for candidate in recommendation.candidates
            if candidate.title.strip()
        ][:3],
        summary="제목 후보 3개를 제안합니다",
    )


def _clean_title_rationale(value: str) -> str:
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", str(value or "")).strip()
    text = re.sub(r"^[\s:：-]*(추천\s*이유|이유)\s*[:：-]\s*", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _skipped_evidence_audit() -> PressReleaseEvidenceAudit:
    return PressReleaseEvidenceAudit(
        status="skipped",
        summary="AI 검증은 실행되지 않았어요.",
    )


def _offline_document(
    request: PressReleaseDraftRequest,
    category_major: PressReleaseCategoryMajor,
) -> PressReleaseDocument:
    source_sections = _source_sections(request.source_text)
    sections = _content_sections_without_press_release_metadata(source_sections)
    flat_items = [item for section in sections for item in section["items"]]
    title = request.source_title.strip() or _title_from_source(sections, flat_items)
    agency = request.agency_name or "경찰청"
    subtitle = _source_subtitle_fallback(request)
    lead_basis = _first_nonempty(flat_items, [section["title"] for section in sections], [request.source_text])
    lead = _sentence(
        f"{agency}은 {_with_korean_particle(title, '과', '와')} 관련해 {lead_basis}",
        fallback=lead_basis,
    )
    candidate_sections = [section for section in sections if section["items"]]
    if _has_meaningful_source_section_titles(candidate_sections):
        body_parts = [
            _compose_section_paragraph(section, agency=agency)
            for section in candidate_sections[:4]
        ]
    else:
        body_parts = _unsectioned_press_release_body_parts(
            flat_items,
            user_prompt=request.user_prompt,
        )
    if not body_parts and flat_items:
        body_parts = [_sentence(" ".join(flat_items[:3]), fallback=flat_items[0])]
    if not body_parts:
        body_parts = ["제공된 내용을 바탕으로 보도자료 초안을 작성한다."]
    plan_section = next(
        (
            section
            for section in candidate_sections
            if re.search(r"향후|계획|후속|조치|추진|일정", section["title"])
        ),
        None,
    )
    plan = (
        _compose_section_paragraph(plan_section, agency=agency)
        if plan_section
        else _press_release_plan_from_items(flat_items)
    )
    statement = (
        f"{agency}은 국민이 체감할 수 있는 성과로 이어지도록 "
        "관계기관과 협력해 후속 조치를 이어갈 방침이다."
    )
    return _document_for_parts(
        category_major=category_major,
        title=title,
        subtitle=subtitle,
        lead=lead,
        body_parts=body_parts,
        plan=_sentence(plan, fallback=plan) if plan else "",
        statement=statement,
    )


def _source_sections(source_text: str) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in source_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^\[참고파일:", line):
            current = None
            continue
        heading_match = re.match(r"^[□■]\s*(?P<title>.+)$", line)
        if heading_match:
            current = {"title": _clean_source_line(heading_match.group("title")), "items": []}
            sections.append(current)
            continue
        cleaned = _clean_source_line(line)
        if not cleaned:
            continue
        if current is None:
            current = {"title": "", "items": []}
            sections.append(current)
        current["items"].append(cleaned)
    return sections


def _source_subtitle_fallback(request: PressReleaseDraftRequest) -> str:
    source_sections = _source_sections(request.source_text)
    explicit_subtitle = _subtitle_from_source(source_sections)
    if explicit_subtitle:
        return explicit_subtitle
    content_sections = _content_sections_without_press_release_metadata(source_sections)
    flat_items = [item for section in content_sections for item in section["items"]]
    title = request.source_title.strip() or _title_from_source(content_sections, flat_items)
    return _fallback_subtitle_from_content(
        title=title,
        items=flat_items,
        agency=request.agency_name or "경찰청",
        user_prompt=request.user_prompt,
    )


def _content_sections_without_press_release_metadata(
    sections: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    content_sections: list[dict[str, Any]] = []
    for section in sections:
        content_sections.append(
            {
                **section,
                "items": [
                    item
                    for item in section.get("items", [])
                    if not _is_press_release_source_metadata_line(str(item))
                ],
            }
        )
    return content_sections


def _is_press_release_source_metadata_line(value: str) -> bool:
    return bool(
        re.match(
            r"^(?:보도자료\s*)?"
            r"(?:제목\s*방향|제목안|제목|부제|부제안|보조\s*제목|보조제목|소제목)\s*[:：]",
            value.strip(),
        )
    )


def _fallback_subtitle_from_content(
    *,
    title: str,
    items: list[str],
    agency: str,
    user_prompt: str,
) -> str:
    title = title.strip() or _first_nonempty(items)
    prompt_or_source = "\n".join([user_prompt, *items])
    agency_label = "경찰" if agency.strip() in {"경찰청", "경찰"} else agency.strip() or "경찰"
    if re.search(r"국민|체감|현장", prompt_or_source):
        subtitle = f"{agency_label}, {title}로 현장 지원과 국민 체감 효과를 높인다"
    else:
        subtitle = f"{agency_label}, {title}의 주요 내용과 향후 계획을 알린다"
    return _clean_press_release_subtitle(subtitle)


def _has_meaningful_source_section_titles(sections: list[dict[str, Any]]) -> bool:
    return any(str(section.get("title") or "").strip() for section in sections)


def _unsectioned_press_release_body_parts(
    items: list[str],
    *,
    user_prompt: str,
) -> list[str]:
    if not items:
        return []
    overview = _join_press_release_sentences(items[:2])
    service_items = _items_matching(
        items,
        r"서비스|AI|인공지능|시스템|자동화|목표|구현|시범|운영|자체",
    )
    public_handling_items = _items_matching(
        items,
        r"국민|체감|현장|대외|공개|담당\s*부서|보안|사양|구성\s*정보|효과|부담|시간|만족도",
    )
    plan_items = _items_matching(
        items,
        r"\d{4}년|\d+\s*월|일정|계획|추진|배포|평가|우선순위|시범서비스",
    )
    if not public_handling_items and re.search(r"국민|체감|현장", user_prompt):
        public_handling_items = [*service_items[:1], *plan_items[:1]]

    parts = [
        overview,
        _join_press_release_sentences(_dedupe_press_release_items(service_items[:3])),
        _join_press_release_sentences(_dedupe_press_release_items(public_handling_items[:3])),
    ]
    return [part for part in parts if part]


def _press_release_plan_from_items(items: list[str]) -> str:
    plan_items = _items_matching(
        items,
        r"\d{4}년|\d+\s*월|일정|향후|계획|추진|배포|평가|우선순위|시범서비스",
    )
    return _join_press_release_sentences(_dedupe_press_release_items(plan_items[:2]))


def _items_matching(items: list[str], pattern: str) -> list[str]:
    return [item for item in items if re.search(pattern, item, re.IGNORECASE)]


def _dedupe_press_release_items(items: list[str]) -> list[str]:
    deduped: list[str] = []
    for item in items:
        value = str(item or "").strip()
        if value and value not in deduped:
            deduped.append(value)
    return deduped


def _join_press_release_sentences(items: list[str]) -> str:
    cleaned = _dedupe_press_release_items(items)
    if not cleaned:
        return ""
    body = ". ".join(item.rstrip(".。") for item in cleaned if item.strip())
    return _sentence(body, fallback=cleaned[0])


def _clean_source_line(value: str) -> str:
    cleaned = re.sub(r"^[\-–—•●○◦▪▫▸▶▷>]+\s*", "", value.strip())
    cleaned = cleaned.strip(" -□■◦\t")
    return " ".join(cleaned.split())


def _title_from_source(sections: list[dict[str, Any]], flat_items: list[str]) -> str:
    for section in sections:
        title = str(section.get("title") or "").strip()
        if title:
            return title
    return flat_items[0] if flat_items else "보도자료 초안"


def _subtitle_from_source(sections: list[dict[str, Any]]) -> str:
    candidates = [
        item
        for section in sections
        for item in [section.get("title", ""), *section.get("items", [])]
    ]
    for candidate in candidates:
        match = re.match(
            r"^(?:보도자료\s*)?(?:부제|부제안|보조\s*제목|보조제목|소제목)\s*[:：]\s*(?P<subtitle>.+)$",
            str(candidate or "").strip(),
        )
        if match:
            return _clean_press_release_subtitle(match.group("subtitle"))
    return ""


def _first_nonempty(*groups: list[str]) -> str:
    for group in groups:
        for item in group:
            if str(item).strip():
                return str(item).strip()
    return "제공된 내용을 바탕으로 보도자료 초안을 작성한다"


def _compose_section_paragraph(section: dict[str, Any] | None, *, agency: str) -> str:
    if not section:
        return ""
    title = str(section.get("title") or "").strip()
    items = [str(item).strip() for item in section.get("items") or [] if str(item).strip()]
    if not items:
        return ""
    first = items[0]
    rest = items[1:4]
    if title:
        base = f"{_with_korean_particle(title, '과', '와')} 관련해 {first}"
    else:
        base = first
    if rest:
        base = f"{base}. " + " ".join(rest)
    if not re.search(r"경찰청|국가수사본부|경찰|기관|센터|부서", base):
        base = f"{agency}은 {base}"
    return _sentence(base, fallback=first)


def _with_korean_particle(value: str, with_batchim: str, without_batchim: str) -> str:
    suffix = with_batchim if _has_final_hangul_consonant(value) else without_batchim
    return f"{value}{suffix}"


def _has_final_hangul_consonant(value: str) -> bool:
    for char in reversed(str(value or "").strip()):
        code = ord(char)
        if 0xAC00 <= code <= 0xD7A3:
            return (code - 0xAC00) % 28 != 0
        if char.isspace():
            continue
        return False
    return False


def _document_for_parts(
    *,
    category_major: PressReleaseCategoryMajor,
    title: str,
    subtitle: str = "",
    lead: str,
    body_parts: list[str],
    plan: str,
    statement: str,
) -> PressReleaseDocument:
    first, second, third = _padded(body_parts, 3)
    if category_major == "행사":
        return EventPressReleaseDocument(
            title=title,
            subtitle=subtitle,
            lead=lead,
            background_or_significance_paragraph=first,
            key_points_paragraph=second,
            follow_up_plan_paragraph=plan or third,
            institutional_statement=statement,
        )
    if category_major == "수사":
        return InvestigationPressReleaseDocument(
            title=title,
            subtitle=subtitle,
            lead=lead,
            case_overview=first,
            major_points_paragraph=second,
            follow_up_actions_paragraph=plan or third,
            institutional_statement=statement,
        )
    if category_major == "홍보":
        return PromotionPressReleaseDocument(
            title=title,
            subtitle=subtitle,
            lead=lead,
            performance_overview=first,
            highlights_paragraph=second,
            public_value=third,
            next_steps_paragraph=plan,
            institutional_statement=statement,
        )
    return PolicyPressReleaseDocument(
        title=title,
        subtitle=subtitle,
        lead=lead,
        policy_overview=first,
        key_changes_paragraph=second,
        citizen_or_field_impact=third,
        implementation_plan_paragraph=plan,
        institutional_statement=statement,
    )


def _document_body_parts(document: PressReleaseDocument) -> tuple[list[str], dict[str, str]]:
    if document.category_major == "행사":
        fields = [
            ("lead", "도입", document.lead),
            ("background_or_significance_paragraph", "배경", document.background_or_significance_paragraph),
            ("key_points_paragraph", "주요 내용", document.key_points_paragraph),
            ("follow_up_plan_paragraph", "향후 계획", document.follow_up_plan_paragraph),
            ("institutional_statement", "기관 입장", document.institutional_statement),
        ]
    elif document.category_major == "수사":
        fields = [
            ("lead", "도입", document.lead),
            ("case_overview", "사건 개요", document.case_overview),
            ("major_points_paragraph", "주요 내용", document.major_points_paragraph),
            ("follow_up_actions_paragraph", "향후 조치", document.follow_up_actions_paragraph),
            ("institutional_statement", "기관 입장", document.institutional_statement),
        ]
    elif document.category_major == "홍보":
        fields = [
            ("lead", "도입", document.lead),
            ("performance_overview", "성과 개요", document.performance_overview),
            ("highlights_paragraph", "주요 성과", document.highlights_paragraph),
            ("public_value", "공공 가치", document.public_value),
            ("next_steps_paragraph", "향후 계획", document.next_steps_paragraph),
            ("institutional_statement", "기관 입장", document.institutional_statement),
        ]
    else:
        fields = [
            ("lead", "도입", document.lead),
            ("policy_overview", "정책 개요", document.policy_overview),
            ("key_changes_paragraph", "주요 내용", document.key_changes_paragraph),
            ("citizen_or_field_impact", "기대 효과", document.citizen_or_field_impact),
            ("implementation_plan_paragraph", "향후 계획", document.implementation_plan_paragraph),
            ("institutional_statement", "기관 입장", document.institutional_statement),
        ]
    parts: list[str] = []
    labels: dict[str, str] = {}
    for field_name, label, text in fields:
        if not text.strip():
            continue
        labels[f"본문#{len(parts)}"] = label
        labels[field_name] = label
        parts.append(text.strip())
    return parts, labels


def _load_structure_catalog() -> list[PressReleaseReferenceItem]:
    if not STRUCTURE_CATALOG_PATH.exists():
        return []
    payload = json.loads(STRUCTURE_CATALOG_PATH.read_text(encoding="utf-8"))
    items: list[PressReleaseReferenceItem] = []
    for raw_item in payload.get("items") or []:
        category = raw_item.get("category")
        if category not in {"행사", "수사", "정책", "홍보"}:
            continue
        items.append(
            PressReleaseReferenceItem(
                sample_id=str(raw_item.get("sample_id") or ""),
                title=str(raw_item.get("title") or ""),
                category=category,
                sub_category=str(raw_item.get("sub_category") or ""),
                reference_excerpt=str(raw_item.get("reference_excerpt") or ""),
                structure_flow=[str(item) for item in raw_item.get("structure_flow") or []],
                style_rules=[str(item) for item in raw_item.get("style_rules") or []],
                keywords=[str(item) for item in raw_item.get("keywords") or []],
                risk_flags=[str(item) for item in raw_item.get("risk_flags") or []],
                quality_score=int(raw_item.get("quality_score") or 0),
                review_status=str(raw_item.get("review_status") or ""),
                structure_path=str(raw_item.get("structure_path") or ""),
                detail_url=str(raw_item.get("detail_url") or ""),
                posted_at=str(raw_item.get("posted_at") or ""),
            )
        )
    return items


def _resolve_structure_sample_path(item: PressReleaseReferenceItem) -> Path:
    raw_path = Path(str(item.structure_path or "").strip())
    if raw_path.is_absolute() and raw_path.exists():
        return raw_path
    candidates: list[Path] = []
    if raw_path:
        candidates.append(ASSET_ROOT / raw_path)
        candidates.append(REPO_ROOT / raw_path)
    if item.sample_id:
        candidates.append(ASSET_ROOT / "structures" / "police_go_kr_v2" / f"{item.sample_id}.json")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[-1] if candidates else ASSET_ROOT / "structures" / "police_go_kr_v2" / f"{item.sample_id}.json"


def _load_reference_samples(references: list[PressReleaseReferenceItem]) -> list[PressReleaseStructureSample]:
    samples: list[PressReleaseStructureSample] = []
    for reference in references:
        path = _resolve_structure_sample_path(reference)
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            samples.append(PressReleaseStructureSample.model_validate(payload))
        except Exception:
            continue
    return samples


def _reference_item_with_sample_metadata(
    reference: PressReleaseReferenceItem,
) -> PressReleaseReferenceItem:
    if reference.posted_at:
        return reference
    path = _resolve_structure_sample_path(reference)
    if not path.exists():
        return reference
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return reference
    return reference.model_copy(
        update={
            "posted_at": str(payload.get("posted_at") or ""),
            "detail_url": reference.detail_url or str(payload.get("detail_url") or ""),
            "original_available": bool(
                str(payload.get("cleaned_text") or payload.get("original_text") or "").strip()
            ),
        }
    )


def _build_dynamic_reference_text(reference_samples: list[PressReleaseStructureSample]) -> str:
    sections: list[str] = []
    for index, sample in enumerate(reference_samples, start=1):
        flow_lines = "\n".join(
            f"{step_index}. {step}"
            for step_index, step in enumerate(sample.structure_flow, start=1)
            if str(step or "").strip()
        )
        style_lines = "\n".join(f"- {rule}" for rule in _generation_style_rules(sample))
        few_shot_text = _few_shot_text(sample)
        sections.append(
            "\n\n".join(
                [
                    f"[레퍼런스 {index}] {sample.title}",
                    f"[레퍼런스 요약]\n{sample.reference_excerpt}",
                    "[레퍼런스 전개 순서 (Structure Flow)]",
                    flow_lines,
                    "[작성 규칙 (Style Rules)]",
                    style_lines,
                    "[레퍼런스 본문 예시 (Few-shot)]",
                    few_shot_text,
                ]
            ).strip()
        )
    return "\n\n".join(sections).strip()


def _build_investigation_pattern_text(category_major: PressReleaseCategoryMajor) -> str:
    if category_major != "수사":
        return ""
    payload = _load_investigation_pattern_cards()
    cards = payload.get("cards") or []
    if not cards:
        return ""
    lines: list[str] = [
        "[서울경찰청 수사·검거형 추상 패턴]",
        "아래 내용은 서울경찰청 검거 보도자료 20건을 원문 없이 구조만 추상화한 작성 기준이다.",
    ]
    for card in cards:
        family = str(card.get("pattern_family") or "").strip()
        title_formula = str(card.get("title_formula") or "").strip()
        flow = [str(item) for item in card.get("recommended_flow") or [] if str(item).strip()]
        rules = [str(item) for item in card.get("style_rules") or [] if str(item).strip()]
        if not family:
            continue
        lines.append(f"\n- 유형: {family}")
        if title_formula:
            lines.append(f"  제목 공식: {title_formula}")
        if flow:
            lines.append("  전개 순서: " + " → ".join(flow[:5]))
        if rules:
            lines.append("  안전 규칙: " + " / ".join(rules[:3]))
    global_rules = [
        str(item) for item in payload.get("global_safety_rules") or [] if str(item).strip()
    ]
    if global_rules:
        lines.append("\n공통 안전선:")
        lines.extend(f"- {rule}" for rule in global_rules[:5])
    return "\n\n" + "\n".join(lines).strip()


def _load_investigation_pattern_cards() -> dict[str, Any]:
    if not SMPA_INVESTIGATION_PATTERN_CARDS_PATH.exists():
        return {}
    try:
        return json.loads(SMPA_INVESTIGATION_PATTERN_CARDS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _investigation_risk_flags_for_text(text: str) -> list[str]:
    flags: list[str] = []
    body_without_contact = "\n".join(
        line for line in text.splitlines() if not _CONTACT_PHONE_RE.search(line)
    )
    if _PHONE_RE.search(body_without_contact):
        flags.append("body_phone_present")
    elif _PHONE_RE.search(text):
        flags.append("contact_phone_present")
    if re.search(r"피의자\s+[A-Z가-힣]\b|[A-Z]\s*씨", text):
        flags.append("suspect_identifier_review")
    if re.search(r"범인|유죄가\s*확정|혐의가\s*확정|범행을\s*저질렀다", text):
        flags.append("guilt_assertion_review")
    if re.search(r"설치\s*링크|우회\s*방법|제조\s*방법|재배\s*방법", text):
        flags.append("actionable_method_review")
    return flags


def _few_shot_text(sample: PressReleaseStructureSample, *, max_chars: int = 1400) -> str:
    parts: list[str] = []
    used_chars = 0
    for block in sample.block_structure:
        text = _normalize_few_shot_block_text(block.text)
        if not text:
            continue
        if used_chars and used_chars + len(text) + 2 > max_chars:
            break
        parts.append(text)
        used_chars += len(text) + 2
    return "\n\n".join(parts).strip()


def _normalize_few_shot_block_text(value: str) -> str:
    normalized_lines: list[str] = []
    for line in str(value or "").splitlines():
        stripped = line.strip()
        if not stripped:
            if normalized_lines and normalized_lines[-1] != "":
                normalized_lines.append("")
            continue
        normalized_lines.append(stripped if stripped.startswith("|") and stripped.endswith("|") else " ".join(stripped.split()))
    while normalized_lines and normalized_lines[0] == "":
        normalized_lines.pop(0)
    while normalized_lines and normalized_lines[-1] == "":
        normalized_lines.pop()
    return "\n".join(normalized_lines).strip()


def _generation_style_rules(sample: PressReleaseStructureSample) -> list[str]:
    blocked_markers = (
        "block_structure",
        "reference_excerpt",
        "keywords",
        "structure_flow",
        "재작성 금지",
        "구조화",
        "추가 해석",
        "창작은 금지",
    )
    rules = [
        rule
        for rule in sample.style_rules
        if str(rule or "").strip() and not any(marker in rule for marker in blocked_markers)
    ]
    if not rules:
        return [
            "리드에서는 정책·조치의 핵심 사실을 먼저 제시한다.",
            "중간 블록에서는 배경, 주요 내용, 기대 효과를 각각 자연스러운 기사형 문장으로 전개한다.",
            "마지막 블록은 향후 계획이나 기관 입장으로 마무리한다.",
        ]
    return rules


def _fallback_fewshot_references(
    category_major: PressReleaseCategoryMajor,
    *,
    limit: int,
) -> list[PressReleaseReferenceItem]:
    if not FEWSHOT_CATALOG_PATH.exists():
        return []
    payload = json.loads(FEWSHOT_CATALOG_PATH.read_text(encoding="utf-8"))
    refs: list[PressReleaseReferenceItem] = []
    for raw_item in payload.get("items") or []:
        if raw_item.get("category_major") != category_major:
            continue
        refs.append(
            PressReleaseReferenceItem(
                sample_id=str(raw_item.get("id") or ""),
                title=str(raw_item.get("title") or ""),
                category=category_major,
                reference_excerpt=str(raw_item.get("body_excerpt") or ""),
                style_rules=[str(raw_item.get("lead_text") or ""), str(raw_item.get("closing_excerpt") or "")],
            )
        )
    return refs[:limit]


def _tokenize(value: str) -> set[str]:
    return {match.group(0).lower() for match in _TOKEN_RE.finditer(value)}


def _padded(values: list[str], count: int) -> tuple[str, ...]:
    padded = list(values[:count])
    while len(padded) < count:
        padded.append("")
    return tuple(padded)


def _sentence(text: str, *, fallback: str) -> str:
    value = " ".join(str(text or fallback).split()).strip()
    if not value:
        return ""
    if value.endswith((".", "다", "요", "임", "음")):
        return value if value.endswith(".") else f"{value}."
    return f"{value}."


def _default_release_time(now: datetime | date | None = None) -> str:
    value = now or datetime.now()
    release_date = value.date() if isinstance(value, datetime) else value
    hour = value.hour if isinstance(value, datetime) else 9
    return f"{release_date.year}. {release_date.month}. {release_date.day}. ({KOREAN_WEEKDAYS[release_date.weekday()]}) {hour:02d}:00"


def _default_online_release_time(now: datetime | date | None = None) -> str:
    value = now or datetime.now()
    release_date = value.date() if isinstance(value, datetime) else value
    hour = value.hour if isinstance(value, datetime) else 9
    return f"{release_date.year}. {release_date.month}. {release_date.day}. ({KOREAN_WEEKDAYS[release_date.weekday()]}) {hour:02d}:00"


PRESS_RELEASE_DOCUMENT_ADAPTER = TypeAdapter(PressReleaseDocument)
