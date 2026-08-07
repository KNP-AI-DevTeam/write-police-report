"""Workflow for Busan regional-police one-page performance reports."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree

from hwp_fit_mcp.editor.hwpx_image import insert_inline_image_in_table_cell_paragraph
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.generation.region_police_report import (
    RegionPoliceReportDraft,
    region_police_draft_to_payload,
)
from hwp_fit_mcp.layout.height_estimator import (
    DocumentHeightEstimate,
    estimate_hwpx_document_height,
)
from hwp_fit_mcp.layout.line_spacing_fit import (
    LineSpacingFitProposal,
    materialize_line_spacing_fit_to_hwpx,
    propose_line_spacing_fit,
)
from hwp_fit_mcp.layout.page_geometry import (
    calculate_line_width_metrics_for_container,
    hwpunit_to_mm,
    mm_to_hwpunit,
)
from hwp_fit_mcp.parser import parse_hwpx_document
from hwp_fit_mcp.rhwp_layer import (
    RhwpRenderContext,
    RhwpSidecarError,
    clear_render_context,
    get_or_create_render_context,
)
from hwp_fit_mcp.template_engine import TemplateRenderOptions, assemble_template
from hwp_fit_mcp.templates import (
    extract_template_package_from_hwpx,
    validate_hwpx_template_integrity,
)
from hwp_fit_mcp.templates.identity import (
    LEGACY_TEMPLATE_DIR_NAMES,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    canonical_template_id,
)
from hwp_fit_mcp.runtime_paths import project_path, project_root, template_root

REPO_ROOT = project_root()
DEFAULT_REGION_POLICE_TEMPLATE_DIR = template_root() / "지역경찰_부산청"
DEFAULT_REGION_POLICE_OUTPUT_DIR = project_path("output", "region_police_report")
REGION_POLICE_TEMPLATE_IDS = frozenset(
    {REGIONAL_POLICE_BUSAN_TEMPLATE_ID, *LEGACY_TEMPLATE_DIR_NAMES[REGIONAL_POLICE_BUSAN_TEMPLATE_ID]}
)
HP_NS = {"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
_DATE_PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*일시\s*및\s*장소\s*:.*?\}\}")
_PHOTO_MARKER_PATTERN = re.compile(r"\{\{\s*[#/]\s*현장사진\s*\}\}")
MIN_PHOTO_TABLE_HEIGHT_MM = 20.0
MIN_PHOTO_TABLE_HEIGHT_HWPUNIT = mm_to_hwpunit(MIN_PHOTO_TABLE_HEIGHT_MM)
TITLE_MIN_SPACING = -20
TITLE_TARGET_WIDTH_RATIO = 0.82
SUMMARY_TABLE_BASE_LINE_COUNT = 2
SUMMARY_TABLE_MIN_LINE_COUNT = 3
SUMMARY_FALLBACK_FONT_HEIGHT_HWPUNIT = 1500


@dataclass(frozen=True)
class RegionPoliceTitleFitDecision:
    """Spacing and measured line count selected for the regional-police title."""

    target_spacing: int
    measured_line_count: int
    line_widths_hwpunit: tuple[int, ...] = ()


@dataclass(frozen=True)
class RegionPolicePhotoLayout:
    """Calculated field-photo table layout for one-page regional reports."""

    requested_count: int = 0
    inserted_count: int = 0
    photo_table_height_hwpunit: int | None = None
    photo_table_height_mm: float | None = None
    photo_table_min_height_mm: float = MIN_PHOTO_TABLE_HEIGHT_MM
    photo_table_too_small: bool = False

    def model_dump(self) -> dict[str, Any]:
        return {
            "requested_count": self.requested_count,
            "inserted_count": self.inserted_count,
            "photo_table_height_hwpunit": self.photo_table_height_hwpunit,
            "photo_table_height_mm": self.photo_table_height_mm,
            "photo_table_min_height_mm": self.photo_table_min_height_mm,
            "photo_table_too_small": self.photo_table_too_small,
        }


@dataclass(frozen=True)
class RegionPolicePostprocessResult:
    """Result of regional-police HWPX cleanup and photo insertion."""

    warnings: tuple[str, ...] = ()
    photo_layout: RegionPolicePhotoLayout = field(default_factory=RegionPolicePhotoLayout)


@dataclass(frozen=True)
class RegionPoliceWorkflowResult:
    """Paths and layout summary emitted by a regional-police workflow run."""

    output_dir: Path
    source_path: Path | None
    draft_path: Path
    assembly_payload_path: Path
    assembled_hwpx_path: Path
    height_estimate_path: Path
    fit_preview_path: Path
    manifest_path: Path
    status: Literal["ok", "manual_review", "failed"] = "ok"
    warnings: tuple[str, ...] = ()
    estimated_page_count: int | None = None
    manual_review_required: bool = False
    photo_layout: RegionPolicePhotoLayout = field(default_factory=RegionPolicePhotoLayout)

    def model_dump(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "output_dir": str(self.output_dir),
            "source_path": str(self.source_path) if self.source_path else None,
            "draft_path": str(self.draft_path),
            "assembly_payload_path": str(self.assembly_payload_path),
            "assembled_hwpx_path": str(self.assembled_hwpx_path),
            "height_estimate_path": str(self.height_estimate_path),
            "fit_preview_path": str(self.fit_preview_path),
            "manifest_path": str(self.manifest_path),
            "warnings": list(self.warnings),
            "estimated_page_count": self.estimated_page_count,
            "manual_review_required": self.manual_review_required,
            "photo_layout": self.photo_layout.model_dump(),
        }


def run_region_police_report_workflow(
    draft: RegionPoliceReportDraft | dict[str, Any],
    *,
    output_dir: str | Path = DEFAULT_REGION_POLICE_OUTPUT_DIR,
    template_dir: str | Path = DEFAULT_REGION_POLICE_TEMPLATE_DIR,
    source_path: str | Path | None = None,
    force_reextract_template: bool = False,
) -> RegionPoliceWorkflowResult:
    """Run draft -> payload -> HWPX -> local one-page fit for regional police."""

    resolved_output_dir = Path(output_dir).expanduser().resolve()
    resolved_output_dir.mkdir(parents=True, exist_ok=True)
    draft_path = resolved_output_dir / "draft.json"
    payload_path = resolved_output_dir / "assembly_payload.json"
    raw_hwpx_path = resolved_output_dir / "assembled.raw.hwpx"
    cleaned_hwpx_path = resolved_output_dir / "assembled.cleaned.hwpx"
    final_hwpx_path = resolved_output_dir / "assembled.hwpx"
    height_estimate_path = resolved_output_dir / "height_estimate.json"
    fit_preview_path = resolved_output_dir / "fit_preview.json"
    manifest_path = resolved_output_dir / "manifest.json"
    warnings: list[str] = []

    try:
        resolved_draft = (
            draft
            if isinstance(draft, RegionPoliceReportDraft)
            else RegionPoliceReportDraft.model_validate(draft)
        )
        _write_json(draft_path, resolved_draft.model_dump(mode="json"))
        payload = region_police_draft_to_payload(resolved_draft)
        _write_json(payload_path, payload)

        resolved_template_dir = Path(template_dir).expanduser().resolve()
        _ensure_region_police_template_catalog(
            resolved_template_dir,
            force_reextract=force_reextract_template,
        )
        include_photos = bool(resolved_draft.현장사진)
        artifact = assemble_template(
            resolved_template_dir,
            payload,
            output_path=raw_hwpx_path,
            render_options=TemplateRenderOptions(include_header_table=True),
        )
        warnings.extend(artifact.warnings)

        postprocess_result = postprocess_region_police_hwpx(
            raw_hwpx_path,
            payload=payload,
            template_dir=resolved_template_dir,
            output_path=cleaned_hwpx_path,
            include_photos=include_photos,
        )
        warnings.extend(postprocess_result.warnings)
        shutil.copyfile(cleaned_hwpx_path, final_hwpx_path)

        height_estimate = estimate_hwpx_document_height(final_hwpx_path)
        fit_preview = propose_line_spacing_fit(
            final_hwpx_path,
            min_percent=135,
            preferred_min_percent=150,
            step=5,
        )
        if (
            height_estimate.overflows_one_page
            and fit_preview.proposed_line_spacing_percent is not None
        ):
            fit_result_path = resolved_output_dir / "assembled.line_spacing_fit.hwpx"
            materialize_line_spacing_fit_to_hwpx(
                final_hwpx_path,
                output_path=fit_result_path,
                min_line_spacing_percent=135,
                step=5,
            )
            shutil.copyfile(fit_result_path, final_hwpx_path)
            height_estimate = estimate_hwpx_document_height(final_hwpx_path)
            fit_preview = propose_line_spacing_fit(
                final_hwpx_path,
                min_percent=135,
                preferred_min_percent=150,
                step=5,
            )

        _write_json(height_estimate_path, height_estimate.model_dump(mode="json"))
        _write_json(fit_preview_path, fit_preview.model_dump(mode="json"))
        manual_review_required = height_estimate.overflows_one_page
        if manual_review_required:
            warnings.append(
                "현재 문서 기준으로는 1쪽을 넘을 가능성이 있어요. "
                "시간대별 부가설명을 조금 줄이면 한 쪽 안에 맞추기 쉽습니다."
            )
        result = RegionPoliceWorkflowResult(
            output_dir=resolved_output_dir,
            source_path=Path(source_path).expanduser().resolve() if source_path else None,
            draft_path=draft_path,
            assembly_payload_path=payload_path,
            assembled_hwpx_path=final_hwpx_path,
            height_estimate_path=height_estimate_path,
            fit_preview_path=fit_preview_path,
            manifest_path=manifest_path,
            status="manual_review" if manual_review_required else "ok",
            warnings=tuple(warnings),
            estimated_page_count=height_estimate.estimated_page_count,
            manual_review_required=manual_review_required,
            photo_layout=postprocess_result.photo_layout,
        )
        _write_json(manifest_path, _manifest_payload(result, height_estimate, fit_preview))
        return result
    except Exception as exc:
        _write_json(
            resolved_output_dir / "error.json",
            {"error_type": type(exc).__name__, "message": str(exc)},
        )
        result = RegionPoliceWorkflowResult(
            output_dir=resolved_output_dir,
            source_path=Path(source_path).expanduser().resolve() if source_path else None,
            draft_path=draft_path,
            assembly_payload_path=payload_path,
            assembled_hwpx_path=final_hwpx_path,
            height_estimate_path=height_estimate_path,
            fit_preview_path=fit_preview_path,
            manifest_path=manifest_path,
            status="failed",
            warnings=(str(exc),),
            manual_review_required=True,
        )
        _write_json(manifest_path, result.model_dump())
        return result


def load_region_police_draft_from_file(path: str | Path) -> RegionPoliceReportDraft:
    """Load a regional-police draft from JSON, or make a minimal draft from plain text."""

    resolved_path = Path(path).expanduser().resolve()
    text = resolved_path.read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _minimal_draft_from_text(text)
    return RegionPoliceReportDraft.model_validate(payload)


def is_region_police_template_id(template_id: str) -> bool:
    """Return whether *template_id* refers to the regional-police template."""

    return canonical_template_id(template_id) == REGIONAL_POLICE_BUSAN_TEMPLATE_ID


def postprocess_region_police_hwpx(
    source_path: str | Path,
    *,
    payload: dict[str, Any],
    template_dir: str | Path,
    output_path: str | Path | None = None,
    include_photos: bool | None = None,
) -> RegionPolicePostprocessResult:
    """Clean assembled regional-police HWPX and preserve the one-page text-first policy."""

    resolved_source = Path(source_path)
    resolved_output = Path(output_path) if output_path is not None else resolved_source
    warnings: list[str] = []
    requested_photo_paths = _photo_paths_from_payload(payload, limit=None)
    requested_count = len(requested_photo_paths)
    keep_photos = bool(include_photos) if include_photos is not None else requested_count > 0
    incident_datetime_place = str(
        payload.get("일시_장소") or payload.get("일시 및 장소") or "일시 및 장소 확인 필요"
    )
    if requested_count > 2:
        warnings.append("현장사진은 최대 2장까지 넣을 수 있어요. 앞의 2장만 사용했습니다.")
    if not keep_photos or requested_count == 0:
        _clean_region_police_hwpx(
            resolved_source,
            resolved_output,
            payload=payload,
            incident_datetime_place=incident_datetime_place,
            photo_mode="remove_all",
        )
        warnings.extend(_fit_region_police_title_to_single_line(resolved_output, payload=payload))
        return RegionPolicePostprocessResult(
            warnings=tuple(warnings),
            photo_layout=RegionPolicePhotoLayout(requested_count=requested_count),
        )

    measurement_path = resolved_output.with_name(f"{resolved_output.stem}.no_photo_table.hwpx")
    _clean_region_police_hwpx(
        resolved_source,
        measurement_path,
        payload=payload,
        incident_datetime_place=incident_datetime_place,
        photo_mode="measure",
    )
    warnings.extend(_fit_region_police_title_to_single_line(measurement_path, payload=payload))
    measurement_estimate = estimate_hwpx_document_height(measurement_path)
    photo_table_height_hwpunit = max(
        measurement_estimate.usable_page_height_hwpunit
        - measurement_estimate.estimated_content_height_hwpunit,
        0,
    )
    photo_table_too_small = photo_table_height_hwpunit < MIN_PHOTO_TABLE_HEIGHT_HWPUNIT
    if photo_table_too_small:
        warnings.append(
            "남은 공간이 작아 현장사진이 작게 들어갔어요. "
            "사진을 크게 보이게 하려면 본문이나 시간대별 부가설명을 조금 줄여 주세요."
        )

    _clean_region_police_hwpx(
        resolved_source,
        resolved_output,
        payload=payload,
        incident_datetime_place=incident_datetime_place,
        photo_mode="insert",
        photo_table_height_hwpunit=photo_table_height_hwpunit,
    )
    warnings.extend(_fit_region_police_title_to_single_line(resolved_output, payload=payload))
    return RegionPolicePostprocessResult(
        warnings=tuple(warnings),
        photo_layout=RegionPolicePhotoLayout(
            requested_count=requested_count,
            inserted_count=min(requested_count, 2),
            photo_table_height_hwpunit=photo_table_height_hwpunit,
            photo_table_height_mm=hwpunit_to_mm(photo_table_height_hwpunit),
            photo_table_too_small=photo_table_too_small,
        ),
    )


def _minimal_draft_from_text(source_text: str) -> RegionPoliceReportDraft:
    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("source text must not be empty.")
    title = lines[0]
    body = " ".join(lines[1:]) or title
    return RegionPoliceReportDraft.model_validate(
        {
            "기준일자": "작성일자",
            "제목": title,
            "지파명": "지역관서",
            "팀번호": "",
            "요약": _truncate(body, 90),
            "일시_장소": "일시 및 장소 확인 필요",
            "사건개요": _truncate(body, 180),
            "지파명_full": "담당 관서",
            "주공": "담당자",
            "부공": "",
            "대상자목록": [],
            "시간대별조치사항목록": [
                {"time": "확인", "action": _truncate(body, 70), "notes": []}
            ],
        }
    )


def _fit_region_police_title_to_single_line(
    hwpx_path: Path,
    *,
    payload: dict[str, Any],
) -> list[str]:
    document = parse_hwpx_document(hwpx_path)
    with ZipFile(hwpx_path) as archive:
        archive_payload = {name: archive.read(name) for name in archive.namelist()}

    header_root = etree.fromstring(archive_payload["Contents/header.xml"])
    section_names = sorted(
        (
            name
            for name in archive_payload
            if name.startswith("Contents/section") and name.endswith(".xml")
        ),
        key=lambda name: int(re.search(r"section(\d+)\.xml$", name).group(1))
        if re.search(r"section(\d+)\.xml$", name)
        else 0,
    )
    title_text = str(payload.get("제목") or "").strip()
    if not title_text:
        return []

    changed = False
    warnings: list[str] = []
    style_cache: dict[tuple[str | None, int], str | None] = {}
    render_context = get_or_create_render_context(hwpx_path)
    source_index = 0
    for section_index, section_name in enumerate(section_names):
        section_root = etree.fromstring(archive_payload[section_name])
        occurrence_by_text: dict[str, int] = {}
        for paragraph_index, paragraph in enumerate(section_root.xpath(".//hp:p", namespaces=HP_NS)):
            paragraph_ir = document.paragraphs[source_index]
            source_index += 1
            occurrence_key = _normalize_measurement_text(paragraph_ir.text)
            occurrence_index = occurrence_by_text.get(occurrence_key, 0)
            if occurrence_key:
                occurrence_by_text[occurrence_key] = occurrence_index + 1
            if not _is_region_police_title_paragraph(paragraph, title_text=title_text):
                continue

            try:
                measurement = _measure_region_title_paragraph(
                    render_context=render_context,
                    section_index=section_index,
                    occurrence_index=occurrence_index,
                    text=paragraph_ir.text,
                )
            except RhwpSidecarError as exc:
                warnings.append(f"rhwp 조판 기준으로 보고서 제목 줄 수를 확인하지 못했어요. {exc}")
                continue
            target_width_hwpunit = _title_target_width_hwpunit(paragraph_ir)
            if (
                measurement.line_count <= 1
                and max(measurement.line_widths_hwpunit or [0]) <= target_width_hwpunit
            ):
                continue

            current_spacing = paragraph_ir.style_profile.spacing
            title_fit = _title_preferred_spacing_with_rhwp(
                hwpx_path=hwpx_path,
                archive_payload=archive_payload,
                header_root=header_root,
                section_name=section_name,
                section_root=section_root,
                section_index=section_index,
                paragraph_index=paragraph_index,
                occurrence_index=occurrence_index,
                text=paragraph_ir.text,
                current_spacing=current_spacing,
                target_width_hwpunit=target_width_hwpunit,
            )
            if title_fit is None:
                title_fit = RegionPoliceTitleFitDecision(
                    target_spacing=TITLE_MIN_SPACING,
                    measured_line_count=measurement.line_count,
                    line_widths_hwpunit=tuple(measurement.line_widths_hwpunit or ()),
                )
                warnings.append(
                    "보고서 제목이 매우 길어 rhwp 조판 기준으로 자간 -20%까지 확인했지만 "
                    "한 줄 배치를 보장하기 어려워요. 제목을 조금 줄이면 더 안정적입니다."
                )
            elif title_fit.measured_line_count > 1:
                warnings.append(
                    "보고서 제목이 매우 길어 rhwp 조판 기준으로 자간 -20%까지 확인했지만 "
                    "한 줄 배치를 보장하기 어려워요. 제목 표 높이를 실제 줄 수에 맞춰 조정했습니다."
                )
            _apply_title_spacing_override(
                paragraph=paragraph,
                target_spacing=title_fit.target_spacing,
                header_root=header_root,
                style_cache=style_cache,
            )
            _ensure_title_table_height_for_lines(
                paragraph=paragraph,
                header_root=header_root,
                measured_line_count=title_fit.measured_line_count,
            )
            changed = True
        if changed:
            archive_payload[section_name] = etree.tostring(
                section_root,
                xml_declaration=True,
                encoding="UTF-8",
                standalone=None,
            )

    if not changed:
        clear_render_context(hwpx_path)
        return warnings
    archive_payload["Contents/header.xml"] = etree.tostring(
        header_root,
        xml_declaration=True,
        encoding="UTF-8",
        standalone=None,
    )
    with ZipFile(hwpx_path, "w", ZIP_DEFLATED) as archive:
        for part_name, content in sorted(archive_payload.items()):
            archive.writestr(part_name, content)
    clear_render_context(hwpx_path)
    return warnings


def _is_region_police_title_paragraph(paragraph: etree._Element, *, title_text: str) -> bool:
    if paragraph.xpath("./hp:run/hp:tbl", namespaces=HP_NS):
        return False
    text = _paragraph_text(paragraph)
    return title_text in text and text.endswith("팀)")


def _title_target_width_hwpunit(paragraph_ir: Any) -> int:
    width_metrics = calculate_line_width_metrics_for_container(
        container_width_hwpunit=paragraph_ir.container_width_hwpunit,
        paragraph_layout=paragraph_ir.paragraph_layout,
    )
    return int(width_metrics.first_line_width_hwpunit * TITLE_TARGET_WIDTH_RATIO)


def _title_preferred_spacing_with_rhwp(
    *,
    hwpx_path: Path,
    archive_payload: dict[str, bytes],
    header_root: etree._Element,
    section_name: str,
    section_root: etree._Element,
    section_index: int,
    paragraph_index: int,
    occurrence_index: int,
    text: str,
    current_spacing: int,
    target_width_hwpunit: int,
) -> RegionPoliceTitleFitDecision | None:
    first_single_line_fit: RegionPoliceTitleFitDecision | None = None
    tightest_fit: RegionPoliceTitleFitDecision | None = None
    with TemporaryDirectory(prefix="hwp-pretext-title-fit-") as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        for spacing in range(current_spacing - 1, TITLE_MIN_SPACING - 1, -1):
            candidate_path = temp_dir / f"title-spacing-{spacing}.hwpx"
            candidate_header = etree.fromstring(etree.tostring(header_root))
            candidate_section = etree.fromstring(etree.tostring(section_root))
            candidate_paragraph = _paragraph_by_flat_index(candidate_section, paragraph_index)
            if candidate_paragraph is None:
                return None
            _apply_title_spacing_override(
                paragraph=candidate_paragraph,
                target_spacing=spacing,
                header_root=candidate_header,
                style_cache={},
            )
            _write_region_police_candidate_hwpx(
                candidate_path=candidate_path,
                archive_payload=archive_payload,
                header_root=candidate_header,
                section_name=section_name,
                section_root=candidate_section,
            )
            try:
                measurement = _measure_region_title_paragraph(
                    render_context=get_or_create_render_context(candidate_path),
                    section_index=section_index,
                    occurrence_index=occurrence_index,
                    text=text,
                )
            except RhwpSidecarError:
                continue
            finally:
                clear_render_context(candidate_path)
            fit = RegionPoliceTitleFitDecision(
                target_spacing=spacing,
                measured_line_count=measurement.line_count,
                line_widths_hwpunit=tuple(measurement.line_widths_hwpunit or ()),
            )
            tightest_fit = fit
            if measurement.line_count <= 1 and first_single_line_fit is None:
                first_single_line_fit = fit
            if measurement.line_count <= 1 and max(measurement.line_widths_hwpunit or [0]) <= target_width_hwpunit:
                return fit
    return first_single_line_fit or tightest_fit


def _measure_region_title_paragraph(
    *,
    render_context: RhwpRenderContext,
    section_index: int,
    occurrence_index: int,
    text: str,
):
    return render_context.measure_paragraph(
        {
            "section_index": section_index,
            "paragraph_index": None,
            "target_text": text,
            "occurrence_index": occurrence_index,
        }
    )


def _paragraph_by_flat_index(section_root: etree._Element, paragraph_index: int) -> etree._Element | None:
    paragraphs = section_root.xpath(".//hp:p", namespaces=HP_NS)
    if paragraph_index < 0 or paragraph_index >= len(paragraphs):
        return None
    return paragraphs[paragraph_index]


def _normalize_measurement_text(value: str) -> str:
    return " ".join(str(value or "").split())


def _write_region_police_candidate_hwpx(
    *,
    candidate_path: Path,
    archive_payload: dict[str, bytes],
    header_root: etree._Element,
    section_name: str,
    section_root: etree._Element,
) -> None:
    with ZipFile(candidate_path, "w", ZIP_DEFLATED) as archive:
        for part_name, content in sorted(archive_payload.items()):
            if part_name == "Contents/header.xml":
                archive.writestr(
                    part_name,
                    etree.tostring(
                        header_root,
                        xml_declaration=True,
                        encoding="UTF-8",
                        standalone=None,
                    ),
                )
            elif part_name == section_name:
                archive.writestr(
                    part_name,
                    etree.tostring(
                        section_root,
                        xml_declaration=True,
                        encoding="UTF-8",
                        standalone=None,
                    ),
                )
            else:
                archive.writestr(part_name, content)


def _apply_title_spacing_override(
    *,
    paragraph: etree._Element,
    target_spacing: int,
    header_root: etree._Element,
    style_cache: dict[tuple[str | None, int], str | None],
) -> None:
    for run in paragraph.xpath("./hp:run[hp:t]", namespaces=HP_NS):
        base_char_pr_id_ref = run.get("charPrIDRef")
        derived_char_pr_id_ref = _title_char_pr_id_with_spacing(
            header_root=header_root,
            base_char_pr_id_ref=base_char_pr_id_ref,
            target_spacing=target_spacing,
            style_cache=style_cache,
        )
        if derived_char_pr_id_ref is None:
            run.attrib.pop("charPrIDRef", None)
        else:
            run.set("charPrIDRef", derived_char_pr_id_ref)
    _remove_paragraph_linesegs(paragraph)
    _remove_ancestor_table_host_linesegs(paragraph)


def _ensure_title_table_height_for_lines(
    *,
    paragraph: etree._Element,
    header_root: etree._Element,
    measured_line_count: int,
) -> None:
    if measured_line_count <= 1:
        return
    table = _ancestor_by_local_name(paragraph, "tbl")
    cell = _ancestor_by_local_name(paragraph, "tc")
    if table is None or cell is None:
        return
    para_pr_id_ref = paragraph.get("paraPrIDRef")
    para_pr = (
        _find_header_para_pr(header_root, para_pr_id_ref)
        if para_pr_id_ref is not None
        else None
    )
    line_height_hwpunit = _summary_line_height_hwpunit(
        header_root=header_root,
        paragraph=paragraph,
        para_pr=para_pr,
    )
    current_height_hwpunit = _current_table_cell_height(table, cell)
    _ensure_table_row_height(
        table=table,
        cell=cell,
        minimum_height_hwpunit=max(
            current_height_hwpunit * measured_line_count,
            line_height_hwpunit * measured_line_count,
        ),
    )
    _remove_ancestor_table_host_linesegs(paragraph)


def _remove_ancestor_table_host_linesegs(node: etree._Element) -> None:
    for ancestor in node.iterancestors():
        if ancestor.tag == f"{{{HP_NS['hp']}}}p" and ancestor.xpath(
            "./hp:run/hp:tbl",
            namespaces=HP_NS,
        ):
            _remove_paragraph_linesegs(ancestor)


def _title_char_pr_id_with_spacing(
    *,
    header_root: etree._Element,
    base_char_pr_id_ref: str | None,
    target_spacing: int,
    style_cache: dict[tuple[str | None, int], str | None],
) -> str | None:
    cache_key = (base_char_pr_id_ref, target_spacing)
    if cache_key in style_cache:
        return style_cache[cache_key]
    if base_char_pr_id_ref is None:
        style_cache[cache_key] = None
        return None

    base_char_pr = _find_header_char_pr(header_root, base_char_pr_id_ref)
    if base_char_pr is None:
        style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref

    derived_char_pr = etree.fromstring(etree.tostring(base_char_pr))
    derived_id = str(_next_header_char_pr_id(header_root))
    derived_char_pr.set("id", derived_id)
    _set_char_pr_spacing(derived_char_pr, target_spacing)
    parent = base_char_pr.getparent()
    if parent is None:
        style_cache[cache_key] = base_char_pr_id_ref
        return base_char_pr_id_ref
    parent.append(derived_char_pr)
    if parent.get("itemCnt") is not None:
        parent.set("itemCnt", str(len(parent)))
    style_cache[cache_key] = derived_id
    return derived_id


def _find_header_char_pr(header_root: etree._Element, char_pr_id_ref: str) -> etree._Element | None:
    for element in header_root.xpath(".//*[local-name()='charPr']"):
        if element.get("id") == char_pr_id_ref:
            return element
    return None


def _next_header_char_pr_id(header_root: etree._Element) -> int:
    ids = [
        int(element.get("id"))
        for element in header_root.xpath(".//*[local-name()='charPr']")
        if str(element.get("id") or "").isdigit()
    ]
    return max(ids, default=0) + 1


def _set_char_pr_spacing(char_pr: etree._Element, target_spacing: int) -> None:
    spacing = None
    for child in char_pr:
        if etree.QName(child).localname == "spacing":
            spacing = child
            break
    if spacing is None:
        spacing = etree.SubElement(
            char_pr,
            f"{{{etree.QName(char_pr).namespace}}}spacing",
        )
    for attribute in ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user"):
        spacing.set(attribute, str(target_spacing))


def _ensure_region_police_template_catalog(
    template_dir: Path,
    *,
    force_reextract: bool,
) -> None:
    if (template_dir / "manifest.json").exists() and not force_reextract:
        return
    template_raw_path = template_dir / "template_raw.hwpx"
    if not template_raw_path.exists():
        raise FileNotFoundError(f"Template source HWPX not found: {template_raw_path}")
    validation_report = validate_hwpx_template_integrity(template_raw_path)
    if not validation_report.is_valid:
        raise DocumentReadError(f"Template validation failed for {template_raw_path}.")
    extract_template_package_from_hwpx(
        template_raw_path,
        template_dir,
        overwrite=True,
        validation_report=validation_report,
    )


def _template_supports_photo_placeholders(template_dir: Path) -> bool:
    content_schema_path = template_dir / "content_schema.json"
    if not content_schema_path.exists():
        return False
    payload = json.loads(content_schema_path.read_text(encoding="utf-8"))
    field_keys = {str(field.get("key", "")) for field in payload.get("fields", [])}
    return bool({"현장사진_1", "현장사진_2"} & field_keys)


def _clean_region_police_hwpx(
    source_path: Path,
    output_path: Path,
    *,
    payload: dict[str, Any],
    incident_datetime_place: str,
    photo_mode: Literal["remove_all", "measure", "insert"],
    photo_table_height_hwpunit: int | None = None,
) -> None:
    with TemporaryDirectory() as tmp_dir_name:
        tmp_dir = Path(tmp_dir_name)
        with ZipFile(source_path) as archive:
            archive.extractall(tmp_dir)
            archive_entries = archive.namelist()
        archive_payload: dict[str, bytes] = {
            path.relative_to(tmp_dir).as_posix(): path.read_bytes()
            for path in tmp_dir.rglob("*")
            if path.is_file()
        }
        content_hpf_bytes = archive_payload.get("Contents/content.hpf")

        section_paths = sorted(
            (
                tmp_dir / name
                for name in archive_entries
                if name.startswith("Contents/section") and name.endswith(".xml")
            ),
            key=lambda path: path.name,
        )
        header_root = etree.fromstring(archive_payload["Contents/header.xml"])
        for section_path in section_paths:
            root = etree.fromstring(section_path.read_bytes())
            if photo_mode == "remove_all":
                _remove_photo_block(root)
            elif photo_mode == "measure":
                _remove_photo_table_preserve_heading(root)
            else:
                content_hpf_bytes = _insert_region_police_photos(
                    root,
                    payload=payload,
                    archive_entries=archive_payload,
                    content_hpf_bytes=content_hpf_bytes,
                    photo_table_height_hwpunit=photo_table_height_hwpunit,
                )
                _remove_photo_marker_paragraphs(root)
            _normalize_region_police_paragraphs(
                root,
                incident_datetime_place=incident_datetime_place,
            )
            _normalize_region_police_summary_cell(
                root,
                header_root=header_root,
                summary_text=str(payload.get("요약") or ""),
            )
            if photo_mode in {"measure", "insert"}:
                _ensure_photo_heading(root)
            archive_payload[section_path.relative_to(tmp_dir).as_posix()] = etree.tostring(
                root,
                xml_declaration=True,
                encoding="UTF-8",
                standalone=None,
            )

        if content_hpf_bytes is not None:
            archive_payload["Contents/content.hpf"] = content_hpf_bytes

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(output_path, "w", ZIP_DEFLATED) as archive:
            for part_name, content in sorted(archive_payload.items()):
                archive.writestr(part_name, content)


def _insert_region_police_photos(
    root: etree._Element,
    *,
    payload: dict[str, Any],
    archive_entries: dict[str, bytes],
    content_hpf_bytes: bytes | None,
    photo_table_height_hwpunit: int | None,
) -> bytes | None:
    photo_paths = _photo_paths_from_payload(payload)
    if not photo_paths:
        _remove_photo_block(root)
        return content_hpf_bytes

    photo_table = _photo_table(root)
    if photo_table is None:
        _remove_photo_block(root)
        return content_hpf_bytes

    if photo_table_height_hwpunit is not None:
        _set_photo_table_height(photo_table, photo_table_height_hwpunit)

    id_allocator = _picture_id_allocator(root)
    updated_content_hpf_bytes = content_hpf_bytes
    cells = photo_table.xpath("./hp:tr[1]/hp:tc", namespaces=HP_NS)
    for index, photo_path in enumerate(photo_paths[: len(cells)]):
        paragraph = cells[index].xpath("./hp:subList/hp:p[1]", namespaces=HP_NS)
        if not paragraph:
            continue
        _remove_paragraph_linesegs(paragraph[0])
        _, updated_content_hpf_bytes = insert_inline_image_in_table_cell_paragraph(
            paragraph=paragraph[0],
            table_cell=cells[index],
            image_path=photo_path,
            archive_entries=archive_entries,
            content_hpf_bytes=updated_content_hpf_bytes,
            id_allocator=id_allocator,
        )
        _center_inserted_picture(paragraph[0])
    return updated_content_hpf_bytes


def _set_photo_table_height(photo_table: etree._Element, height_hwpunit: int) -> None:
    resolved_height = max(height_hwpunit, 1)
    table_size = photo_table.find("hp:sz", namespaces=HP_NS)
    if table_size is not None:
        table_size.set("height", str(resolved_height))
    for cell_size in photo_table.xpath("./hp:tr/hp:tc/hp:cellSz", namespaces=HP_NS):
        cell_size.set("height", str(resolved_height))


def _normalize_region_police_summary_cell(
    root: etree._Element,
    *,
    header_root: etree._Element,
    summary_text: str,
) -> None:
    normalized_summary = _normalize_measurement_text(summary_text)
    if not normalized_summary:
        return

    for paragraph in root.xpath(".//hp:p", namespaces=HP_NS):
        if _normalize_measurement_text(_paragraph_text(paragraph)) != normalized_summary:
            continue
        table = _ancestor_by_local_name(paragraph, "tbl")
        cell = _ancestor_by_local_name(paragraph, "tc")
        if table is None or cell is None:
            continue

        base_para_pr_id_ref = paragraph.get("paraPrIDRef")
        base_para_pr = (
            _find_header_para_pr(header_root, base_para_pr_id_ref)
            if base_para_pr_id_ref is not None
            else None
        )
        _remove_paragraph_linesegs(paragraph)
        _remove_ancestor_table_host_linesegs(paragraph)

        line_height_hwpunit = _summary_line_height_hwpunit(
            header_root=header_root,
            paragraph=paragraph,
            para_pr=base_para_pr,
        )
        _ensure_summary_table_height_for_three_lines(
            table=table,
            cell=cell,
            line_height_hwpunit=line_height_hwpunit,
        )


def _find_header_para_pr(
    header_root: etree._Element,
    para_pr_id_ref: str,
) -> etree._Element | None:
    for element in header_root.xpath(".//*[local-name()='paraPr']"):
        if element.get("id") == para_pr_id_ref:
            return element
    return None


def _summary_line_height_hwpunit(
    *,
    header_root: etree._Element,
    paragraph: etree._Element,
    para_pr: etree._Element | None,
) -> int:
    font_height_hwpunit = max(
        (
            _char_pr_height_hwpunit(header_root, char_pr_id_ref)
            for char_pr_id_ref in paragraph.xpath("./hp:run[hp:t]/@charPrIDRef", namespaces=HP_NS)
        ),
        default=SUMMARY_FALLBACK_FONT_HEIGHT_HWPUNIT,
    )
    line_spacing_percent = _para_pr_line_spacing_percent(para_pr)
    return max(int(round(font_height_hwpunit * line_spacing_percent / 100)), 1)


def _char_pr_height_hwpunit(header_root: etree._Element, char_pr_id_ref: str) -> int:
    char_pr = _find_header_char_pr(header_root, char_pr_id_ref)
    if char_pr is None:
        return SUMMARY_FALLBACK_FONT_HEIGHT_HWPUNIT
    try:
        return int(char_pr.get("height") or SUMMARY_FALLBACK_FONT_HEIGHT_HWPUNIT)
    except ValueError:
        return SUMMARY_FALLBACK_FONT_HEIGHT_HWPUNIT


def _para_pr_line_spacing_percent(para_pr: etree._Element | None) -> int:
    if para_pr is None:
        return 100
    line_spacing_nodes = para_pr.xpath(".//*[local-name()='lineSpacing']")
    for line_spacing in line_spacing_nodes:
        if line_spacing.get("type") == "PERCENT":
            try:
                return int(line_spacing.get("value") or "100")
            except ValueError:
                return 100
    return 100


def _ensure_summary_table_height_for_three_lines(
    *,
    table: etree._Element,
    cell: etree._Element,
    line_height_hwpunit: int,
) -> None:
    table_size = table.find("hp:sz", namespaces=HP_NS)
    cell_size = cell.find("hp:cellSz", namespaces=HP_NS)
    current_heights = [
        _int_attr(table_size, "height"),
        _int_attr(cell_size, "height"),
    ]
    known_heights = [height for height in current_heights if height is not None]
    if not known_heights:
        return
    current_height_hwpunit = max(known_heights)
    extra_lines = max(SUMMARY_TABLE_MIN_LINE_COUNT - SUMMARY_TABLE_BASE_LINE_COUNT, 0)
    target_height_hwpunit = current_height_hwpunit + line_height_hwpunit * extra_lines
    _ensure_table_row_height(
        table=table,
        cell=cell,
        minimum_height_hwpunit=target_height_hwpunit,
    )


def _current_table_cell_height(table: etree._Element, cell: etree._Element) -> int:
    table_size = table.find("hp:sz", namespaces=HP_NS)
    cell_size = cell.find("hp:cellSz", namespaces=HP_NS)
    heights = [_int_attr(table_size, "height"), _int_attr(cell_size, "height")]
    return max((height for height in heights if height is not None), default=0)


def _ensure_table_row_height(
    *,
    table: etree._Element,
    cell: etree._Element,
    minimum_height_hwpunit: int,
) -> None:
    table_size = table.find("hp:sz", namespaces=HP_NS)
    if table_size is not None:
        table_size.set(
            "height",
            str(max(_int_attr(table_size, "height") or 0, minimum_height_hwpunit)),
        )

    row = _ancestor_by_local_name(cell, "tr")
    cell_size = cell.find("hp:cellSz", namespaces=HP_NS)
    target_cells = (
        row.xpath("./hp:tc/hp:cellSz", namespaces=HP_NS)
        if row is not None
        else [cell_size] if cell_size is not None else []
    )
    for target_cell_size in target_cells:
        target_cell_size.set(
            "height",
            str(max(_int_attr(target_cell_size, "height") or 0, minimum_height_hwpunit)),
        )


def _ancestor_by_local_name(node: etree._Element, local_name: str) -> etree._Element | None:
    for ancestor in node.iterancestors():
        if etree.QName(ancestor).localname == local_name:
            return ancestor
    return None


def _int_attr(element: etree._Element | None, attribute: str) -> int | None:
    if element is None:
        return None
    try:
        return int(element.get(attribute) or "0")
    except ValueError:
        return None


def _center_inserted_picture(paragraph: etree._Element) -> None:
    for position in paragraph.xpath(".//hp:pic/hp:pos", namespaces=HP_NS):
        position.set("treatAsChar", "1")
        position.set("horzAlign", "CENTER")


def _photo_paths_from_payload(payload: dict[str, Any], *, limit: int | None = 2) -> list[Path]:
    paths: list[Path] = []
    indexed_keys = sorted(
        (
            key
            for key in payload
            if re.fullmatch(r"현장사진_\d+", key) and isinstance(payload.get(key), dict)
        ),
        key=lambda key: int(key.rsplit("_", 1)[1]),
    )
    for key in indexed_keys:
        value = payload.get(key)
        if isinstance(value, dict) and value.get("path"):
            paths.append(Path(str(value["path"])).expanduser().resolve())
    if not paths and isinstance(payload.get("현장사진"), list):
        for item in payload["현장사진"]:
            if isinstance(item, dict) and item.get("path"):
                paths.append(Path(str(item["path"])).expanduser().resolve())
    return paths if limit is None else paths[:limit]


def _photo_table(root: etree._Element) -> etree._Element | None:
    paragraphs = root.xpath(".//hp:p", namespaces=HP_NS)
    inside_photo_block = False
    for paragraph in paragraphs:
        text = _paragraph_text(paragraph)
        if "{{#현장사진}}" in text:
            inside_photo_block = True
            continue
        if "{{/현장사진}}" in text:
            return None
        if not inside_photo_block:
            continue
        table = paragraph.xpath("./hp:run/hp:tbl", namespaces=HP_NS)
        if table:
            return table[0]
    return None


def _picture_id_allocator(root: etree._Element) -> dict[str, int]:
    ids = [
        int(value)
        for value in root.xpath(".//*[@id]/@id")
        if str(value).isdigit() and int(value) < 2_000_000_000
    ]
    z_orders = [
        int(value)
        for value in root.xpath(".//*[@zOrder]/@zOrder")
        if str(value).isdigit()
    ]
    return {
        "next": max(ids, default=0) + 1,
        "next_z_order": max(z_orders, default=0) + 1,
    }


def _remove_paragraph_linesegs(paragraph: etree._Element) -> None:
    for lineseg in paragraph.xpath("./hp:linesegarray", namespaces=HP_NS):
        paragraph.remove(lineseg)


def _remove_photo_block(root: etree._Element) -> None:
    paragraphs = root.xpath(".//hp:p", namespaces=HP_NS)
    start: etree._Element | None = None
    for paragraph in paragraphs:
        text = _paragraph_text(paragraph)
        if "{{#현장사진}}" in text:
            start = paragraph
        if start is not None and "{{/현장사진}}" in text:
            parent = start.getparent()
            if parent is None or paragraph.getparent() is not parent:
                return
            children = list(parent)
            start_index = children.index(start)
            end_index = children.index(paragraph)
            for child in children[start_index : end_index + 1]:
                parent.remove(child)
            return
    for paragraph in paragraphs:
        text = _paragraph_text(paragraph)
        if "현장 사진이 있는 경우만 기입" in text or _PHOTO_MARKER_PATTERN.search(text):
            parent = paragraph.getparent()
            if parent is not None:
                parent.remove(paragraph)


def _remove_photo_table_preserve_heading(root: etree._Element) -> None:
    paragraphs = root.xpath(".//hp:p", namespaces=HP_NS)
    start: etree._Element | None = None
    for paragraph in paragraphs:
        text = _paragraph_text(paragraph)
        if "{{#현장사진}}" in text:
            start = paragraph
        if start is not None and "{{/현장사진}}" in text:
            parent = start.getparent()
            if parent is None or paragraph.getparent() is not parent:
                return
            children = list(parent)
            start_index = children.index(start)
            end_index = children.index(paragraph)
            for child in children[start_index : end_index + 1]:
                if child.tag != f"{{{HP_NS['hp']}}}p":
                    continue
                child_text = _paragraph_text(child)
                if _is_photo_heading_text(child_text):
                    continue
                parent.remove(child)
            return
    for paragraph in list(paragraphs):
        text = _paragraph_text(paragraph)
        if _is_photo_heading_text(text):
            continue
        if (
            "현장 사진이 있는 경우만 기입" in text
            or _PHOTO_MARKER_PATTERN.search(text)
            or paragraph.xpath("./hp:run/hp:tbl", namespaces=HP_NS)
        ):
            _remove_paragraph(paragraph)


def _remove_photo_marker_paragraphs(root: etree._Element) -> None:
    for paragraph in list(root.xpath(".//hp:p", namespaces=HP_NS)):
        if _PHOTO_MARKER_PATTERN.search(_paragraph_text(paragraph)):
            _remove_paragraph(paragraph)


def _normalize_region_police_paragraphs(
    root: etree._Element,
    *,
    incident_datetime_place: str,
) -> None:
    previous_text: str | None = None
    for paragraph in list(root.xpath(".//hp:p", namespaces=HP_NS)):
        text = _paragraph_text(paragraph)
        normalized = " ".join(text.split())
        if not normalized:
            continue
        if paragraph.xpath(".//hp:fieldBegin[@type='MEMO']", namespaces=HP_NS) and not (
            _is_photo_heading_text(normalized)
        ):
            _remove_paragraph(paragraph)
            continue
        contains_table = bool(paragraph.xpath(".//hp:tbl", namespaces=HP_NS))
        if _should_remove_instruction_paragraph(normalized):
            _remove_paragraph(paragraph)
            continue
        if _DATE_PLACEHOLDER_PATTERN.search(normalized) or normalized.startswith("□ 일시·장소□"):
            _overwrite_datetime_paragraph_text(paragraph, incident_datetime_place)
            previous_text = _paragraph_text(paragraph)
            continue
        if normalized.startswith("◦ 대상자 : 곽 ○ ○ (") and normalized.endswith(")"):
            inner = normalized.removeprefix("◦ 대상자 : 곽 ○ ○ (").removesuffix(")")
            if " : " in inner or ":" in inner:
                _overwrite_paragraph_text(paragraph, f"◦ {inner}")
                normalized = _paragraph_text(paragraph)
        if previous_text == normalized and (
            normalized.startswith("(") or normalized.startswith("잘한 점")
        ):
            _remove_paragraph(paragraph)
            continue
        if not contains_table:
            previous_text = normalized
    _ensure_datetime_paragraph(root, incident_datetime_place=incident_datetime_place)


def _ensure_photo_heading(root: etree._Element) -> None:
    if any(
        _is_photo_heading_text(_paragraph_text(paragraph))
        for paragraph in root.xpath(".//hp:p", namespaces=HP_NS)
    ):
        return
    anchor = _photo_table_host_paragraph(root)
    if anchor is None:
        for paragraph in root.xpath(".//hp:p", namespaces=HP_NS):
            if _paragraph_text(paragraph).strip() == "□ 담당자":
                anchor = paragraph
                break
    if anchor is None:
        return
    prototype = _heading_prototype(root) or anchor
    parent = anchor.getparent()
    if parent is None:
        return
    clone = etree.fromstring(etree.tostring(prototype))
    _overwrite_paragraph_text(clone, "□ 현장사진")
    parent.insert(parent.index(anchor), clone)


def _heading_prototype(root: etree._Element) -> etree._Element | None:
    preferred = {"□ 시간대별 조치사항", "□ 대상자 인적사항", "□ 담당자"}
    for paragraph in root.xpath(".//hp:p", namespaces=HP_NS):
        if _paragraph_text(paragraph).strip() in preferred:
            return paragraph
    return None


def _photo_table_host_paragraph(root: etree._Element) -> etree._Element | None:
    table = _photo_table(root)
    if table is None:
        return None
    for ancestor in table.iterancestors():
        if ancestor.tag == f"{{{HP_NS['hp']}}}p":
            return ancestor
    return None


def _is_photo_heading_text(text: str) -> bool:
    normalized = " ".join(text.split()).replace(" ", "")
    return normalized.startswith("□현장사진")


def _ensure_datetime_paragraph(root: etree._Element, *, incident_datetime_place: str) -> None:
    existing = [
        paragraph
        for paragraph in root.xpath(".//hp:p", namespaces=HP_NS)
        if _paragraph_text(paragraph).startswith("□ 일시")
    ]
    if existing:
        _overwrite_datetime_paragraph_text(existing[0], incident_datetime_place)
        return
    for paragraph in root.xpath(".//hp:p", namespaces=HP_NS):
        if _paragraph_text(paragraph).strip() != "□ 대상자 인적사항":
            continue
        parent = paragraph.getparent()
        if parent is None:
            return
        clone = etree.fromstring(etree.tostring(paragraph))
        _overwrite_datetime_paragraph_text(clone, incident_datetime_place)
        parent.insert(parent.index(paragraph), clone)
        return


def _should_remove_instruction_paragraph(text: str) -> bool:
    if "{{#현장사진}}" in text or "{{/현장사진}}" in text:
        return True
    exact_removals = {
        "글씨체 : HY헤드라인M",
        "글자크기 : 20",
        "괄호안에 지역관서만 기입(ex. 재송)",
        "⇒ HY헤드라인M, 글자크기 15",
        "현장 사진이 있는 경우만 기입",
        "포상",
        "◦사유 :",
        "◦지시 :",
    }
    if text in exact_removals:
        return True
    return text.startswith("포상 ◦사유")


def _paragraph_text(paragraph: etree._Element) -> str:
    return "".join(paragraph.xpath(".//hp:t/text()", namespaces=HP_NS)).strip()


def _overwrite_paragraph_text(paragraph: etree._Element, replacement_text: str) -> None:
    text_nodes = paragraph.xpath(".//hp:t", namespaces=HP_NS)
    if not text_nodes:
        return
    text_nodes[0].text = replacement_text
    for text_node in text_nodes[1:]:
        text_node.text = ""
    for lineseg in paragraph.xpath("./hp:linesegarray", namespaces=HP_NS):
        paragraph.remove(lineseg)


def _overwrite_datetime_paragraph_text(
    paragraph: etree._Element,
    incident_datetime_place: str,
) -> None:
    """Preserve the regional-police date value run instead of collapsing into the heading run."""

    runs = paragraph.xpath("./hp:run", namespaces=HP_NS)
    if not runs:
        _overwrite_paragraph_text(paragraph, f"□ 일시‧장소 : {incident_datetime_place}")
        return

    parent = runs[0].getparent()
    if parent is None:
        _overwrite_paragraph_text(paragraph, f"□ 일시‧장소 : {incident_datetime_place}")
        return

    heading_char_pr_id_ref = runs[0].get("charPrIDRef") or "10"
    label_char_pr_id_ref = _datetime_label_char_pr_id(runs) or heading_char_pr_id_ref
    body_char_pr_id_ref = _datetime_body_char_pr_id(runs) or "32"
    insert_index = parent.index(runs[0])
    for run in runs:
        parent.remove(run)
    for offset, run in enumerate(
        [
            _text_run_like(runs[0], char_pr_id_ref=heading_char_pr_id_ref, text="□"),
            _text_run_like(runs[0], char_pr_id_ref=label_char_pr_id_ref, text=" 일시‧장소 : "),
            _text_run_like(
                runs[0],
                char_pr_id_ref=body_char_pr_id_ref,
                text=incident_datetime_place,
            ),
        ]
    ):
        parent.insert(insert_index + offset, run)
    for lineseg in paragraph.xpath("./hp:linesegarray", namespaces=HP_NS):
        paragraph.remove(lineseg)


def _datetime_label_char_pr_id(runs: list[etree._Element]) -> str | None:
    for run in runs:
        text = "".join(run.xpath(".//hp:t/text()", namespaces=HP_NS))
        if "일시" in text and "{{" not in text:
            return run.get("charPrIDRef")
    return None


def _datetime_body_char_pr_id(runs: list[etree._Element]) -> str | None:
    for run in runs:
        text = "".join(run.xpath(".//hp:t/text()", namespaces=HP_NS))
        char_pr_id_ref = run.get("charPrIDRef")
        if not char_pr_id_ref:
            continue
        if "{{일시" in text or "일시 및 장소" in text or "’26" in text:
            return char_pr_id_ref
    for run in runs:
        char_pr_id_ref = run.get("charPrIDRef")
        if char_pr_id_ref in {"32", "28", "17", "26"}:
            return char_pr_id_ref
    return None


def _text_run_like(
    prototype: etree._Element,
    *,
    char_pr_id_ref: str,
    text: str,
) -> etree._Element:
    run = etree.fromstring(etree.tostring(prototype))
    run.set("charPrIDRef", char_pr_id_ref)
    for child in list(run):
        run.remove(child)
    text_node = etree.SubElement(run, f"{{{HP_NS['hp']}}}t")
    text_node.text = text
    return run


def _remove_paragraph(paragraph: etree._Element) -> None:
    parent = paragraph.getparent()
    if parent is not None:
        parent.remove(paragraph)


def _manifest_payload(
    result: RegionPoliceWorkflowResult,
    height_estimate: DocumentHeightEstimate,
    fit_preview: LineSpacingFitProposal,
) -> dict[str, Any]:
    payload = result.model_dump()
    payload["layout_summary"] = {
        "estimated_page_count": height_estimate.estimated_page_count,
        "height_overflows_one_page": height_estimate.overflows_one_page,
        "estimated_content_height_hwpunit": height_estimate.estimated_content_height_hwpunit,
        "usable_page_height_hwpunit": height_estimate.usable_page_height_hwpunit,
        "line_spacing_status": fit_preview.status,
        "line_spacing_policy": fit_preview.policy,
        "proposed_line_spacing_percent": fit_preview.proposed_line_spacing_percent,
        "manual_review_required": result.manual_review_required,
        "photo_table_height_hwpunit": result.photo_layout.photo_table_height_hwpunit,
        "photo_table_height_mm": result.photo_layout.photo_table_height_mm,
        "photo_table_min_height_mm": result.photo_layout.photo_table_min_height_mm,
        "photo_table_too_small": result.photo_layout.photo_table_too_small,
    }
    return payload


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _truncate(value: str, max_chars: int) -> str:
    normalized = " ".join(value.split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 1].rstrip() + "…"
