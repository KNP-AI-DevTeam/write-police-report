"""Page-count reduction workflow for natural-language chat editing."""

from __future__ import annotations

import copy
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.session_store import EditorSession
from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.domain import DocumentPatch, PatchPreview
from hwp_fit_mcp.generation.edit_rewrite import (
    EditRewriteProvider,
    EditRewriteRequest,
    get_edit_rewrite_provider,
)
from hwp_fit_mcp.generation.preview_patch import build_patch, preview_for_patch
from hwp_fit_mcp.layout.height_estimator import DocumentHeightEstimate, estimate_hwpx_document_height
from hwp_fit_mcp.orchestrator.executor import validate_tool_plan
from hwp_fit_mcp.orchestrator.models import (
    PageFitDiagnostics,
    PageFitExecutionResult,
    ToolExecutionResult,
)
from hwp_fit_mcp.orchestrator.planner import (
    PageFitPlanner,
    PageFitPlannerRequest,
    get_page_fit_planner,
)
from hwp_fit_mcp.preview import set_value_by_json_path
from hwp_fit_mcp.templates.identity import PRESS_RELEASE_TEMPLATE_ID, is_template_id
from hwp_fit_mcp.template_engine import TemplateRenderOptions, assemble_template


class PageFitError(ValueError):
    """Raised when a page-fit proposal cannot be produced safely."""


@dataclass(frozen=True)
class ChatTarget:
    json_path: str
    text: str | None = None


@dataclass(frozen=True)
class _CompressionCandidate:
    json_path: str
    text: str
    score: int
    paragraph_id: str | None = None


def run_page_fit_plan(
    session: EditorSession,
    instruction: str,
    *,
    current_payload: dict[str, Any],
    attached_target: Any | None = None,
    reference_snippets: list[str] | None = None,
    rewrite_provider: EditRewriteProvider | None = None,
    planner_provider: PageFitPlanner | None = None,
    render_options: TemplateRenderOptions | None = None,
) -> PageFitExecutionResult:
    """Create a preview-first payload/spacing proposal for reducing page count."""

    before = estimate_hwpx_document_height(session.hwpx_path)
    target_page_count, explicit_target = _resolve_target_page_count(instruction, before)
    if before.estimated_page_count <= target_page_count:
        return PageFitExecutionResult(
            status="page_fit_failed",
            summary=f"현재 문서는 이미 {target_page_count}쪽 안에 들어올 것으로 보여요.",
            before_payload=current_payload,
            after_payload=current_payload,
            diagnostics=PageFitDiagnostics(
                before_page_count=before.estimated_page_count,
                after_page_count=before.estimated_page_count,
                target_page_count=target_page_count,
                before_overflow_hwpunit=before.overflow_hwpunit,
                after_overflow_hwpunit=before.overflow_hwpunit,
                improved=False,
                target_met=True,
            ),
        )

    planner = planner_provider or get_page_fit_planner()
    plan = planner.plan(
        PageFitPlannerRequest(
            instruction=instruction,
            template_id=session.template_id,
            current_page_count=before.estimated_page_count,
            target_page_count=target_page_count,
            has_selected_target=attached_target is not None,
            reference_snippets=list(reference_snippets or []),
        )
    )
    try:
        validate_tool_plan(plan)
    except Exception as exc:
        raise PageFitError(str(exc)) from exc

    tool_results = [
        ToolExecutionResult(
            tool="inspect_document",
            status="ok",
            summary=f"현재 예상 {before.estimated_page_count}쪽, 목표 {target_page_count}쪽",
        ),
        ToolExecutionResult(
            tool="estimate_page_count",
            status="ok",
            output=before.model_dump(mode="json", exclude={"paragraph_estimates"}),
        ),
    ]

    candidates = _select_compression_candidates(
        current_payload,
        attached_target=attached_target,
        max_candidates=4,
    )
    tool_results.append(
        ToolExecutionResult(
            tool="select_compression_candidates",
            status="ok" if candidates else "failed",
            summary=f"축약 후보 {len(candidates)}곳을 찾았어요.",
            output={"json_paths": [candidate.json_path for candidate in candidates]},
        )
    )
    if not candidates:
        raise PageFitError("줄일 수 있는 텍스트 후보를 찾지 못했어요.")

    resolved_rewrite_provider = rewrite_provider or get_edit_rewrite_provider()
    after_payload = copy.deepcopy(current_payload)
    changed_paths: list[str] = []
    rewrite_warnings: list[str] = []
    provider_name = getattr(resolved_rewrite_provider, "provider_name", "rewrite")
    provider_model: str | None = None
    for candidate in candidates:
        rewritten = resolved_rewrite_provider.rewrite(
            EditRewriteRequest(
                current_text=candidate.text,
                selected_text=candidate.text,
                json_path=candidate.json_path,
                template_id=session.template_id,
                instruction=_rewrite_instruction(
                    instruction=instruction,
                    target_page_count=target_page_count,
                    current_page_count=before.estimated_page_count,
                ),
                reference_snippets=list(reference_snippets or []),
            )
        )
        provider_model = provider_model or rewritten.model
        rewrite_warnings.extend(rewritten.warnings)
        replacement_text = rewritten.replacement_text.strip()
        if replacement_text and replacement_text != candidate.text.strip() and len(replacement_text) < len(candidate.text.strip()):
            after_payload = set_value_by_json_path(after_payload, candidate.json_path, replacement_text)
            changed_paths.append(candidate.json_path)

    tool_results.append(
        ToolExecutionResult(
            tool="rewrite_text_for_fit",
            status="ok" if changed_paths else "failed",
            summary=f"문구 {len(changed_paths)}곳을 줄였어요.",
            output={"changed_paths": changed_paths},
        )
    )
    if not changed_paths:
        raise PageFitError("문구를 줄인 수정안을 만들지 못했어요.")

    base_render_options = render_options or TemplateRenderOptions(include_header_table=True)
    text_only_render_options = base_render_options.model_copy(
        update={"auto_spacing_line_reduction": False}
    )
    after = _estimate_candidate_payload_height(
        session=session,
        payload=after_payload,
        render_options=text_only_render_options,
    )
    diagnostics = PageFitDiagnostics(
        before_page_count=before.estimated_page_count,
        after_page_count=after.estimated_page_count,
        target_page_count=target_page_count,
        before_overflow_hwpunit=before.overflow_hwpunit,
        after_overflow_hwpunit=after.overflow_hwpunit,
        improved=(
            after.estimated_page_count < before.estimated_page_count
            or after.estimated_content_height_hwpunit < before.estimated_content_height_hwpunit
        ),
        target_met=after.estimated_page_count <= target_page_count,
    )
    patch: DocumentPatch | None = None
    patch_preview: PatchPreview | None = None
    effective_render_options = text_only_render_options
    spacing_summary = "문구 축약만으로 목표에 들어와 자간 조정은 건너뛰었어요."
    spacing_status = "skipped"
    if not diagnostics.target_met:
        if base_render_options.auto_spacing_line_reduction:
            patch, patch_preview = _first_spacing_patch(
                session,
                changed_paths,
                max_negative_spacing=base_render_options.max_negative_spacing,
            )
            if patch is not None:
                effective_render_options = base_render_options
                spacing_status = "ok"
                spacing_summary = "문구 축약만으로는 부족해 설정된 자간 조정 후보를 함께 준비했어요."
                after = _estimate_candidate_payload_height(
                    session=session,
                    payload=after_payload,
                    render_options=effective_render_options,
                )
                diagnostics = PageFitDiagnostics(
                    before_page_count=before.estimated_page_count,
                    after_page_count=after.estimated_page_count,
                    target_page_count=target_page_count,
                    before_overflow_hwpunit=before.overflow_hwpunit,
                    after_overflow_hwpunit=after.overflow_hwpunit,
                    improved=(
                        after.estimated_page_count < before.estimated_page_count
                        or after.estimated_content_height_hwpunit < before.estimated_content_height_hwpunit
                    ),
                    target_met=after.estimated_page_count <= target_page_count,
                )
            else:
                spacing_summary = "문구 축약 뒤에는 추가 자간 조정 후보를 만들지 않았어요."
        else:
            spacing_summary = "문구 축약 뒤 자동 자간 조정은 꺼져 있어 추가 후보를 만들지 않았어요."
    tool_results.append(
        ToolExecutionResult(
            tool="propose_spacing_patch",
            status=spacing_status,
            summary=spacing_summary,
        )
    )
    tool_results.extend(
        [
            ToolExecutionResult(tool="preview_payload_patch", status="ok", summary="수정 미리보기를 만들었어요."),
            ToolExecutionResult(
                tool="verify_page_fit",
                status="ok",
                output=after.model_dump(mode="json", exclude={"paragraph_estimates"}),
            ),
        ]
    )
    if not diagnostics.improved:
        raise PageFitError("문구를 줄였지만 예상 페이지 수나 문서 높이가 개선되지 않았어요.")

    status = "page_fit_ready" if diagnostics.target_met else "page_fit_partial"
    summary = _summary_for_diagnostics(diagnostics, used_spacing_patch=patch is not None)
    warnings = list(rewrite_warnings)
    if not diagnostics.target_met:
        warnings.append(
            f"목표 {target_page_count}쪽에는 아직 못 미치지만 예상 페이지 수가 "
            f"{before.estimated_page_count}쪽에서 {after.estimated_page_count}쪽으로 줄었어요."
        )
    return PageFitExecutionResult(
        status=status,
        summary=summary,
        before_payload=current_payload,
        after_payload=after_payload,
        changed_paths=changed_paths,
        warnings=warnings,
        diagnostics=diagnostics,
        patch=patch,
        patch_preview=patch_preview,
        provider_name=provider_name,
        provider_model=provider_model,
        provider_reason=plan.reason or None,
        render_options=effective_render_options.model_dump(mode="json"),
        tool_results=tool_results,
    )


def _resolve_target_page_count(instruction: str, before: DocumentHeightEstimate) -> tuple[int, bool]:
    explicit = _explicit_target_page_count(instruction)
    if explicit is not None:
        return explicit, True
    return max(before.estimated_page_count - 1, 1), False


def _explicit_target_page_count(instruction: str) -> int | None:
    normalized = instruction.replace(" ", "")
    match = re.search(r"(\d+)\s*(?:쪽|페이지|page)", instruction, flags=re.IGNORECASE)
    if match:
        return max(int(match.group(1)), 1)
    korean_numbers = {
        "한쪽": 1,
        "한페이지": 1,
        "두쪽": 2,
        "두페이지": 2,
        "세쪽": 3,
        "세페이지": 3,
        "네쪽": 4,
        "네페이지": 4,
    }
    for token, value in korean_numbers.items():
        if token in normalized:
            return value
    return None


def _select_compression_candidates(
    payload: dict[str, Any],
    *,
    attached_target: Any | None,
    max_candidates: int,
) -> list[_CompressionCandidate]:
    candidates = [
        _CompressionCandidate(json_path=path, text=text, score=len(text))
        for path, text in _iter_string_leaf_paths(payload)
        if len(text.strip()) >= 20 and not _looks_like_metadata_path(path)
    ]
    selected_path = getattr(attached_target, "json_path", None)
    if isinstance(attached_target, dict):
        selected_path = attached_target.get("json_path")
    selected: list[_CompressionCandidate] = []
    if selected_path:
        for candidate in candidates:
            if candidate.json_path == selected_path:
                selected.append(candidate)
                break
    remaining = [candidate for candidate in candidates if candidate.json_path not in {item.json_path for item in selected}]
    balanced = _balanced_long_candidates(remaining, max(max_candidates - len(selected), 0))
    return [*selected, *balanced][:max_candidates]


def _balanced_long_candidates(
    candidates: list[_CompressionCandidate],
    limit: int,
) -> list[_CompressionCandidate]:
    if limit <= 0 or not candidates:
        return []
    if len(candidates) <= limit:
        return sorted(candidates, key=lambda item: item.score, reverse=True)
    bucket_size = max(len(candidates) // limit, 1)
    selected: list[_CompressionCandidate] = []
    for index in range(0, len(candidates), bucket_size):
        bucket = candidates[index:index + bucket_size]
        if bucket:
            selected.append(max(bucket, key=lambda item: item.score))
        if len(selected) >= limit:
            break
    return selected


def _first_spacing_patch(
    session: EditorSession,
    changed_paths: list[str],
    *,
    max_negative_spacing: int,
) -> tuple[DocumentPatch | None, PatchPreview | None]:
    if is_template_id(session.template_id, PRESS_RELEASE_TEMPLATE_ID):
        return None, None
    try:
        document = load_document_from_source(session.hwpx_path)
    except Exception:
        return None, None
    paragraphs = _paragraphs_for_changed_paths(session=session, changed_paths=changed_paths)
    paragraphs.extend(
        paragraph
        for paragraph in document.paragraphs
        if paragraph.paragraph_id not in {item.paragraph_id for item in paragraphs}
    )
    for paragraph in paragraphs:
        if not paragraph.text.strip():
            continue
        suggested_spacing = paragraph.style_profile.spacing - 1
        suggested_spacing = max(suggested_spacing, max_negative_spacing)
        if suggested_spacing == paragraph.style_profile.spacing:
            continue
        patch = build_patch(paragraph, suggested_spacing=suggested_spacing)
        if patch.operations:
            return patch, preview_for_patch(paragraph, patch)
    return None, None


def _paragraphs_for_changed_paths(
    *,
    session: EditorSession,
    changed_paths: list[str],
) -> list[Any]:
    if not changed_paths or not session.preview_path.exists():
        return []
    try:
        from hwp_fit_mcp.preview.models import PreviewDocument

        document = load_document_from_source(session.hwpx_path)
        preview = PreviewDocument.model_validate_json(session.preview_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    paragraphs = []
    for json_path in changed_paths:
        paragraph_id = _paragraph_id_for_json_path(preview.model_dump(mode="json"), json_path)
        if not paragraph_id:
            continue
        try:
            paragraphs.append(get_paragraph_by_id(document, paragraph_id))
        except Exception:
            continue
    return paragraphs


def _paragraph_id_for_json_path(node: Any, json_path: str) -> str | None:
    if isinstance(node, dict):
        if node.get("json_path") == json_path and node.get("paragraph_id"):
            return str(node["paragraph_id"])
        for key in ("pages", "blocks", "rows", "cells", "paragraphs", "nested_tables", "content_items"):
            found = _paragraph_id_for_json_path(node.get(key), json_path)
            if found:
                return found
        found = _paragraph_id_for_json_path(node.get("table"), json_path)
        if found:
            return found
        found = _paragraph_id_for_json_path(node.get("paragraph"), json_path)
        if found:
            return found
    if isinstance(node, list):
        for item in node:
            found = _paragraph_id_for_json_path(item, json_path)
            if found:
                return found
    return None


def _estimate_candidate_payload_height(
    *,
    session: EditorSession,
    payload: dict[str, Any],
    render_options: TemplateRenderOptions | None,
) -> DocumentHeightEstimate:
    resolved_render_options = render_options or TemplateRenderOptions(include_header_table=True)
    with tempfile.TemporaryDirectory(prefix=f"hwp-pretext-page-fit-{session.session_id}-") as temp_dir:
        output_path = Path(temp_dir) / "candidate.hwpx"
        assemble_template(
            session.template_dir,
            payload,
            output_path=output_path,
            render_options=resolved_render_options,
        )
        return estimate_hwpx_document_height(output_path)


def _rewrite_instruction(
    *,
    instruction: str,
    target_page_count: int,
    current_page_count: int,
) -> str:
    return (
        f"{instruction}\n\n"
        f"현재 문서는 약 {current_page_count}쪽이고 목표는 {target_page_count}쪽입니다. "
        "선택된 텍스트 하나만 의미를 유지하며 더 짧게 줄이세요. "
        "표 구조, JSON 경로, 항목 기호는 바꾸지 마세요."
    )


def _summary_for_diagnostics(
    diagnostics: PageFitDiagnostics,
    *,
    used_spacing_patch: bool,
) -> str:
    if diagnostics.target_met:
        if not used_spacing_patch:
            return (
                f"문구를 줄여 목표 {diagnostics.target_page_count}쪽 안에 "
                "들어오도록 수정안을 준비했어요."
            )
        return (
            f"문구를 줄이고 자간 조정 후보를 더해 목표 {diagnostics.target_page_count}쪽 안에 "
            "들어오도록 수정안을 준비했어요."
        )
    return (
        f"문구를 줄여 예상 페이지 수를 {diagnostics.before_page_count}쪽에서 "
        f"{diagnostics.after_page_count}쪽으로 낮춘 수정안을 준비했어요."
    )


def _iter_string_leaf_paths(value: Any, prefix: str = ""):
    if isinstance(value, str):
        yield prefix, value
        return
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from _iter_string_leaf_paths(child, child_prefix)
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            yield from _iter_string_leaf_paths(child, f"{prefix}[{index}]")


def _looks_like_metadata_path(path: str) -> bool:
    return path in {"부서명", "작성일자"} or path.endswith(".부서명") or path.endswith(".작성일자")
