"""Raw HWPX ingestion helpers for major-work RAG."""

from __future__ import annotations

import argparse
import json
import os
import re
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.document_index import ModelProfile, document_index_path
from hwp_fit_mcp.api.major_work import (
    MajorWorkBlock,
    extract_major_work_blocks_from_hwpx,
)
from hwp_fit_mcp.api.major_work_rag import ensure_major_work_rag_index
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT
from hwp_fit_mcp.generation.llm_provider import DEFAULT_EMBEDDING_MODEL, LLMProvider
from hwp_fit_mcp.model_config import load_model_endpoint_config

DEFAULT_RAWDATA_DIR = Path("rawdata") / "주요업무"
RAWDATA_SHARED_USER_ID = ""
RAWDATA_LOCAL_USER_ID = "local_user"
RAWDATA_SHARED_SCOPE = "shared"
RAWDATA_USER_SCOPE = "user_history"


def collect_rawdata_major_work_blocks(
    *,
    rawdata_dir: Path | None = None,
    user_id: str = RAWDATA_LOCAL_USER_ID,
) -> list[MajorWorkBlock]:
    return _collect_rawdata_major_work_blocks(rawdata_dir=rawdata_dir, user_id=user_id, dedupe=True)


def _collect_rawdata_major_work_blocks(
    *,
    rawdata_dir: Path | None = None,
    user_id: str = RAWDATA_LOCAL_USER_ID,
    dedupe: bool = True,
) -> list[MajorWorkBlock]:
    root = _resolve_rawdata_dir(rawdata_dir)
    if not root.exists():
        return []
    blocks: list[MajorWorkBlock] = []
    for path in _iter_hwpx_files(root):
        is_user_history = _is_development_team_path(root, path)
        owner_user_id = user_id if is_user_history else RAWDATA_SHARED_USER_ID
        source_scope = RAWDATA_USER_SCOPE if is_user_history else RAWDATA_SHARED_SCOPE
        for block in extract_major_work_blocks_from_hwpx(path):
            storage_title = _storage_title(block.title)
            structure = dict(block.structure or {})
            if storage_title != block.title:
                structure.setdefault("original_title", block.title)
            blocks.append(
                replace(
                    block,
                    block_id=f"{source_scope}:{owner_user_id or 'shared'}:{block.block_id}",
                    title=storage_title,
                    user_id=owner_user_id,
                    source_scope=source_scope,
                    source_session_id="rawdata",
                    structure=structure,
                )
            )
    if not dedupe:
        return blocks
    return _dedupe_rawdata_blocks(blocks)


def summarize_rawdata_major_work(
    *,
    rawdata_dir: Path | None = None,
    user_id: str = RAWDATA_LOCAL_USER_ID,
) -> dict[str, Any]:
    root = _resolve_rawdata_dir(rawdata_dir)
    files = list(_iter_hwpx_files(root)) if root.exists() else []
    raw_blocks = _collect_rawdata_major_work_blocks(rawdata_dir=root, user_id=user_id, dedupe=False)
    blocks = _dedupe_rawdata_blocks(raw_blocks)
    by_file: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for path in files:
        key = str(path)
        by_file[key] = {
            "scope": RAWDATA_USER_SCOPE if _is_development_team_path(root, path) else RAWDATA_SHARED_SCOPE,
            "user_id": user_id if _is_development_team_path(root, path) else RAWDATA_SHARED_USER_ID,
            "block_count": 0,
            "raw_block_count": 0,
            "basis_start_date": "",
            "basis_end_date": "",
            "source_label": "",
        }
    for block in raw_blocks:
        item = by_file.setdefault(block.source_path, {"block_count": 0})
        item["raw_block_count"] = int(item.get("raw_block_count") or 0) + 1
        item["basis_start_date"] = item.get("basis_start_date") or block.basis_start_date
        item["basis_end_date"] = item.get("basis_end_date") or block.basis_end_date
        item["source_label"] = item.get("source_label") or block.source_label
    for block in blocks:
        item = by_file.setdefault(block.source_path, {"block_count": 0})
        item["block_count"] = int(item.get("block_count") or 0) + 1
    for file_path, item in by_file.items():
        if not item.get("raw_block_count"):
            warnings.append(f"업무블록을 찾지 못한 파일: {file_path}")
        if not item.get("basis_start_date"):
            warnings.append(f"주간 기준일을 찾지 못한 파일: {file_path}")
    return {
        "rawdata_dir": str(root),
        "file_count": len(files),
        "block_count": len(blocks),
        "shared_block_count": sum(1 for block in blocks if block.source_scope == RAWDATA_SHARED_SCOPE),
        "user_history_block_count": sum(1 for block in blocks if block.source_scope == RAWDATA_USER_SCOPE),
        "raw_block_count": len(raw_blocks),
        "deduped_block_count": len(blocks),
        "duplicate_block_count": len(raw_blocks) - len(blocks),
        "files": by_file,
        "warnings": warnings,
    }


def import_rawdata_major_work_blocks(
    *,
    rawdata_dir: Path | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
    db_path: Path | None = None,
    user_id: str = RAWDATA_LOCAL_USER_ID,
    embedding_provider: Any | None = None,
    embedding_model: str | None = None,
) -> dict[str, Any]:
    blocks = collect_rawdata_major_work_blocks(rawdata_dir=rawdata_dir, user_id=user_id)
    if embedding_provider is None:
        embedding_provider = _default_embedding_provider()
    resolved_embedding_model = embedding_model or _embedding_model_from_provider(embedding_provider)
    indexed = ensure_major_work_rag_index(
        db_path=db_path or document_index_path(session_root),
        blocks=blocks,
        embedding_provider=embedding_provider,
        embedding_model=resolved_embedding_model,
        user_id=user_id,
        include_shared=True,
        prune_stale=False,
    )
    summary = summarize_rawdata_major_work(rawdata_dir=rawdata_dir, user_id=user_id)
    return {**summary, "indexed_block_count": len(indexed), "embedding_model": resolved_embedding_model}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주요업무 rawdata HWPX를 업무블록 RAG 인덱스로 탑재합니다.")
    parser.add_argument("--rawdata-dir", type=Path, default=None)
    parser.add_argument("--session-root", type=Path, default=DEFAULT_SESSION_ROOT)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--user-id", default=RAWDATA_LOCAL_USER_ID)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.dry_run:
        result = summarize_rawdata_major_work(rawdata_dir=args.rawdata_dir, user_id=args.user_id)
    else:
        result = import_rawdata_major_work_blocks(
            rawdata_dir=args.rawdata_dir,
            session_root=args.session_root,
            db_path=args.db_path,
            user_id=args.user_id,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _iter_hwpx_files(root: Path) -> list[Path]:
    return sorted(path for path in root.glob("**/*.hwpx") if path.is_file())


def _is_development_team_path(root: Path, path: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return any(_normalize_name(part) == "개발팀" for part in parts[:-1])


def _normalize_name(value: str) -> str:
    return unicodedata.normalize("NFC", value).replace(" ", "")


def _dedupe_rawdata_blocks(blocks: list[MajorWorkBlock]) -> list[MajorWorkBlock]:
    groups: dict[tuple[str, str, str, str, str, str], list[MajorWorkBlock]] = {}
    order: list[tuple[str, str, str, str, str, str]] = []
    for block in blocks:
        key = _rawdata_dedupe_key(block)
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(block)
    result: list[MajorWorkBlock] = []
    for key in order:
        clusters: list[list[MajorWorkBlock]] = []
        for candidate in groups[key]:
            for cluster in clusters:
                if _is_same_actual_work(cluster[0], candidate):
                    cluster.append(candidate)
                    break
            else:
                clusters.append([candidate])
        for candidates in clusters:
            if len(candidates) == 1:
                result.append(candidates[0])
                continue
            result.append(_choose_representative_block(candidates))
    return result


def _choose_representative_block(candidates: list[MajorWorkBlock]) -> MajorWorkBlock:
    winner = max(candidates, key=_rawdata_block_quality_score)
    duplicate_sources = sorted({block.source_path for block in candidates if block.source_path != winner.source_path})
    structure = dict(winner.structure or {})
    structure["duplicate_count"] = len(candidates)
    structure["duplicate_sources"] = duplicate_sources
    original_titles = sorted(
        {
            str((block.structure or {}).get("original_title") or block.title)
            for block in candidates
            if str((block.structure or {}).get("original_title") or block.title) != winner.title
        }
    )
    if original_titles:
        structure["duplicate_original_titles"] = original_titles
    return replace(winner, structure=structure)


def _is_same_actual_work(left: MajorWorkBlock, right: MajorWorkBlock) -> bool:
    left_text = _normalized_body_text(left)
    right_text = _normalized_body_text(right)
    if not left_text or not right_text:
        return left_text == right_text
    if left_text in right_text or right_text in left_text:
        return True
    left_tokens = set(_content_tokens(left_text))
    right_tokens = set(_content_tokens(right_text))
    if not left_tokens or not right_tokens:
        return False
    overlap = len(left_tokens & right_tokens) / max(len(left_tokens), len(right_tokens))
    return overlap >= 0.82


def _rawdata_dedupe_key(block: MajorWorkBlock) -> tuple[str, str, str, str, str, str]:
    return (
        block.source_scope,
        block.user_id,
        block.basis_start_date,
        _normalize_name(block.department),
        _normalize_name(block.team),
        _normalize_title(block.title),
    )


def _normalize_title(title: str) -> str:
    normalized = _storage_title(title)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _storage_title(title: str) -> str:
    normalized = unicodedata.normalize("NFC", title)
    normalized = re.sub(r"\s*\((?:계속|주중|限)\)\s*$", "", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _normalized_body_text(block: MajorWorkBlock) -> str:
    text = " ".join(line.text for line in block.lines if line.text.strip())
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text))


def _content_tokens(text: str) -> list[str]:
    return re.findall(r"[0-9A-Za-z가-힣]{2,}", text)


def _rawdata_block_quality_score(block: MajorWorkBlock) -> tuple[int, int, int, int, int]:
    structure = block.structure or {}
    fields = structure.get("fields") if isinstance(structure.get("fields"), dict) else {}
    table_groups = structure.get("table_groups") if isinstance(structure.get("table_groups"), list) else []
    body_len = sum(len(line.text) for line in block.lines)
    source_name = Path(block.source_path).name
    non_copy_bonus = 0 if any(marker in source_name for marker in ("복사본", "-1.hwpx")) else 1
    return (len(fields), len(table_groups), len(block.lines), body_len, non_copy_bonus)


def _resolve_rawdata_dir(rawdata_dir: Path | None) -> Path:
    if rawdata_dir is not None:
        return rawdata_dir
    default = DEFAULT_RAWDATA_DIR
    if default.exists():
        return default
    decomposed = Path("rawdata") / "주요업무"
    return decomposed


def _default_embedding_provider() -> LLMProvider:
    if _has_embedding_env_override():
        return LLMProvider(
            ModelProfile(
                profile_id="major-work-rawdata-rag",
                label="주요업무 rawdata RAG 임베딩",
                provider="openai-compatible",
                model=os.environ.get("HWP_PRETEXT_MAJOR_WORK_EMBEDDING_MODEL", "").strip()
                or DEFAULT_EMBEDDING_MODEL,
                base_url=os.environ.get("HWP_PRETEXT_MAJOR_WORK_EMBEDDING_BASE_URL", "").strip()
                or "http://127.0.0.1:1234/v1",
                timeout_seconds=_env_float("HWP_PRETEXT_MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS", 90.0),
                api_key_env=os.environ.get("HWP_PRETEXT_MAJOR_WORK_EMBEDDING_API_KEY_ENV", "").strip()
                or "OPENAI_API_KEY",
            )
        )
    config = load_model_endpoint_config()
    configured = None
    if config is not None:
        configured = config.role_profile("retrieval_embedding") or config.role_profile(
            "major_work_embedding"
        )
    if configured is not None:
        return LLMProvider(configured)
    return LLMProvider(
        ModelProfile(
            profile_id="major-work-rawdata-rag",
            label="주요업무 rawdata RAG 임베딩",
            provider="openai-compatible",
            model=DEFAULT_EMBEDDING_MODEL,
            base_url="http://127.0.0.1:1234/v1",
            timeout_seconds=90.0,
            api_key_env="OPENAI_API_KEY",
        )
    )


def _has_embedding_env_override() -> bool:
    return any(
        os.environ.get(name, "").strip()
        for name in (
            "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_MODEL",
            "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_BASE_URL",
            "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_TIMEOUT_SECONDS",
            "HWP_PRETEXT_MAJOR_WORK_EMBEDDING_API_KEY_ENV",
        )
    )


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _embedding_model_from_provider(provider: Any) -> str:
    return str(getattr(getattr(provider, "profile", None), "model", "") or DEFAULT_EMBEDDING_MODEL)


if __name__ == "__main__":
    raise SystemExit(main())
