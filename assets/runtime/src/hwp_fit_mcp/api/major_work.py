"""Major-work weekly planning helpers for the editor API."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.api.document_index import document_index_path
from hwp_fit_mcp.api.major_work_rag import (
    ensure_major_work_rag_index,
    ready_major_work_rag_index,
    select_major_work_reference_blocks,
)
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT, _read_json
from hwp_fit_mcp.generation.llm_provider import DEFAULT_EMBEDDING_MODEL
from hwp_fit_mcp.generation.prompt_slots import template_style_flow_prompt_block
from hwp_fit_mcp.parser import parse_hwpx_document
from hwp_fit_mcp.templates.identity import MAJOR_WORK_TEMPLATE_ID, is_template_id

TEMPLATE_ID = MAJOR_WORK_TEMPLATE_ID
MAJOR_WORK_LLM_MAX_TOKENS_ENV = "HWP_PRETEXT_MAJOR_WORK_LLM_MAX_TOKENS"
DEFAULT_MAJOR_WORK_LLM_MAX_TOKENS = 2500
WORK_TYPES = (
    "회의",
    "보고/자료작성",
    "행사/교육",
    "점검/현장방문",
    "사업/계약",
    "시스템/보안",
    "기타",
)
REFERENCE_HWPX_PATHS = (
    Path("/Volumes/Dangchan/Police/rpt/251222 미래치안정책국 주요 추진 업무(1222-1226).hwpx"),
    Path("/Volumes/Dangchan/Police/rpt/251229 미래치안정책국 주요 추진 업무(1229-0102).hwpx"),
)
PRIVATE_USE_SYMBOL_TRANSLATION = str.maketrans(
    {
        "\U000f02fc": "▵",
        "\U000f02fb": "▸",
        "\U000f0806": "•",
        "\uf09e": "•",
    }
)


@dataclass(frozen=True)
class MajorWorkLine:
    bullet: str
    text: str
    style_hint: str = "body"

    def to_json(self) -> dict[str, str]:
        return {
            "bullet": normalize_private_use_symbols(self.bullet),
            "text": normalize_private_use_symbols(self.text),
            "style_hint": self.style_hint,
        }


@dataclass(frozen=True)
class MajorWorkBlock:
    block_id: str
    title: str
    work_type: str
    department: str = ""
    team: str = ""
    user_id: str = "local_user"
    tenant_id: str = "local_tenant"
    basis_start_date: str = ""
    basis_end_date: str = ""
    source_scope: str = "user_history"
    source_label: str = ""
    source_session_id: str = ""
    source_path: str = ""
    updated_at: str = ""
    lines: list[MajorWorkLine] = field(default_factory=list)
    structure: dict[str, Any] = field(default_factory=dict)

    def to_context_json(self) -> dict[str, Any]:
        excerpt = " ".join(line.text for line in self.lines[:2]).strip()
        structure = self.structure or structure_major_work_lines(self.lines)
        return {
            "block_id": self.block_id,
            "title": self.title,
            "work_type": self.work_type,
            "department": self.department,
            "team": self.team,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "basis_start_date": self.basis_start_date,
            "basis_end_date": self.basis_end_date,
            "source_scope": self.source_scope,
            "source_label": self.source_label,
            "source_session_id": self.source_session_id,
            "source_path": self.source_path,
            "updated_at": self.updated_at,
            "excerpt": excerpt[:180],
            "lines": [line.to_json() for line in self.lines],
            "structure": structure,
        }


class MajorWorkLLMLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bullet: str = Field(description="본문 앞에 붙일 기호. 없으면 빈 문자열")
    text: str = Field(description="사용자 메모에서 확인된 사실만 정리한 본문")
    style_hint: str = Field(description="body, detail, note, subhead 중 하나")


class MajorWorkLLMStructure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary_layout: str = Field(default="", description="field_list, grouped_items, flat 중 하나. 모르면 빈 문자열")
    traits: list[str] = Field(default_factory=list, description="field_like, grouped, has_notes 등 구조 특성")
    field_sequence: list[str] = Field(default_factory=list, description="일시·장소, 참석자, 주요내용 같은 필드 라벨 순서")
    group_headings: list[str] = Field(default_factory=list, description="세부 묶음 제목 목록")
    item_counts: list[int] = Field(default_factory=list, description="각 세부 묶음의 항목 수")


class MajorWorkLLMTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="업무명")
    work_type: str = Field(description="업무 유형")
    date: str = Field(description="월, 화, 수, 목, 금, 주중, 계속 또는 MM.DD")
    lines: list[MajorWorkLLMLine] = Field(description="업무 본문 줄 목록")
    structure: MajorWorkLLMStructure = Field(default_factory=MajorWorkLLMStructure)


class MajorWorkLLMOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[MajorWorkLLMTask]


def build_major_work_context(
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    embedding_provider: Any | None = None,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    db_path: Path | None = None,
    user_id: str = "local_user",
    tenant_id: str = "local_tenant",
    department: str = "",
    team: str = "",
    allow_inline_index: bool = True,
) -> dict[str, Any]:
    basis = default_week_basis()
    blocks = collect_major_work_blocks(
        session_root=session_root,
        user_id=user_id,
        tenant_id=tenant_id,
        include_reference=False,
    )
    if not blocks:
        return {
            "basis": basis,
            "recommendations": [],
            "matched_blocks": [],
            "reference_blocks": [],
            "rag_status": "empty",
            "embedding_model": embedding_model,
            "warnings": ["저장된 주요업무 이력이 아직 없어요. 주요업무 문서를 저장하면 다음부터 추천할 수 있어요."],
        }
    resolved_db_path = db_path or document_index_path(session_root)
    if embedding_provider is not None and allow_inline_index:
        indexed_rows = ensure_major_work_rag_index(
            db_path=resolved_db_path,
            blocks=blocks,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=True,
        )
        ready_index = {
            "indexed_rows": indexed_rows,
            "status": "ready",
            "stale_block_ids": [],
            "candidate_count": len(blocks),
        }
    else:
        ready_index = ready_major_work_rag_index(
            db_path=resolved_db_path,
            blocks=blocks,
            embedding_model=embedding_model,
            user_id=user_id,
            tenant_id=tenant_id,
            include_shared=True,
        )
    indexed_rows = ready_index["indexed_rows"]
    indexed_by_block_id = {row["block_id"]: row for row in indexed_rows}
    ready_blocks = [block for block in blocks if block.block_id in indexed_by_block_id]
    recommendations = [
        _recommendation_from_block(block)
        for block in _rank_recommendation_blocks(ready_blocks, basis=basis, department=department, team=team)[:8]
    ]
    for recommendation in recommendations:
        row = indexed_by_block_id.get(str(recommendation.get("source_block_id") or ""))
        recommendation["search_method"] = "벡터 RAG + BM25 하이브리드"
        recommendation["ranker_algorithm"] = "major_work_reference_hybrid_v1"
        recommendation["embedding_model"] = embedding_model
        if row:
            recommendation["source_indexed_at"] = row.get("indexed_at", "")
    rag_status = str(ready_index["status"])
    warnings: list[str] = []
    if rag_status == "missing":
        warnings.append("추천 색인을 준비하고 있어요. 색인이 끝나면 저장된 업무를 추천할 수 있어요.")
    elif rag_status == "stale":
        warnings.append("추천을 갱신하고 있어요. 지금은 이전 색인 결과만 보여드릴게요.")
    return {
        "basis": basis,
        "recommendations": recommendations,
        "matched_blocks": [_indexed_row_to_context_json(row) for row in indexed_rows],
        "reference_blocks": [_indexed_row_to_context_json(row) for row in indexed_rows[:12]],
        "rag_status": rag_status,
        "embedding_model": embedding_model,
        "warnings": warnings,
    }


def build_major_work_draft(
    request: dict[str, Any],
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    llm_provider: Any | None = None,
    template_style_flow_prompt: str = "",
    embedding_provider: Any | None = None,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    db_path: Path | None = None,
    user_id: str = "local_user",
    tenant_id: str = "local_tenant",
    department: str = "",
    team: str = "",
    allow_inline_index: bool = True,
) -> dict[str, Any]:
    context = build_major_work_context(
        session_root=session_root,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        db_path=db_path,
        user_id=user_id,
        tenant_id=tenant_id,
        department=department,
        team=team,
        allow_inline_index=allow_inline_index,
    )
    blocks = collect_major_work_blocks(
        session_root=session_root,
        user_id=user_id,
        tenant_id=tenant_id,
        include_reference=False,
    )
    selected_ids = set(str(item) for item in request.get("selected_recommendation_ids") or [])
    recommendations = [
        item for item in context["recommendations"] if item["recommendation_id"] in selected_ids
    ]
    warnings = [str(item) for item in request.get("_warnings") or [] if str(item).strip()]
    memo_tasks, llm_warnings = _memo_tasks_from_request(
        request,
        context,
        llm_provider,
        template_style_flow_prompt=template_style_flow_prompt,
    )
    warnings.extend(llm_warnings)
    basis = {**context["basis"], **(request.get("basis") or {})}
    blocks_by_id = {
        block["block_id"]: block
        for block in context["matched_blocks"]
    }

    work_items: list[dict[str, Any]] = []
    reference_blocks: list[dict[str, Any]] = []
    for recommendation in recommendations:
        block = blocks_by_id.get(str(recommendation.get("source_block_id") or ""))
        lines = block.get("lines") if block else []
        if block:
            reference_blocks.append(block)
        work_items.append(
            _work_item(
                title=str(recommendation.get("title") or ""),
                date_text=str(recommendation.get("suggested_date") or "주중"),
                work_type=str(recommendation.get("work_type") or "기타"),
                department=str(recommendation.get("department") or "미래치안정책"),
                team=str(recommendation.get("team") or "담당계"),
                lines=lines or [{"bullet": "•", "text": "지난 업무 후속 진행 상황 확인", "style_hint": "body"}],
                reference_id=str(recommendation.get("source_block_id") or ""),
            )
        )

    for task in memo_tasks:
        matched = []
        if blocks:
            matched = select_major_work_reference_blocks(
                db_path=db_path or document_index_path(session_root),
                query_text=" ".join([task["title"], task.get("work_type") or "", task.get("date") or ""]),
                blocks=blocks,
                embedding_provider=embedding_provider,
                embedding_model=embedding_model,
                work_type=task["work_type"],
                department=str(request.get("department") or department or ""),
                team=str(request.get("team") or team or ""),
                user_id=user_id,
                tenant_id=tenant_id,
                include_shared=True,
                limit=6,
                preferred_layout=_preferred_layout_for_task(task),
                allow_inline_index=allow_inline_index,
            )
        source_lines = matched[0]["lines"] if matched else []
        source_structure = matched[0].get("structure") if matched and isinstance(matched[0].get("structure"), dict) else {}
        reference_blocks.extend(_indexed_row_to_context_json(row) for row in matched)
        task_lines = task.get("lines") if isinstance(task.get("lines"), list) else None
        task_structure = task.get("structure") if isinstance(task.get("structure"), dict) else {}
        work_items.append(
            _work_item(
                title=task["title"],
                date_text=_resolved_task_date(task.get("date") or "", basis),
                work_type=task["work_type"],
                department=str(request.get("department") or department or "미래치안정책"),
                team=str(request.get("team") or team or "담당계"),
                lines=task_lines or _lines_for_task(task, source_lines, source_structure=source_structure),
                reference_id=matched[0]["block_id"] if matched else "",
                structure=task_structure or {},
                reference_structure=source_structure,
            )
        )

    if not work_items and not str(request.get("memo") or "").strip() and not selected_ids:
        return {
            "basis": basis,
            "classified_tasks": [],
            "matched_blocks": context["matched_blocks"],
            "recommendations": context["recommendations"],
            "reference_blocks": [],
            "rag_status": context["rag_status"],
            "embedding_model": embedding_model,
            "payload": {},
            "warnings": warnings or ["다음 주 업무 메모가 비어 있어 지난 주요업무 추천을 준비했어요."],
        }

    payload = _payload_from_work_items(basis, work_items)
    return {
        "basis": basis,
        "classified_tasks": memo_tasks,
        "matched_blocks": context["matched_blocks"],
        "recommendations": recommendations,
        "reference_blocks": _dedupe_context_blocks(reference_blocks),
        "rag_status": "ready",
        "embedding_model": embedding_model,
        "payload": payload,
        "warnings": warnings or ([] if work_items else ["선택한 추천 업무나 추가 메모가 없어 샘플 구조로 준비했어요."]),
    }


def collect_major_work_blocks(
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    user_id: str | None = "local_user",
    tenant_id: str | None = "local_tenant",
    include_reference: bool = True,
    include_shared: bool = True,
    rawdata_dir: Path | None = None,
) -> list[MajorWorkBlock]:
    blocks: list[MajorWorkBlock] = []
    blocks.extend(_blocks_from_saved_sessions(session_root, user_id=user_id, tenant_id=tenant_id))
    if include_shared:
        from hwp_fit_mcp.api.major_work_rawdata import collect_rawdata_major_work_blocks

        blocks.extend(
            collect_rawdata_major_work_blocks(
                rawdata_dir=rawdata_dir,
                user_id=user_id or "local_user",
            )
        )
    if include_reference:
        blocks.extend(_blocks_from_reference_hwpx())
    return sorted(
        _dedupe_blocks(blocks),
        key=lambda block: (block.updated_at, block.source_label, block.title),
        reverse=True,
    )


def _indexed_row_to_context_json(row: dict[str, Any]) -> dict[str, Any]:
    raw_lines = row.get("lines") if isinstance(row.get("lines"), list) else []
    lines = [
        {
            **line,
            "bullet": normalize_private_use_symbols(str(line.get("bullet") or "")),
            "text": normalize_private_use_symbols(str(line.get("text") or "")),
        }
        for line in raw_lines
        if isinstance(line, dict)
    ]
    excerpt = normalize_private_use_symbols(
        " ".join(str(line.get("text") or "") for line in lines[:2] if isinstance(line, dict)).strip()
    )
    return {
        "block_id": str(row.get("block_id") or ""),
        "title": str(row.get("title") or ""),
        "work_type": str(row.get("work_type") or ""),
        "department": str(row.get("department") or ""),
        "team": str(row.get("team") or ""),
        "user_id": str(row.get("user_id") or "local_user"),
        "tenant_id": str(row.get("tenant_id") or "local_tenant"),
        "basis_start_date": str(row.get("basis_start_date") or ""),
        "basis_end_date": str(row.get("basis_end_date") or ""),
        "source_scope": str(row.get("source_scope") or ""),
        "source_label": str(row.get("source_label") or ""),
        "source_session_id": str(row.get("source_session_id") or ""),
        "source_path": str(row.get("source_path") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "excerpt": excerpt[:180] or normalize_private_use_symbols(str(row.get("body_text") or ""))[:180],
        "lines": lines,
        "structure": row.get("structure") if isinstance(row.get("structure"), dict) else {},
        "similarity": row.get("similarity"),
        "dense_score": row.get("dense_score"),
        "bm25_score": row.get("bm25_score"),
        "lexical_score": row.get("lexical_score"),
        "keyword_score": row.get("keyword_score"),
        "context_score": row.get("context_score"),
        "structure_score": row.get("structure_score"),
        "recency_score": row.get("recency_score"),
        "score": row.get("score"),
        "search_method": row.get("search_method") or "벡터 RAG",
        "ranker_algorithm": row.get("ranker_algorithm") or "",
        "embedding_model": str(row.get("embedding_model") or DEFAULT_EMBEDDING_MODEL),
        "indexed_at": str(row.get("indexed_at") or ""),
    }


def _dedupe_context_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for block in blocks:
        block_id = str(block.get("block_id") or "")
        if not block_id or block_id in seen:
            continue
        seen.add(block_id)
        result.append(block)
    return result


def extract_major_work_blocks_from_hwpx(path: str | Path) -> list[MajorWorkBlock]:
    source_path = Path(path)
    document = parse_hwpx_document(source_path)
    return _blocks_from_paragraphs(
        path=source_path,
        paragraphs=[paragraph.text.strip() for paragraph in document.paragraphs],
    )


def classify_memo_tasks(memo: str) -> list[dict[str, str]]:
    chunks = _split_memo_task_chunks(memo)
    tasks: list[dict[str, str]] = []
    for chunk in chunks:
        if not chunk:
            continue
        title = _title_from_memo_chunk(chunk)
        tasks.append(
            {
                "title": title,
                "work_type": classify_work_type(chunk),
                "date": _date_hint(chunk),
                "time": _time_hint(chunk),
                "location": _location_hint(chunk),
                "attendees": _attendees_hint(chunk),
                "raw_text": chunk,
            }
        )
    return tasks


def _memo_tasks_from_request(
    request: dict[str, Any],
    context: dict[str, Any],
    llm_provider: Any | None,
    *,
    template_style_flow_prompt: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    memo = str(request.get("memo") or "").strip()
    provided_tasks = _provided_classified_tasks(request.get("classified_tasks"))
    if provided_tasks:
        return provided_tasks, []
    if not memo:
        return [], []
    if request.get("live_llm") and llm_provider is not None:
        return _classify_memo_tasks_with_llm(
            memo=memo,
            matched_blocks=context["matched_blocks"],
            llm_provider=llm_provider,
            template_style_flow_prompt=template_style_flow_prompt,
        ), []
    if request.get("live_llm"):
        raise RuntimeError("주요업무 AI 양식 맞춤 provider가 연결되지 않았어요.")
    return classify_memo_tasks(memo), []


def _provided_classified_tasks(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    tasks: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = _clean_task_text(str(item.get("title") or ""))
        if not title:
            continue
        work_type = str(item.get("work_type") or "")
        lines = item.get("lines") if isinstance(item.get("lines"), list) else []
        tasks.append(
            {
                "title": title,
                "work_type": work_type if work_type in WORK_TYPES else classify_work_type(title),
                "date": str(item.get("date") or ""),
                "structure": item.get("structure") if isinstance(item.get("structure"), dict) else {},
                "lines": [
                    {
                        "bullet": str(line.get("bullet") or "•"),
                        "text": _clean_task_text(str(line.get("text") or "")),
                        "style_hint": str(line.get("style_hint") or "body"),
                    }
                    for line in lines
                    if isinstance(line, dict) and _clean_task_text(str(line.get("text") or ""))
                ],
            }
        )
    return tasks


def _classify_memo_tasks_with_llm(
    *,
    memo: str,
    matched_blocks: list[dict[str, Any]],
    llm_provider: Any,
    template_style_flow_prompt: str = "",
) -> list[dict[str, Any]]:
    references = "\n".join(
        (
            f"- [{block.get('work_type') or '기타'}] {block.get('title') or ''}: {block.get('excerpt') or ''}\n"
            f"  구조: {_structure_prompt_summary(block.get('structure') if isinstance(block.get('structure'), dict) else {})}"
        )
        for block in matched_blocks[:6]
    )
    result = llm_provider.generate_structured(
        [
            {
                "role": "system",
                "content": (
                    "당신은 경찰 주간 주요업무 초안을 작성하는 실무 보조자입니다. "
                    "입력된 사용자 메모와 지난 업무 참조 블록을 근거로 다음 주 주요업무 초안을 작성하세요. "
                    "사용자 메모와 참조 블록에서 확인되는 사실만 사용하고, 없는 고유명사·일정·참석자·완료 여부·수치·기관명은 새로 만들지 마세요. "
                    "참조 블록은 구조와 문체, 업무 전개 흐름을 참고하기 위한 것입니다. "
                    "참조 블록에 구조 정보가 있으면 같은 primary_layout, field_sequence, group_count, item_count 패턴을 가능한 한 유지하세요. "
                    "업무명은 사용자 메모 또는 참조 블록의 핵심 업무명을 바탕으로 간결하게 정리하세요. "
                    f"업무 유형은 다음 중 하나만 사용하세요: {', '.join(WORK_TYPES)}. "
                    f"{template_style_flow_prompt_block(MAJOR_WORK_TEMPLATE_ID, template_style_flow_prompt)} "
                ),
            },
            {
                "role": "user",
                "content": (
                    f"사용자 메모:\n{memo}\n\n"
                    f"참고할 수 있는 지난 업무 양식:\n{references or '없음'}\n\n"
                    "업무명, 업무유형, 일자, 본문줄목록, structure를 JSON schema에 맞춰 반환하세요. "
                    "structure는 primary_layout, traits, field_sequence, group_headings, item_counts만 사용합니다."
                ),
            },
        ],
        response_schema=MajorWorkLLMOutput,
        temperature=0.1,
        max_tokens=_major_work_llm_max_tokens(),
    )
    tasks: list[dict[str, Any]] = []
    for task in result.tasks:
        title = _clean_task_text(task.title)
        if not title:
            continue
        line_texts = " ".join(_clean_task_text(line.text) for line in task.lines)
        work_type = _validated_llm_work_type(
            llm_work_type=task.work_type,
            evidence_text=" ".join([memo, title, line_texts]),
        )
        lines = [
            {
                "bullet": normalize_private_use_symbols(line.bullet)
                if normalize_private_use_symbols(line.bullet) in {"", "※", "•", "◦", "▵", "▸", "-", "①", "②", "③", "④", "⑤"}
                else "•",
                "text": _clean_task_text(line.text),
                "style_hint": line.style_hint if line.style_hint in {"body", "detail", "note", "subhead", "numbered"} else "body",
            }
            for line in task.lines
            if _clean_task_text(line.text)
        ]
        structure = _llm_structure_to_dict(task.structure)
        expanded = _expand_compound_grouped_lines(
            memo=memo,
            title=title,
            work_type=work_type,
            lines=lines,
            structure=structure,
        )
        if expanded is not None:
            lines, structure = expanded
        tasks.append(
            {
                "title": title,
                "work_type": work_type,
                "date": _date_hint(task.date) or task.date.strip(),
                "lines": lines,
                "structure": structure,
                "raw_text": memo,
            }
        )
    if not tasks:
        raise ValueError("주요업무 AI 양식 맞춤 결과에 사용할 업무가 없어요.")
    return tasks


def _llm_structure_to_dict(structure: MajorWorkLLMStructure) -> dict[str, Any]:
    primary_layout = structure.primary_layout if structure.primary_layout in {"field_list", "grouped_items", "flat"} else ""
    if not primary_layout:
        return {}
    groups = [
        {
            "heading": heading,
            "item_count": structure.item_counts[index] if index < len(structure.item_counts) else 0,
            "items": [],
        }
        for index, heading in enumerate(structure.group_headings)
        if heading.strip()
    ]
    return {
        "schema_version": "major_work_block_structure.v2",
        "body_structure_version": 2,
        "primary_layout": primary_layout,
        "traits": [trait for trait in structure.traits if trait],
        "field_sequence": [
            {"role": _role_for_llm_field_label(label), "label": label}
            for label in structure.field_sequence
            if label.strip()
        ],
        "groups": groups,
        "source": "llm",
    }


def _role_for_llm_field_label(label: str) -> str:
    role = _structure_role_for_label(label)
    return role or "context"


def _validated_llm_work_type(*, llm_work_type: str, evidence_text: str) -> str:
    if llm_work_type not in WORK_TYPES:
        llm_work_type = "기타"
    deterministic = classify_work_type(evidence_text)
    if deterministic == "기타" or deterministic == llm_work_type:
        return llm_work_type
    if llm_work_type in {"기타", "보고/자료작성"} and deterministic != "보고/자료작성":
        return deterministic
    return llm_work_type


def _expand_compound_grouped_lines(
    *,
    memo: str,
    title: str,
    work_type: str,
    lines: list[dict[str, str]],
    structure: dict[str, Any],
) -> tuple[list[dict[str, str]], dict[str, Any]] | None:
    evidence = " ".join([memo, title, " ".join(line.get("text") or "" for line in lines)])
    if work_type == "회의":
        return None
    if not any(marker in evidence for marker in ("세부 과제", "세부과제", "과제별", "트랙", "분야별")):
        return None
    candidate_evidence = " ".join([memo, title])
    candidates = _compound_group_candidates(candidate_evidence, title=title)
    if len(candidates) < 2:
        return None
    expanded_lines: list[dict[str, str]] = []
    groups: list[dict[str, Any]] = []
    for candidate in candidates[:6]:
        details = _compound_group_details(evidence, candidate)
        if not details:
            detail_text = "진행상황 정리" if "진행상황" in evidence else "추진내용 정리"
            details = [f"{candidate} {detail_text}"]
        expanded_lines.append({"bullet": "", "text": candidate, "style_hint": "subhead"})
        for detail in details[:3]:
            expanded_lines.append({"bullet": "▵", "text": detail, "style_hint": "detail"})
        groups.append(
            {
                "heading": candidate,
                "item_count": len(details[:3]),
                "items": [{"bullet": "▵", "style_hint": "detail", "text": detail} for detail in details[:3]],
            }
        )
    grouped_structure = {
        "schema_version": "major_work_block_structure.v2",
        "body_structure_version": 2,
        "primary_layout": "grouped_items",
        "traits": ["grouped"],
        "field_sequence": [],
        "groups": groups,
        "line_pattern": [
            {"index": index, "bullet": line["bullet"], "style_hint": line["style_hint"], "label": ""}
            for index, line in enumerate(expanded_lines)
        ],
        "source": "deterministic_compound_memo",
    }
    return expanded_lines, grouped_structure


def _compound_group_candidates(text: str, *, title: str = "") -> list[str]:
    normalized = re.sub(r"\s+", " ", text.replace("，", ",")).strip()
    parts = [part.strip(" .。") for part in re.split(r",| 및 |[.。]\s*", normalized) if part.strip(" .。")]
    result: list[str] = []
    normalized_title = re.sub(r"\s+", "", title)
    for part in parts:
        cleaned = re.sub(r"^(?:그리고|또는|각|세부\s*과제별|세부\s*과제|트랙별)\s*", "", part).strip()
        cleaned = re.sub(r"\s*(?:세부\s*과제별|과제별)\s*(?:진행상황|추진내용)?.*$", "", cleaned).strip()
        cleaned = _compound_group_heading_from_fragment(cleaned)
        if not cleaned or len(cleaned) > 40:
            continue
        if any(marker in cleaned for marker in ("다음 주", "후속 추진", "정리해", "표로")):
            continue
        if normalized_title and re.sub(r"\s+", "", cleaned) == normalized_title:
            continue
        if not any(keyword in cleaned for keyword in ("AI", "시스템", "어시스턴트", "에이전트", "서비스", "플랫폼", "데이터", "사업", "교육", "회의")):
            continue
        if cleaned not in result:
            result.append(cleaned)
    return result


def _compound_group_heading_from_fragment(text: str) -> str:
    cleaned = text.strip()
    for marker in ("은 ", "는 ", "가 ", "의 ", " 관련", " 담당", " 대상"):
        if marker in cleaned:
            cleaned = cleaned.split(marker, 1)[0].strip()
            break
    cleaned = re.sub(r"\s*(?:을|를|은|는|의)$", "", cleaned).strip()
    return cleaned


def _compound_group_details(text: str, heading: str) -> list[str]:
    fragment = _fragment_for_heading(text, heading)
    if not fragment:
        return []
    fragment = re.sub(rf"^\s*{re.escape(heading)}\s*(?:은|는|의|관련)?\s*", "", fragment).strip()
    fragment = re.sub(r"^(?:은|는|의)\s*", "", fragment).strip()
    fragment = re.sub(r"\s*(?:한다|하고|하며|비교한다|점검한다)\s*$", "", fragment).strip()
    parts = [
        part.strip(" ,。.")
        for part in re.split(r"\s*(?:와\s|과\s|및|하고|,)\s*", fragment)
        if part.strip(" ,。.")
    ]
    details: list[str] = []
    for part in parts:
        if heading in part or len(part) <= 1:
            continue
        if _looks_like_compound_heading_fragment(part):
            continue
        details.append(part)
    return details[:3]


def _looks_like_compound_heading_fragment(text: str) -> bool:
    cleaned = _compound_group_heading_from_fragment(text)
    if cleaned != text.strip():
        return False
    return len(cleaned) <= 40 and any(
        keyword in cleaned
        for keyword in ("시스템", "어시스턴트", "에이전트", "서비스", "플랫폼")
    )


def _fragment_for_heading(text: str, heading: str) -> str:
    compact_heading = re.sub(r"\s+", "", heading)
    for fragment in re.split(r"[.。]\s*", text):
        clauses = [clause.strip() for clause in re.split(r",\s*", fragment) if clause.strip()]
        for clause in clauses or [fragment]:
            if heading and heading in clause:
                return clause.strip()
        for clause in clauses or [fragment]:
            if compact_heading and compact_heading in re.sub(r"\s+", "", clause):
                return clause.strip()
    return ""


def match_blocks_for_text(
    text: str,
    blocks: list[dict[str, Any]],
    work_type: str,
    *,
    department: str = "",
    team: str = "",
    limit: int = 3,
) -> list[dict[str, Any]]:
    scored: list[tuple[float, dict[str, Any]]] = []
    text_tokens = _tokens(text)
    for index, block in enumerate(blocks):
        score = 0.0
        if block.get("work_type") == work_type:
            score += 8
        if department and block.get("department") == department:
            score += 5
        if team and block.get("team") == team:
            score += 5
        block_text = " ".join(
            [str(block.get("title") or ""), str(block.get("excerpt") or "")]
        )
        block_tokens = _tokens(block_text)
        score += len(text_tokens & block_tokens) * 3
        if block.get("department") and not department:
            score += 1
        score += max(0.0, 3.0 - (index * 0.15))
        if score:
            scored.append((score, block))
    return [block for _score, block in sorted(scored, key=lambda item: item[0], reverse=True)[:limit]]


def classify_work_type(text: str) -> str:
    normalized = text.lower()
    if any(keyword in normalized for keyword in ("회의", "협의", "간담회", "자문", "이사회", "보고회")):
        return "회의"
    if any(keyword in normalized for keyword in ("poc", "개념 검증", "서비스 개발", "시스템 개발", "ai 검색시스템", "어시스턴트")):
        return "시스템/보안"
    if any(keyword in normalized for keyword in ("교육", "워크숍", "행사", "설명회", "성과보고회")):
        return "행사/교육"
    if any(keyword in normalized for keyword in ("점검", "방문", "현장", "실태", "검사")):
        return "점검/현장방문"
    if any(keyword in normalized for keyword in ("보고", "자료", "제출", "작성", "검토", "계획")):
        return "보고/자료작성"
    if any(keyword in normalized for keyword in ("사업", "계약", "예산", "제안요청", "용역", "구매")):
        return "사업/계약"
    if any(keyword in normalized for keyword in ("시스템", "보안", "개인정보", "정보화", "데이터", "클라우드")):
        return "시스템/보안"
    return "기타"


def default_week_basis(today: date | None = None) -> dict[str, str]:
    resolved = today or date.today()
    monday = resolved - timedelta(days=resolved.weekday()) + timedelta(days=7)
    friday = monday + timedelta(days=4)
    return {
        "mm": str(monday.month),
        "weeknum": _week_number_name(monday),
        "duration": f"{monday.month:02d}.{monday.day:02d}. ~ {friday.month:02d}.{friday.day:02d}.",
        "기준일자": f"’{monday.year % 100:02d}. {monday.month}. {monday.day}.",
    }


def _blocks_from_saved_sessions(
    session_root: Path,
    *,
    user_id: str | None = "local_user",
    tenant_id: str | None = "local_tenant",
) -> list[MajorWorkBlock]:
    if not session_root.exists():
        return []
    blocks: list[MajorWorkBlock] = []
    requested_user_id = str(user_id or "").strip() if user_id is not None else None
    for manifest_path in sorted(session_root.glob("*/manifest.json")):
        try:
            manifest = _read_json(manifest_path)
        except Exception:
            continue
        if not is_template_id(str(manifest.get("template_id") or ""), TEMPLATE_ID) or not manifest.get("saved_at"):
            continue
        owner_user_id = str(manifest.get("owner_user_id") or manifest.get("user_id") or "local_user")
        owner_tenant_id = str(manifest.get("tenant_id") or "local_tenant")
        if requested_user_id is not None and owner_user_id != requested_user_id:
            continue
        if tenant_id is not None and owner_tenant_id != str(tenant_id or "local_tenant"):
            continue
        payload_path = Path(str(manifest.get("payload_path") or manifest_path.parent / "master_payload.json"))
        try:
            payload = _read_json(payload_path)
        except Exception:
            continue
        blocks.extend(
            _blocks_from_payload(
                payload,
                source_label=_source_label_from_payload(payload),
                source_session_id=str(manifest.get("session_id") or manifest_path.parent.name),
                updated_at=str(manifest.get("updated_at") or ""),
                user_id=owner_user_id,
                tenant_id=owner_tenant_id,
                user_department=str(manifest.get("user_department") or ""),
                user_team=str(manifest.get("user_team") or ""),
            )
        )
    return blocks


def _blocks_from_reference_hwpx() -> list[MajorWorkBlock]:
    blocks: list[MajorWorkBlock] = []
    for path in REFERENCE_HWPX_PATHS:
        if not path.exists():
            continue
        try:
            document = parse_hwpx_document(path)
        except Exception:
            continue
        blocks.extend(_blocks_from_paragraphs(path=path, paragraphs=[p.text.strip() for p in document.paragraphs]))
    return blocks


def _blocks_from_payload(
    payload: dict[str, Any],
    *,
    source_label: str,
    source_session_id: str,
    updated_at: str,
    user_id: str = "local_user",
    tenant_id: str = "local_tenant",
    user_department: str = "",
    user_team: str = "",
) -> list[MajorWorkBlock]:
    blocks: list[MajorWorkBlock] = []
    basis_start_date = _basis_start_date_from_payload(payload)
    for department in payload.get("과목록") or []:
        department_name = str(department.get("과명") or user_department or "").strip()
        for team in department.get("계목록") or []:
            team_name = str(team.get("계명칭") or user_team or "").strip()
            for index, work in enumerate(team.get("업무목록") or []):
                title = str(work.get("업무명") or "").strip()
                if not title:
                    continue
                lines = _payload_work_lines(work)
                block_id = f"{source_session_id}:{department_name}:{team_name}:{index}"
                blocks.append(
                    MajorWorkBlock(
                        block_id=block_id,
                        title=title,
                        work_type=str(work.get("업무유형") or classify_work_type(title)),
                        department=department_name,
                        team=team_name,
                        user_id=user_id or "local_user",
                        tenant_id=tenant_id or "local_tenant",
                        basis_start_date=basis_start_date,
                        source_label=source_label,
                        source_session_id=source_session_id,
                        updated_at=updated_at,
                        lines=lines,
                        structure=work.get("본문구조") if isinstance(work.get("본문구조"), dict) else structure_major_work_lines(lines),
                    )
                )
    return blocks


def _blocks_from_paragraphs(*, path: Path, paragraphs: list[str]) -> list[MajorWorkBlock]:
    blocks: list[MajorWorkBlock] = []
    department = ""
    team = ""
    current_title = ""
    current_lines: list[MajorWorkLine] = []
    metadata = _source_metadata_from_paragraphs(path, paragraphs)
    source_label = metadata["source_label"]

    def flush() -> None:
        nonlocal current_title, current_lines
        if not current_title:
            return
        block_id = _stable_hwpx_block_id(path=path, title=current_title, lines=current_lines, index=len(blocks))
        blocks.append(
            MajorWorkBlock(
                block_id=block_id,
                title=current_title,
                work_type=classify_work_type(" ".join([current_title, *(line.text for line in current_lines)])),
                department=department,
                team=team,
                user_id=str(metadata.get("user_id") or ""),
                basis_start_date=str(metadata.get("basis_start_date") or ""),
                basis_end_date=str(metadata.get("basis_end_date") or ""),
                source_scope=str(metadata.get("source_scope") or "shared"),
                source_label=source_label,
                source_path=str(path),
                updated_at=str(metadata.get("updated_at") or ""),
                lines=list(current_lines),
                structure=structure_major_work_lines(current_lines),
            )
        )
        current_title = ""
        current_lines = []

    for raw_text in paragraphs:
        text = raw_text.strip()
        if not text:
            continue
        if _is_department_line(text):
            flush()
            department = text.replace(" ", "")
            continue
        if text.startswith("<") and text.endswith(">"):
            heading = text.strip("<>")
            if current_title and not _is_team_heading(heading):
                current_lines.append(MajorWorkLine(bullet="", text=heading, style_hint="subhead"))
                continue
            flush()
            team = heading
            continue
        if text.startswith("【") and text.endswith("】"):
            current_lines.append(MajorWorkLine(bullet="", text=text, style_hint="subhead"))
            continue
        if text.startswith("▸"):
            title = text.lstrip("▸ ").strip()
            if current_title and _is_embedded_detail_title(title):
                current_lines.append(MajorWorkLine(bullet="", text=title, style_hint="detail"))
                continue
            flush()
            current_title = title
            continue
        if current_title:
            current_lines.append(_line_from_text(text))
    flush()
    return blocks


def _payload_work_lines(work: dict[str, Any]) -> list[MajorWorkLine]:
    freeform = work.get("본문줄목록")
    if isinstance(freeform, list):
        lines = [
            MajorWorkLine(
                bullet=str(item.get("bullet") or ""),
                text=str(item.get("text") or "").strip(),
                style_hint=str(item.get("style_hint") or "body"),
            )
            for item in freeform
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if lines:
            return lines
    lines: list[MajorWorkLine] = []
    for item in work.get("항목") or []:
        name = str(item.get("항목명") or "").strip()
        content = str(item.get("항목내용") or "").strip()
        if name or content:
            lines.append(MajorWorkLine(bullet="•", text=f"{name} : {content}" if name else content))
        for detail in item.get("세부내용") or []:
            detail_text = str(detail.get("세부내용텍스트") or "").strip()
            if detail_text:
                lines.append(MajorWorkLine(bullet="-", text=detail_text, style_hint="detail"))
    return lines


def _line_from_text(text: str) -> MajorWorkLine:
    text = normalize_private_use_symbols(text)
    for bullet in ("※", "•", "◦", "▵", "▸", "-", "①", "②", "③", "④", "⑤"):
        if text.startswith(bullet):
            return MajorWorkLine(bullet=bullet, text=text[len(bullet):].strip(), style_hint=_style_hint_for_bullet(bullet))
    return MajorWorkLine(bullet="", text=text, style_hint="body")


def structure_major_work_lines(lines: list[MajorWorkLine]) -> dict[str, Any]:
    fields: dict[str, list[str]] = {}
    sections: list[dict[str, Any]] = []
    table_like: list[str] = []
    table_groups: list[dict[str, Any]] = []
    notes: list[str] = []
    unlabeled: list[str] = []
    current_section: dict[str, Any] | None = None
    current_table_group: dict[str, Any] | None = None

    for index, line in enumerate(lines):
        text = line.text.strip()
        if not text:
            continue
        label, content = _split_structured_line(text)
        role = _structure_role_for_label(label) if label else ""
        entry = {
            "index": index,
            "bullet": line.bullet,
            "text": text,
            "style_hint": line.style_hint,
            "label": label,
            "role": role,
        }
        if content != text:
            entry["content"] = content
        if line.bullet == "※" or line.style_hint == "note":
            notes.append(text)
        if role:
            current_table_group = None
            fields.setdefault(role, []).append(content)
            current_section = {
                "role": role,
                "label": label,
                "heading": label,
                "lines": [entry],
            }
            sections.append(current_section)
            continue
        if line.style_hint == "subhead" or _looks_like_section_heading(text):
            current_table_group = None
            current_section = {
                "role": "section",
                "label": text,
                "heading": text,
                "lines": [],
            }
            sections.append(current_section)
            continue
        if _looks_like_table_fragment(text):
            table_like.append(text)
            if current_table_group is None:
                current_table_group = {"start_index": index, "lines": []}
                table_groups.append(current_table_group)
            current_table_group["lines"].append(entry)
        else:
            current_table_group = None
        if current_section is not None:
            current_section.setdefault("lines", []).append(entry)
        else:
            unlabeled.append(text)
    summary_roles = {
        "datetime": fields.get("datetime", []),
        "location": fields.get("location", []),
        "attendees": fields.get("attendees", []),
        "main_content": fields.get("main_content", []),
        "progress": fields.get("progress", []),
        "plan": fields.get("plan", []),
    }
    base_structure = {
        "schema_version": "major_work_block_structure.v2",
        "fields": {key: value for key, value in summary_roles.items() if value},
        "sections": sections,
        "notes": notes,
        "table_like_lines": table_like,
        "table_groups": _normalize_table_groups(table_groups),
        "unlabeled_lines": unlabeled,
    }
    base_structure.update(_body_structure_v2(lines=lines, base_structure=base_structure))
    return base_structure


def _body_structure_v2(
    *,
    lines: list[MajorWorkLine],
    base_structure: dict[str, Any],
) -> dict[str, Any]:
    fields = base_structure.get("fields") if isinstance(base_structure.get("fields"), dict) else {}
    sections = base_structure.get("sections") if isinstance(base_structure.get("sections"), list) else []
    table_groups = base_structure.get("table_groups") if isinstance(base_structure.get("table_groups"), list) else []
    field_sequence = _field_sequence_from_sections(sections)
    groups = _groups_from_sections(sections)
    traits: list[str] = []
    if fields:
        traits.append("field_like")
    if groups:
        traits.append("grouped")
    if table_groups:
        traits.append("table_like")
    if base_structure.get("notes"):
        traits.append("has_notes")
    if any(_looks_like_agenda_line(line.text) for line in lines):
        traits.append("agenda_like")
    primary_layout = _primary_layout_for_structure(
        fields=fields,
        groups=groups,
        table_groups=table_groups,
        line_count=len([line for line in lines if line.text.strip()]),
    )
    return {
        "body_structure_version": 2,
        "primary_layout": primary_layout,
        "traits": traits,
        "field_sequence": field_sequence,
        "groups": groups,
        "line_pattern": [
            {
                "index": index,
                "bullet": line.bullet,
                "style_hint": line.style_hint,
                "label": _split_structured_line(line.text.strip())[0],
            }
            for index, line in enumerate(lines)
            if line.text.strip()
        ],
    }


def _field_sequence_from_sections(sections: list[Any]) -> list[dict[str, str]]:
    sequence: list[dict[str, str]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        role = str(section.get("role") or "")
        if not role or role == "section":
            continue
        sequence.append(
            {
                "role": role,
                "label": str(section.get("label") or section.get("heading") or ""),
            }
        )
    return sequence


def _groups_from_sections(sections: list[Any]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for section in sections:
        if not isinstance(section, dict) or section.get("role") != "section":
            continue
        heading = str(section.get("heading") or section.get("label") or "").strip()
        if not heading:
            continue
        items = []
        for line in section.get("lines") or []:
            if not isinstance(line, dict):
                continue
            text = str(line.get("text") or "").strip()
            if not text:
                continue
            items.append(
                {
                    "bullet": str(line.get("bullet") or ""),
                    "style_hint": str(line.get("style_hint") or "body"),
                    "text": text,
                }
            )
        groups.append({"heading": heading, "item_count": len(items), "items": items})
    return groups


def _primary_layout_for_structure(
    *,
    fields: dict[str, Any],
    groups: list[dict[str, Any]],
    table_groups: list[Any],
    line_count: int,
) -> str:
    field_count = len(fields)
    has_table_header = any(
        isinstance(group, dict) and group.get("header_candidates")
        for group in table_groups
    )
    if has_table_header and line_count >= 4:
        return "table_matrix"
    if field_count >= 2:
        return "field_list"
    if groups:
        return "grouped_items"
    return "flat"


def _looks_like_agenda_line(text: str) -> bool:
    stripped = text.strip()
    return bool(re.match(r"^(?:안건|논의|검토|보고)\s*\d*", stripped)) or stripped.startswith(("①", "②", "③", "④"))


def _normalize_table_groups(table_groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for group in table_groups:
        lines = group.get("lines") or []
        if not lines:
            continue
        texts = [str(line.get("text") or "") for line in lines if str(line.get("text") or "")]
        if not texts:
            continue
        normalized.append(
            {
                "start_index": int(group.get("start_index") or 0),
                "line_count": len(texts),
                "texts": texts,
                "header_candidates": _table_header_candidates(texts),
            }
        )
    return normalized


def _table_header_candidates(texts: list[str]) -> list[str]:
    headers: list[str] = []
    for text in texts[:8]:
        if _looks_like_table_header_candidate(text):
            headers.append(text)
    return headers


def _looks_like_table_header_candidate(text: str) -> bool:
    compact = re.sub(r"\s+", "", text.strip())
    if not compact or len(compact) > 12:
        return False
    if re.search(r"\d|[.!?。]|입니다|합니다|하였다|추진|개선|운영", compact):
        return False
    return bool(re.fullmatch(r"[가-힣A-Za-z+/·()]{1,12}", compact))


def _split_structured_line(text: str) -> tuple[str, str]:
    label, content = _split_label_content(text)
    if label:
        return label, content
    match = re.match(r"^\(?([^()：:]{1,18})\)?\s*[：:]\s*(.+)$", text)
    if match:
        label = match.group(1).strip()
        if _structure_role_for_label(label):
            return label, match.group(2).strip()
    match = re.match(r"^\(([^)]+)\)\s*(.+)$", text)
    if match:
        label = match.group(1).strip()
        if _structure_role_for_label(label):
            return label, match.group(2).strip()
    return "", text


def _structure_role_for_label(label: str) -> str:
    normalized = re.sub(r"\s+", "", label.strip())
    if normalized in {"일시", "일시장소", "일시·장소", "일시‧장소", "일정", "추진일정"}:
        return "datetime"
    if normalized in {"장소"}:
        return "location"
    if normalized in {"참석자", "참석대상", "참석", "대상"}:
        return "attendees"
    if normalized in {"주요내용", "내용", "논의내용", "회의내용", "추진내용", "연구내용"}:
        return "main_content"
    if normalized in {"추진경과", "추진현황", "그간추진경과", "현황"}:
        return "progress"
    if normalized in {"향후계획", "향후일정", "후속조치", "조치사항", "협조사항", "검토사항"}:
        return "plan"
    if normalized in {"추진배경", "개요", "목적", "방식", "수행기관", "계약기간", "계약금액", "사업기간", "사업비", "관련근거"}:
        return "context"
    return ""


def _looks_like_section_heading(text: str) -> bool:
    normalized = text.strip()
    if normalized.startswith(("【", "<")) and normalized.endswith(("】", ">")):
        return True
    if re.match(r"^\(?[가-힣A-Za-z0-9·‧\s]{1,18}\)?$", normalized) and any(
        keyword in normalized for keyword in ("개요", "보고", "회의", "자문", "목적", "방식", "서비스")
    ):
        return True
    return False


def _looks_like_table_fragment(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    if len(compact) <= 2:
        return True
    if compact in {
        "구분",
        "대상",
        "계",
        "국장님",
        "과장님",
        "담당자",
        "일정",
        "내용",
        "분야",
        "인원",
        "시간",
        "장소",
        "비고",
        "소속",
        "성명",
        "약력",
        "현황+계획",
        "국회대응",
        "AI어시스턴트",
        "치안지식",
        "검색시스템",
    }:
        return True
    if "▵" in normalize_private_use_symbols(text) and len(text) <= 120:
        return True
    return False


def _lines_for_task(
    task: dict[str, str],
    source_lines: list[dict[str, Any]],
    *,
    source_structure: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    if task["work_type"] == "회의":
        datetime_text = " ".join(part for part in (task.get("date"), task.get("time")) if part).strip()
        location = str(task.get("location") or "").strip()
        attendees = str(task.get("attendees") or "").strip()
        meeting_content = _meeting_content_text(task)
        return [
            {
                "bullet": "•",
                "text": f"일시·장소 : {datetime_text or '일정 확인 필요'}"
                + (f" / {location}" if location else ""),
                "style_hint": "body",
            },
            {"bullet": "•", "text": f"참석자 : {attendees or '참석자 확인 중'}", "style_hint": "body"},
            {"bullet": "•", "text": f"주요내용 : {meeting_content}", "style_hint": "body"},
            {"bullet": "•", "text": "향후계획 : 회의 결과를 반영해 후속 조치 예정", "style_hint": "body"},
        ]
    structured_lines = _lines_for_task_from_reference_structure(task, source_structure or {})
    if structured_lines:
        return structured_lines
    if source_lines:
        lines: list[dict[str, str]] = []
        for source in source_lines[:4]:
            bullet = str(source.get("bullet") or "•")
            text = str(source.get("text") or "").strip()
            if not text:
                continue
            label = _line_label(text)
            lines.append(
                {
                    "bullet": bullet,
                    "text": f"{label} : {task['title']}" if label else task["title"],
                    "style_hint": str(source.get("style_hint") or "body"),
                }
            )
        if lines:
            return lines
    if task["work_type"] == "보고/자료작성":
        return [
            {"bullet": "•", "text": f"주요내용 : {task['title']}", "style_hint": "body"},
            {"bullet": "•", "text": "향후계획 : 검토 결과를 반영해 보고자료 보완", "style_hint": "body"},
        ]
    return [
        {"bullet": "•", "text": f"내용 : {task['title']}", "style_hint": "body"},
        {"bullet": "•", "text": "향후계획 : 세부 일정 확인 후 추진", "style_hint": "body"},
    ]


def _work_item(
    *,
    title: str,
    date_text: str,
    work_type: str,
    department: str,
    team: str,
    lines: list[dict[str, Any]],
    reference_id: str,
    structure: dict[str, Any] | None = None,
    reference_structure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_lines = [
        {
            "bullet": str(line.get("bullet") or ""),
            "text": str(line.get("text") or "").strip(),
            "style_hint": str(line.get("style_hint") or "body"),
        }
        for line in lines
        if str(line.get("text") or "").strip()
    ]
    generated_structure = _normalize_work_item_structure(
        lines=normalized_lines,
        explicit_structure=structure or {},
        reference_structure=reference_structure or {},
    )
    structure_validation = _validate_work_structure(
        generated_structure=generated_structure,
        reference_structure=reference_structure or {},
    )
    return {
        "업무명": title,
        "일자": date_text,
        "업무유형": work_type,
        "과명": department or "미래치안정책",
        "계명칭": team or "담당계",
        "본문줄목록": normalized_lines,
        "본문구조": generated_structure,
        "구조검증": structure_validation,
        "참조업무블록ID": reference_id,
        "항목": _legacy_items_from_lines(normalized_lines),
    }


def _lines_for_task_from_reference_structure(
    task: dict[str, str],
    structure: dict[str, Any],
) -> list[dict[str, str]]:
    if not structure:
        return []
    primary_layout = str(structure.get("primary_layout") or "")
    field_sequence = structure.get("field_sequence") if isinstance(structure.get("field_sequence"), list) else []
    if primary_layout == "field_list" and field_sequence:
        result: list[dict[str, str]] = []
        used_roles: set[str] = set()
        for field in field_sequence[:5]:
            if not isinstance(field, dict):
                continue
            role = str(field.get("role") or "")
            label = str(field.get("label") or _default_label_for_role(role) or "").strip()
            if not role or role in used_roles or not label:
                continue
            text = _structured_field_content_for_task(role, task)
            if not text:
                continue
            result.append({"bullet": "•", "text": f"{label} : {text}", "style_hint": "body"})
            used_roles.add(role)
        if result:
            return result
    if primary_layout == "grouped_items":
        groups = structure.get("groups") if isinstance(structure.get("groups"), list) else []
        result = []
        for group in groups[:4]:
            if not isinstance(group, dict):
                continue
            heading = str(group.get("heading") or "").strip()
            if not heading:
                continue
            result.append({"bullet": "", "text": heading, "style_hint": "subhead"})
            item_count = max(1, min(int(group.get("item_count") or 1), 3))
            for index in range(item_count):
                text = task["title"] if index == 0 else "세부 추진내용 확인 및 후속 조치 정리"
                result.append({"bullet": "▵", "text": text, "style_hint": "detail"})
        if result:
            return result
    return []


def _default_label_for_role(role: str) -> str:
    return {
        "datetime": "일시·장소",
        "location": "장소",
        "attendees": "참석자",
        "main_content": "주요내용",
        "progress": "추진현황",
        "plan": "향후계획",
        "context": "개요",
    }.get(role, "")


def _structured_field_content_for_task(role: str, task: dict[str, str]) -> str:
    if role == "datetime":
        datetime_text = " ".join(part for part in (task.get("date"), task.get("time")) if part).strip()
        location = str(task.get("location") or "").strip()
        return datetime_text + (f" / {location}" if location else "")
    if role == "location":
        return str(task.get("location") or "").strip()
    if role == "attendees":
        return str(task.get("attendees") or "").strip()
    if role == "main_content":
        return _meeting_content_text(task) if task.get("work_type") == "회의" else task["title"]
    if role == "plan":
        return "세부 추진내용 확인 후 후속 조치 예정"
    if role in {"progress", "context"}:
        return task["title"]
    return ""


def _normalize_work_item_structure(
    *,
    lines: list[dict[str, str]],
    explicit_structure: dict[str, Any],
    reference_structure: dict[str, Any],
) -> dict[str, Any]:
    if explicit_structure:
        structure = dict(explicit_structure)
        structure.setdefault("schema_version", "major_work_block_structure.v2")
        structure.setdefault("body_structure_version", 2)
        structure.setdefault("source", "llm")
        return structure
    line_objects = [
        MajorWorkLine(
            bullet=str(line.get("bullet") or ""),
            text=str(line.get("text") or ""),
            style_hint=str(line.get("style_hint") or "body"),
        )
        for line in lines
    ]
    structure = structure_major_work_lines(line_objects)
    if reference_structure:
        structure["reference_primary_layout"] = reference_structure.get("primary_layout") or ""
        structure["reference_traits"] = reference_structure.get("traits") or []
    structure.setdefault("source", "deterministic")
    return structure


def _validate_work_structure(
    *,
    generated_structure: dict[str, Any],
    reference_structure: dict[str, Any],
) -> dict[str, Any]:
    warnings: list[str] = []
    reference_layout = str(reference_structure.get("primary_layout") or "")
    generated_layout = str(generated_structure.get("primary_layout") or "")
    if reference_layout and generated_layout and reference_layout != generated_layout:
        warnings.append(f"참조 업무는 {reference_layout} 구조지만 생성 업무는 {generated_layout} 구조입니다.")
    if reference_layout == "grouped_items":
        reference_groups = reference_structure.get("groups") if isinstance(reference_structure.get("groups"), list) else []
        generated_groups = generated_structure.get("groups") if isinstance(generated_structure.get("groups"), list) else []
        if reference_groups and len(generated_groups) < len(reference_groups):
            warnings.append("참조 업무보다 생성 업무의 세부 묶음 수가 적습니다.")
    return {"status": "warning" if warnings else "ok", "warnings": warnings}


def _preferred_layout_for_task(task: dict[str, Any]) -> str:
    structure = task.get("structure") if isinstance(task.get("structure"), dict) else {}
    if structure.get("primary_layout"):
        return str(structure["primary_layout"])
    if task.get("work_type") == "회의":
        return "field_list"
    return ""


def _structure_prompt_summary(structure: dict[str, Any]) -> str:
    if not structure:
        return "없음"
    parts = [
        f"layout={structure.get('primary_layout') or 'unknown'}",
        f"traits={','.join(str(item) for item in structure.get('traits') or [])}",
    ]
    field_sequence = structure.get("field_sequence") if isinstance(structure.get("field_sequence"), list) else []
    if field_sequence:
        parts.append(
            "fields="
            + ",".join(str(field.get("label") or field.get("role") or "") for field in field_sequence if isinstance(field, dict))
        )
    groups = structure.get("groups") if isinstance(structure.get("groups"), list) else []
    if groups:
        parts.append(
            "groups="
            + ",".join(
                f"{group.get('heading')}({group.get('item_count')})"
                for group in groups
                if isinstance(group, dict)
            )
        )
    return "; ".join(part for part in parts if part)


def _meeting_content_text(task: dict[str, str]) -> str:
    title = str(task.get("title") or "").strip()
    raw_text = str(task.get("raw_text") or "").strip()
    if not raw_text:
        return f"{title} 개최 및 논의" if title else "회의 안건 논의"
    first_part = _clean_task_text(raw_text.split(",", 1)[0])
    first_part = _title_from_memo_chunk(first_part)
    if "회의" in first_part:
        return f"{first_part} 개최, 주요 안건 및 관계부서 협조사항 논의"
    return f"{first_part or title} 관련 주요 안건 및 관계부서 협조사항 논의"


def _resolved_task_date(date_text: str, basis: dict[str, Any]) -> str:
    text = str(date_text or "").strip()
    if not text:
        return "주중"
    if re.match(r"^\d{2}\.\d{2}", text):
        return text
    weekday_offsets = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4}
    if text not in weekday_offsets:
        return text
    duration = str(basis.get("duration") or "")
    match = re.search(r"(\d{2})\.(\d{2})\.", duration)
    if not match:
        return text
    month = int(match.group(1))
    day = int(match.group(2)) + weekday_offsets[text]
    try:
        year = _basis_year(basis)
        resolved = date(year, month, day)
    except ValueError:
        return text
    return f"{resolved.month:02d}.{resolved.day:02d}.({text})"


def _basis_year(basis: dict[str, Any]) -> int:
    basis_date = str(basis.get("기준일자") or "")
    match = re.search(r"[’']?(\d{2})\.", basis_date)
    if match:
        return 2000 + int(match.group(1))
    return date.today().year


def _payload_from_work_items(basis: dict[str, Any], work_items: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for item in work_items:
        department = str(item.pop("과명", "미래치안정책") or "미래치안정책")
        team = str(item.pop("계명칭", "담당계") or "담당계")
        grouped.setdefault(department, {}).setdefault(team, []).append(item)
    if not grouped:
        grouped = {
            "미래치안정책": {
                "담당계": [
                    _work_item(
                        title="다음 주 주요업무 정리",
                        date_text="주중",
                        work_type="기타",
                        department="미래치안정책",
                        team="담당계",
                        lines=[{"bullet": "•", "text": "업무 메모 확인 필요", "style_hint": "body"}],
                        reference_id="",
                    )
                ]
            }
        }
    return {
        "MM": str(basis.get("mm") or basis.get("MM") or ""),
        "weeknum": str(basis.get("weeknum") or ""),
        "duration": str(basis.get("duration") or ""),
        "기준일자": str(basis.get("기준일자") or ""),
        "과목록": [
            {
                "과명": department,
                "계목록": [
                    {"계명칭": team, "업무목록": items}
                    for team, items in teams.items()
                ],
            }
            for department, teams in grouped.items()
        ],
    }


def _legacy_items_from_lines(lines: list[dict[str, str]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for line in lines:
        bullet = line.get("bullet") or "•"
        text = line.get("text") or ""
        style_hint = line.get("style_hint") or "body"
        if style_hint == "subhead" and text.strip():
            items.append({"항목명": text.strip(), "항목내용": "", "세부내용": []})
            continue
        if bullet in {"-", "▵"} or style_hint == "detail":
            if not items:
                items.append({"항목명": "세부내용", "항목내용": "", "세부내용": []})
            items[-1].setdefault("세부내용", []).append({"세부내용텍스트": text})
            continue
        name, content = _split_label_content(text)
        if not name:
            name = _infer_legacy_item_label(text)
            content = text.strip()
        prefix = "" if bullet == "•" else bullet
        items.append(
            {
                "항목명": f"{prefix}{name}".strip() if name else prefix.strip() or "내용",
                "항목내용": content or ("" if name else text),
                "세부내용": [],
            }
        )
    return items or [{"항목명": "내용", "항목내용": "확인 필요", "세부내용": []}]


def _recommendation_from_block(block: MajorWorkBlock) -> dict[str, Any]:
    return {
        "recommendation_id": f"rec:{block.block_id}",
        "title": normalize_private_use_symbols(_followup_title(block.title)),
        "source_title": normalize_private_use_symbols(block.title),
        "work_type": block.work_type,
        "department": block.department,
        "team": block.team,
        "suggested_date": "주중",
        "reason": f"{block.source_label or '지난 주요업무'} 업무와 이어질 가능성이 있어요.",
        "source_block_id": block.block_id,
        "source_label": block.source_label,
        "source_session_id": block.source_session_id,
        "basis_start_date": block.basis_start_date,
        "basis_end_date": block.basis_end_date,
        "excerpt": normalize_private_use_symbols(" ".join(line.text for line in block.lines[:2]).strip())[:180],
        "confidence": 0.72,
    }


def _rank_recommendation_blocks(
    blocks: list[MajorWorkBlock],
    *,
    basis: dict[str, Any],
    department: str = "",
    team: str = "",
) -> list[MajorWorkBlock]:
    recent_start, recent_end = _recent_two_week_window_from_basis(basis)

    def score(block: MajorWorkBlock) -> tuple[int, str, str]:
        recency = block.updated_at or block.basis_start_date or ""
        rank = 0
        if recent_start and recent_end and _block_in_date_window(block, recent_start, recent_end):
            rank += 100
        if department and block.department == department:
            rank += 10
        if team and block.team == team:
            rank += 8
        return (rank, recency, block.title)

    recent_blocks = [
        block
        for block in blocks
        if not recent_start or not recent_end or _block_in_date_window(block, recent_start, recent_end)
    ]
    ranked_blocks = recent_blocks if recent_start and recent_end else blocks
    return sorted(ranked_blocks, key=score, reverse=True)


def _basis_start_date_from_payload(payload: dict[str, Any]) -> str:
    text = str(payload.get("기준일자") or "").strip()
    match = re.search(r"[’']?(\d{2,4})\.\s*(\d{1,2})\.\s*(\d{1,2})", text)
    if not match:
        return ""
    year = int(match.group(1))
    if year < 100:
        year += 2000
    try:
        return date(year, int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return ""


def _source_metadata_from_paragraphs(path: Path, paragraphs: list[str]) -> dict[str, str]:
    leading_text = "\n".join(text.strip() for text in paragraphs[:30] if text.strip())
    start_date, end_date = _document_week_dates(path=path, leading_text=leading_text)
    source_label = _source_label_from_dates(path.stem, start_date, end_date)
    return {
        "basis_start_date": start_date.isoformat() if start_date else "",
        "basis_end_date": end_date.isoformat() if end_date else "",
        "updated_at": start_date.isoformat() if start_date else "",
        "source_label": source_label,
        "source_scope": "shared",
        "user_id": "",
    }


def _document_week_dates(*, path: Path, leading_text: str) -> tuple[date | None, date | None]:
    year = _document_year(path.stem, leading_text)
    prefix_date = _filename_prefix_date(path.stem)
    content_candidates = [
        candidate
        for period in _periods_from_text(leading_text)
        if (candidate := _dates_from_period(period, year))[0] is not None
    ]
    if content_candidates:
        if prefix_date and len(content_candidates) > 1:
            return min(
                content_candidates,
                key=lambda candidate: abs((candidate[0] - prefix_date).days),  # type: ignore[operator]
            )
        if prefix_date and not _period_from_text(path.stem):
            return prefix_date, prefix_date + timedelta(days=4)
        return content_candidates[-1]
    header = re.search(r"[’']?(\d{2,4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.", leading_text)
    if header:
        parsed_year = int(header.group(1))
        if parsed_year < 100:
            parsed_year += 2000
        try:
            start = date(parsed_year, int(header.group(2)), int(header.group(3)))
            return start, start + timedelta(days=4)
        except ValueError:
            pass
    if prefix_date:
        filename_period = _period_from_text(path.stem)
        if filename_period:
            filename_dates = _dates_from_period(filename_period, year)
            if filename_dates[0] is not None and filename_dates[1] is not None:
                return filename_dates
        return prefix_date, prefix_date + timedelta(days=4)
    return None, None


def _dates_from_period(period: tuple[int, int, int, int], year: int | None) -> tuple[date | None, date | None]:
    if not year:
        return None, None
    start_month, start_day, end_month, end_day = period
    end_year = year + 1 if end_month < start_month else year
    try:
        return date(year, start_month, start_day), date(end_year, end_month, end_day)
    except ValueError:
        return None, None


def _document_year(stem: str, text: str) -> int | None:
    match = re.match(r"\D*(\d{2})(\d{2})(\d{2})", stem)
    if match:
        return 2000 + int(match.group(1))
    match = re.search(r"[’']?(\d{2,4})\.\s*\d{1,2}\.\s*\d{1,2}\.", text)
    if match:
        year = int(match.group(1))
        return 2000 + year if year < 100 else year
    return None


def _filename_prefix_date(stem: str) -> date | None:
    match = re.match(r"\D*(\d{2})(\d{2})(\d{2})", stem)
    if not match:
        return None
    try:
        return date(2000 + int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _period_from_text(text: str) -> tuple[int, int, int, int] | None:
    periods = _periods_from_text(text)
    return periods[-1] if periods else None


def _periods_from_text(text: str) -> list[tuple[int, int, int, int]]:
    patterns = (
        r"\((\d{2})(\d{2})\s*[-~]\s*(\d{2})(\d{2})\)",
        r"(\d{1,2})\.\s*(\d{1,2})\.\s*[~∼-]\s*(\d{1,2})\.\s*(\d{1,2})\.",
        r"(\d{1,2})\.\s*(\d{1,2})\s*[~∼-]\s*(\d{1,2})\.\s*(\d{1,2})",
    )
    periods: list[tuple[int, int, int, int]] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            values = tuple(int(match.group(index)) for index in range(1, 5))
            periods.append(values)  # type: ignore[arg-type]
    return periods


def _source_label_from_dates(stem: str, start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.month:02d}{start.day:02d}-{end.month:02d}{end.day:02d}"
    return _source_label_from_filename(stem)


def _stable_hwpx_block_id(*, path: Path, title: str, lines: list[MajorWorkLine], index: int) -> str:
    body = "\n".join([title, *(line.text for line in lines)])
    digest = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]
    source_key = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
    return f"hwpx:{source_key}:{index}:{digest}"


def _previous_week_start_from_basis(basis: dict[str, Any]) -> str:
    start = _basis_start_date_from_payload({"기준일자": basis.get("기준일자")})
    if not start:
        return ""
    try:
        return (date.fromisoformat(start) - timedelta(days=7)).isoformat()
    except ValueError:
        return ""


def _recent_two_week_window_from_basis(basis: dict[str, Any]) -> tuple[date | None, date | None]:
    start = _basis_start_date_from_payload({"기준일자": basis.get("기준일자")})
    if not start:
        return None, None
    try:
        basis_start = date.fromisoformat(start)
    except ValueError:
        return None, None
    return basis_start - timedelta(days=14), basis_start - timedelta(days=1)


def _block_in_date_window(block: MajorWorkBlock, start: date, end: date) -> bool:
    for raw_value in (block.basis_start_date, block.updated_at[:10] if block.updated_at else ""):
        if not raw_value:
            continue
        try:
            value = date.fromisoformat(raw_value)
        except ValueError:
            continue
        if start <= value <= end:
            return True
    return False


def _dedupe_blocks(blocks: list[MajorWorkBlock]) -> list[MajorWorkBlock]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[MajorWorkBlock] = []
    for block in blocks:
        key = (
            block.source_scope,
            block.user_id,
            block.basis_start_date,
            block.department,
            block.team,
            re.sub(r"\s+", " ", block.title),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(block)
    return unique


def _source_label_from_payload(payload: dict[str, Any]) -> str:
    month = str(payload.get("MM") or payload.get("mm") or "").strip()
    week = str(payload.get("weeknum") or "").strip()
    return f"{month}월 {week}".strip() or "저장된 주요업무"


def _source_label_from_filename(stem: str) -> str:
    match = re.search(r"(\d{4})[-_]?(\d{4})", stem)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return stem


def _is_department_line(text: str) -> bool:
    normalized = text.replace(" ", "")
    if len(normalized) > 12:
        return False
    return normalized in {
        "미래치안정책",
        "정보화기반",
        "장비운영",
        "데이터정책",
        "과학치안산업",
        "과학치안진흥센터",
        "과학기술개발진흥",
    }


def _is_team_heading(text: str) -> bool:
    normalized = text.replace(" ", "")
    if not normalized or len(normalized) > 24:
        return False
    if normalized.endswith(("계", "팀", "센터")):
        return True
    return normalized in {
        "AI정책계",
        "AI융합계",
        "미래치안기획계",
        "연구개발지원계",
        "데이터기획계",
        "데이터운영계",
        "장비정책계",
        "장비운영계",
        "정보화관리계",
        "정보화기반계",
        "정보시스템운영계",
        "정보화보안계",
        "안전기술개발계",
    }


def _is_embedded_detail_title(title: str) -> bool:
    match = re.match(r"^\(([^)]+)\)", title.strip())
    if not match:
        return False
    label = re.sub(r"\s+", "", match.group(1))
    return label in {
        "수행기관",
        "계약기간",
        "계약금액",
        "연구내용",
        "사업기간",
        "사업비",
        "주요내용",
        "추진내용",
        "향후계획",
        "관련근거",
    }


def _style_hint_for_bullet(bullet: str) -> str:
    bullet = normalize_private_use_symbols(bullet)
    if bullet in {"※"}:
        return "note"
    if bullet in {"-", "▵", "▸"}:
        return "detail"
    if bullet in {"①", "②", "③", "④", "⑤"}:
        return "numbered"
    return "body"


def _clean_task_text(text: str) -> str:
    text = normalize_private_use_symbols(text)
    return re.sub(r"\s+", " ", text.strip(" -•◦▵▸\t\r\n")).strip()


def _major_work_llm_max_tokens() -> int | None:
    raw_value = (os.getenv(MAJOR_WORK_LLM_MAX_TOKENS_ENV) or "").strip()
    if not raw_value:
        return DEFAULT_MAJOR_WORK_LLM_MAX_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_MAJOR_WORK_LLM_MAX_TOKENS
    return value if value > 0 else None


def normalize_private_use_symbols(text: str) -> str:
    return text.translate(PRIVATE_USE_SYMBOL_TRANSLATION)


def _split_memo_task_chunks(memo: str) -> list[str]:
    raw_parts = [
        _clean_task_text(part)
        for part in re.split(r"[\n;]+|(?:\s+그리고\s+)|(?:\s+또\s+)|,", memo)
    ]
    chunks: list[str] = []
    for part in raw_parts:
        if not part:
            continue
        if chunks and _looks_like_memo_detail(part, chunks[-1]):
            chunks[-1] = f"{chunks[-1]}, {part}"
        else:
            chunks.append(part)
    return chunks


def _looks_like_memo_detail(part: str, previous: str) -> bool:
    normalized = part.replace(" ", "")
    if re.match(r"^(장소|일시|시간|참석자|참석|대상|내용|안건|회의실|명단)", normalized):
        return True
    if "회의" in previous and any(keyword in normalized for keyword in ("장소", "회의실", "참석", "명단")):
        return True
    return False


def _title_from_memo_chunk(chunk: str) -> str:
    first_part = _clean_task_text(chunk.split(",", 1)[0])
    first_part = re.sub(r"^(월요일|화요일|수요일|목요일|금요일|토요일|일요일|월|화|수|목|금)\s*", "", first_part)
    first_part = re.sub(r"^\d{1,2}:\d{2}\s*", "", first_part)
    first_part = re.sub(r"^\d{1,2}시(?:\s*\d{1,2}분)?\s*", "", first_part)
    return first_part or _clean_task_text(chunk)


def _time_hint(text: str) -> str:
    if match := re.search(r"\b([0-2]?\d):([0-5]\d)\b", text):
        return f"{int(match.group(1)):02d}:{match.group(2)}"
    if match := re.search(r"\b([0-2]?\d)시\s*([0-5]?\d)?분?", text):
        minute = int(match.group(2) or 0)
        return f"{int(match.group(1)):02d}:{minute:02d}"
    return ""


def _location_hint(text: str) -> str:
    if match := re.search(r"(?:장소|회의실)\s*[:：]?\s*([^,;]+)", text):
        location = _clean_task_text(match.group(1))
        return re.sub(r"^(장소\s*)?", "", location).strip()
    return ""


def _attendees_hint(text: str) -> str:
    if match := re.search(r"(참석자|참석|대상)\s*[:：]?\s*([^,;]+)", text):
        return _clean_task_text(match.group(2))
    return ""


def _date_hint(text: str) -> str:
    if match := re.search(r"([01]?\d)[./월]\s*([0-3]?\d)", text):
        return f"{int(match.group(1)):02d}.{int(match.group(2)):02d}"
    for keyword, value in (("월요일", "월"), ("화요일", "화"), ("수요일", "수"), ("목요일", "목"), ("금요일", "금"), ("주중", "주중"), ("계속", "계속")):
        if keyword in text:
            return value
    return ""


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in re.split(r"[^0-9A-Za-z가-힣]+", text)
        if len(token) >= 2
    }


def _line_label(text: str) -> str:
    label, _content = _split_label_content(text)
    if label and len(label) <= 12:
        return label
    for candidate in ("주요내용", "내용", "향후계획", "일시·장소", "참석자"):
        if candidate in text:
            return candidate
    return ""


def _split_label_content(text: str) -> tuple[str, str]:
    match = re.match(r"^\s*\(?([A-Za-z가-힣·\s]{1,16})\)?\s*:\s+(.+)$", text)
    if match:
        label = match.group(1).strip()
        if _is_major_work_line_label(label):
            return label, match.group(2).strip()
    if " : " in text:
        label, content = text.split(" : ", 1)
        label = label.strip("() ")
        if _is_major_work_line_label(label):
            return label, content.strip()
    return "", text.strip()


def _is_major_work_line_label(label: str) -> bool:
    normalized = re.sub(r"\s+", "", label.strip())
    if not normalized or re.search(r"\d", normalized):
        return False
    known_labels = {
        "일시",
        "일시장소",
        "일시·장소",
        "장소",
        "참석자",
        "참석대상",
        "주요내용",
        "내용",
        "추진내용",
        "향후계획",
        "후속조치",
        "조치사항",
        "협조사항",
        "검토사항",
    }
    return normalized in known_labels or len(normalized) <= 8


def _infer_legacy_item_label(text: str) -> str:
    if re.search(r"\b\d{1,2}\s*:\s*\d{2}\b", text) or any(
        keyword in text for keyword in ("회의실", "장소", "에서")
    ):
        return "일시·장소"
    if "참석" in text or "명단" in text:
        return "참석자"
    return "내용"


def _followup_title(title: str) -> str:
    normalized = re.sub(r"\([^)]*\)\s*$", "", title).strip()
    if any(keyword in normalized for keyword in ("점검", "검토", "작성", "보고", "추진")):
        return f"{normalized} 후속 조치"
    return f"{normalized} 추진 상황 점검"


def _week_number_name(monday: date) -> str:
    first_day = monday.replace(day=1)
    week_index = ((monday.day + first_day.weekday() - 1) // 7) + 1
    names = {1: "첫째주", 2: "둘째주", 3: "셋째주", 4: "넷째주", 5: "다섯째주", 6: "여섯째주"}
    return names.get(week_index, f"{week_index}주")
