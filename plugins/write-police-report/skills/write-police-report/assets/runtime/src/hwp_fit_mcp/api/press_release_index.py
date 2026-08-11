"""Press-release reference embedding index management."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from hwp_fit_mcp.api.document_index import (
    delete_stale_press_release_reference_embeddings,
    list_press_release_reference_embeddings,
    upsert_press_release_reference_embeddings,
)
from hwp_fit_mcp.generation.press_release import (
    _load_structure_catalog,
    _reference_search_text,
    _resolve_structure_sample_path,
    press_release_reference_content_hash,
)


class PressReleaseIndexError(RuntimeError):
    """Raised when the press-release reference index cannot be prepared."""


def press_release_reference_index_status(
    *,
    db_path: Path,
    embedding_model: str,
) -> dict[str, Any]:
    candidates = _reference_index_candidates()
    existing = {
        str(row.get("sample_id") or ""): row
        for row in list_press_release_reference_embeddings(db_path, embedding_model=embedding_model)
    }
    candidate_ids = {candidate["sample_id"] for candidate in candidates}
    matching = [
        candidate
        for candidate in candidates
        if _embedding_row_matches(candidate, existing.get(candidate["sample_id"]))
    ]
    extra_count = len([sample_id for sample_id in existing if sample_id not in candidate_ids])
    stale_count = max(0, len(candidates) - len(matching)) + extra_count
    status = "ready" if candidates and stale_count == 0 else "stale" if matching else "missing"
    indexed_at_values = [
        str(existing[candidate["sample_id"]].get("indexed_at") or "")
        for candidate in matching
        if candidate["sample_id"] in existing
    ]
    dims = [
        int(existing[candidate["sample_id"]].get("embedding_dim") or 0)
        for candidate in matching
        if candidate["sample_id"] in existing
    ]
    return {
        "status": status,
        "embedding_model": embedding_model,
        "embedding_dim": dims[0] if dims else 0,
        "indexed_count": len(matching),
        "source_count": len(candidates),
        "stale_count": stale_count,
        "last_indexed_at": max(indexed_at_values) if indexed_at_values else "",
    }


def ensure_press_release_reference_embedding_index(
    *,
    db_path: Path,
    embedding_provider: Any,
    embedding_model: str,
    batch_size: int = 16,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    candidates = _reference_index_candidates()
    if not candidates:
        raise PressReleaseIndexError("보도자료 참고자료 catalog가 비어 있어 추천 색인을 만들 수 없어요.")
    existing = {
        str(row.get("sample_id") or ""): row
        for row in list_press_release_reference_embeddings(db_path, embedding_model=embedding_model)
    }
    missing_or_changed = [
        candidate
        for candidate in candidates
        if not _embedding_row_matches(candidate, existing.get(candidate["sample_id"]))
    ]
    completed_count = 0
    target_count = len(missing_or_changed)
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "embedding",
                "message": "보도자료 참고자료 중 갱신이 필요한 항목을 확인했어요.",
                "source_count": len(candidates),
                "target_count": target_count,
                "completed_count": completed_count,
                "removed_count": 0,
                "percent": 100 if target_count == 0 else 0,
                "embedding_model": embedding_model,
            }
        )
    if missing_or_changed:
        expected_dim = 0
        resolved_batch_size = max(1, int(batch_size or 16))
        for start in range(0, len(missing_or_changed), resolved_batch_size):
            batch = missing_or_changed[start : start + resolved_batch_size]
            embeddings = embedding_provider.embed_texts(
                [candidate["search_text"] for candidate in batch],
                model=embedding_model,
            )
            if len(embeddings) != len(batch):
                raise PressReleaseIndexError("보도자료 참고자료 임베딩 응답 개수가 맞지 않아요.")
            first_dim = len(embeddings[0]) if embeddings else 0
            if first_dim <= 0:
                raise PressReleaseIndexError("보도자료 참고자료 임베딩 벡터가 비어 있어요.")
            if expected_dim and first_dim != expected_dim:
                raise PressReleaseIndexError("보도자료 참고자료 임베딩 벡터 차원이 서로 달라요.")
            expected_dim = first_dim
            for embedding in embeddings:
                if len(embedding) != expected_dim:
                    raise PressReleaseIndexError("보도자료 참고자료 임베딩 벡터 차원이 서로 달라요.")
            upsert_press_release_reference_embeddings(
                db_path,
                [
                    {
                        "sample_id": candidate["sample_id"],
                        "embedding_model": embedding_model,
                        "content_hash": candidate["content_hash"],
                        "source_updated_at": candidate["source_updated_at"],
                        "embedding": embedding,
                    }
                    for candidate, embedding in zip(batch, embeddings, strict=True)
                ],
            )
            completed_count += len(batch)
            if progress_callback is not None:
                progress_callback(
                    {
                        "stage": "embedding",
                        "message": "보도자료 참고자료 임베딩을 저장하고 있어요.",
                        "source_count": len(candidates),
                        "target_count": target_count,
                        "completed_count": completed_count,
                        "removed_count": 0,
                        "percent": _progress_percent(completed_count, target_count),
                        "embedding_model": embedding_model,
                    }
                )
    removed_count = delete_stale_press_release_reference_embeddings(
        db_path,
        embedding_model=embedding_model,
        valid_content_hashes={
            candidate["sample_id"]: candidate["content_hash"]
            for candidate in candidates
        },
    )
    status = press_release_reference_index_status(
        db_path=db_path,
        embedding_model=embedding_model,
    )
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "completed",
                "message": "보도자료 참고자료 추천 색인을 확인했어요.",
                "source_count": len(candidates),
                "target_count": target_count,
                "completed_count": completed_count,
                "removed_count": removed_count,
                "percent": 100,
                "embedding_model": embedding_model,
            }
        )
    return {
        **status,
        "embedded_count": len(missing_or_changed),
        "removed_count": removed_count,
    }


def _progress_percent(completed_count: int, target_count: int) -> int:
    if target_count <= 0:
        return 100
    return min(100, max(0, round((completed_count / target_count) * 100)))


def _reference_index_candidates() -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    for item in _load_structure_catalog():
        if not _resolve_structure_sample_path(item).exists():
            continue
        sample_id = str(item.sample_id or "")
        if not sample_id:
            continue
        search_text = _reference_search_text(item)
        candidates.append(
            {
                "sample_id": sample_id,
                "search_text": search_text,
                "content_hash": press_release_reference_content_hash(item),
                "source_updated_at": _source_updated_at(item),
            }
        )
    return candidates


def _embedding_row_matches(candidate: dict[str, str], row: dict[str, Any] | None) -> bool:
    if row is None:
        return False
    embedding = row.get("embedding") or []
    return (
        bool(embedding)
        and int(row.get("embedding_dim") or 0) == len(embedding)
        and str(row.get("content_hash") or "") == candidate["content_hash"]
    )


def _source_updated_at(item: Any) -> str:
    raw = getattr(item, "updated_at", "") or ""
    return str(raw)
