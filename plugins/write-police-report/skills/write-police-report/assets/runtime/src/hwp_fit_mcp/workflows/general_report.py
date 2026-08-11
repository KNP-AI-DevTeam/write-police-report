"""Artifact-producing workflows for JSON-first general report generation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.generation.openai_report_draft import generate_general_report_draft
from hwp_fit_mcp.generation.openai_target_page_adjust import (
    adjust_general_report_draft_with_openai,
)
from hwp_fit_mcp.generation.report_models import GeneralReportDraft
from hwp_fit_mcp.generation.target_page_adjust import (
    adjust_general_report_draft_for_target_pages,
)
from hwp_fit_mcp.layout.render_measurement import (
    RenderedHwpxMeasurement,
    measure_rendered_hwpx,
)
from hwp_fit_mcp.runtime_paths import project_path, project_root, template_root
from hwp_fit_mcp.template_engine import TemplateRenderOptions, assemble_template
from hwp_fit_mcp.template_engine.general_report_draft import general_report_draft_to_payload

REPO_ROOT = project_root()
DEFAULT_GENERAL_REPORT_TEMPLATE_DIR = template_root() / "일반보고"
DEFAULT_REPORT_LOGIC_SMOKE_OUTPUT_DIR = project_path("output", "report_logic_smoke")
HP_NS = {"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
GENERAL_REPORT_SMOKE_CASES = (
    "json_basic_no_table",
    "json_with_tables",
    "json_notes_footnotes_lists",
    "height_one_page_fit",
    "height_two_page_overflow",
    "openai_live_smoke",
    "workflow_overflow_preview",
)
OfflineCaseId = Literal[
    "json_basic_no_table",
    "json_with_tables",
    "json_notes_footnotes_lists",
    "height_one_page_fit",
    "height_two_page_overflow",
    "workflow_overflow_preview",
]


@dataclass(frozen=True)
class GeneralReportWorkflowResult:
    """Paths and warnings emitted by one general-report workflow run."""

    case_id: str
    output_dir: Path
    source_path: Path
    draft_path: Path | None
    assembly_payload_path: Path | None
    assembled_hwpx_path: Path | None
    analysis_path: Path | None
    overflow_path: Path | None
    height_estimate_path: Path | None
    fit_preview_path: Path | None
    render_measurement_path: Path | None
    patch_preview_path: Path | None
    manifest_path: Path
    status: Literal["ok", "failed", "skipped"] = "ok"
    warnings: tuple[str, ...] = ()
    validation_summary: dict[str, Any] | None = None
    layout_summary: dict[str, Any] | None = None

    def model_dump(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "output_dir": str(self.output_dir),
            "source_path": str(self.source_path),
            "draft_path": str(self.draft_path) if self.draft_path else None,
            "assembly_payload_path": (
                str(self.assembly_payload_path) if self.assembly_payload_path else None
            ),
            "assembled_hwpx_path": (
                str(self.assembled_hwpx_path) if self.assembled_hwpx_path else None
            ),
            "analysis_path": str(self.analysis_path) if self.analysis_path else None,
            "overflow_path": str(self.overflow_path) if self.overflow_path else None,
            "height_estimate_path": (
                str(self.height_estimate_path) if self.height_estimate_path else None
            ),
            "fit_preview_path": str(self.fit_preview_path) if self.fit_preview_path else None,
            "render_measurement_path": (
                str(self.render_measurement_path) if self.render_measurement_path else None
            ),
            "patch_preview_path": str(self.patch_preview_path) if self.patch_preview_path else None,
            "manifest_path": str(self.manifest_path),
            "warnings": list(self.warnings),
            "validation_summary": self.validation_summary or {},
            "layout_summary": self.layout_summary or {},
        }


@dataclass(frozen=True)
class TargetPageAttempt:
    """One generate/assemble/measure attempt in target-page report generation."""

    attempt_index: int
    output_dir: Path
    draft_path: Path
    assembly_payload_path: Path
    assembled_hwpx_path: Path
    render_measurement_path: Path
    manifest_path: Path
    page_count: int
    target_met: bool
    adjustment: Literal["initial", "compressed", "expanded"]
    adjustment_provider: Literal["none", "local", "openai"] = "none"
    warnings: tuple[str, ...] = ()

    def model_dump(self) -> dict[str, Any]:
        return {
            "attempt_index": self.attempt_index,
            "output_dir": str(self.output_dir),
            "draft_path": str(self.draft_path),
            "assembly_payload_path": str(self.assembly_payload_path),
            "assembled_hwpx_path": str(self.assembled_hwpx_path),
            "render_measurement_path": str(self.render_measurement_path),
            "manifest_path": str(self.manifest_path),
            "page_count": self.page_count,
            "target_met": self.target_met,
            "adjustment": self.adjustment,
            "adjustment_provider": self.adjustment_provider,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class TargetPageGeneralReportResult:
    """Result of exact target-page general-report generation."""

    status: Literal["ok", "failed"]
    output_dir: Path
    target_page_count: int
    final_page_count: int | None
    target_met: bool
    attempts: tuple[TargetPageAttempt, ...]
    final_draft_path: Path | None
    final_assembled_hwpx_path: Path | None
    final_render_measurement_path: Path | None
    manifest_path: Path
    warnings: tuple[str, ...] = ()
    error: str | None = None

    def model_dump(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "output_dir": str(self.output_dir),
            "target_page_count": self.target_page_count,
            "final_page_count": self.final_page_count,
            "target_met": self.target_met,
            "attempts": [attempt.model_dump() for attempt in self.attempts],
            "final_draft_path": str(self.final_draft_path) if self.final_draft_path else None,
            "final_assembled_hwpx_path": (
                str(self.final_assembled_hwpx_path) if self.final_assembled_hwpx_path else None
            ),
            "final_render_measurement_path": (
                str(self.final_render_measurement_path)
                if self.final_render_measurement_path
                else None
            ),
            "manifest_path": str(self.manifest_path),
            "warnings": list(self.warnings),
            "error": self.error,
        }


def generate_target_page_general_report(
    source_text: str,
    *,
    output_dir: str | Path,
    target_page_count: int = 1,
    max_attempts: int = 3,
    draft: GeneralReportDraft | dict[str, Any] | None = None,
    live_openai: bool = False,
    live_adjustment: bool = False,
    model: str | None = None,
    adjustment_model: str | None = None,
    timeout_seconds: float | None = None,
    reference_snippets: list[str] | None = None,
    template_dir: str | Path = DEFAULT_GENERAL_REPORT_TEMPLATE_DIR,
    include_header_table: bool = True,
) -> TargetPageGeneralReportResult:
    """Generate a general report that aims for exactly *target_page_count* pages."""

    if not 1 <= target_page_count <= 3:
        raise ValueError("target_page_count must be between 1 and 3.")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1.")

    resolved_output_dir = Path(output_dir).expanduser().resolve()
    resolved_output_dir.mkdir(parents=True, exist_ok=True)
    source_path = resolved_output_dir / "source.txt"
    source_path.write_text(source_text, encoding="utf-8")
    manifest_path = resolved_output_dir / "manifest.json"
    warnings: list[str] = []

    if draft is not None:
        current_draft = (
            draft
            if isinstance(draft, GeneralReportDraft)
            else GeneralReportDraft.model_validate(draft)
        )
    elif live_openai:
        current_draft = generate_general_report_draft(
            source_text,
            model=model,
            timeout_seconds=timeout_seconds,
        )
    else:
        current_draft = _offline_draft_for_case("json_basic_no_table")
        warnings.append("live_openai=False이므로 내장 일반보고 초안을 사용했습니다.")

    attempts: list[TargetPageAttempt] = []
    last_measurement: RenderedHwpxMeasurement | None = None
    adjustment: Literal["initial", "compressed", "expanded"] = "initial"
    adjustment_provider: Literal["none", "local", "openai"] = "none"
    for attempt_index in range(1, max_attempts + 1):
        attempt_dir = resolved_output_dir / f"attempt-{attempt_index:02d}"
        attempt = _run_target_page_attempt(
            source_text=source_text,
            draft=current_draft,
            output_dir=attempt_dir,
            attempt_index=attempt_index,
            target_page_count=target_page_count,
            adjustment=adjustment,
            adjustment_provider=adjustment_provider,
            template_dir=template_dir,
            include_header_table=include_header_table,
        )
        attempts.append(attempt)
        last_measurement = RenderedHwpxMeasurement.model_validate(
            _load_json(attempt.render_measurement_path)
        )
        if attempt.target_met:
            result = TargetPageGeneralReportResult(
                status="ok",
                output_dir=resolved_output_dir,
                target_page_count=target_page_count,
                final_page_count=attempt.page_count,
                target_met=True,
                attempts=tuple(attempts),
                final_draft_path=attempt.draft_path,
                final_assembled_hwpx_path=attempt.assembled_hwpx_path,
                final_render_measurement_path=attempt.render_measurement_path,
                manifest_path=manifest_path,
                warnings=tuple(warnings),
            )
            _write_json(manifest_path, result.model_dump())
            return result
        if attempt_index == max_attempts:
            break
        adjustment = "compressed" if attempt.page_count > target_page_count else "expanded"
        adjustment_provider = "openai" if live_adjustment else "local"
        try:
            if live_adjustment:
                current_draft = adjust_general_report_draft_with_openai(
                    current_draft,
                    measurement=last_measurement,
                    target_page_count=target_page_count,
                    source_text=source_text,
                    reference_snippets=reference_snippets or [],
                    model=adjustment_model or model,
                    timeout_seconds=timeout_seconds,
                )
            else:
                current_draft = adjust_general_report_draft_for_target_pages(
                    current_draft,
                    measurement=last_measurement,
                    target_page_count=target_page_count,
                    source_text=source_text,
                    reference_snippets=reference_snippets or [],
                )
        except Exception as exc:
            error = f"target-page draft adjustment failed via {adjustment_provider}: {exc}"
            result = TargetPageGeneralReportResult(
                status="failed",
                output_dir=resolved_output_dir,
                target_page_count=target_page_count,
                final_page_count=attempt.page_count,
                target_met=False,
                attempts=tuple(attempts),
                final_draft_path=attempt.draft_path,
                final_assembled_hwpx_path=attempt.assembled_hwpx_path,
                final_render_measurement_path=attempt.render_measurement_path,
                manifest_path=manifest_path,
                warnings=tuple([*warnings, error]),
                error=error,
            )
            _write_json(manifest_path, result.model_dump())
            return result

    final_attempt = attempts[-1] if attempts else None
    result = TargetPageGeneralReportResult(
        status="failed",
        output_dir=resolved_output_dir,
        target_page_count=target_page_count,
        final_page_count=final_attempt.page_count if final_attempt else None,
        target_met=False,
        attempts=tuple(attempts),
        final_draft_path=final_attempt.draft_path if final_attempt else None,
        final_assembled_hwpx_path=final_attempt.assembled_hwpx_path if final_attempt else None,
        final_render_measurement_path=(
            final_attempt.render_measurement_path if final_attempt else None
        ),
        manifest_path=manifest_path,
        warnings=tuple(
            [
                *warnings,
                f"{max_attempts}회 시도 후에도 정확히 {target_page_count}쪽을 충족하지 못했습니다.",
            ]
        ),
    )
    _write_json(manifest_path, result.model_dump())
    return result


def _run_target_page_attempt(
    *,
    source_text: str,
    draft: GeneralReportDraft,
    output_dir: Path,
    attempt_index: int,
    target_page_count: int,
    adjustment: Literal["initial", "compressed", "expanded"],
    adjustment_provider: Literal["none", "local", "openai"],
    template_dir: str | Path,
    include_header_table: bool,
) -> TargetPageAttempt:
    output_dir.mkdir(parents=True, exist_ok=True)
    draft_path = output_dir / "draft.json"
    payload_path = output_dir / "assembly_payload.json"
    hwpx_path = output_dir / "assembled.hwpx"
    measurement_path = output_dir / "render_measurement.json"
    manifest_path = output_dir / "manifest.json"

    _write_json(draft_path, draft.model_dump(mode="json"))
    payload = general_report_draft_to_payload(draft)
    _write_json(payload_path, payload)
    artifact = assemble_template(
        template_dir,
        payload,
        output_path=hwpx_path,
        render_options=TemplateRenderOptions(
            include_header_table=include_header_table,
            auto_spacing_line_reduction=False,
        ),
    )
    measurement = measure_rendered_hwpx(hwpx_path, target_page_count=target_page_count)
    _write_json(measurement_path, measurement.model_dump(mode="json"))
    validation_summary = _build_validation_summary(draft, payload)
    layout_summary = _build_layout_summary(
        hwpx_path,
        include_header_table=include_header_table,
        render_measurement=measurement,
    )
    attempt = TargetPageAttempt(
        attempt_index=attempt_index,
        output_dir=output_dir,
        draft_path=draft_path,
        assembly_payload_path=payload_path,
        assembled_hwpx_path=hwpx_path,
        render_measurement_path=measurement_path,
        manifest_path=manifest_path,
        page_count=measurement.page_count,
        target_met=bool(measurement.target_met),
        adjustment=adjustment,
        adjustment_provider=adjustment_provider,
        warnings=tuple([*artifact.warnings, *measurement.warnings]),
    )
    _write_json(
        manifest_path,
        {
            "source_text": source_text,
            **attempt.model_dump(),
            "validation_summary": validation_summary,
            "layout_summary": layout_summary,
        },
    )
    return attempt


def run_general_report_workflow(
    source_text: str,
    *,
    output_dir: str | Path,
    case_id: str = "custom",
    draft: GeneralReportDraft | dict[str, Any] | None = None,
    live_openai: bool = False,
    model: str | None = None,
    timeout_seconds: float | None = None,
    template_dir: str | Path = DEFAULT_GENERAL_REPORT_TEMPLATE_DIR,
    include_patch_preview: bool = False,
    include_header_table: bool = True,
    target_page_count: int = 1,
) -> GeneralReportWorkflowResult:
    """Run draft -> payload -> HWPX -> analysis and write inspectable artifacts."""

    resolved_output_dir = Path(output_dir).expanduser().resolve()
    resolved_output_dir.mkdir(parents=True, exist_ok=True)
    source_path = resolved_output_dir / "source.txt"
    draft_path = resolved_output_dir / "draft.json"
    payload_path = resolved_output_dir / "assembly_payload.json"
    hwpx_path = resolved_output_dir / "assembled.hwpx"
    analysis_path = resolved_output_dir / "analysis.json"
    overflow_path = resolved_output_dir / "overflow.json"
    height_estimate_path = resolved_output_dir / "height_estimate.json"
    fit_preview_path = resolved_output_dir / "fit_preview.json"
    render_measurement_path = resolved_output_dir / "render_measurement.json"
    patch_preview_path = resolved_output_dir / "patch_preview.json"
    manifest_path = resolved_output_dir / "manifest.json"

    source_path.write_text(source_text, encoding="utf-8")
    warnings: list[str] = []
    try:
        if draft is not None:
            if isinstance(draft, GeneralReportDraft):
                resolved_draft = draft
            else:
                resolved_draft = GeneralReportDraft.model_validate(draft)
        elif live_openai:
            resolved_draft = generate_general_report_draft(
                source_text,
                model=model,
                timeout_seconds=timeout_seconds,
            )
        else:
            resolved_draft = _offline_draft_for_case(case_id)

        _write_json(draft_path, resolved_draft.model_dump(mode="json"))
        payload = general_report_draft_to_payload(resolved_draft)
        _write_json(payload_path, payload)
        artifact = assemble_template(
            template_dir,
            payload,
            output_path=hwpx_path,
            render_options=TemplateRenderOptions(
                include_header_table=include_header_table,
                auto_spacing_line_reduction=False,
            ),
        )
        warnings.extend(artifact.warnings)
        if include_patch_preview:
            warnings.append(
                "include_patch_preview는 rhwp artifact 측정 경로에서 "
                "더 이상 자동 실행하지 않습니다."
            )
        render_measurement = measure_rendered_hwpx(
            hwpx_path,
            target_page_count=target_page_count,
        )
        _write_json(render_measurement_path, render_measurement.model_dump(mode="json"))
        validation_summary = _build_validation_summary(resolved_draft, payload)
        layout_summary = _build_layout_summary(
            hwpx_path,
            include_header_table=include_header_table,
            render_measurement=render_measurement,
        )
        result = GeneralReportWorkflowResult(
            case_id=case_id,
            output_dir=resolved_output_dir,
            source_path=source_path,
            draft_path=draft_path,
            assembly_payload_path=payload_path,
            assembled_hwpx_path=hwpx_path,
            analysis_path=None,
            overflow_path=None,
            height_estimate_path=None,
            fit_preview_path=None,
            render_measurement_path=render_measurement_path,
            patch_preview_path=patch_preview_path,
            manifest_path=manifest_path,
            warnings=tuple(warnings),
            validation_summary=validation_summary,
            layout_summary=layout_summary,
        )
        _write_manifest(manifest_path, result)
        return result
    except Exception as exc:
        _write_json(
            resolved_output_dir / "error.json",
            {
                "case_id": case_id,
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
        result = GeneralReportWorkflowResult(
            case_id=case_id,
            output_dir=resolved_output_dir,
            source_path=source_path,
            draft_path=draft_path if draft_path.exists() else None,
            assembly_payload_path=payload_path if payload_path.exists() else None,
            assembled_hwpx_path=hwpx_path if hwpx_path.exists() else None,
            analysis_path=analysis_path if analysis_path.exists() else None,
            overflow_path=overflow_path if overflow_path.exists() else None,
            height_estimate_path=height_estimate_path if height_estimate_path.exists() else None,
            fit_preview_path=fit_preview_path if fit_preview_path.exists() else None,
            render_measurement_path=(
                render_measurement_path if render_measurement_path.exists() else None
            ),
            patch_preview_path=patch_preview_path if patch_preview_path.exists() else None,
            manifest_path=manifest_path,
            status="failed",
            warnings=(str(exc),),
        )
        _write_manifest(manifest_path, result)
        return result


def run_general_report_smoke_case(
    case_id: str,
    *,
    output_root: str | Path = DEFAULT_REPORT_LOGIC_SMOKE_OUTPUT_DIR,
    live_openai: bool = False,
    model: str | None = None,
    timeout_seconds: float | None = None,
    template_dir: str | Path = DEFAULT_GENERAL_REPORT_TEMPLATE_DIR,
    include_header_table: bool = True,
) -> GeneralReportWorkflowResult:
    """Run one named smoke case and write artifacts under *output_root*."""

    if case_id == "openai_live_smoke" and not live_openai:
        output_dir = Path(output_root).expanduser().resolve() / case_id
        output_dir.mkdir(parents=True, exist_ok=True)
        source_path = output_dir / "source.txt"
        manifest_path = output_dir / "manifest.json"
        source_path.write_text(_source_for_case(case_id), encoding="utf-8")
        result = GeneralReportWorkflowResult(
            case_id=case_id,
            output_dir=output_dir,
            source_path=source_path,
            draft_path=None,
            assembly_payload_path=None,
            assembled_hwpx_path=None,
            analysis_path=None,
            overflow_path=None,
            height_estimate_path=None,
            fit_preview_path=None,
            render_measurement_path=None,
            patch_preview_path=None,
            manifest_path=manifest_path,
            status="skipped",
            warnings=("openai_live_smoke requires --live-openai.",),
        )
        _write_manifest(manifest_path, result)
        return result

    return run_general_report_workflow(
        _source_for_case(case_id),
        output_dir=Path(output_root).expanduser().resolve() / case_id,
        case_id=case_id,
        draft=None if case_id == "openai_live_smoke" else _offline_draft_for_case(case_id),
        live_openai=case_id == "openai_live_smoke" and live_openai,
        model=model,
        timeout_seconds=timeout_seconds,
        template_dir=template_dir,
        include_patch_preview=case_id == "workflow_overflow_preview",
        include_header_table=include_header_table,
    )


def _source_for_case(case_id: str) -> str:
    if case_id == "json_with_tables":
        return (
            "AI 언론 대응 시스템의 탐지, 작성, 평가 단계를 표로 정리한 일반보고가 필요함. "
            "각 단계별 시스템 처리와 결과물을 비교할 수 있어야 함."
        )
    if case_id == "json_notes_footnotes_lists":
        return (
            "시범운영 계획 보고가 필요함. 분석기간, 분석내용을 나열하고, RAG 용어 설명과 "
            "세부 일정 조정 가능성을 부가설명으로 포함해야 함."
        )
    if case_id == "workflow_overflow_preview":
        return (
            "매우 긴 상위항목을 포함한 일반보고를 만들어 overflow 분석과 patch preview가 "
            "작동하는지 확인해야 함."
        )
    if case_id == "height_one_page_fit":
        return (
            "1페이지를 거의 채우지만 넘기지 않는 일반보고 높이 예측 샘플. "
            "세부 과제와 점검 항목을 경계값에 가깝게 포함한다."
        )
    if case_id == "height_two_page_overflow":
        return (
            "1페이지 경계를 아주 조금 넘기는 일반보고 높이 예측 샘플. "
            "동일한 구성에서 하위 점검 항목 하나를 추가한다."
        )
    return (
        "AI 언론 대응 시스템 도입 경과 보고가 필요함. 기존에는 부서별 뉴스 검색과 "
        "보고자료 작성이 수작업으로 진행되어 시간이 많이 걸림. 새 시스템은 키워드 기반 "
        "뉴스 탐지, 중복 기사 압축, 위험도 판독, 보고서 초안 생성을 한 흐름으로 묶는 것이 "
        "핵심임. 기대 효과는 대응 속도 향상, 문서 작성 부담 완화, 부서별 대응 기준 표준화임."
    )


def _offline_draft_for_case(case_id: str) -> GeneralReportDraft:
    if case_id == "height_one_page_fit":
        boundary_items = _height_boundary_upper_items(extra_lower_items=2)
        return GeneralReportDraft.model_validate(
            {
                "title": "AI 언론 대응 시스템 1페이지 경계 높이 예측 보고",
                "department_name": "AI정책과",
                "written_date": "2026.04.27.",
                "sections": [
                    {
                        "heading": "세부 추진 과제",
                        "upper_items": boundary_items,
                    },
                ],
            }
        )
    if case_id == "height_two_page_overflow":
        boundary_items = _height_boundary_upper_items(extra_lower_items=3)
        return GeneralReportDraft.model_validate(
            {
                "title": "AI 언론 대응 시스템 2페이지 경계 높이 예측 보고",
                "department_name": "AI정책과",
                "written_date": "2026.04.27.",
                "sections": [
                    {
                        "heading": "세부 추진 과제",
                        "upper_items": boundary_items,
                    }
                ],
            }
        )
    if case_id == "json_with_tables":
        return GeneralReportDraft.model_validate(
            {
                "title": "AI 언론 대응 시스템 업무 흐름 보고",
                "department_name": "AI정책과",
                "written_date": "2026.04.27.",
                "sections": [
                    {
                        "heading": "핵심 기능별 업무 흐름",
                        "upper_items": [
                            {
                                "summary_label": "프로세스",
                                "text": "탐지·작성·평가 기능을 단일 업무 흐름으로 연계한 체계 정리",
                                "tables": [
                                    {
                                        "table_id": "workflow",
                                        "headers": [
                                            {"text": "단계"},
                                            {"text": "시스템 처리"},
                                            {"text": "결과물"},
                                        ],
                                        "rows": [
                                            [
                                                {"text": "탐지"},
                                                {"lines": ["유사도 분석", "위험도 판독"]},
                                                {"text": "맞춤형 뉴스 알림"},
                                            ],
                                            [
                                                {"text": "작성"},
                                                {"text": "보고서 초안 구조화"},
                                                {"text": "일반보고 초안"},
                                            ],
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )
    if case_id == "json_notes_footnotes_lists":
        return GeneralReportDraft.model_validate(
            {
                "title": "AI 언론 대응 시스템 시범운영 계획 보고",
                "department_name": "AI정책과",
                "written_date": "2026.04.27.",
                "sections": [
                    {
                        "heading": "시범운영 계획",
                        "upper_items": [
                            {
                                "summary_label": "운영계획",
                                "text": (
                                    "부서별 업무 수요를 반영한 시범운영 및 "
                                    "피드백 수렴 체계 마련"
                                ),
                                "list_items": ["분석기간 명시", "핵심 분석 내용 정리"],
                                "notes": ["세부 일정은 협의 결과에 따라 조정 가능"],
                                "footnotes": ["RAG는 참고 문서 기반 생성 기술"],
                                "lower_items": [
                                    {
                                        "text": (
                                            "운영 결과를 토대로 기능 보완 및 "
                                            "적용 범위 단계적 확대"
                                        ),
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )
    if case_id == "workflow_overflow_preview":
        long_text = (
            "부서별 수작업 뉴스 검색과 보고자료 작성에 따른 지연 요인을 해소하기 위해 "
            "탐지·분석·초안생성·성과정리를 하나의 행정 처리 흐름으로 통합하는 "
            "AI 기반 언론 대응 지원 체계 구축 및 단계적 고도화 추진"
        )
        return GeneralReportDraft.model_validate(
            {
                "title": "AI 언론 대응 시스템 overflow 점검 보고",
                "sections": [
                    {
                        "heading": "점검 내용",
                        "upper_items": [{"summary_label": "장문점검", "text": long_text}],
                    }
                ],
            }
        )
    return GeneralReportDraft.model_validate(
        {
            "title": "AI 언론 대응 시스템 도입 경과 보고",
            "department_name": "AI정책과",
            "written_date": "2026.04.27.",
            "sections": [
                {
                    "heading": "추진 배경",
                    "upper_items": [
                        {
                            "summary_label": "업무부담",
                            "text": (
                                "부서별 수작업 중심의 뉴스 검색 및 "
                                "보고자료 작성 부담 완화 필요"
                            ),
                            "lower_items": [
                                {
                                    "text": (
                                        "중복 기사 압축과 위험도 판독을 통한 "
                                        "대응 속도 향상 기반 마련"
                                    ),
                                }
                            ],
                        }
                    ],
                },
                {
                    "heading": "기대 효과",
                    "upper_items": [
                        {
                            "summary_label": "대응강화",
                            "text": "문서 작성 부담 완화 및 부서별 대응 기준 표준화",
                        }
                    ],
                },
            ],
        }
    )


def _height_boundary_upper_items(extra_lower_items: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index in range(1, 4):
        items.append(
            {
                "summary_label": f"과제{index:02d}",
                "text": (
                    "부서별 언론 동향 탐지, 중복 기사 정리, 위험도 판단, 보고서 초안 작성, "
                    "검토 의견 반영, 후속 조치 기록을 하나의 관리 흐름으로 연결하는 "
                    f"{index}차 세부 추진 과제"
                ),
                "lower_items": [
                    {
                        "text": (
                            "담당 부서는 주요 이슈별 사실관계, 조치 필요성, 예상 질의, "
                            "대응 메시지를 사전에 점검하고 결과를 시스템에 기록"
                        )
                    },
                    {
                        "text": (
                            "주간 단위 품질 점검을 통해 누락 키워드, 과잉 알림, 부정확한 "
                            "요약 사례를 수집하고 개선 항목을 다음 배포에 반영"
                        )
                    },
                ],
            }
        )
    items.append(
        {
            "summary_label": "점검",
            "text": "운영 결과를 종합하여 다음 단계 보완 과제를 정리",
            "lower_items": [
                {"text": "주요 개선 사항은 다음 회의 안건으로 상정"},
                {"text": "부서별 검토 의견은 별도 관리대장에 기록"},
                {"text": "추가 확인 사항은 배포 전 최종 점검"},
            ][:extra_lower_items],
        }
    )
    return items


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(path: Path, result: GeneralReportWorkflowResult) -> None:
    payload = result.model_dump()
    payload.update(payload.get("validation_summary", {}))
    payload.update(payload.get("layout_summary", {}))
    payload["generated_at"] = datetime.now(tz=UTC).isoformat()
    _write_json(path, payload)


def _build_validation_summary(
    draft: GeneralReportDraft,
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload_json = json.dumps(payload, ensure_ascii=False)
    return {
        "draft_validated": True,
        "template_id": draft.template_id,
        "section_count": len(draft.sections),
        "upper_item_count": sum(len(section.upper_items) for section in draft.sections),
        "markdown_tables_used": "_markdown_tables" in payload_json,
    }


def _build_layout_summary(
    hwpx_path: Path,
    *,
    include_header_table: bool,
    render_measurement: RenderedHwpxMeasurement,
) -> dict[str, Any]:
    with ZipFile(hwpx_path) as archive:
        section_root = etree.fromstring(archive.read("Contents/section0.xml"))

    header_tables = section_root.xpath(".//hp:header//hp:tbl", namespaces=HP_NS)
    header_table_positions = section_root.xpath(
        ".//hp:header//hp:tbl/hp:pos",
        namespaces=HP_NS,
    )
    table_cell_page_hiding = section_root.xpath(
        ".//hp:tbl//hp:tc/hp:subList/hp:p/hp:run/hp:ctrl/hp:pageHiding",
        namespaces=HP_NS,
    )
    top_level_page_hiding = section_root.xpath(
        "./hp:p/hp:run/hp:ctrl/hp:pageHiding",
        namespaces=HP_NS,
    )
    top_level_section_properties = section_root.xpath(
        "./hp:p/hp:run/hp:secPr",
        namespaces=HP_NS,
    )
    return {
        "basis": render_measurement.basis,
        "header_table_in_header": bool(header_tables),
        "header_table_centered": bool(header_table_positions)
        and all(position.get("horzAlign") == "CENTER" for position in header_table_positions),
        "header_hiding_strategy": (
            "automatic_header_hiding_disabled" if include_header_table else "header_table_disabled"
        ),
        "page_hiding_in_table_cell_count": len(table_cell_page_hiding),
        "top_level_page_hiding_count": len(top_level_page_hiding),
        "section_split_used": len(top_level_section_properties) > 1,
        "markdown_tables_used": False,
        "page_count": render_measurement.page_count,
        "target_page_count": render_measurement.target_page_count,
        "target_met": render_measurement.target_met,
        "page_delta": render_measurement.page_delta,
        "page_overflows_target": render_measurement.page_overflows_target,
        "paragraph_measurement_count": len(render_measurement.paragraph_measurements),
        "measurement_warning_count": len(render_measurement.warnings),
    }
