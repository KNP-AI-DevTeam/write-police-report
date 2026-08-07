"""Speech-material draft generation lowered to the HWPX template payload."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.api.document_index import list_speech_material_reference_embeddings
from hwp_fit_mcp.generation.llm_provider import LLMProvider
from hwp_fit_mcp.generation.prompt_slots import template_style_flow_prompt_block
from hwp_fit_mcp.runtime_paths import package_asset_path, project_root
from hwp_fit_mcp.template_engine.date_normalizer import (
    format_general_report_date,
    normalize_dates_in_text,
)
from hwp_fit_mcp.templates.identity import SPEECH_MATERIAL_TEMPLATE_ID

REPO_ROOT = project_root()
ASSET_ROOT = package_asset_path("speech_material")
SPEECH_MATERIAL_CATALOG_PATH = ASSET_ROOT / "speech_material_structure_catalog.v1.json"
SPEECH_CHARS_PER_MINUTE = 420
MIN_SPEECH_DURATION_MINUTES = 3
MAX_SPEECH_DURATION_MINUTES = 7
DEFAULT_SPEECH_DURATION_MINUTES = 5
SPEECH_MATERIAL_EVENT_BRIEF_MAX_TOKENS_ENV = "HWP_PRETEXT_SPEECH_MATERIAL_EVENT_BRIEF_MAX_TOKENS"
SPEECH_MATERIAL_DRAFT_MAX_TOKENS_ENV = "HWP_PRETEXT_SPEECH_MATERIAL_DRAFT_MAX_TOKENS"
DEFAULT_SPEECH_MATERIAL_EVENT_BRIEF_MAX_TOKENS = 1200
KST = ZoneInfo("Asia/Seoul")
_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}")
_HANGUL_BASE = 0xAC00
_HANGUL_END = 0xD7A3
_HANGUL_FINAL_RIEUL_INDEX = 8
_TRAILING_NON_WORD_CHARS = "\"'”’)]}〉》」』"

SpeechMaterialProgressCallback = Callable[[str, str, dict[str, Any] | None], None]


def _emit_progress(
    progress_callback: SpeechMaterialProgressCallback | None,
    event: str,
    message: str,
    **data: Any,
) -> None:
    if progress_callback is not None:
        progress_callback(event, message, data or None)


class SpeechMaterialContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_name: str = ""
    event_type: str = ""
    event_datetime: str = ""
    venue: str = ""
    speaker_title: str = ""
    agency_name: str = "경찰청"
    audience_notes: str = ""
    core_request: str = ""
    program_notes: str = ""
    speech_duration_minutes: int = Field(
        default=DEFAULT_SPEECH_DURATION_MINUTES,
        ge=MIN_SPEECH_DURATION_MINUTES,
        le=MAX_SPEECH_DURATION_MINUTES,
    )


class SpeechMaterialEventBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_name: str = ""
    event_type: str = ""
    event_datetime: str = ""
    venue: str = ""
    speaker_title: str = ""
    agency_name: str = ""
    audience_notes: str = ""
    core_request: str = ""
    program_notes: str = ""
    evidence_snippets: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SpeechMaterialDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: SpeechMaterialContext = Field(default_factory=SpeechMaterialContext)
    source_text: str = ""
    user_prompt: str = ""
    style_flow_prompt: str = ""
    reference_limit: int = Field(default=3, ge=1, le=5)


class SpeechMaterialReferenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = ""
    source_name: str = ""
    title: str = ""
    speaker_title: str = ""
    event_type: str = ""
    audience_type: str = ""
    reference_excerpt: str = ""
    structure_flow: list[str] = Field(default_factory=list)
    style_rules: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    risk_flags: list[str] = Field(default_factory=list)
    quality_score: int = 0
    review_status: str = ""
    detail_url: str = ""
    structure_path: str = ""


class SpeechMaterialLengthPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    duration_minutes: int
    target_char_count: int
    min_char_count: int
    max_char_count: int
    actual_char_count: int
    fit_status: Literal["within_range", "too_short", "too_long"]
    adjustment_applied: bool = False


class SpeechMaterialGeneratedContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    opening: str
    body_paragraphs: list[str]
    closing: str
    evidence_notes: list[str]


class GeneratedSpeechMaterialDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    opening: str
    body_paragraphs: list[str]
    closing: str
    length_plan: SpeechMaterialLengthPlan
    reference_items: list[SpeechMaterialReferenceItem] = Field(default_factory=list)
    evidence_notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class SpeechMaterialPayloadResult:
    payload: dict[str, Any]
    draft: GeneratedSpeechMaterialDraft


@dataclass(frozen=True)
class _RankedSpeechMaterialReference:
    item: SpeechMaterialReferenceItem
    score: float


def generate_speech_material_payload(
    *,
    context: SpeechMaterialContext | dict[str, Any],
    source_text: str = "",
    user_prompt: str = "",
    style_flow_prompt: str = "",
    live_llm: bool = False,
    provider: LLMProvider | None = None,
    reference_limit: int = 3,
    base_payload: dict[str, Any] | None = None,
    reference_index_db_path: Path | None = None,
    reference_embedding_provider: Any | None = None,
    reference_embedding_model: str = "",
    document_written_date: str | None = None,
    filename_date: str | None = None,
    current_date: date | None = None,
    progress_callback: SpeechMaterialProgressCallback | None = None,
) -> SpeechMaterialPayloadResult:
    request = SpeechMaterialDraftRequest(
        context=(
            context
            if isinstance(context, SpeechMaterialContext)
            else SpeechMaterialContext.model_validate(context)
        ),
        source_text=source_text,
        user_prompt=user_prompt,
        style_flow_prompt=style_flow_prompt,
        reference_limit=reference_limit,
    )
    draft = generate_speech_material_draft(
        request,
        live_llm=live_llm,
        provider=provider,
        reference_index_db_path=reference_index_db_path,
        reference_embedding_provider=reference_embedding_provider,
        reference_embedding_model=reference_embedding_model,
        progress_callback=progress_callback,
    )
    return SpeechMaterialPayloadResult(
        payload=speech_material_draft_to_template_payload(
            draft,
            base_payload=base_payload,
            event_datetime=request.context.event_datetime,
            document_written_date=document_written_date,
            filename_date=filename_date,
            current_date=current_date,
        ),
        draft=draft,
    )


def generate_speech_material_draft(
    request: SpeechMaterialDraftRequest,
    *,
    live_llm: bool = False,
    provider: LLMProvider | None = None,
    reference_index_db_path: Path | None = None,
    reference_embedding_provider: Any | None = None,
    reference_embedding_model: str = "",
    progress_callback: SpeechMaterialProgressCallback | None = None,
) -> GeneratedSpeechMaterialDraft:
    references = select_speech_material_references(
        query_text=_reference_query_text(request),
        limit=request.reference_limit,
        reference_index_db_path=reference_index_db_path,
        embedding_provider=reference_embedding_provider,
        embedding_model=reference_embedding_model,
    )
    if live_llm:
        if provider is None:
            raise RuntimeError("말씀자료 AI 초안 생성 provider가 연결되지 않았어요.")
        if not request.source_text.strip() and not request.user_prompt.strip() and not references:
            raise RuntimeError("말씀자료 생성에 필요한 행사 정보나 참고자료를 찾지 못했어요.")
    _emit_progress(
        progress_callback,
        "outline_ready",
        "말씀자료 원고 흐름을 정리했어요.",
        reference_count=len(references),
        percent=55,
    )
    _emit_progress(
        progress_callback,
        "draft_generating",
        "말씀자료 원고를 작성하고 있어요.",
        percent=58,
    )
    if live_llm:
        content = _generate_live_content(provider, request, references)
        draft = _draft_from_content(content, request, references, adjustment_applied=False)
        if draft.length_plan.fit_status != "within_range":
            adjusted_content = _adjust_live_content_for_duration(
                provider, request, references, draft
            )
            draft = _draft_from_content(
                adjusted_content,
                request,
                references,
                adjustment_applied=True,
            )
        return draft
    content = _offline_content(request)
    draft = _draft_from_content(content, request, references, adjustment_applied=False)
    if draft.length_plan.fit_status != "within_range":
        content = _fit_offline_content_once(content, request)
        draft = _draft_from_content(content, request, references, adjustment_applied=True)
    return draft


def speech_material_draft_to_template_payload(
    draft: GeneratedSpeechMaterialDraft,
    *,
    base_payload: dict[str, Any] | None = None,
    event_datetime: str = "",
    document_written_date: str | None = None,
    filename_date: str | None = None,
    current_date: date | None = None,
) -> dict[str, Any]:
    payload = dict(base_payload or {})
    date_roles = _resolve_speech_material_date_roles(
        event_datetime=event_datetime,
        document_written_date=document_written_date,
        filename_date=filename_date,
        template_sample_date=str(payload.get("작성일자") or "").strip(),
        current_date=current_date,
    )
    payload["제목"] = draft.title
    payload.setdefault("부서명", "")
    payload["작성일자"] = date_roles["document_written_date"]["value"]
    paragraphs = [draft.opening, *draft.body_paragraphs, draft.closing]
    payload["문단목록"] = [{"내용": paragraph} for paragraph in paragraphs if paragraph.strip()]
    payload["_speech_material_generation"] = {
        "duration_minutes": draft.length_plan.duration_minutes,
        "target_char_count": draft.length_plan.target_char_count,
        "actual_char_count": draft.length_plan.actual_char_count,
        "fit_status": draft.length_plan.fit_status,
        "adjustment_applied": draft.length_plan.adjustment_applied,
        "reference_items": [item.model_dump(mode="json") for item in draft.reference_items],
        "evidence_notes": list(draft.evidence_notes),
        "warnings": list(draft.warnings),
        "date_roles": date_roles,
    }
    return payload


def _resolve_speech_material_date_roles(
    *,
    event_datetime: str,
    document_written_date: str | None,
    filename_date: str | None,
    template_sample_date: str,
    current_date: date | None,
) -> dict[str, dict[str, Any]]:
    explicit_written_date = str(document_written_date or "").strip()
    if explicit_written_date:
        resolved_written_date = normalize_dates_in_text(explicit_written_date)
        written_date_provenance = "explicit_user_metadata"
    else:
        resolved_written_date = format_general_report_date(
            current_date or datetime.now(KST).date()
        )
        written_date_provenance = "system_current_kst"

    explicit_filename_date = str(filename_date or "").strip()
    if explicit_filename_date:
        resolved_filename_date = normalize_dates_in_text(explicit_filename_date)
        filename_date_provenance = "explicit_user_metadata"
    else:
        resolved_filename_date = resolved_written_date
        filename_date_provenance = "document_written_date"

    resolved_event_datetime = str(event_datetime or "").strip()
    resolved_template_sample_date = str(template_sample_date or "").strip()
    return {
        "event_datetime": {
            "value": resolved_event_datetime,
            "provenance": (
                "speech_material_context" if resolved_event_datetime else "not_provided"
            ),
            "authoritative": True,
        },
        "document_written_date": {
            "value": resolved_written_date,
            "provenance": written_date_provenance,
            "authoritative": True,
        },
        "filename_date": {
            "value": resolved_filename_date,
            "provenance": filename_date_provenance,
            "authoritative": True,
        },
        "template_sample_date": {
            "value": resolved_template_sample_date,
            "provenance": (
                "template_sample" if resolved_template_sample_date else "not_provided"
            ),
            "authoritative": False,
        },
    }


def select_speech_material_references(
    *,
    query_text: str,
    limit: int = 3,
    reference_index_db_path: Path | None = None,
    embedding_provider: Any | None = None,
    embedding_model: str = "",
) -> list[SpeechMaterialReferenceItem]:
    catalog = _load_reference_catalog()
    if not catalog:
        return []
    dense_scores = _dense_reference_scores(
        query=query_text,
        catalog=catalog,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        reference_index_db_path=reference_index_db_path,
    )
    query_tokens = set(_tokens(query_text))
    ranked: list[_RankedSpeechMaterialReference] = []
    for item, dense_score in zip(catalog, dense_scores, strict=True):
        search_text = _reference_search_text(item)
        item_tokens = set(_tokens(search_text))
        overlap = len(query_tokens & item_tokens)
        lexical_score = min(1.0, overlap / max(1, len(query_tokens))) if query_tokens else 0.0
        quality_score = max(0.0, min(1.0, item.quality_score / 100.0))
        score = dense_score * 0.55 + lexical_score * 0.30 + quality_score * 0.15
        if item.risk_flags:
            score -= min(0.20, len(item.risk_flags) * 0.03)
        ranked.append(_RankedSpeechMaterialReference(item=item, score=score))
    ranked.sort(key=lambda row: (row.score, row.item.title), reverse=True)
    return [row.item for row in ranked[:limit] if row.score > 0 or not query_tokens]


def _reference_search_text(item: SpeechMaterialReferenceItem) -> str:
    return " ".join(
        [
            item.title,
            item.speaker_title,
            item.event_type,
            item.audience_type,
            item.reference_excerpt,
            " ".join(item.keywords),
        ]
    )


def _dense_reference_scores(
    *,
    query: str,
    catalog: list[SpeechMaterialReferenceItem],
    embedding_provider: Any | None,
    embedding_model: str,
    reference_index_db_path: Path | None,
) -> list[float]:
    if (
        embedding_provider is None
        or reference_index_db_path is None
        or not embedding_model.strip()
    ):
        return [0.0 for _item in catalog]
    indexed = _ready_speech_material_reference_embeddings(
        db_path=reference_index_db_path,
        catalog=catalog,
        embedding_model=embedding_model,
    )
    try:
        query_embedding = embedding_provider.embed_texts([query], model=embedding_model)[0]
    except Exception as exc:
        raise RuntimeError(
            "말씀자료 맞춤 초안 생성에 필요한 검색어 임베딩 호출에 실패했어요. "
            f"임베딩 모델({embedding_model}) 설정을 확인해 주세요."
        ) from exc
    return [_cosine(query_embedding, indexed[str(item.sample_id)]) for item in catalog]


def _ready_speech_material_reference_embeddings(
    *,
    db_path: Path,
    catalog: list[SpeechMaterialReferenceItem],
    embedding_model: str,
) -> dict[str, list[float]]:
    existing = {
        str(row.get("sample_id") or ""): row
        for row in list_speech_material_reference_embeddings(
            db_path,
            embedding_model=embedding_model,
        )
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
            or str(row.get("content_hash") or "") != speech_material_reference_content_hash(item)
        ):
            stale_sample_ids.append(sample_id)
            continue
        ready[sample_id] = [float(value) for value in embedding]
    if stale_sample_ids:
        raise RuntimeError(
            "말씀자료 참고자료 추천 색인이 준비되지 않았어요. "
            "말씀자료 참고자료 색인을 다시 만든 뒤 초안을 생성해 주세요."
        )
    return ready


def speech_material_reference_content_hash(item: SpeechMaterialReferenceItem) -> str:
    payload = {
        "sample_id": item.sample_id,
        "source_name": item.source_name,
        "title": item.title,
        "speaker_title": item.speaker_title,
        "event_type": item.event_type,
        "audience_type": item.audience_type,
        "reference_excerpt": item.reference_excerpt,
        "structure_flow": item.structure_flow,
        "style_rules": item.style_rules,
        "keywords": item.keywords,
        "risk_flags": item.risk_flags,
        "quality_score": item.quality_score,
        "review_status": item.review_status,
        "detail_url": item.detail_url,
        "structure_path": item.structure_path,
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_speech_material_event_brief(
    *,
    provider: LLMProvider,
    source_text: str,
    current_context: SpeechMaterialContext | dict[str, Any] | None = None,
) -> SpeechMaterialEventBrief:
    context = (
        current_context
        if isinstance(current_context, SpeechMaterialContext)
        else SpeechMaterialContext.model_validate(current_context or {})
    )
    text = _normalize_brief_text(source_text)
    if not text:
        raise ValueError("참고자료에서 읽을 수 있는 텍스트를 찾지 못했어요.")
    return provider.generate_structured(
        _event_brief_messages(source_text=text, context=context),
        response_schema=SpeechMaterialEventBrief,
        temperature=0.0,
        max_tokens=_env_positive_int(
            SPEECH_MATERIAL_EVENT_BRIEF_MAX_TOKENS_ENV,
            DEFAULT_SPEECH_MATERIAL_EVENT_BRIEF_MAX_TOKENS,
        ),
    )


def _event_brief_messages(
    *,
    source_text: str,
    context: SpeechMaterialContext,
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "당신은 경찰 지휘부 말씀자료 작성을 위한 행사 계획서 정보 추출 담당자입니다. "
                "업로드 자료와 사용자가 이미 입력한 context에 근거한 정보만 구조화합니다. "
                "자료에 없는 일시, 장소, 직위, 참석자, 기관명, 식순, 정책명은 만들지 않습니다. "
                "불확실한 값은 빈 문자열로 두고 missing_fields 또는 warnings에 남깁니다. "
                "evidence_snippets에는 판단 근거가 되는 짧은 원문 조각만 넣습니다. "
                "HWPX XML이나 원고 문장이 아니라 구조화된 JSON만 반환합니다."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "current_context": context.model_dump(mode="json"),
                    "source_text": source_text,
                    "required_fields": [
                        "event_name",
                        "event_type",
                        "speaker_title",
                        "core_request",
                    ],
                    "extract_fields": [
                        "event_name",
                        "event_type",
                        "event_datetime",
                        "venue",
                        "speaker_title",
                        "agency_name",
                        "audience_notes",
                        "core_request",
                        "program_notes",
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
        },
    ]


def _generate_live_content(
    provider: LLMProvider,
    request: SpeechMaterialDraftRequest,
    references: list[SpeechMaterialReferenceItem],
) -> SpeechMaterialGeneratedContent:
    return provider.generate_structured(
        _generation_messages(request, references),
        response_schema=SpeechMaterialGeneratedContent,
        temperature=0.2,
        max_tokens=_speech_material_draft_max_tokens(request.context.speech_duration_minutes),
    )


def _adjust_live_content_for_duration(
    provider: LLMProvider,
    request: SpeechMaterialDraftRequest,
    references: list[SpeechMaterialReferenceItem],
    draft: GeneratedSpeechMaterialDraft,
) -> SpeechMaterialGeneratedContent:
    return provider.generate_structured(
        [
            *_generation_messages(request, references),
            {
                "role": "assistant",
                "content": draft.model_dump_json(indent=2),
            },
            {
                "role": "user",
                "content": (
                    "위 초안의 사실관계와 구조를 유지하면서 목표 발화 시간에 맞게 한 번만 "
                    "압축하거나 확장해 주세요. 새 사실은 추가하지 마세요."
                ),
            },
        ],
        response_schema=SpeechMaterialGeneratedContent,
        temperature=0.2,
        max_tokens=_speech_material_draft_max_tokens(request.context.speech_duration_minutes),
    )


def _generation_messages(
    request: SpeechMaterialDraftRequest,
    references: list[SpeechMaterialReferenceItem],
) -> list[dict[str, str]]:
    context = request.context
    length = _length_bounds(context.speech_duration_minutes)
    style_flow_block = template_style_flow_prompt_block(
        SPEECH_MATERIAL_TEMPLATE_ID,
        request.style_flow_prompt,
    )
    return [
        {
            "role": "system",
            "content": (
                "당신은 경찰 지휘부 말씀자료 전문 작성자입니다. 행사장에서 직접 읽는 "
                "한국어 존댓말 원고를 작성합니다.\n\n"
                "말씀자료 문체 규칙과 JSON 출력 계약을 모두 지킵니다. 반환 JSON의 최상위 키는 "
                "`title`, `opening`, `body_paragraphs`, `closing`, `evidence_notes`만 사용합니다. "
                "`title`, `opening`, `closing`은 문자열이고, `body_paragraphs`와 "
                "`evidence_notes`는 문자열 배열입니다. `speech_metadata`, `speech_content`, "
                "`greeting`, `main_message` 같은 다른 구조로 감싸지 않습니다.\n\n"
                f"{style_flow_block}\n\n"
                "참고 자료에 없는 기관명, 수치, 정책명, "
                "인명은 만들지 않습니다. 근거가 약한 내용은 evidence_notes에 표시합니다. "
                "HWPX XML이 아니라 구조화된 JSON만 반환합니다."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "context": context.model_dump(mode="json"),
                    "source_text": request.source_text,
                    "user_prompt": request.user_prompt,
                    "target_length": length,
                    "reference_items": [item.model_dump(mode="json") for item in references],
                },
                ensure_ascii=False,
                indent=2,
            ),
        },
    ]


def _offline_content(request: SpeechMaterialDraftRequest) -> SpeechMaterialGeneratedContent:
    context = request.context
    event_name = context.event_name.strip() or "행사"
    speaker_title = context.speaker_title.strip() or "지휘부"
    agency_name = context.agency_name.strip() or "경찰청"
    core = (
        context.core_request.strip() or request.user_prompt.strip() or request.source_text.strip()
    )
    evidence_notes = []
    if not core:
        evidence_notes.append(
            "구체적인 행사 자료가 부족해 일반적인 안전·협력 메시지로 구성했습니다."
        )
    body_seed = core or "국민안전과 현장 대응 역량 강화를 중심으로 말씀해 주세요."
    return SpeechMaterialGeneratedContent(
        title=f"{event_name} 관련 말씀자료",
        opening=(
            f"여러분, 반갑습니다. {event_name}에 함께해 주신 모든 분들께 깊이 감사드립니다. "
            f"오늘 이 자리는 {_with_iga(agency_name)} 국민의 안전을 더 두텁게 지키기 위해 "
            "현장의 목소리를 듣고 함께 방향을 확인하는 뜻깊은 자리입니다."
        ),
        body_paragraphs=[
            (
                f"{_with_euroseo(speaker_title)} 먼저 강조하고 싶은 것은 현장의 신뢰입니다. "
                f"{_clip_sentence(body_seed, 260)}"
            ),
            (
                "치안 환경은 빠르게 달라지고 있지만, 국민이 기대하는 경찰의 기본은 "
                "변하지 않습니다. "
                "위험을 먼저 살피고, 도움이 필요한 분들께 더 빨리 다가가며, 관계기관과 힘을 모아 "
                "실질적인 변화를 만들어야 합니다."
            ),
            (
                "오늘 나눈 의견은 앞으로의 정책과 현장 지원에 충실히 반영하겠습니다. "
                "각자의 자리에서 쌓아 온 경험과 제안이 국민안전을 지키는 더 나은 "
                "기준이 될 수 있도록 계속 챙기겠습니다."
            ),
        ],
        closing=(
            "다시 한 번 참석해 주신 여러분께 감사드립니다. 여러분의 헌신과 협력에 힘입어 "
            "국민께 더 믿음직한 경찰로 나아가겠습니다. 감사합니다."
        ),
        evidence_notes=evidence_notes,
    )


def _fit_offline_content_once(
    content: SpeechMaterialGeneratedContent,
    request: SpeechMaterialDraftRequest,
) -> SpeechMaterialGeneratedContent:
    length = _length_bounds(request.context.speech_duration_minutes)
    paragraphs = [content.opening, *content.body_paragraphs, content.closing]
    text = "\n\n".join(paragraphs)
    if len(text) > length["max_char_count"]:
        ratio = max(0.55, length["target_char_count"] / max(1, len(text)))
        fitted = [
            _clip_sentence(paragraph, max(120, int(len(paragraph) * ratio)))
            for paragraph in paragraphs
        ]
    else:
        additions = _offline_expansion_paragraphs(request)
        fitted = [*paragraphs]
        while len("\n\n".join(fitted)) < length["min_char_count"] and additions:
            insert_at = max(1, len(fitted) - 1)
            fitted.insert(insert_at, additions.pop(0))
    return SpeechMaterialGeneratedContent(
        title=content.title,
        opening=fitted[0],
        body_paragraphs=fitted[1:-1],
        closing=fitted[-1],
        evidence_notes=content.evidence_notes,
    )


def _draft_from_content(
    content: SpeechMaterialGeneratedContent,
    request: SpeechMaterialDraftRequest,
    references: list[SpeechMaterialReferenceItem],
    *,
    adjustment_applied: bool,
) -> GeneratedSpeechMaterialDraft:
    length_plan = _length_plan(
        content,
        duration_minutes=request.context.speech_duration_minutes,
        adjustment_applied=adjustment_applied,
    )
    warnings: list[str] = []
    if not references:
        warnings.append("말씀자료 reference asset이 없어 입력 자료 중심으로 초안을 구성했습니다.")
    if length_plan.fit_status != "within_range":
        warnings.append("목표 발화 시간과 원고 길이가 아직 완전히 맞지 않습니다.")
    return GeneratedSpeechMaterialDraft(
        title=content.title,
        opening=content.opening,
        body_paragraphs=content.body_paragraphs,
        closing=content.closing,
        length_plan=length_plan,
        reference_items=references,
        evidence_notes=content.evidence_notes,
        warnings=warnings,
    )


def _length_plan(
    content: SpeechMaterialGeneratedContent,
    *,
    duration_minutes: int,
    adjustment_applied: bool,
) -> SpeechMaterialLengthPlan:
    length = _length_bounds(duration_minutes)
    actual = len("\n\n".join([content.opening, *content.body_paragraphs, content.closing]))
    if actual < length["min_char_count"]:
        fit_status: Literal["within_range", "too_short", "too_long"] = "too_short"
    elif actual > length["max_char_count"]:
        fit_status = "too_long"
    else:
        fit_status = "within_range"
    return SpeechMaterialLengthPlan(
        duration_minutes=duration_minutes,
        target_char_count=length["target_char_count"],
        min_char_count=length["min_char_count"],
        max_char_count=length["max_char_count"],
        actual_char_count=actual,
        fit_status=fit_status,
        adjustment_applied=adjustment_applied,
    )


def _length_bounds(duration_minutes: int) -> dict[str, int]:
    duration = min(
        MAX_SPEECH_DURATION_MINUTES, max(MIN_SPEECH_DURATION_MINUTES, int(duration_minutes))
    )
    target = duration * SPEECH_CHARS_PER_MINUTE
    return {
        "duration_minutes": duration,
        "target_char_count": target,
        "min_char_count": int(target * 0.85),
        "max_char_count": int(target * 1.15),
    }


def _speech_material_draft_max_tokens(duration_minutes: int) -> int | None:
    configured = _env_positive_int(SPEECH_MATERIAL_DRAFT_MAX_TOKENS_ENV, 0)
    if configured is not None:
        return configured
    length = _length_bounds(duration_minutes)
    return max(2500, min(7000, length["max_char_count"] * 2))


def _env_positive_int(name: str, default: int) -> int | None:
    raw_value = (os.getenv(name) or "").strip()
    if not raw_value:
        return default if default > 0 else None
    try:
        value = int(raw_value)
    except ValueError:
        return default if default > 0 else None
    return value if value > 0 else None


def _reference_query_text(request: SpeechMaterialDraftRequest) -> str:
    context = request.context
    return "\n".join(
        [
            context.event_name,
            context.event_type,
            context.event_datetime,
            context.venue,
            context.speaker_title,
            context.audience_notes,
            context.core_request,
            context.program_notes,
            request.source_text,
            request.user_prompt,
        ]
    )


def _load_reference_catalog() -> list[SpeechMaterialReferenceItem]:
    if not SPEECH_MATERIAL_CATALOG_PATH.exists():
        return []
    payload = json.loads(SPEECH_MATERIAL_CATALOG_PATH.read_text(encoding="utf-8"))
    items = payload.get("items") or []
    return [SpeechMaterialReferenceItem.model_validate(item) for item in items]


def _tokens(text: str) -> list[str]:
    return [token for token in _TOKEN_RE.findall(text) if token not in {"말씀자료", "행사", "관련"}]


def _with_iga(value: str) -> str:
    return _with_korean_particle(value, with_batchim="이", without_batchim="가")


def _with_euroseo(value: str) -> str:
    return _with_korean_particle(
        value,
        with_batchim="으로서",
        without_batchim="로서",
        with_rieul="로서",
    )


def _with_korean_particle(
    value: str,
    *,
    with_batchim: str,
    without_batchim: str,
    with_rieul: str | None = None,
) -> str:
    normalized = re.sub(r"\s+", " ", value).strip()
    if not normalized:
        return normalized
    final_index = _hangul_final_consonant_index(normalized)
    if final_index is None or final_index == 0:
        particle = without_batchim
    elif final_index == _HANGUL_FINAL_RIEUL_INDEX and with_rieul is not None:
        particle = with_rieul
    else:
        particle = with_batchim
    return f"{normalized}{particle}"


def _hangul_final_consonant_index(value: str) -> int | None:
    for char in reversed(value.strip()):
        if char.isspace() or char in _TRAILING_NON_WORD_CHARS:
            continue
        codepoint = ord(char)
        if _HANGUL_BASE <= codepoint <= _HANGUL_END:
            return (codepoint - _HANGUL_BASE) % 28
        return None
    return None


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = sum(value * value for value in left) ** 0.5
    right_norm = sum(value * value for value in right) ** 0.5
    if left_norm <= 0 or right_norm <= 0:
        return 0.0
    return numerator / (left_norm * right_norm)


def _clip_sentence(value: str, limit: int) -> str:
    normalized = re.sub(r"\s+", " ", value).strip()
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: max(1, limit - 1)].rstrip()}."


def _normalize_brief_text(value: str) -> str:
    lines = [re.sub(r"\s+", " ", line).strip() for line in value.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _offline_expansion_paragraphs(request: SpeechMaterialDraftRequest) -> list[str]:
    context = request.context
    event_type = context.event_type.strip() or "이번 행사"
    audience = context.audience_notes.strip() or "함께해 주신 모든 분들"
    source = (
        context.core_request.strip() or request.source_text.strip() or request.user_prompt.strip()
    )
    grounded_detail = _clip_sentence(source, 220) if source else ""
    detail_sentence = (
        f" 특히 {grounded_detail}"
        if grounded_detail
        else " 특히 국민이 체감할 수 있는 변화는 현장의 작은 실천이 꾸준히 쌓일 때 만들어집니다."
    )
    return [
        (
            f"{event_type}의 의미는 선언에 그치지 않습니다.{detail_sentence} "
            "그 과정에서 가장 중요한 기준은 국민의 눈높이와 현장의 실행 가능성입니다."
        ),
        (
            f"{audience}께서 보내 주신 관심과 협력은 우리 조직이 더 책임 있게 "
            "움직이게 하는 힘입니다. "
            "앞으로도 현장의 의견을 세심하게 듣고, 필요한 지원이 제때 이어지도록 챙기겠습니다."
        ),
        (
            "무엇보다 안전은 어느 한 기관의 노력만으로 완성되지 않습니다. "
            "지방자치단체, 관계기관, 지역사회가 함께 움직일 때 예방과 대응의 "
            "빈틈을 줄일 수 있습니다."
        ),
        (
            "저 역시 오늘 이 자리의 약속이 문서에 머물지 않도록 직접 확인하겠습니다. "
            "국민께서 변화를 느끼실 수 있도록 계획은 구체적으로, 실행은 흔들림 없이 이어가겠습니다."
        ),
        (
            "현장의 어려움도 잘 알고 있습니다. 새로운 과제는 계속 늘어나고 "
            "국민의 기대도 높아지고 있지만, 서로의 경험을 공유하고 필요한 절차를 "
            "다듬어 가면 더 빠르고 정확한 대응 체계를 만들 수 있습니다."
        ),
        (
            "또한 성과를 내는 것만큼 중요한 것은 신뢰를 지키는 일입니다. "
            "모든 과정에서 기본과 원칙을 놓치지 않고, 설명할 수 있는 결정과 "
            "책임 있는 집행을 이어가겠습니다."
        ),
        (
            "오늘 논의된 내용은 담당 부서와 함께 다시 점검하겠습니다. "
            "필요한 과제는 우선순위를 정해 추진하고, 현장에서 체감하기 어려운 "
            "부분은 다시 의견을 듣겠습니다."
        ),
        (
            "함께해 주신 여러분께서도 각자의 자리에서 같은 방향을 바라봐 주시기 바랍니다. "
            "작은 실천이 모이면 국민의 일상에 더 큰 안심으로 돌아갈 것입니다."
        ),
    ]
