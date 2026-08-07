"""Deterministic evidence packing for general report generation."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hwp_fit_mcp.generation.llm_provider import DEFAULT_EMBEDDING_MODEL
from hwp_fit_mcp.generation.report_models import (
    GeneralReportOutline,
    GeneralReportOutlineSectionPlan,
)

_SOURCE_TOKEN_PATTERN = re.compile(r"[0-9A-Za-z가-힣]{2,}")
_NUMBER_PATTERN = re.compile(
    r"\d+(?:[.,]\d+)*(?:\s*(?:억|만|천|백|명|건|원|회|개|대|곳|월|일|년|%|퍼센트))?"
)
_DATE_PATTERN = re.compile(
    r"(?:20\d{2}|'\d{2}|\d{1,2})[.\-년]\s*\d{1,2}"
    r"(?:[.\-월]\s*\d{1,2}\s*일?)?|(?:\d{1,2})월\s*\d{0,2}\s*일?"
)
_SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[.!?])\s+|(?<=다\.)\s+|(?<=요\.)\s+|\n+")
_REPORT_BULLET_PATTERN = re.compile(
    r"^\s*(?:[-*•◦○●▪▫▶▷▸▹·]\s+|\(?\d{1,3}\)?[.)]\s+|[가-힣][.)]\s+)"
)
_REPORT_HEADING_PATTERN = re.compile(
    r"^\s*(?:#{1,6}\s+|[□■▣]\s*|"
    r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]{1,6}|\d{1,2})[.)]\s+)"
)
_SOURCE_FILE_MARKER_PATTERN = re.compile(r"^\s*\[참고파일:\s*(?P<filename>[^\]]+)\]\s*$")
_BRACKET_HEADING_PATTERN = re.compile(r"^\s*\[[^\]]{2,40}\]\s*$")
_PAGE_MARKER_PATTERN = re.compile(
    r"^\s*(?:\[?\s*(?:p(?:age)?|쪽|페이지)\s*[:#]?\s*(?P<page>\d{1,4})\s*\]?|"
    r"[-=]{2,}\s*(?:p(?:age)?|쪽|페이지)\s*(?P<page2>\d{1,4})\s*[-=]{2,})\s*$",
    re.IGNORECASE,
)
_PIPE_OR_TABULAR_ROW_PATTERN = re.compile(r"^\s*\|.+\|\s*$|^[^\n\t]+\t+[^\n\t]+")
_SECTION_SOURCE_STOPWORDS = {
    "개요",
    "근거",
    "내용",
    "목표",
    "보고",
    "보고서",
    "섹션",
    "요약",
    "입력",
    "자료",
    "작성",
    "정리",
    "계획",
    "추진",
    "향후",
    "일정",
    "운영",
    "체계",
    "방안",
    "효과",
    "배경",
    "필요성",
    "일반",
    "주요",
    "핵심",
    "참고",
    "문서",
}
DEFAULT_GENERAL_REPORT_CHUNK_OVERLAP_CHARS = 120


@dataclass(frozen=True)
class GeneralReportChunkingOptions:
    """Deterministic source chunking options for general-report evidence."""

    target_chars: int = 900
    overlap_chars: int = 120
    min_chunk_chars: int = 180
    prefer_page_boundaries: bool = True
    prefer_report_structure: bool = True
    prefer_semantic_boundaries: bool = True

    def normalized(self) -> GeneralReportChunkingOptions:
        target_chars = max(240, self.target_chars)
        overlap_chars = min(max(0, self.overlap_chars), target_chars // 2)
        min_chunk_chars = min(max(80, self.min_chunk_chars), target_chars)
        return GeneralReportChunkingOptions(
            target_chars=target_chars,
            overlap_chars=overlap_chars,
            min_chunk_chars=min_chunk_chars,
            prefer_page_boundaries=self.prefer_page_boundaries,
            prefer_report_structure=self.prefer_report_structure,
            prefer_semantic_boundaries=self.prefer_semantic_boundaries,
        )


class GeneralReportEmbeddingProvider(Protocol):
    """OpenAI-compatible embedding provider contract used by evidence routing."""

    def embed_texts(
        self,
        texts: list[str],
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
    ) -> list[list[float]]:
        """Return one dense vector for each input text."""


class GeneralReportRerankProvider(Protocol):
    """Query-document reranker used after broad lexical/dense retrieval."""

    def rerank_texts(
        self,
        query: str,
        documents: list[str],
        *,
        model: str = "",
    ) -> list[float]:
        """Return one relevance score for each document."""


class GeneralReportEvidenceExtractionProvider(Protocol):
    """Structured provider contract for evidence-card extraction."""

    def generate_structured(
        self,
        messages: list[dict[str, str]],
        *,
        response_schema: type[Any],
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> Any:
        """Return a structured evidence extraction batch."""


class GeneralReportAtomicFactExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact: str
    type: str = "claim"

    @model_validator(mode="after")
    def _normalize_fact(self) -> GeneralReportAtomicFactExtraction:
        self.fact = self.fact.strip()
        self.type = self.type.strip() or "claim"
        if not self.fact:
            raise ValueError("fact must not be empty.")
        return self


class GeneralReportEvidenceCardExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    summary: str
    atomic_facts: list[GeneralReportAtomicFactExtraction] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    numbers: list[str] = Field(default_factory=list)
    dates: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_extraction(self) -> GeneralReportEvidenceCardExtraction:
        self.evidence_id = self.evidence_id.strip()
        self.summary = self.summary.strip()
        if not self.evidence_id:
            raise ValueError("evidence_id must not be empty.")
        if not self.summary:
            raise ValueError("summary must not be empty.")
        self.entities = _unique_strings(self.entities)[:8]
        self.numbers = _unique_strings(self.numbers)[:8]
        self.dates = _unique_strings(self.dates)[:8]
        self.keywords = _unique_strings(self.keywords)[:12]
        return self


class GeneralReportEvidenceExtractionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cards: list[GeneralReportEvidenceCardExtraction]


@dataclass(frozen=True)
class GeneralReportRetrievalOptions:
    """Evidence routing options for section-level report generation."""

    bm25_top_k: int = 30
    vector_top_k: int = 30
    rerank_top_k: int = 6
    max_pack_chunks: int = 3
    diversity: float = 0.3
    min_relevance_score: float = 0.08
    include_adjacent_chunks: bool = True
    require_embeddings: bool = False
    external_rerank_top_k: int = 12
    require_reranker: bool = False

    def normalized(self) -> GeneralReportRetrievalOptions:
        return GeneralReportRetrievalOptions(
            bm25_top_k=max(1, self.bm25_top_k),
            vector_top_k=max(0, self.vector_top_k),
            rerank_top_k=max(1, self.rerank_top_k),
            max_pack_chunks=max(1, self.max_pack_chunks),
            diversity=min(max(0.0, self.diversity), 0.9),
            min_relevance_score=max(0.0, self.min_relevance_score),
            include_adjacent_chunks=self.include_adjacent_chunks,
            require_embeddings=self.require_embeddings,
            external_rerank_top_k=max(0, self.external_rerank_top_k),
            require_reranker=self.require_reranker,
        )


@dataclass(frozen=True)
class GeneralReportEvidenceCard:
    """One source chunk prepared for section-level report drafting."""

    evidence_id: str
    chunk_id: str
    source_id: str
    source_span: dict[str, int]
    text: str
    summary: str
    facts: list[str]
    atomic_facts: list[dict[str, str]]
    entities: list[str]
    numbers: list[str]
    dates: list[str]
    keywords: list[str]
    pinned: bool = False
    source_refs: list[str] = field(default_factory=list)
    chunk_kind: str = "paragraph"
    heading_context: str | None = None
    semantic_label: str | None = None
    overlap_chars_before: int = 0
    page_number: int | None = None
    start_page: int | None = None
    end_page: int | None = None
    quote_preview: str = ""
    term_counts: dict[str, int] = field(default_factory=dict)
    term_count: int = 0
    embedding: tuple[float, ...] = field(default_factory=tuple)
    extraction_source: str = "bootstrap"

    def to_summary_payload(self) -> dict[str, Any]:
        payload = _base_payload_for_card(self)
        payload["excerpt"] = self.quote_preview
        if self.extraction_source == "llm":
            payload.update(_extraction_payload_for_card(self))
        return payload

    def to_pack_payload(self, *, quote: str) -> dict[str, Any]:
        payload = _writer_payload_for_card(self)
        payload["quote"] = quote
        return payload


@dataclass(frozen=True)
class GeneralReportEvidenceStore:
    """Prepared source evidence for one general-report request."""

    source_id: str
    source_text: str
    cards: tuple[GeneralReportEvidenceCard, ...]
    source_metadata: dict[str, Any] = field(default_factory=dict)
    chunking: dict[str, Any] = field(default_factory=dict)
    retrieval_index: dict[str, Any] = field(default_factory=dict)
    embedding_model: str | None = None
    embedding_provider: GeneralReportEmbeddingProvider | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    rerank_model: str | None = None
    rerank_provider: GeneralReportRerankProvider | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    extraction_source: str = "bootstrap"

    @property
    def source_text_chars(self) -> int:
        return len(self.source_text)


def build_general_report_evidence_store(
    source_text: str,
    *,
    source_id: str = "input_001",
    source_metadata: dict[str, Any] | None = None,
    chunk_chars: int = 900,
    chunk_overlap_chars: int | None = None,
    chunking_options: GeneralReportChunkingOptions | None = None,
    embedding_provider: GeneralReportEmbeddingProvider | None = None,
    embedding_model: str | None = None,
    require_embeddings: bool = False,
    rerank_provider: GeneralReportRerankProvider | None = None,
    rerank_model: str | None = None,
    require_reranker: bool = False,
    extraction_provider: GeneralReportEvidenceExtractionProvider | None = None,
    extraction_max_tokens: int | None = None,
    require_extractions: bool = False,
) -> GeneralReportEvidenceStore:
    """Split source text into traceable evidence cards without LLM fallback."""

    normalized_source = source_text.strip()
    if require_embeddings and embedding_provider is None:
        raise ValueError("일반보고 evidence store 생성에 필요한 임베딩 provider가 없어요.")
    if require_reranker and rerank_provider is None:
        raise ValueError("일반보고 evidence pack 재정렬 provider가 없어요.")
    if require_extractions and extraction_provider is None:
        raise ValueError("일반보고 evidence card 추출 provider가 없어요.")
    options = (
        chunking_options
        or GeneralReportChunkingOptions(
            target_chars=chunk_chars,
            overlap_chars=(
                DEFAULT_GENERAL_REPORT_CHUNK_OVERLAP_CHARS
                if chunk_overlap_chars is None
                else chunk_overlap_chars
            ),
        )
    ).normalized()
    segments = _split_source_segments_with_spans(
        normalized_source,
        source_metadata=source_metadata or {},
        options=options,
    )
    cards = tuple(
        _evidence_card_from_segment(
            segment,
            index=index,
            source_id=source_id,
            source_metadata=source_metadata or {},
        )
        for index, segment in enumerate(segments, start=1)
    )
    cards = _cards_with_structured_extractions(
        cards,
        extraction_provider=extraction_provider,
        max_tokens=extraction_max_tokens,
        require_extractions=require_extractions,
    )
    resolved_embedding_model = embedding_model or DEFAULT_EMBEDDING_MODEL
    cards = _cards_with_embeddings(
        cards,
        embedding_provider=embedding_provider,
        embedding_model=resolved_embedding_model,
        require_embeddings=require_embeddings,
    )
    return GeneralReportEvidenceStore(
        source_id=source_id,
        source_text=normalized_source,
        cards=cards,
        source_metadata=source_metadata or {},
        chunking={
            "strategy": "structure_page_overlap",
            "target_chars": options.target_chars,
            "overlap_chars": options.overlap_chars,
            "min_chunk_chars": options.min_chunk_chars,
            "prefer_page_boundaries": options.prefer_page_boundaries,
            "prefer_report_structure": options.prefer_report_structure,
            "prefer_semantic_boundaries": options.prefer_semantic_boundaries,
        },
        retrieval_index=_build_retrieval_index(
            cards,
            embedding_provider=embedding_provider,
            embedding_model=resolved_embedding_model,
        ),
        embedding_model=resolved_embedding_model if embedding_provider is not None else None,
        embedding_provider=embedding_provider,
        rerank_model=rerank_model,
        rerank_provider=rerank_provider,
        extraction_source="llm" if extraction_provider is not None else "bootstrap",
    )


def general_report_outline_user_content(
    evidence_store: GeneralReportEvidenceStore,
    *,
    max_chars: int,
) -> str:
    """Return either the full small source or a bounded corpus map for planning."""

    if evidence_store.source_text_chars <= max_chars:
        return evidence_store.source_text
    context_budget = max(400, max_chars - 120)
    corpus_map = general_report_corpus_map(
        evidence_store,
        max_chars=context_budget,
    )
    payload = {
        "source_context": corpus_map,
    }
    while _json_char_count(payload) > max_chars and corpus_map["evidence_summaries"]:
        corpus_map["evidence_summaries"].pop()
        corpus_map["included_evidence_count"] = len(corpus_map["evidence_summaries"])
    return json.dumps(payload, ensure_ascii=False)


def general_report_corpus_map(
    evidence_store: GeneralReportEvidenceStore,
    *,
    max_chars: int,
) -> dict[str, Any]:
    """Build a bounded source map for outline planning."""

    candidates = _corpus_map_candidate_cards(evidence_store.cards)
    summaries: list[dict[str, Any]] = []
    for card in candidates:
        candidate = _corpus_summary_payload(card)
        trial = [*summaries, candidate]
        payload = _corpus_map_payload(evidence_store, trial)
        if _json_char_count(payload) > max_chars and summaries:
            continue
        summaries = trial
        if _json_char_count(payload) >= max_chars:
            break
    return _corpus_map_payload(evidence_store, summaries)


def general_report_section_source_context(
    evidence_store: GeneralReportEvidenceStore,
    *,
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
    max_chars: int,
    retrieval_options: GeneralReportRetrievalOptions | None = None,
) -> dict[str, Any]:
    """Route only relevant evidence cards to one section writer."""

    if evidence_store.source_text_chars <= max_chars:
        return {
            "selection_policy": "full_source",
            "source_id": evidence_store.source_id,
            "source_documents": _source_document_titles(evidence_store),
            "source_text_chars": evidence_store.source_text_chars,
            "selected_text_chars": evidence_store.source_text_chars,
            "snippets": [{"index": 1, "text": evidence_store.source_text}],
        }

    selected_cards = build_general_report_section_evidence_pack(
        evidence_store,
        outline=outline,
        section_plan=section_plan,
        max_chars=max_chars,
        retrieval_options=retrieval_options,
    )
    chunks: list[str] = []
    selected_text_chars = 0
    for card in selected_cards:
        remaining_chars = max_chars - selected_text_chars
        if remaining_chars <= 0:
            break
        quote = _bounded_quote(card.text, remaining_chars)
        if not quote:
            continue
        selected_text_chars += len(quote)
        chunks.append(quote)

    return {
        "selection_policy": "evidence_pack",
        "source_id": evidence_store.source_id,
        "source_documents": _source_document_titles(evidence_store, selected_cards),
        "source_text_chars": evidence_store.source_text_chars,
        "evidence_count": len(evidence_store.cards),
        "selected_text_chars": selected_text_chars,
        "max_selected_text_chars": max_chars,
        "chunks": chunks,
    }


def general_report_source_document_titles(
    evidence_store: GeneralReportEvidenceStore,
    selected_cards: list[GeneralReportEvidenceCard] | None = None,
    *,
    max_items: int = 5,
) -> list[str]:
    """Return bounded source document titles for writer-facing context."""

    return _source_document_titles(
        evidence_store,
        selected_cards,
        max_items=max_items,
    )


def build_general_report_section_evidence_pack(
    evidence_store: GeneralReportEvidenceStore,
    *,
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
    max_chars: int,
    retrieval_options: GeneralReportRetrievalOptions | None = None,
) -> list[GeneralReportEvidenceCard]:
    """Select a bounded, diversified evidence pack for one planned section."""

    options = (retrieval_options or GeneralReportRetrievalOptions()).normalized()
    query_text = _section_query_text(outline, section_plan)
    query_terms = _section_query_terms(outline, section_plan)
    return _route_evidence_cards(
        evidence_store.cards,
        query_text=query_text,
        query_terms=query_terms,
        retrieval_index=evidence_store.retrieval_index,
        max_chars=max_chars,
        options=options,
        embedding_provider=evidence_store.embedding_provider,
        embedding_model=evidence_store.embedding_model,
        rerank_provider=evidence_store.rerank_provider,
        rerank_model=evidence_store.rerank_model,
    )


@dataclass(frozen=True)
class _SourceBlock:
    text: str
    start_char: int
    end_char: int
    kind: str = "paragraph"
    heading_context: str | None = None
    source_refs: list[str] = field(default_factory=list)
    page_number: int | None = None
    semantic_label: str | None = None


@dataclass(frozen=True)
class _SourceSegment:
    text: str
    start_char: int
    end_char: int
    source_refs: list[str] = field(default_factory=list)
    kind: str = "paragraph"
    heading_context: str | None = None
    page_number: int | None = None
    start_page: int | None = None
    end_page: int | None = None
    semantic_label: str | None = None
    overlap_chars_before: int = 0


@dataclass(frozen=True)
class _RetrievalCandidate:
    card: GeneralReportEvidenceCard
    bm25_score: float
    dense_score: float
    lexical_score: float
    quality_score: float
    rerank_score: float


def _split_source_segments_with_spans(
    source_text: str,
    *,
    source_metadata: dict[str, Any],
    options: GeneralReportChunkingOptions,
) -> list[_SourceSegment]:
    blocks = _source_blocks_with_spans(source_text, source_metadata)
    return _segments_from_source_blocks(blocks, options)


def _source_blocks_with_spans(
    source_text: str,
    source_metadata: dict[str, Any],
) -> list[_SourceBlock]:
    blocks: list[_SourceBlock] = []
    pending_lines: list[str] = []
    pending_start: int | None = None
    pending_end = 0
    current_heading: str | None = None
    current_source_refs: list[str] = []
    current_page: int | None = None

    def flush_paragraph() -> None:
        nonlocal pending_lines, pending_start, pending_end
        if pending_start is None:
            return
        text = "\n".join(line.strip() for line in pending_lines if line.strip()).strip()
        if text:
            blocks.append(
                _SourceBlock(
                    text=text,
                    start_char=pending_start,
                    end_char=pending_end,
                    kind="paragraph",
                    heading_context=current_heading,
                    source_refs=current_source_refs
                    or _source_refs_for_segment(text, source_metadata),
                    page_number=current_page
                    or _metadata_page_for_span(source_metadata, pending_start, pending_end),
                    semantic_label=_semantic_label_for_span(
                        source_metadata,
                        pending_start,
                        pending_end,
                    ),
                )
            )
        pending_lines = []
        pending_start = None
        pending_end = 0

    offset = 0
    for raw_line in source_text.splitlines(keepends=True):
        line_start = offset
        offset += len(raw_line)
        line_text = raw_line.rstrip("\r\n")
        line_end = line_start + len(line_text)
        stripped = line_text.strip()

        if "\f" in line_text:
            flush_paragraph()
            current_page = (current_page or 1) + 1
            continue

        if not stripped:
            flush_paragraph()
            continue

        page_number = _page_number_from_marker(stripped)
        if page_number is not None:
            flush_paragraph()
            current_page = page_number
            continue

        marker_refs = _source_refs_for_marker(stripped, source_metadata)
        if marker_refs:
            flush_paragraph()
            current_source_refs = marker_refs
            blocks.append(
                _SourceBlock(
                    text=stripped,
                    start_char=line_start,
                    end_char=line_end,
                    kind="source_marker",
                    source_refs=marker_refs,
                    page_number=current_page
                    or _metadata_page_for_span(source_metadata, line_start, line_end),
                    semantic_label=_semantic_label_for_span(
                        source_metadata,
                        line_start,
                        line_end,
                    ),
                )
            )
            continue

        kind = _classify_source_line(stripped)
        if kind in {"heading", "bullet", "table_row"}:
            flush_paragraph()
            heading_context = current_heading if kind != "heading" else None
            blocks.append(
                _SourceBlock(
                    text=stripped,
                    start_char=line_start,
                    end_char=line_end,
                    kind=kind,
                    heading_context=heading_context,
                    source_refs=current_source_refs
                    or _source_refs_for_segment(stripped, source_metadata),
                    page_number=current_page
                    or _metadata_page_for_span(source_metadata, line_start, line_end),
                    semantic_label=_semantic_label_for_span(
                        source_metadata,
                        line_start,
                        line_end,
                    ),
                )
            )
            if kind == "heading":
                current_heading = _clean_heading_text(stripped)
            continue

        if _is_bullet_continuation(line_text, blocks, pending_lines):
            previous = blocks.pop()
            combined_text = f"{previous.text}\n{stripped}".strip()
            blocks.append(
                _SourceBlock(
                    text=combined_text,
                    start_char=previous.start_char,
                    end_char=line_end,
                    kind=previous.kind,
                    heading_context=previous.heading_context,
                    source_refs=previous.source_refs,
                    page_number=previous.page_number,
                    semantic_label=previous.semantic_label,
                )
            )
            continue

        if pending_start is None:
            pending_start = line_start
        pending_lines.append(stripped)
        pending_end = line_end

    flush_paragraph()
    return blocks


def _segments_from_source_blocks(
    blocks: list[_SourceBlock],
    options: GeneralReportChunkingOptions,
) -> list[_SourceSegment]:
    segments: list[_SourceSegment] = []
    current_blocks: list[_SourceBlock] = []
    overlap_chars_before = 0

    def flush_current(*, keep_overlap: bool) -> None:
        nonlocal current_blocks, overlap_chars_before
        if not current_blocks:
            return
        segments.append(
            _segment_from_blocks(
                current_blocks,
                overlap_chars_before=overlap_chars_before,
            )
        )
        if keep_overlap:
            current_blocks = _tail_blocks_for_overlap(
                current_blocks,
                options.overlap_chars,
            )
            overlap_chars_before = _blocks_text_len(current_blocks)
        else:
            current_blocks = []
            overlap_chars_before = 0

    for block in blocks:
        if len(block.text) > options.target_chars:
            flush_current(keep_overlap=True)
            long_segments = _segments_from_long_block(block, options)
            segments.extend(long_segments)
            current_blocks = []
            overlap_chars_before = 0
            continue

        if _should_start_new_segment(
            current_blocks,
            next_block=block,
            options=options,
            overlap_chars_before=overlap_chars_before,
        ):
            flush_current(
                keep_overlap=_should_keep_overlap_between(
                    current_blocks,
                    next_block=block,
                    options=options,
                )
            )

        if (
            current_blocks
            and _blocks_text_len([*current_blocks, block]) > options.target_chars
            and _blocks_text_len(current_blocks) >= options.min_chunk_chars
        ):
            flush_current(keep_overlap=True)

        current_blocks.append(block)

    flush_current(keep_overlap=False)
    return [segment for segment in segments if segment.text.strip()]


def _should_start_new_segment(
    current_blocks: list[_SourceBlock],
    *,
    next_block: _SourceBlock,
    options: GeneralReportChunkingOptions,
    overlap_chars_before: int,
) -> bool:
    if not current_blocks:
        return False
    current_len = _blocks_text_len(current_blocks)
    previous = current_blocks[-1]
    if (
        options.prefer_page_boundaries
        and previous.page_number is not None
        and next_block.page_number is not None
        and previous.page_number != next_block.page_number
    ):
        return True
    if (
        options.prefer_semantic_boundaries
        and previous.semantic_label
        and next_block.semantic_label
        and previous.semantic_label != next_block.semantic_label
    ):
        return True
    if (
        options.prefer_report_structure
        and next_block.kind == "heading"
        and _has_splittable_report_content(current_blocks)
    ):
        return True
    non_overlap_len = max(0, current_len - overlap_chars_before)
    if non_overlap_len < options.min_chunk_chars:
        return False
    return bool(options.prefer_report_structure and next_block.kind == "heading")


def _should_keep_overlap_between(
    current_blocks: list[_SourceBlock],
    *,
    next_block: _SourceBlock,
    options: GeneralReportChunkingOptions,
) -> bool:
    if not current_blocks:
        return False
    previous = current_blocks[-1]
    if (
        options.prefer_page_boundaries
        and previous.page_number is not None
        and next_block.page_number is not None
        and previous.page_number != next_block.page_number
    ):
        return False
    if (
        options.prefer_semantic_boundaries
        and previous.semantic_label
        and next_block.semantic_label
        and previous.semantic_label != next_block.semantic_label
    ):
        return False
    if (
        options.prefer_report_structure
        and next_block.kind == "heading"
        and _has_splittable_report_content(current_blocks)
    ):
        return False
    return options.overlap_chars > 0


def _has_splittable_report_content(blocks: list[_SourceBlock]) -> bool:
    return any(block.kind != "source_marker" for block in blocks)


def _segment_from_blocks(
    blocks: list[_SourceBlock],
    *,
    overlap_chars_before: int,
) -> _SourceSegment:
    text = "\n".join(block.text for block in blocks if block.text.strip()).strip()
    pages = [block.page_number for block in blocks if block.page_number is not None]
    start_page = min(pages) if pages else None
    end_page = max(pages) if pages else None
    semantic_labels = [
        block.semantic_label for block in blocks if block.semantic_label is not None
    ]
    return _SourceSegment(
        text=text,
        start_char=min(block.start_char for block in blocks),
        end_char=max(block.end_char for block in blocks),
        source_refs=_unique_strings(ref for block in blocks for ref in block.source_refs),
        kind=_combined_block_kind(blocks),
        heading_context=_segment_heading_context(blocks),
        page_number=start_page if start_page is not None and start_page == end_page else None,
        start_page=start_page,
        end_page=end_page,
        semantic_label=semantic_labels[0]
        if semantic_labels and all(label == semantic_labels[0] for label in semantic_labels)
        else None,
        overlap_chars_before=overlap_chars_before,
    )


def _tail_blocks_for_overlap(
    blocks: list[_SourceBlock],
    overlap_chars: int,
) -> list[_SourceBlock]:
    if overlap_chars <= 0:
        return []
    tail: list[_SourceBlock] = []
    total = 0
    for block in reversed(blocks):
        if block.kind == "source_marker" and tail:
            continue
        tail.insert(0, block)
        total += len(block.text)
        if total >= overlap_chars:
            break
    return tail


def _segments_from_long_block(
    block: _SourceBlock,
    options: GeneralReportChunkingOptions,
) -> list[_SourceSegment]:
    segments: list[_SourceSegment] = []
    start = 0
    previous_cut = 0
    while start < len(block.text):
        raw_cut = min(len(block.text), start + options.target_chars)
        if raw_cut < len(block.text):
            raw_cut = start + _source_segment_cut_index(
                block.text[start:raw_cut],
                options.target_chars,
            )
        raw = block.text[start:raw_cut]
        leading_trim = len(raw) - len(raw.lstrip())
        trailing_trim = len(raw) - len(raw.rstrip())
        text = raw.strip()
        if text:
            text_start = start + leading_trim
            text_end = raw_cut - trailing_trim
            segments.append(
                _SourceSegment(
                    text=text,
                    start_char=block.start_char + text_start,
                    end_char=block.start_char + text_end,
                    source_refs=block.source_refs,
                    kind=block.kind,
                    heading_context=block.heading_context,
                    page_number=block.page_number,
                    start_page=block.page_number,
                    end_page=block.page_number,
                    semantic_label=block.semantic_label,
                    overlap_chars_before=max(0, previous_cut - start),
                )
            )
        if raw_cut >= len(block.text):
            break
        previous_cut = raw_cut
        overlap_start = _source_overlap_start_index(
            block.text,
            raw_cut,
            options.overlap_chars,
        )
        start = max(overlap_start, start + 1)
    return segments


def _source_segment_cut_index(text: str, limit: int) -> int:
    minimum = max(1, limit // 2)
    for marker in ("\n", ". ", "다. ", "? ", "! ", "; ", ", "):
        cut_at = text.rfind(marker, minimum, limit)
        if cut_at >= minimum:
            return cut_at + len(marker)
    return limit


def _source_overlap_start_index(text: str, cut_at: int, overlap_chars: int) -> int:
    if overlap_chars <= 0:
        return cut_at
    minimum = max(0, cut_at - overlap_chars)
    for marker in ("\n", ". ", "다. ", "? ", "! ", "; ", ", "):
        boundary = text.find(marker, minimum, cut_at)
        if boundary >= 0:
            return boundary + len(marker)
    return minimum


def _structure_payload_for_card(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if card.chunk_kind:
        payload["chunk_kind"] = card.chunk_kind
    if card.heading_context:
        payload["heading_context"] = card.heading_context
    if card.semantic_label:
        payload["semantic_label"] = card.semantic_label
    if card.overlap_chars_before:
        payload["overlap_chars_before"] = card.overlap_chars_before
    return payload


def _base_payload_for_card(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "evidence_id": card.evidence_id,
        "source_id": card.source_id,
        "chunk_id": card.chunk_id,
        "source_span": card.source_span,
    }
    if card.page_number is not None:
        payload["page"] = card.page_number
    elif card.start_page is not None or card.end_page is not None:
        payload["page_range"] = {
            "start_page": card.start_page,
            "end_page": card.end_page,
        }
    if card.source_refs:
        payload["source_refs"] = card.source_refs
    structure = _structure_payload_for_card(card)
    if structure:
        payload["structure"] = structure
    return payload


def _writer_payload_for_card(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "evidence_id": card.evidence_id,
    }
    if card.page_number is not None:
        payload["page"] = card.page_number
    elif card.start_page is not None or card.end_page is not None:
        payload["page_range"] = {
            "start_page": card.start_page,
            "end_page": card.end_page,
        }
    if card.source_refs:
        payload["source_refs"] = card.source_refs
    if card.numbers:
        payload["numbers"] = card.numbers[:4]
    if card.dates:
        payload["dates"] = card.dates[:4]
    return payload


def _extraction_payload_for_card(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    return {
        "summary": card.summary,
        "atomic_facts": card.atomic_facts,
        "entities": card.entities,
        "numbers": card.numbers,
        "dates": card.dates,
        "keywords": card.keywords,
    }


def _page_number_from_marker(text: str) -> int | None:
    match = _PAGE_MARKER_PATTERN.match(text)
    if not match:
        return None
    raw_page = match.group("page") or match.group("page2")
    return int(raw_page) if raw_page else None


def _source_refs_for_marker(text: str, source_metadata: dict[str, Any]) -> list[str]:
    match = _SOURCE_FILE_MARKER_PATTERN.match(text)
    if not match:
        return []
    filename = match.group("filename").strip()
    if not filename:
        return []
    refs = _source_refs_for_segment(filename, source_metadata)
    return refs or [filename]


def _classify_source_line(text: str) -> str:
    if _PIPE_OR_TABULAR_ROW_PATTERN.match(text):
        return "table_row"
    if _REPORT_HEADING_PATTERN.match(text) or _BRACKET_HEADING_PATTERN.match(text):
        return "heading"
    if _REPORT_BULLET_PATTERN.match(text):
        return "bullet"
    return "paragraph"


def _is_bullet_continuation(
    line_text: str,
    blocks: list[_SourceBlock],
    pending_lines: list[str],
) -> bool:
    if pending_lines or not blocks:
        return False
    if not line_text[:1].isspace():
        return False
    return blocks[-1].kind == "bullet"


def _clean_heading_text(text: str) -> str:
    cleaned = text.strip().strip("#").strip()
    cleaned = re.sub(r"^[□■▣]\s*", "", cleaned)
    cleaned = re.sub(r"^(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]{1,6}|\d{1,2})[.)]\s+", "", cleaned)
    return cleaned.strip("[] ").strip() or text.strip()


def _metadata_page_for_span(
    source_metadata: dict[str, Any],
    start_char: int,
    end_char: int,
) -> int | None:
    for page in _metadata_page_ranges(source_metadata):
        page_start = _metadata_int(page.get("start_char"), default=-1)
        page_end = _metadata_int(page.get("end_char"), default=-1)
        if page_start < 0 or page_end < 0:
            continue
        if start_char < page_end and end_char > page_start:
            raw_page = page.get("page") or page.get("page_number")
            return int(raw_page) if raw_page is not None else None
    return None


def _semantic_label_for_span(
    source_metadata: dict[str, Any],
    start_char: int,
    end_char: int,
) -> str | None:
    for span in _metadata_semantic_spans(source_metadata):
        span_start = _metadata_int(span.get("start_char"), default=-1)
        span_end = _metadata_int(span.get("end_char"), default=-1)
        if span_start < 0 or span_end < 0:
            continue
        if start_char < span_end and end_char > span_start:
            label = str(span.get("label") or span.get("type") or "").strip()
            if label:
                return label
    return None


def _metadata_page_ranges(source_metadata: dict[str, Any]) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    for page in source_metadata.get("pages") or []:
        if isinstance(page, dict):
            pages.append(page)
    for document in source_metadata.get("documents") or []:
        if not isinstance(document, dict):
            continue
        for page in document.get("pages") or []:
            if isinstance(page, dict):
                pages.append(page)
    return pages


def _metadata_semantic_spans(source_metadata: dict[str, Any]) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for span in source_metadata.get("spans") or []:
        if isinstance(span, dict):
            spans.append(span)
    for document in source_metadata.get("documents") or []:
        if not isinstance(document, dict):
            continue
        for span in document.get("spans") or document.get("blocks") or []:
            if isinstance(span, dict):
                spans.append(span)
    return spans


def _metadata_int(value: Any, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _blocks_text_len(blocks: list[_SourceBlock]) -> int:
    if not blocks:
        return 0
    return sum(len(block.text) for block in blocks) + max(0, len(blocks) - 1)


def _combined_block_kind(blocks: list[_SourceBlock]) -> str:
    kinds = [block.kind for block in blocks if block.kind != "source_marker"]
    if not kinds:
        return "source_marker"
    if all(kind == kinds[0] for kind in kinds):
        return kinds[0]
    if "table_row" in kinds:
        return "mixed_table"
    if "bullet" in kinds:
        return "mixed_bullet"
    return "mixed"


def _segment_heading_context(blocks: list[_SourceBlock]) -> str | None:
    for block in reversed(blocks):
        if block.kind == "heading":
            return _clean_heading_text(block.text)
        if block.heading_context:
            return block.heading_context
    return None


def _unique_strings(values: Any) -> list[str]:
    unique: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if normalized and normalized not in unique:
            unique.append(normalized)
    return unique


def _cards_with_embeddings(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    embedding_provider: GeneralReportEmbeddingProvider | None,
    embedding_model: str,
    require_embeddings: bool,
) -> tuple[GeneralReportEvidenceCard, ...]:
    if embedding_provider is None:
        if require_embeddings:
            raise ValueError("일반보고 evidence card 임베딩을 만들 provider가 없어요.")
        return cards
    embedding_inputs = [_embedding_input_for_card(card) for card in cards]
    embeddings = embedding_provider.embed_texts(embedding_inputs, model=embedding_model)
    if len(embeddings) != len(cards):
        raise ValueError("일반보고 evidence card 임베딩 응답 개수가 맞지 않아요.")
    normalized_embeddings = [_normalized_vector(embedding) for embedding in embeddings]
    first_dim = len(normalized_embeddings[0]) if normalized_embeddings else 0
    if first_dim <= 0:
        raise ValueError("일반보고 evidence card 임베딩 벡터가 비어 있어요.")
    for embedding in normalized_embeddings:
        if len(embedding) != first_dim:
            raise ValueError("일반보고 evidence card 임베딩 차원이 서로 달라요.")
    return tuple(
        replace(card, embedding=tuple(embedding))
        for card, embedding in zip(cards, normalized_embeddings, strict=True)
    )


def _cards_with_structured_extractions(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    extraction_provider: GeneralReportEvidenceExtractionProvider | None,
    max_tokens: int | None,
    require_extractions: bool,
) -> tuple[GeneralReportEvidenceCard, ...]:
    if extraction_provider is None:
        if require_extractions:
            raise ValueError("일반보고 evidence card 추출 provider가 없어요.")
        return cards
    if not cards:
        return cards
    extraction = extraction_provider.generate_structured(
        _evidence_extraction_messages(cards),
        response_schema=GeneralReportEvidenceExtractionBatch,
        temperature=0.0,
        max_tokens=max_tokens,
    )
    if not isinstance(extraction, GeneralReportEvidenceExtractionBatch):
        extraction = GeneralReportEvidenceExtractionBatch.model_validate(extraction)
    by_id = {card.evidence_id: card for card in cards}
    extracted_by_id = {item.evidence_id: item for item in extraction.cards}
    missing_ids = sorted(evidence_id for evidence_id in by_id if evidence_id not in extracted_by_id)
    if missing_ids:
        raise ValueError("일반보고 evidence card 추출 결과에 누락된 evidence_id가 있어요.")
    return tuple(
        _card_with_extraction(card, extracted_by_id[card.evidence_id])
        for card in cards
    )


def _evidence_extraction_messages(
    cards: tuple[GeneralReportEvidenceCard, ...],
) -> list[dict[str, str]]:
    extraction_input = {
        "instruction": (
            "각 evidence card의 원문에 근거해 summary, atomic_facts, entities, "
            "numbers, dates, keywords를 추출하세요. 원문에 없는 내용은 만들지 마세요."
        ),
        "cards": [
            {
                "evidence_id": card.evidence_id,
                "source_span": card.source_span,
                "structure": _structure_payload_for_card(card),
                "quote": _bounded_quote(card.text, 1400),
            }
            for card in cards
        ],
    }
    return [
        {
            "role": "system",
            "content": (
                "당신은 공공 보고서 근거 카드 추출기입니다. "
                "반드시 제공된 quote에 있는 내용만 구조화하고, 추론으로 새 사실을 만들지 않습니다."
            ),
        },
        {"role": "user", "content": json.dumps(extraction_input, ensure_ascii=False)},
    ]


def _card_with_extraction(
    card: GeneralReportEvidenceCard,
    extraction: GeneralReportEvidenceCardExtraction,
) -> GeneralReportEvidenceCard:
    facts = [item.fact for item in extraction.atomic_facts]
    term_counts = _term_counts_from_text(
        "\n".join(
            [
                card.text,
                extraction.summary,
                *facts,
                *extraction.entities,
                *extraction.numbers,
                *extraction.dates,
                *extraction.keywords,
            ]
        )
    )
    return replace(
        card,
        summary=_truncate_text(extraction.summary, 220),
        facts=[_truncate_text(fact, 160) for fact in facts[:5]],
        atomic_facts=[
            {"fact": _truncate_text(item.fact, 180), "type": item.type}
            for item in extraction.atomic_facts[:5]
        ],
        entities=extraction.entities[:8],
        numbers=extraction.numbers[:8],
        dates=extraction.dates[:8],
        keywords=extraction.keywords[:12],
        term_counts=term_counts,
        term_count=sum(term_counts.values()),
        extraction_source="llm",
    )


def _embedding_input_for_card(card: GeneralReportEvidenceCard) -> str:
    parts = [
        card.heading_context or "",
        card.summary,
        " ".join(card.facts),
        " ".join(card.entities),
        " ".join(card.numbers),
        " ".join(card.dates),
        " ".join(card.keywords),
        card.quote_preview,
    ]
    return "\n".join(part for part in parts if part.strip())


def _build_retrieval_index(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    embedding_provider: GeneralReportEmbeddingProvider | None,
    embedding_model: str,
) -> dict[str, Any]:
    index = _build_bm25_index(cards)
    embedding_dim = len(cards[0].embedding) if cards and cards[0].embedding else 0
    index["embedding"] = {
        "enabled": bool(embedding_provider is not None and embedding_dim),
        "model": embedding_model if embedding_provider is not None else "",
        "dim": embedding_dim,
        "card_count": sum(1 for card in cards if card.embedding),
    }
    return index


def _build_bm25_index(cards: tuple[GeneralReportEvidenceCard, ...]) -> dict[str, Any]:
    document_frequency: Counter[str] = Counter()
    total_terms = 0
    for card in cards:
        document_frequency.update(card.term_counts.keys())
        total_terms += card.term_count
    document_count = len(cards)
    return {
        "bm25": {
            "enabled": bool(cards),
            "document_count": document_count,
            "avg_term_count": total_terms / document_count if document_count else 0.0,
            "document_frequency": dict(document_frequency),
        }
    }


def _retrieval_index_prompt_metadata(index: dict[str, Any]) -> dict[str, Any]:
    bm25 = index.get("bm25") if isinstance(index.get("bm25"), dict) else {}
    embedding = index.get("embedding") if isinstance(index.get("embedding"), dict) else {}
    return {
        "bm25_enabled": bool(bm25.get("enabled")),
        "embedding_enabled": bool(embedding.get("enabled")),
        "embedding_model": str(embedding.get("model") or ""),
        "embedding_dim": int(embedding.get("dim") or 0),
    }


def _topic_clusters_for_summaries(
    summaries: list[dict[str, Any]],
    *,
    max_topics: int = 6,
) -> list[dict[str, Any]]:
    topic_cards: dict[str, list[str]] = {}
    for summary in summaries:
        evidence_id = str(summary.get("evidence_id") or "")
        for keyword in summary.get("keywords") or []:
            topic = str(keyword or "").strip()
            if len(topic) < 2:
                continue
            topic_cards.setdefault(topic, [])
            if evidence_id and evidence_id not in topic_cards[topic]:
                topic_cards[topic].append(evidence_id)
    ranked = sorted(topic_cards.items(), key=lambda item: (len(item[1]), item[0]), reverse=True)
    return [
        {"topic": topic, "related_evidence_ids": evidence_ids[:8]}
        for topic, evidence_ids in ranked[:max_topics]
    ]


def _corpus_summary_payload(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "evidence_id": card.evidence_id,
        "chunk_id": card.chunk_id,
        "source_span": card.source_span,
        "keywords": card.keywords[:5],
    }
    if card.extraction_source == "llm":
        payload["summary"] = card.summary
        payload["atomic_facts"] = card.atomic_facts[:2]
        payload["entities"] = card.entities[:3]
        payload["numbers"] = card.numbers[:4]
        payload["dates"] = card.dates[:4]
    else:
        payload["excerpt"] = card.quote_preview
    if card.source_refs:
        payload["source_refs"] = card.source_refs
    structure = _structure_payload_for_card(card)
    if structure:
        payload["structure"] = structure
    return payload


def _evidence_card_from_segment(
    segment: _SourceSegment,
    *,
    index: int,
    source_id: str,
    source_metadata: dict[str, Any],
) -> GeneralReportEvidenceCard:
    text = segment.text
    facts = _facts_from_text(text)
    source_span = {"start_char": segment.start_char, "end_char": segment.end_char}
    if segment.page_number is not None:
        source_span["page"] = segment.page_number
    elif segment.start_page is not None or segment.end_page is not None:
        if segment.start_page is not None:
            source_span["start_page"] = segment.start_page
        if segment.end_page is not None:
            source_span["end_page"] = segment.end_page
    term_counts = _term_counts_from_text(_card_search_text(text, facts=facts))
    return GeneralReportEvidenceCard(
        evidence_id=f"E{index:04d}",
        chunk_id=f"{source_id}_c{index:04d}",
        source_id=source_id,
        source_span=source_span,
        text=text,
        summary=_summary_from_text(text, heading_context=segment.heading_context),
        facts=facts,
        atomic_facts=_atomic_facts_from_facts(facts),
        entities=_entities_from_text(text),
        numbers=_unique_matches(_NUMBER_PATTERN, text, max_items=8),
        dates=_unique_matches(_DATE_PATTERN, text, max_items=8),
        keywords=_keywords_from_text(text),
        pinned=segment.overlap_chars_before == 0
        and _is_pinned_source_text(index=index, text=text),
        source_refs=segment.source_refs or _source_refs_for_segment(text, source_metadata),
        chunk_kind=segment.kind,
        heading_context=segment.heading_context,
        semantic_label=segment.semantic_label,
        overlap_chars_before=segment.overlap_chars_before,
        page_number=segment.page_number,
        start_page=segment.start_page,
        end_page=segment.end_page,
        quote_preview=_bounded_quote(text, 260),
        term_counts=term_counts,
        term_count=sum(term_counts.values()),
    )


def _source_refs_for_segment(text: str, source_metadata: dict[str, Any]) -> list[str]:
    if not source_metadata:
        return []
    documents = source_metadata.get("documents")
    if not isinstance(documents, list):
        return []
    matched_refs: list[str] = []
    for document in documents:
        if not isinstance(document, dict):
            continue
        source_ref = _document_source_ref(document)
        if not source_ref:
            continue
        filename = str(document.get("filename") or "").strip()
        attachment_id = str(document.get("attachment_id") or "").strip()
        source_id = str(document.get("source_id") or "").strip()
        if any(value and value in text for value in [filename, attachment_id, source_id]):
            matched_refs.append(source_ref)
    return matched_refs


def _source_index_for_refs(
    source_metadata: dict[str, Any],
    source_refs: list[str],
) -> dict[str, Any]:
    if not source_metadata:
        return {}
    documents = source_metadata.get("documents")
    if not isinstance(documents, list):
        return source_metadata
    unique_refs = {ref for ref in source_refs if ref}
    if not unique_refs:
        return source_metadata
    filtered_documents = [
        document
        for document in documents
        if isinstance(document, dict) and _document_source_ref(document) in unique_refs
    ]
    if not filtered_documents:
        return {}
    return {**source_metadata, "documents": filtered_documents}


def _source_document_titles(
    evidence_store: GeneralReportEvidenceStore,
    selected_cards: list[GeneralReportEvidenceCard] | None = None,
    *,
    max_items: int = 5,
) -> list[str]:
    documents = evidence_store.source_metadata.get("documents")
    if not isinstance(documents, list):
        return []
    selected_refs = {
        ref
        for card in selected_cards or []
        for ref in card.source_refs
        if ref
    }
    titles: list[str] = []
    for document in documents:
        if not isinstance(document, dict):
            continue
        if selected_refs and _document_source_ref(document) not in selected_refs:
            continue
        title = _document_display_title(document)
        if not title or title in titles:
            continue
        titles.append(title)
        if len(titles) >= max_items:
            break
    if titles or selected_refs:
        return titles
    for document in documents:
        if not isinstance(document, dict):
            continue
        title = _document_display_title(document)
        if not title or title in titles:
            continue
        titles.append(title)
        if len(titles) >= max_items:
            break
    return titles


def _document_display_title(document: dict[str, Any]) -> str:
    return str(
        document.get("title")
        or document.get("source_title")
        or document.get("filename")
        or document.get("attachment_id")
        or document.get("source_id")
        or ""
    ).strip()


def _document_source_ref(document: dict[str, Any]) -> str:
    return str(
        document.get("source_id")
        or document.get("attachment_id")
        or document.get("filename")
        or ""
    ).strip()


def _summary_from_text(
    text: str,
    *,
    heading_context: str | None = None,
    max_chars: int = 180,
) -> str:
    fragments = _salient_fragments_from_text(text, max_items=3)
    summary = fragments[0] if fragments else text.strip()
    if heading_context and heading_context not in summary:
        summary = f"{heading_context}: {summary}"
    return _truncate_text(summary.strip(), max_chars)


def _facts_from_text(text: str, *, max_items: int = 3) -> list[str]:
    return [
        _truncate_text(fragment, 140)
        for fragment in _salient_fragments_from_text(text, max_items=max_items)
    ]


def _salient_fragments_from_text(text: str, *, max_items: int) -> list[str]:
    fragments: list[tuple[int, int, str]] = []
    for index, raw_fragment in enumerate(_SENTENCE_SPLIT_PATTERN.split(text)):
        stripped = _clean_fragment_text(raw_fragment)
        if len(stripped) < 8:
            continue
        score = _fragment_salience_score(raw_fragment, stripped)
        fragments.append((score, -index, stripped))
    ranked = sorted(fragments, reverse=True)
    selected: list[str] = []
    for _score, _negative_index, fragment in ranked:
        if fragment in selected:
            continue
        selected.append(fragment)
        if len(selected) >= max_items:
            break
    return selected


def _clean_fragment_text(text: str) -> str:
    stripped = text.strip()
    stripped = _REPORT_BULLET_PATTERN.sub("", stripped).strip()
    stripped = _REPORT_HEADING_PATTERN.sub("", stripped).strip()
    return stripped


def _fragment_salience_score(raw_fragment: str, cleaned_fragment: str) -> int:
    score = 1
    if _REPORT_BULLET_PATTERN.match(raw_fragment):
        score += 2
    if _NUMBER_PATTERN.search(cleaned_fragment):
        score += 3
    if _DATE_PATTERN.search(cleaned_fragment):
        score += 2
    if _entities_from_text(cleaned_fragment, max_items=2):
        score += 1
    score += min(3, len(set(_source_terms(cleaned_fragment))) // 3)
    return score


def _atomic_facts_from_facts(facts: list[str]) -> list[dict[str, str]]:
    return [
        {
            "fact": fact,
            "type": _atomic_fact_type(fact),
        }
        for fact in facts
    ]


def _atomic_fact_type(fact: str) -> str:
    if _NUMBER_PATTERN.search(fact):
        return "number"
    if _DATE_PATTERN.search(fact):
        return "date"
    if _entities_from_text(fact, max_items=1):
        return "entity"
    return "claim"


def _card_search_text(text: str, *, facts: list[str]) -> str:
    return "\n".join([text, *facts])


def _term_counts_from_text(text: str) -> dict[str, int]:
    return dict(Counter(_source_terms(text)))


def _entities_from_text(text: str, *, max_items: int = 8) -> list[str]:
    entities: list[str] = []
    entity_pattern = r"[A-Z][A-Za-z0-9_-]{1,}|[가-힣]{2,}(?:청|서|과|계|팀|센터|위원회)"
    for raw in re.findall(entity_pattern, text):
        value = raw.strip()
        if value and value not in entities:
            entities.append(value)
        if len(entities) >= max_items:
            break
    return entities


def _keywords_from_text(text: str, *, max_items: int = 12) -> list[str]:
    keywords: list[str] = []
    for token in _source_terms(text):
        if token not in keywords:
            keywords.append(token)
        if len(keywords) >= max_items:
            break
    return keywords


def _unique_matches(pattern: re.Pattern[str], text: str, *, max_items: int) -> list[str]:
    values: list[str] = []
    for match in pattern.finditer(text):
        value = match.group(0).strip()
        if value and value not in values:
            values.append(value)
        if len(values) >= max_items:
            break
    return values


def _is_pinned_source_text(*, index: int, text: str) -> bool:
    stripped = text.lstrip()
    return (
        stripped.startswith("[작성 기준]")
        or stripped.startswith("[작성 지시사항]")
    )


def _corpus_map_candidate_cards(
    cards: tuple[GeneralReportEvidenceCard, ...],
) -> list[GeneralReportEvidenceCard]:
    pinned = [card for card in cards if card.pinned]
    rest = sorted(
        (card for card in cards if not card.pinned),
        key=lambda card: (_corpus_card_score(card), -int(card.evidence_id[1:])),
        reverse=True,
    )
    return rest or pinned


def _corpus_card_score(card: GeneralReportEvidenceCard) -> int:
    return (
        len(card.keywords) * 3
        + len(card.numbers) * 4
        + len(card.dates) * 3
        + len(card.entities) * 2
        + len(card.facts)
    )


def _corpus_map_payload(
    evidence_store: GeneralReportEvidenceStore,
    summaries: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = {
        "selection_policy": "corpus_map",
        "source_id": evidence_store.source_id,
        "source_text_chars": evidence_store.source_text_chars,
        "evidence_count": len(evidence_store.cards),
        "included_evidence_count": len(summaries),
        "chunking_strategy": evidence_store.chunking.get("strategy", ""),
        "retrieval_index": _retrieval_index_prompt_metadata(evidence_store.retrieval_index),
        "planner_note": (
            "전체 원문 대신 쓰는 근거 지도입니다. evidence_summaries에 포함된 "
            "본문 근거를 중심으로 개요를 작성합니다."
        ),
        "evidence_summaries": summaries,
    }
    guidance = [
        _corpus_guidance_payload(card)
        for card in evidence_store.cards
        if card.pinned
    ][:2]
    if guidance:
        payload["generation_guidance"] = guidance
    return payload


def _corpus_guidance_payload(card: GeneralReportEvidenceCard) -> dict[str, Any]:
    payload = {
        "evidence_id": card.evidence_id,
        "excerpt": card.quote_preview,
    }
    structure = _structure_payload_for_card(card)
    if structure:
        payload["structure"] = structure
    return payload


def _route_evidence_cards(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    query_text: str,
    query_terms: dict[str, int],
    retrieval_index: dict[str, Any],
    max_chars: int,
    options: GeneralReportRetrievalOptions,
    embedding_provider: GeneralReportEmbeddingProvider | None = None,
    embedding_model: str | None = None,
    rerank_provider: GeneralReportRerankProvider | None = None,
    rerank_model: str | None = None,
) -> list[GeneralReportEvidenceCard]:
    bm25_hits = _bm25_search(
        cards,
        query_terms=query_terms,
        retrieval_index=retrieval_index,
        top_k=options.bm25_top_k,
    )
    vector_hits = _embedding_search(
        cards,
        query_text=query_text,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        top_k=options.vector_top_k,
        require_embeddings=options.require_embeddings,
    )
    candidate_scores = _merge_retrieval_hits(
        bm25_hits=bm25_hits,
        vector_hits=vector_hits,
        cards=cards,
        query_terms=query_terms,
    )
    if options.include_adjacent_chunks:
        candidate_scores = _with_adjacent_chunk_scores(cards, candidate_scores)
    candidate_scores = _with_external_rerank_scores(
        candidate_scores,
        query_text=query_text,
        rerank_provider=rerank_provider,
        rerank_model=rerank_model,
        top_k=options.external_rerank_top_k,
        require_reranker=options.require_reranker,
    )
    reranked = sorted(
        candidate_scores.values(),
        key=lambda item: (item.rerank_score, item.card.pinned, -_card_index(item.card)),
        reverse=True,
    )
    if not reranked and cards:
        reranked = [
            _RetrievalCandidate(
                card=cards[0],
                bm25_score=0.0,
                dense_score=0.0,
                lexical_score=0.0,
                quality_score=_card_quality_score(cards[0]),
                rerank_score=0.01,
            )
        ]
    relevant = _filter_relevant_candidates(
        reranked,
        min_relevance_score=options.min_relevance_score,
        query_terms=query_terms,
    )
    selected = _mmr_select_candidates(
        relevant or reranked[:1],
        top_k=options.rerank_top_k,
        diversity=options.diversity,
    )
    return _compress_cards_to_budget(
        selected,
        max_chars=max_chars,
        max_chunks=options.max_pack_chunks,
    )


def _filter_relevant_candidates(
    candidates: list[_RetrievalCandidate],
    *,
    min_relevance_score: float,
    query_terms: dict[str, int],
) -> list[_RetrievalCandidate]:
    if not candidates:
        return []
    top_score = max(candidate.rerank_score for candidate in candidates)
    relative_floor = top_score * 0.18 if top_score > 0 else 0.0
    score_floor = min_relevance_score if top_score >= min_relevance_score else 0.0
    floor = max(score_floor, relative_floor)
    filtered = [
        candidate
        for candidate in candidates
        if candidate.rerank_score >= floor
        and (
            candidate.bm25_score > 0
            or candidate.dense_score > 0
            or candidate.lexical_score > 0
            or candidate.card.pinned
        )
    ]
    primary_anchored = [
        candidate
        for candidate in filtered
        if candidate.card.pinned
        or _candidate_has_primary_query_anchor(candidate.card, query_terms)
    ]
    has_primary_content_anchor = any(
        not candidate.card.pinned for candidate in primary_anchored
    )
    if has_primary_content_anchor:
        return primary_anchored
    anchored = [
        candidate
        for candidate in filtered
        if candidate.card.pinned
        or candidate.lexical_score >= 0.5
        or candidate.bm25_score >= 0.45
    ]
    has_content_anchor = any(not candidate.card.pinned for candidate in anchored)
    return anchored if has_content_anchor else filtered


def _candidate_has_primary_query_anchor(
    card: GeneralReportEvidenceCard,
    query_terms: dict[str, int],
) -> bool:
    primary_terms = [
        term
        for term, weight in query_terms.items()
        if weight >= 5 and len(term) >= 2
    ]
    if not primary_terms:
        return False
    text = " ".join(
        [
            card.heading_context or "",
            card.text,
            card.summary,
            " ".join(card.keywords),
        ]
    ).lower()
    compact = re.sub(r"\s+", "", text)
    matched_terms = [
        term
        for term in primary_terms
        if term in card.term_counts or term in text or re.sub(r"\s+", "", term) in compact
    ]
    return any(len(term) >= 3 for term in matched_terms) or len(matched_terms) >= 2


def _section_query_terms(
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
) -> dict[str, int]:
    weighted_texts = [
        (outline.title, 2),
        (section_plan.heading, 4),
        (section_plan.objective, 3),
        (section_plan.evidence_summary, 3),
    ]
    retrieval_queries = getattr(section_plan, "retrieval_queries", [])
    must_cover = getattr(section_plan, "must_cover", [])
    weighted_texts.extend((str(value), 4) for value in retrieval_queries)
    weighted_texts.extend((str(value), 5) for value in must_cover)
    terms: dict[str, int] = {}
    for text, weight in weighted_texts:
        for token in _source_terms(text):
            terms[token] = max(terms.get(token, 0), weight)
    return terms


def _section_query_text(
    outline: GeneralReportOutline,
    section_plan: GeneralReportOutlineSectionPlan,
) -> str:
    values = [
        outline.title,
        section_plan.heading,
        section_plan.objective,
        section_plan.evidence_summary,
        *getattr(section_plan, "retrieval_queries", []),
        *getattr(section_plan, "must_cover", []),
    ]
    return "\n".join(str(value).strip() for value in values if str(value).strip())


def _bm25_search(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    query_terms: dict[str, int],
    retrieval_index: dict[str, Any],
    top_k: int,
) -> list[tuple[GeneralReportEvidenceCard, float]]:
    bm25 = retrieval_index.get("bm25") if isinstance(retrieval_index.get("bm25"), dict) else {}
    document_frequency = bm25.get("document_frequency") or {}
    document_count = int(bm25.get("document_count") or len(cards))
    avgdl = float(bm25.get("avg_term_count") or 1.0)
    if not query_terms or not cards:
        return []
    k1 = 1.5
    b = 0.75
    scores: list[tuple[GeneralReportEvidenceCard, float]] = []
    for card in cards:
        score = 0.0
        doc_len = max(card.term_count, 1)
        for term, weight in query_terms.items():
            tf = card.term_counts.get(term, 0)
            if tf <= 0:
                continue
            df = int(document_frequency.get(term) or 0)
            idf = math.log(1 + ((document_count - df + 0.5) / (df + 0.5)))
            numerator = tf * (k1 + 1)
            denominator = tf + k1 * (1 - b + b * (doc_len / max(avgdl, 1e-9)))
            score += float(weight) * idf * (numerator / denominator)
        if score > 0:
            scores.append((card, score))
    return sorted(scores, key=_retrieval_hit_sort_key, reverse=True)[:top_k]


def _embedding_search(
    cards: tuple[GeneralReportEvidenceCard, ...],
    *,
    query_text: str,
    embedding_provider: GeneralReportEmbeddingProvider | None,
    embedding_model: str | None,
    top_k: int,
    require_embeddings: bool,
) -> list[tuple[GeneralReportEvidenceCard, float]]:
    embedded_cards = [card for card in cards if card.embedding]
    if not embedded_cards or top_k <= 0:
        if require_embeddings:
            raise ValueError("일반보고 evidence pack 생성을 위한 card 임베딩이 준비되지 않았어요.")
        return []
    if embedding_provider is None:
        if require_embeddings:
            raise ValueError("일반보고 evidence pack 검색어 임베딩 provider가 없어요.")
        return []
    query_embeddings = embedding_provider.embed_texts(
        [query_text],
        model=embedding_model or DEFAULT_EMBEDDING_MODEL,
    )
    if len(query_embeddings) != 1:
        raise ValueError("일반보고 evidence pack 검색어 임베딩 응답 개수가 맞지 않아요.")
    query_embedding = _normalized_vector(query_embeddings[0])
    scored: list[tuple[GeneralReportEvidenceCard, float]] = []
    for card in embedded_cards:
        if len(card.embedding) != len(query_embedding):
            raise ValueError("일반보고 evidence card 임베딩 차원이 검색어와 맞지 않아요.")
        score = _cosine(query_embedding, card.embedding)
        scored.append((card, score))
    return sorted(scored, key=_retrieval_hit_sort_key, reverse=True)[:top_k]


def _retrieval_hit_sort_key(
    item: tuple[GeneralReportEvidenceCard, float],
) -> tuple[float, bool, int]:
    card, score = item
    return (score, card.pinned, -_card_index(card))


def _merge_retrieval_hits(
    *,
    bm25_hits: list[tuple[GeneralReportEvidenceCard, float]],
    vector_hits: list[tuple[GeneralReportEvidenceCard, float]],
    cards: tuple[GeneralReportEvidenceCard, ...],
    query_terms: dict[str, int],
) -> dict[str, _RetrievalCandidate]:
    bm25_by_id = {card.evidence_id: score for card, score in bm25_hits}
    dense_by_id = {card.evidence_id: score for card, score in vector_hits}
    candidate_ids = set(bm25_by_id) | set(dense_by_id) | {
        card.evidence_id for card in cards if card.pinned
    }
    max_bm25 = max(bm25_by_id.values(), default=1.0)
    candidates: dict[str, _RetrievalCandidate] = {}
    for card in cards:
        if card.evidence_id not in candidate_ids:
            continue
        bm25_score = bm25_by_id.get(card.evidence_id, 0.0) / max(max_bm25, 1e-9)
        dense_score = dense_by_id.get(card.evidence_id, 0.0)
        lexical_score = min(1.0, _evidence_card_score(card, query_terms) / 12)
        quality_score = _card_quality_score(card)
        pinned_score = 0.12 if card.pinned else 0.0
        rerank_score = (
            dense_score * 0.42
            + bm25_score * 0.28
            + lexical_score * 0.14
            + quality_score * 0.10
            + pinned_score
        )
        candidates[card.evidence_id] = _RetrievalCandidate(
            card=card,
            bm25_score=bm25_score,
            dense_score=dense_score,
            lexical_score=lexical_score,
            quality_score=quality_score,
            rerank_score=rerank_score,
        )
    return candidates


def _with_adjacent_chunk_scores(
    cards: tuple[GeneralReportEvidenceCard, ...],
    candidates: dict[str, _RetrievalCandidate],
) -> dict[str, _RetrievalCandidate]:
    by_index = {_card_index(card): card for card in cards}
    enriched = dict(candidates)
    for candidate in list(candidates.values()):
        base_index = _card_index(candidate.card)
        for neighbor_index in (base_index - 1, base_index + 1):
            neighbor = by_index.get(neighbor_index)
            if neighbor is None or neighbor.evidence_id in enriched:
                continue
            if not _is_adjacent_context_compatible(candidate.card, neighbor):
                continue
            inherited_score = candidate.rerank_score * 0.62
            enriched[neighbor.evidence_id] = _RetrievalCandidate(
                card=neighbor,
                bm25_score=0.0,
                dense_score=0.0,
                lexical_score=0.0,
                quality_score=_card_quality_score(neighbor),
                rerank_score=inherited_score,
            )
    return enriched


def _with_external_rerank_scores(
    candidates: dict[str, _RetrievalCandidate],
    *,
    query_text: str,
    rerank_provider: GeneralReportRerankProvider | None,
    rerank_model: str | None,
    top_k: int,
    require_reranker: bool,
) -> dict[str, _RetrievalCandidate]:
    if rerank_provider is None:
        if require_reranker:
            raise ValueError("일반보고 evidence pack 재정렬 provider가 없어요.")
        return candidates
    if top_k <= 0 or not candidates:
        return candidates
    ranked = sorted(
        candidates.values(),
        key=lambda item: (item.rerank_score, item.card.pinned, -_card_index(item.card)),
        reverse=True,
    )
    target_candidates = ranked[:top_k]
    documents = [_reranker_document_for_card(candidate.card) for candidate in target_candidates]
    scores = rerank_provider.rerank_texts(
        query_text,
        documents,
        model=rerank_model or "",
    )
    if len(scores) != len(target_candidates):
        raise ValueError("일반보고 evidence pack 재정렬 응답 개수가 맞지 않아요.")
    normalized_scores = _normalized_rerank_scores(scores)
    enriched = dict(candidates)
    for candidate, external_score in zip(
        target_candidates,
        normalized_scores,
        strict=True,
    ):
        enriched[candidate.card.evidence_id] = replace(
            candidate,
            rerank_score=(candidate.rerank_score * 0.35) + (external_score * 0.65),
        )
    return enriched


def _reranker_document_for_card(card: GeneralReportEvidenceCard) -> str:
    parts = [
        card.heading_context or "",
        card.summary,
        card.quote_preview or card.text,
    ]
    return "\n".join(part for part in parts if part.strip())


def _normalized_rerank_scores(scores: list[float]) -> list[float]:
    if not scores:
        return []
    clamped = [min(max(float(score), 0.0), 1.0) for score in scores]
    min_score = min(clamped)
    max_score = max(clamped)
    if math.isclose(min_score, max_score):
        return clamped
    return [(score - min_score) / (max_score - min_score) for score in clamped]


def _is_adjacent_context_compatible(
    base: GeneralReportEvidenceCard,
    neighbor: GeneralReportEvidenceCard,
) -> bool:
    if neighbor.source_id != base.source_id:
        return False
    if base.source_refs and neighbor.source_refs and set(base.source_refs).isdisjoint(
        neighbor.source_refs
    ):
        return False
    if (
        _is_routing_heading_context(base.heading_context)
        and _is_routing_heading_context(neighbor.heading_context)
    ):
        return base.heading_context == neighbor.heading_context
    if base.semantic_label and neighbor.semantic_label:
        return base.semantic_label == neighbor.semantic_label
    if base.page_number is not None and neighbor.page_number is not None:
        return base.page_number == neighbor.page_number
    return False


def _is_routing_heading_context(value: str | None) -> bool:
    if not value:
        return False
    normalized = re.sub(r"\s+", "", value)
    return normalized not in {
        "작성기준",
        "작성지시사항",
        "작성지시",
        "참고자료",
        "참고파일",
        "분량목표",
    }


def _mmr_select_candidates(
    candidates: list[_RetrievalCandidate],
    *,
    top_k: int,
    diversity: float,
) -> list[_RetrievalCandidate]:
    selected: list[_RetrievalCandidate] = []
    remaining = list(candidates)
    while remaining and len(selected) < top_k:
        best_index = 0
        best_score = float("-inf")
        for index, candidate in enumerate(remaining):
            novelty_penalty = 0.0
            if selected:
                novelty_penalty = max(
                    _card_similarity(candidate.card, chosen.card) for chosen in selected
                )
            mmr_score = candidate.rerank_score * (1 - diversity) - novelty_penalty * diversity
            if mmr_score > best_score:
                best_score = mmr_score
                best_index = index
        selected.append(remaining.pop(best_index))
    return selected


def _compress_cards_to_budget(
    candidates: list[_RetrievalCandidate],
    *,
    max_chars: int,
    max_chunks: int,
) -> list[GeneralReportEvidenceCard]:
    selected: list[GeneralReportEvidenceCard] = []
    selected_chars = 0
    for candidate in candidates:
        if len(selected) >= max_chunks:
            break
        card = candidate.card
        if card in selected:
            continue
        projected = selected_chars + min(len(card.text), max_chars - selected_chars)
        if selected and projected > max_chars:
            continue
        selected.append(card)
        selected_chars = projected
        if selected_chars >= max_chars:
            break
    if not selected and candidates:
        selected.append(candidates[0].card)
    return selected


def _source_terms(text: str) -> list[str]:
    terms: list[str] = []
    accepted_tokens: list[str] = []
    for raw_token in _SOURCE_TOKEN_PATTERN.findall(text.lower()):
        token = raw_token.strip()
        if token in _SECTION_SOURCE_STOPWORDS:
            continue
        terms.append(token)
        accepted_tokens.append(token)
    compact = re.sub(r"\s+", "", text.lower())
    if (
        accepted_tokens
        and 2 <= len(compact) <= 16
        and compact not in _SECTION_SOURCE_STOPWORDS
    ):
        terms.append(compact)
    return terms


def _evidence_card_score(
    card: GeneralReportEvidenceCard,
    query_terms: dict[str, int],
) -> int:
    search_parts = [
        card.text,
        card.summary,
        " ".join(card.facts),
        " ".join(card.entities),
        " ".join(card.numbers),
        " ".join(card.dates),
        " ".join(card.keywords),
    ]
    lowered = " ".join(search_parts).lower()
    compact = re.sub(r"\s+", "", lowered)
    score = 0
    for term, weight in query_terms.items():
        if term in lowered:
            score += weight
            continue
        compact_term = re.sub(r"\s+", "", term)
        if compact_term and compact_term in compact:
            score += weight
    return score


def _card_index(card: GeneralReportEvidenceCard) -> int:
    match = re.search(r"(\d+)$", card.evidence_id)
    return int(match.group(1)) if match else 0


def _card_quality_score(card: GeneralReportEvidenceCard) -> float:
    score = 0.0
    score += min(0.25, len(card.numbers) * 0.04)
    score += min(0.20, len(card.dates) * 0.04)
    score += min(0.20, len(card.entities) * 0.03)
    score += min(0.20, len(card.atomic_facts) * 0.05)
    if card.chunk_kind in {"table_row", "mixed_table"}:
        score += 0.08
    if card.heading_context:
        score += 0.04
    return min(1.0, score)


def _card_similarity(
    left: GeneralReportEvidenceCard,
    right: GeneralReportEvidenceCard,
) -> float:
    if left.embedding and right.embedding and len(left.embedding) == len(right.embedding):
        return max(0.0, _cosine(left.embedding, right.embedding))
    left_terms = set(left.term_counts)
    right_terms = set(right.term_counts)
    if not left_terms or not right_terms:
        return 0.0
    return len(left_terms & right_terms) / len(left_terms | right_terms)


def _normalized_vector(values: list[float] | tuple[float, ...]) -> tuple[float, ...]:
    if not values:
        raise ValueError("일반보고 임베딩 벡터가 비어 있어요.")
    vector = tuple(float(value) for value in values)
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        raise ValueError("일반보고 임베딩 벡터 크기가 0이에요.")
    return tuple(value / norm for value in vector)


def _cosine(
    left: list[float] | tuple[float, ...],
    right: list[float] | tuple[float, ...],
) -> float:
    if len(left) != len(right):
        raise ValueError("일반보고 임베딩 벡터 차원이 서로 달라요.")
    return sum(float(a) * float(b) for a, b in zip(left, right, strict=True))


def _bounded_quote(text: str, remaining_chars: int) -> str:
    if remaining_chars <= 0:
        return ""
    if len(text) <= remaining_chars:
        return text
    if remaining_chars < 160:
        return ""
    return text[:remaining_chars].rstrip()


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip()


def _json_char_count(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False))
