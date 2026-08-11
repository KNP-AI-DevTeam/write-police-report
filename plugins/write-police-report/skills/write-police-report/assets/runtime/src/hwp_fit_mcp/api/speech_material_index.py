"""Speech-material reference seed and embedding index management."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.document_index import (
    delete_stale_speech_material_reference_embeddings,
    delete_stale_speech_material_references,
    index_speech_material_references,
    list_speech_material_reference_embeddings,
    list_speech_material_reference_rows,
    upsert_speech_material_reference_embeddings,
)
from hwp_fit_mcp.generation.speech_material import (
    SPEECH_MATERIAL_CATALOG_PATH,
    SpeechMaterialReferenceItem,
    speech_material_reference_content_hash,
)


class SpeechMaterialIndexError(RuntimeError):
    """Raised when the speech-material reference index cannot be prepared."""


def speech_material_reference_index_status(
    *,
    db_path: Path,
    embedding_model: str,
    catalog_path: Path = SPEECH_MATERIAL_CATALOG_PATH,
) -> dict[str, Any]:
    candidates = _reference_index_candidates(catalog_path=catalog_path)
    existing_references = {
        str(row.get("sample_id") or ""): row
        for row in list_speech_material_reference_rows(db_path)
    }
    candidate_ids = {candidate["sample_id"] for candidate in candidates}
    matching_references = [
        candidate
        for candidate in candidates
        if _reference_row_matches(candidate, existing_references.get(candidate["sample_id"]))
    ]
    extra_reference_count = len(
        [sample_id for sample_id in existing_references if sample_id not in candidate_ids]
    )
    reference_stale_count = (
        max(0, len(candidates) - len(matching_references)) + extra_reference_count
    )

    existing_embeddings = {
        str(row.get("sample_id") or ""): row
        for row in list_speech_material_reference_embeddings(
            db_path,
            embedding_model=embedding_model,
        )
    }
    matching_embeddings = [
        candidate
        for candidate in candidates
        if _embedding_row_matches(candidate, existing_embeddings.get(candidate["sample_id"]))
    ]
    extra_embedding_count = len(
        [sample_id for sample_id in existing_embeddings if sample_id not in candidate_ids]
    )
    embedding_stale_count = (
        max(0, len(candidates) - len(matching_embeddings)) + extra_embedding_count
    )
    stale_count = reference_stale_count + embedding_stale_count
    indexed_at_values = [
        str(existing_embeddings[candidate["sample_id"]].get("indexed_at") or "")
        for candidate in matching_embeddings
        if candidate["sample_id"] in existing_embeddings
    ]
    dims = [
        int(existing_embeddings[candidate["sample_id"]].get("embedding_dim") or 0)
        for candidate in matching_embeddings
        if candidate["sample_id"] in existing_embeddings
    ]
    if candidates and stale_count == 0:
        status = "ready"
    elif matching_references or matching_embeddings:
        status = "stale"
    else:
        status = "missing"
    return {
        "status": status,
        "embedding_model": embedding_model,
        "embedding_dim": dims[0] if dims else 0,
        "indexed_count": len(matching_embeddings),
        "source_count": len(candidates),
        "stale_count": stale_count,
        "last_indexed_at": max(indexed_at_values) if indexed_at_values else "",
        "reference_indexed_count": len(matching_references),
        "reference_stale_count": reference_stale_count,
        "embedding_stale_count": embedding_stale_count,
    }


def ensure_speech_material_reference_embedding_index(
    *,
    db_path: Path,
    embedding_provider: Any,
    embedding_model: str,
    catalog_path: Path = SPEECH_MATERIAL_CATALOG_PATH,
    batch_size: int = 16,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    candidates = _reference_index_candidates(catalog_path=catalog_path)
    if not candidates:
        raise SpeechMaterialIndexError(
            "말씀자료 참고자료 catalog가 비어 있어 추천 색인을 만들 수 없어요."
        )

    if progress_callback is not None:
        progress_callback(
            {
                "stage": "reference_index",
                "message": "말씀자료 참고자료 목록을 DB에 반영하고 있어요.",
                "source_count": len(candidates),
                "target_count": len(candidates),
                "completed_count": 0,
                "removed_count": 0,
                "percent": 0,
                "embedding_model": embedding_model,
            }
        )
    reference_indexed_count = index_speech_material_references(db_path, catalog_path)
    reference_removed_count = delete_stale_speech_material_references(
        db_path,
        valid_sample_ids={candidate["sample_id"] for candidate in candidates},
    )
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "reference_index",
                "message": "말씀자료 참고자료 목록을 확인했어요.",
                "source_count": len(candidates),
                "target_count": len(candidates),
                "completed_count": reference_indexed_count,
                "removed_count": reference_removed_count,
                "percent": 100,
                "embedding_model": embedding_model,
            }
        )

    existing_embeddings = {
        str(row.get("sample_id") or ""): row
        for row in list_speech_material_reference_embeddings(
            db_path,
            embedding_model=embedding_model,
        )
    }
    missing_or_changed = [
        candidate
        for candidate in candidates
        if not _embedding_row_matches(candidate, existing_embeddings.get(candidate["sample_id"]))
    ]
    completed_count = 0
    target_count = len(missing_or_changed)
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "embedding",
                "message": "말씀자료 참고자료 중 갱신이 필요한 항목을 확인했어요.",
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
                raise SpeechMaterialIndexError("말씀자료 참고자료 임베딩 응답 개수가 맞지 않아요.")
            first_dim = len(embeddings[0]) if embeddings else 0
            if first_dim <= 0:
                raise SpeechMaterialIndexError("말씀자료 참고자료 임베딩 벡터가 비어 있어요.")
            if expected_dim and first_dim != expected_dim:
                raise SpeechMaterialIndexError("말씀자료 참고자료 임베딩 벡터 차원이 서로 달라요.")
            expected_dim = first_dim
            for embedding in embeddings:
                if len(embedding) != expected_dim:
                    raise SpeechMaterialIndexError(
                        "말씀자료 참고자료 임베딩 벡터 차원이 서로 달라요."
                    )
            upsert_speech_material_reference_embeddings(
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
                        "message": "말씀자료 참고자료 임베딩을 저장하고 있어요.",
                        "source_count": len(candidates),
                        "target_count": target_count,
                        "completed_count": completed_count,
                        "removed_count": 0,
                        "percent": _progress_percent(completed_count, target_count),
                        "embedding_model": embedding_model,
                    }
                )
    removed_count = delete_stale_speech_material_reference_embeddings(
        db_path,
        embedding_model=embedding_model,
        valid_content_hashes={
            candidate["sample_id"]: candidate["content_hash"]
            for candidate in candidates
        },
    )
    status = speech_material_reference_index_status(
        db_path=db_path,
        embedding_model=embedding_model,
        catalog_path=catalog_path,
    )
    if progress_callback is not None:
        progress_callback(
            {
                "stage": "completed",
                "message": "말씀자료 참고자료 추천 색인을 확인했어요.",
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
        "reference_indexed_count": reference_indexed_count,
        "reference_removed_count": reference_removed_count,
    }


def _progress_percent(completed_count: int, target_count: int) -> int:
    if target_count <= 0:
        return 100
    return min(100, max(0, round((completed_count / target_count) * 100)))


def _reference_index_candidates(
    *,
    catalog_path: Path = SPEECH_MATERIAL_CATALOG_PATH,
) -> list[dict[str, Any]]:
    if not catalog_path.exists():
        return []
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    candidates: list[dict[str, Any]] = []
    for raw_item in payload.get("items") or []:
        item = SpeechMaterialReferenceItem.model_validate(raw_item)
        if not item.sample_id:
            continue
        search_text = _reference_search_text(item)
        candidates.append(
            {
                "sample_id": item.sample_id,
                "item": item,
                "search_text": search_text,
                "content_hash": speech_material_reference_content_hash(item),
                "source_updated_at": _source_updated_at(catalog_path),
                "source_path": str(catalog_path),
            }
        )
    return candidates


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


def _reference_row_matches(candidate: dict[str, Any], row: dict[str, Any] | None) -> bool:
    if row is None:
        return False
    item: SpeechMaterialReferenceItem = candidate["item"]
    return (
        str(row.get("sample_id") or "") == item.sample_id
        and str(row.get("title") or "") == item.title
        and str(row.get("source_name") or "") == item.source_name
        and str(row.get("speaker_title") or "") == item.speaker_title
        and str(row.get("event_type") or "") == item.event_type
        and str(row.get("audience_type") or "") == item.audience_type
        and str(row.get("reference_excerpt") or "") == item.reference_excerpt
        and list(row.get("keywords") or []) == list(item.keywords)
        and list(row.get("risk_flags") or []) == list(item.risk_flags)
        and int(row.get("quality_score") or 0) == int(item.quality_score or 0)
        and str(row.get("review_status") or "") == item.review_status
        and str(row.get("structure_path") or "") == item.structure_path
        and str(row.get("source_path") or "") == candidate["source_path"]
    )


def _embedding_row_matches(candidate: dict[str, Any], row: dict[str, Any] | None) -> bool:
    if row is None:
        return False
    embedding = row.get("embedding") or []
    return (
        bool(embedding)
        and int(row.get("embedding_dim") or 0) == len(embedding)
        and str(row.get("content_hash") or "") == candidate["content_hash"]
    )


def _source_updated_at(catalog_path: Path) -> str:
    try:
        return str(catalog_path.stat().st_mtime_ns)
    except OSError:
        return ""
