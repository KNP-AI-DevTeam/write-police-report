"""Vector RAG index and retrieval for major-work blocks."""

from __future__ import annotations

import re
import math
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from hwp_fit_mcp.api.document_index import (
    delete_stale_major_work_block_embeddings,
    list_major_work_block_embeddings,
    upsert_major_work_block_embeddings,
)
from hwp_fit_mcp.generation.llm_provider import DEFAULT_EMBEDDING_MODEL

MIN_MAJOR_WORK_EMBEDDING_DIM = 128
MAJOR_WORK_HYBRID_RANKER_ALGORITHM = "major_work_reference_hybrid_v1"


class MajorWorkRagError(RuntimeError):
    """Raised when major-work RAG cannot complete without fallback."""


def ensure_major_work_rag_index(
    *,
    db_path: Path,
    blocks: list[Any],
    embedding_provider: Any,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    user_id: str | None = None,
    tenant_id: str | None = None,
    include_shared: bool = False,
    prune_stale: bool = True,
    batch_size: int = 16,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    if not blocks:
        raise MajorWorkRagError("저장된 주요업무 업무블록이 없어 RAG 인덱스를 만들 수 없어요.")
    existing = {
        str(row.get("block_id") or ""): row
        for row in list_major_work_block_embeddings(
            db_path,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=include_shared,
        )
    }
    candidates = [_row_from_block(block, embedding_model) for block in blocks]
    candidate_ids = {row["block_id"] for row in candidates}
    expected_dim = next(
        (
            len(row.get("embedding") or [])
            for row in existing.values()
            if len(row.get("embedding") or []) >= MIN_MAJOR_WORK_EMBEDDING_DIM
        ),
        0,
    )
    existing = {
        block_id: row
        for block_id, row in existing.items()
        if block_id in candidate_ids
        and (
            len(row.get("embedding") or []) == expected_dim
            if expected_dim
            else len(row.get("embedding") or []) >= MIN_MAJOR_WORK_EMBEDDING_DIM
        )
    }
    missing_or_changed = [
        row
        for row in candidates
        if _needs_embedding(row, existing.get(row["block_id"]), expected_dim=expected_dim)
    ]
    completed_count = 0
    target_count = len(missing_or_changed)
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "embedding",
                "message": "주요업무 자료 중 갱신이 필요한 항목을 확인했어요.",
                "source_count": len(candidates),
                "target_count": target_count,
                "completed_count": completed_count,
                "removed_count": 0,
                "percent": 100 if target_count == 0 else 0,
                "embedding_model": embedding_model,
            }
        )
    if missing_or_changed:
        first_dim = expected_dim
        resolved_batch_size = max(1, int(batch_size or 16))
        for start in range(0, len(missing_or_changed), resolved_batch_size):
            batch = missing_or_changed[start : start + resolved_batch_size]
            embeddings = embedding_provider.embed_texts(
                [row["body_text"] for row in batch],
                model=embedding_model,
            )
            if len(embeddings) != len(batch):
                raise MajorWorkRagError("임베딩 응답 개수가 업무블록 개수와 맞지 않아요.")
            batch_dim = len(embeddings[0]) if embeddings else 0
            if batch_dim <= 0:
                raise MajorWorkRagError("임베딩 벡터가 비어 있어 RAG 인덱스를 만들 수 없어요.")
            if first_dim and batch_dim != first_dim:
                raise MajorWorkRagError("임베딩 벡터 차원이 서로 달라 RAG 인덱스를 만들 수 없어요.")
            first_dim = batch_dim
            expected_dim = batch_dim
            for embedding in embeddings:
                if len(embedding) < MIN_MAJOR_WORK_EMBEDDING_DIM:
                    raise MajorWorkRagError(
                        f"임베딩 벡터 차원({len(embedding)})이 너무 작아 주요업무 RAG 인덱스로 사용할 수 없어요."
                    )
                if len(embedding) != first_dim:
                    raise MajorWorkRagError("임베딩 벡터 차원이 서로 달라 RAG 인덱스를 만들 수 없어요.")
            upsert_major_work_block_embeddings(
                db_path,
                [
                    {**row, "embedding": embedding}
                    for row, embedding in zip(batch, embeddings, strict=True)
                ],
            )
            completed_count += len(batch)
            if progress_callback is not None:
                progress_callback(
                    {
                        "stage": "embedding",
                        "message": "주요업무 추천 색인을 저장하고 있어요.",
                        "source_count": len(candidates),
                        "target_count": target_count,
                        "completed_count": completed_count,
                        "removed_count": 0,
                        "percent": _progress_percent(completed_count, target_count),
                        "embedding_model": embedding_model,
                    }
                )
    if prune_stale and expected_dim:
        delete_stale_major_work_block_embeddings(
            db_path,
            embedding_model=embedding_model,
            valid_block_ids=candidate_ids,
            embedding_dim=expected_dim,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=include_shared,
        )
    indexed = [
        row
        for row in list_major_work_block_embeddings(
            db_path,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=include_shared,
        )
        if str(row.get("block_id") or "") in candidate_ids
        and len(row.get("embedding") or []) == expected_dim
    ]
    if not indexed:
        raise MajorWorkRagError("주요업무 RAG 인덱스가 비어 있어 검색할 수 없어요.")
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "completed",
                "message": "주요업무 추천 색인을 확인했어요.",
                "source_count": len(candidates),
                "target_count": target_count,
                "completed_count": completed_count,
                "removed_count": 0,
                "percent": 100,
                "embedding_model": embedding_model,
            }
        )
    return indexed


def _progress_percent(completed_count: int, target_count: int) -> int:
    if target_count <= 0:
        return 100
    return min(100, max(0, round((completed_count / target_count) * 100)))


def ready_major_work_rag_index(
    *,
    db_path: Path,
    blocks: list[Any],
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    user_id: str | None = None,
    tenant_id: str | None = None,
    include_shared: bool = False,
) -> dict[str, Any]:
    candidates = [_row_from_block(block, embedding_model) for block in blocks]
    candidate_by_id = {row["block_id"]: row for row in candidates}
    existing_rows = [
        row
        for row in list_major_work_block_embeddings(
            db_path,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=include_shared,
        )
        if str(row.get("block_id") or "") in candidate_by_id
    ]
    ready_rows: list[dict[str, Any]] = []
    stale_block_ids: set[str] = set(candidate_by_id)
    for row in existing_rows:
        block_id = str(row.get("block_id") or "")
        embedding = row.get("embedding") or []
        if not embedding or _needs_embedding(
            candidate_by_id[block_id],
            row,
            expected_dim=len(embedding),
        ):
            continue
        ready_rows.append(row)
        stale_block_ids.discard(block_id)
    status = "ready" if ready_rows and not stale_block_ids else "stale" if ready_rows else "missing"
    return {
        "indexed_rows": ready_rows,
        "status": status,
        "stale_block_ids": sorted(stale_block_ids),
        "candidate_count": len(candidate_by_id),
    }


def select_major_work_reference_blocks(
    *,
    db_path: Path,
    query_text: str,
    blocks: list[Any],
    embedding_provider: Any,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    work_type: str = "",
    department: str = "",
    team: str = "",
    user_id: str | None = None,
    tenant_id: str | None = None,
    include_shared: bool = False,
    allow_inline_index: bool = True,
    limit: int = 3,
    preferred_layout: str = "",
) -> list[dict[str, Any]]:
    indexed = ready_major_work_rag_index(
        db_path=db_path,
        blocks=blocks,
        embedding_model=embedding_model,
        user_id=user_id,
        tenant_id=tenant_id,
        include_shared=include_shared,
    )["indexed_rows"]
    if not indexed and allow_inline_index:
        indexed = ensure_major_work_rag_index(
            db_path=db_path,
            blocks=blocks,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=include_shared,
        )
    if not indexed:
        raise MajorWorkRagError("주요업무 RAG 인덱스가 아직 준비되지 않았어요.")
    query = query_text.strip()
    if not query:
        raise MajorWorkRagError("RAG 검색어가 비어 있어 유사 업무를 찾을 수 없어요.")
    query_embedding = embedding_provider.embed_texts([query], model=embedding_model)[0]
    if not query_embedding:
        raise MajorWorkRagError("검색어 임베딩이 비어 있어 유사 업무를 찾을 수 없어요.")
    query_tokens = _tokens(query)
    document_texts = [_major_work_search_text(row) for row in indexed]
    bm25_scores = _bm25_query_scores(_token_list(query), [_token_list(text) for text in document_texts])
    recency_scores = _relative_recency_scores(indexed)
    scored: list[tuple[float, dict[str, Any]]] = []
    for row, document_text, bm25_score, recency_score in zip(
        indexed, document_texts, bm25_scores, recency_scores, strict=True
    ):
        embedding = row.get("embedding") or []
        if len(embedding) < MIN_MAJOR_WORK_EMBEDDING_DIM:
            raise MajorWorkRagError(
                f"저장된 업무블록 임베딩 차원({len(embedding)})이 너무 작아 RAG 검색을 중단했어요."
            )
        if len(embedding) != len(query_embedding):
            raise MajorWorkRagError("저장된 업무블록 임베딩 차원이 검색어와 맞지 않아요.")
        dense_score = _cosine(query_embedding, embedding)
        lexical_score = _token_overlap_score(query, document_text)
        keyword_score = _keyword_overlap_score(query_tokens, set(row.get("keywords") or []))
        context_score = _context_score(
            row,
            work_type=work_type,
            department=department,
            team=team,
            user_id=user_id,
        )
        structure_score = _structure_score(row, preferred_layout=preferred_layout)
        rerank_score = (
            dense_score * 0.40
            + bm25_score * 0.18
            + lexical_score * 0.08
            + keyword_score * 0.07
            + context_score * 0.05
            + structure_score * 0.07
            + recency_score * 0.15
        )
        result = dict(row)
        result["similarity"] = dense_score
        result["dense_score"] = dense_score
        result["bm25_score"] = bm25_score
        result["lexical_score"] = lexical_score
        result["keyword_score"] = keyword_score
        result["context_score"] = context_score
        result["structure_score"] = structure_score
        result["recency_score"] = recency_score
        result["score"] = rerank_score
        result["search_method"] = "벡터 RAG + BM25 하이브리드"
        result["ranker_algorithm"] = MAJOR_WORK_HYBRID_RANKER_ALGORITHM
        scored.append((rerank_score, result))
    scored.sort(key=lambda item: (item[0], item[1].get("updated_at") or "", item[1].get("title") or ""), reverse=True)
    if not scored:
        raise MajorWorkRagError("RAG 검색 결과가 없어 유사 업무를 찾을 수 없어요.")
    return [row for _score, row in scored[:limit]]


def _row_from_block(block: Any, embedding_model: str) -> dict[str, Any]:
    lines = [line.to_json() if hasattr(line, "to_json") else dict(line) for line in getattr(block, "lines", [])]
    structure = getattr(block, "structure", None) or {}
    body_text = _block_body_text(block, lines)
    return {
        "block_id": str(getattr(block, "block_id", "")),
        "embedding_model": embedding_model,
        "title": str(getattr(block, "title", "")),
        "work_type": str(getattr(block, "work_type", "")),
        "department": str(getattr(block, "department", "")),
        "team": str(getattr(block, "team", "")),
        "user_id": str(getattr(block, "user_id", "") or ""),
        "tenant_id": str(getattr(block, "tenant_id", "") or "local_tenant"),
        "basis_start_date": str(getattr(block, "basis_start_date", "") or ""),
        "basis_end_date": str(getattr(block, "basis_end_date", "") or ""),
        "source_scope": str(getattr(block, "source_scope", "") or ""),
        "source_label": str(getattr(block, "source_label", "")),
        "source_session_id": str(getattr(block, "source_session_id", "")),
        "source_path": str(getattr(block, "source_path", "")),
        "updated_at": str(getattr(block, "updated_at", "")),
        "body_text": body_text,
        "lines": lines,
        "structure": structure,
        "keywords": sorted(_tokens(body_text)),
    }


def _block_body_text(block: Any, lines: list[dict[str, Any]]) -> str:
    structure = getattr(block, "structure", None) or {}
    parts = [
        str(getattr(block, "department", "")),
        str(getattr(block, "team", "")),
        str(getattr(block, "work_type", "")),
        f"▸{getattr(block, 'title', '')}",
        _structure_search_text(structure),
    ]
    for line in lines:
        parts.append(" ".join([str(line.get("bullet") or ""), str(line.get("text") or "")]).strip())
    return "\n".join(part for part in parts if part.strip())


def _needs_embedding(row: dict[str, Any], existing: dict[str, Any] | None, *, expected_dim: int) -> bool:
    if existing is None:
        return True
    if not existing.get("embedding"):
        return True
    if len(existing.get("embedding") or []) != expected_dim:
        return True
    return any(
        str(existing.get(key) or "") != str(row.get(key) or "")
        for key in (
            "title",
            "work_type",
            "department",
            "team",
            "user_id",
            "basis_start_date",
            "basis_end_date",
            "source_scope",
            "updated_at",
            "body_text",
            "structure",
        )
    )


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in _token_list(text)
        if len(token) >= 2
    }


def _token_list(text: str) -> list[str]:
    return [match.group(0).lower() for match in re.finditer(r"[0-9A-Za-z가-힣]+", text or "")]


def _token_overlap_score(left: str, right: str) -> float:
    left_tokens = set(_token_list(left))
    right_tokens = set(_token_list(right))
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def _keyword_overlap_score(query_tokens: set[str], keywords: set[str]) -> float:
    if not query_tokens or not keywords:
        return 0.0
    return len(query_tokens & keywords) / len(query_tokens)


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
    return max(0.0, min(1.0, sum(float(a) * float(b) for a, b in zip(left, right, strict=True))))


def _major_work_search_text(row: dict[str, Any]) -> str:
    return " ".join(
        part
        for part in [
            str(row.get("title") or ""),
            str(row.get("work_type") or ""),
            str(row.get("department") or ""),
            str(row.get("team") or ""),
            str(row.get("body_text") or ""),
            _structure_search_text(row.get("structure") if isinstance(row.get("structure"), dict) else {}),
            " ".join(str(keyword) for keyword in row.get("keywords") or []),
        ]
        if part.strip()
    )


def _structure_search_text(structure: dict[str, Any]) -> str:
    if not structure:
        return ""
    parts = [
        f"layout {structure.get('primary_layout') or ''}",
        " ".join(str(item) for item in structure.get("traits") or []),
    ]
    for field in structure.get("field_sequence") or []:
        if isinstance(field, dict):
            parts.append(" ".join([str(field.get("role") or ""), str(field.get("label") or "")]).strip())
    for group in structure.get("groups") or []:
        if isinstance(group, dict):
            parts.append(str(group.get("heading") or ""))
    for table_group in structure.get("table_groups") or []:
        if isinstance(table_group, dict):
            parts.append(" ".join(str(item) for item in table_group.get("header_candidates") or []))
    return " ".join(part for part in parts if part.strip())


def _structure_score(row: dict[str, Any], *, preferred_layout: str) -> float:
    if not preferred_layout:
        return 0.0
    structure = row.get("structure") if isinstance(row.get("structure"), dict) else {}
    if not structure:
        return 0.0
    primary_layout = str(structure.get("primary_layout") or "")
    if primary_layout == preferred_layout:
        return 1.0
    traits = {str(item) for item in structure.get("traits") or []}
    if preferred_layout == "field_list" and "field_like" in traits:
        return 0.65
    if preferred_layout == "grouped_items" and "grouped" in traits:
        return 0.65
    if preferred_layout == "table_matrix" and "table_like" in traits:
        return 0.65
    return 0.0


def _context_score(
    row: dict[str, Any],
    *,
    work_type: str,
    department: str,
    team: str,
    user_id: str | None,
) -> float:
    score = 0.0
    weight = 0.0
    if work_type:
        weight += 0.35
        score += 0.35 if row.get("work_type") == work_type else 0.0
    if department:
        weight += 0.20
        score += 0.20 if row.get("department") == department else 0.0
    if team:
        weight += 0.25
        score += 0.25 if row.get("team") == team else 0.0
    if user_id:
        weight += 0.20
        score += 0.20 if row.get("user_id") == user_id else 0.0
    if weight <= 0:
        return 0.0
    return score / weight


def _relative_recency_scores(rows: list[dict[str, Any]]) -> list[float]:
    dates = [_row_date_ordinal(row) for row in rows]
    known_dates = [value for value in dates if value is not None]
    if not known_dates:
        return [0.0 for _row in rows]
    latest = max(known_dates)
    scores: list[float] = []
    for value in dates:
        if value is None:
            scores.append(0.0)
            continue
        days_old = max(0, latest - value)
        if days_old <= 0:
            scores.append(1.0)
        elif days_old <= 7:
            scores.append(0.85)
        elif days_old <= 14:
            scores.append(0.65)
        elif days_old <= 28:
            scores.append(0.40)
        else:
            scores.append(0.15)
    return scores


def _row_date_ordinal(row: dict[str, Any]) -> int | None:
    for key in ("basis_start_date", "updated_at"):
        value = str(row.get(key) or "")
        match = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
        if not match:
            continue
        try:
            return (
                int(match.group(1)) * 372
                + int(match.group(2)) * 31
                + int(match.group(3))
            )
        except ValueError:
            continue
    return None
