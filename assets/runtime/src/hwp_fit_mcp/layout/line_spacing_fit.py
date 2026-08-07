"""Preview-first line-spacing fit materialization for assembled HWPX artifacts."""

from __future__ import annotations

from math import ceil
from pathlib import Path
from typing import Literal
from zipfile import ZipFile

from lxml import etree
from pydantic import BaseModel, Field

from hwp_fit_mcp.editor.xml_utils import (
    build_preview_text,
    section_sort_key,
    strip_linesegarray,
    update_content_hpf_modified_date,
)
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.layout.height_estimator import (
    DocumentHeightEstimate,
    estimate_hwpx_document_height,
)
from hwp_fit_mcp.layout.page_geometry import pt_to_hwpunit

PARA_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
NS = {"hp": PARA_NS}
LINE_SPACING_POLICY_FLOOR_PERCENT = 135


class LineSpacingFitProposal(BaseModel):
    """Preview-only line-spacing fit proposal."""

    source_path: str
    status: Literal["ok", "not_needed", "blocked"]
    policy: Literal["safe", "manual_review", "blocked"]
    reason: str
    before_estimated_page_count: int
    after_estimated_page_count: int | None = None
    before_content_height_hwpunit: int
    after_content_height_hwpunit: int | None = None
    usable_page_height_hwpunit: int
    before_overflow_hwpunit: int
    after_overflow_hwpunit: int | None = None
    proposed_line_spacing_percent: int | None = None
    changed_para_pr_ids: list[str] = Field(default_factory=list)
    changed_paragraph_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class ReportFitPreview(BaseModel):
    """Phase 2 preview summary for one assembled report artifact."""

    source_path: str
    status: Literal["ok"] = "ok"
    height_estimate: DocumentHeightEstimate
    line_spacing_proposal: LineSpacingFitProposal
    rewrite_preview_count: int = 0
    manual_review_required: bool = False
    warnings: list[str] = Field(default_factory=list)


class LineSpacingFitResult(BaseModel):
    """Result of materializing a line-spacing fit artifact."""

    source_path: str
    output_path: str
    before_estimated_page_count: int
    after_estimated_page_count: int
    before_content_height_hwpunit: int
    after_content_height_hwpunit: int
    usable_page_height_hwpunit: int
    before_overflow_hwpunit: int
    after_overflow_hwpunit: int
    applied_line_spacing_percent: int | None = None
    changed_para_pr_ids: list[str] = Field(default_factory=list)
    changed_paragraph_count: int = 0
    warnings: list[str] = Field(default_factory=list)


def materialize_line_spacing_fit_to_hwpx(
    source: str | Path,
    *,
    output_path: str | Path,
    min_line_spacing_percent: int = 135,
    step: int = 5,
) -> LineSpacingFitResult:
    """Write a new HWPX artifact with body line spacing reduced enough to fit one page."""

    source_path = Path(source)
    proposal = propose_line_spacing_fit(
        source_path,
        min_percent=min_line_spacing_percent,
        step=step,
    )
    before = estimate_hwpx_document_height(source_path)
    if proposal.proposed_line_spacing_percent is None:
        warning = proposal.reason
        if proposal.warnings:
            warning = f"{warning} {' '.join(proposal.warnings)}"
        return _copy_without_changes(
            source_path,
            output_path=Path(output_path),
            before=before,
            warning=warning,
        )

    return _write_line_spacing_variant(
        source_path,
        output_path=Path(output_path),
        target_percent=proposal.proposed_line_spacing_percent,
        before=before,
    )


def propose_line_spacing_fit(
    source: str | Path,
    *,
    min_percent: int = LINE_SPACING_POLICY_FLOOR_PERCENT,
    preferred_min_percent: int = 150,
    step: int = 5,
) -> LineSpacingFitProposal:
    """Return a preview-only line-spacing fit proposal without writing an artifact."""

    source_path = Path(source)
    _validate_hwpx_source(source_path)
    if step < 1:
        raise ValueError("step must be >= 1.")

    before = estimate_hwpx_document_height(source_path)
    if not before.overflows_one_page:
        return LineSpacingFitProposal(
            source_path=str(source_path),
            status="not_needed",
            policy="safe",
            reason="현재 문서는 1쪽 안에 들어올 것으로 보여요.",
            before_estimated_page_count=before.estimated_page_count,
            after_estimated_page_count=before.estimated_page_count,
            before_content_height_hwpunit=before.estimated_content_height_hwpunit,
            after_content_height_hwpunit=before.estimated_content_height_hwpunit,
            usable_page_height_hwpunit=before.usable_page_height_hwpunit,
            before_overflow_hwpunit=before.overflow_hwpunit,
            after_overflow_hwpunit=before.overflow_hwpunit,
        )

    section_roots = _read_section_roots(source_path)
    target_para_pr_ids = _target_para_pr_ids(before, section_roots)
    target_paragraph_count = _count_paragraphs_with_para_pr(section_roots, target_para_pr_ids)
    warnings: list[str] = []
    if min_percent < LINE_SPACING_POLICY_FLOOR_PERCENT:
        warnings.append(
            f"요청한 줄간격 {min_percent}%는 너무 좁아 보일 수 있어요. "
            f"읽기 쉬운 최소값인 {LINE_SPACING_POLICY_FLOOR_PERCENT}%로 확인했습니다."
        )
    effective_min_percent = max(min_percent, LINE_SPACING_POLICY_FLOOR_PERCENT)
    candidates = _candidate_line_spacing_values(before, effective_min_percent, step)
    if not target_para_pr_ids or not candidates:
        return _blocked_line_spacing_proposal(
            source_path=source_path,
            before=before,
            reason="줄간격을 줄여도 안정적으로 맞출 수 있는 본문 항목을 찾지 못했어요.",
            warnings=warnings,
        )

    best_candidate: tuple[int, int, int, int] | None = None
    for target_percent in candidates:
        after_content_height_hwpunit = _estimate_content_height_with_line_spacing(
            before,
            section_roots=section_roots,
            target_para_pr_ids=target_para_pr_ids,
            target_percent=target_percent,
        )
        after_overflow_hwpunit = max(
            after_content_height_hwpunit - before.usable_page_height_hwpunit,
            0,
        )
        after_estimated_page_count = max(
            ceil(after_content_height_hwpunit / max(before.usable_page_height_hwpunit, 1)),
            1,
        )
        best_candidate = (
            target_percent,
            after_content_height_hwpunit,
            after_overflow_hwpunit,
            after_estimated_page_count,
        )
        if after_estimated_page_count <= 1 and after_overflow_hwpunit == 0:
            policy = _policy_for_line_spacing(target_percent, preferred_min_percent)
            return LineSpacingFitProposal(
                source_path=str(source_path),
                status="ok",
                policy=policy,
                reason=(
                    f"본문 항목 줄간격을 {target_percent}%로 조정하면 "
                    "문서가 1쪽 안에 들어올 것으로 보여요."
                ),
                before_estimated_page_count=before.estimated_page_count,
                after_estimated_page_count=after_estimated_page_count,
                before_content_height_hwpunit=before.estimated_content_height_hwpunit,
                after_content_height_hwpunit=after_content_height_hwpunit,
                usable_page_height_hwpunit=before.usable_page_height_hwpunit,
                before_overflow_hwpunit=before.overflow_hwpunit,
                after_overflow_hwpunit=after_overflow_hwpunit,
                proposed_line_spacing_percent=target_percent,
                changed_para_pr_ids=sorted(
                    target_para_pr_ids,
                    key=lambda value: int(value) if value.isdigit() else 0,
                ),
                changed_paragraph_count=target_paragraph_count,
                warnings=warnings,
            )

    proposal = _blocked_line_spacing_proposal(
        source_path=source_path,
        before=before,
        reason="읽기 쉬운 최소 줄간격까지 줄여도 1쪽 안에 맞추기 어려워요.",
        warnings=warnings,
    )
    if best_candidate is not None:
        _, after_height, after_overflow, after_page_count = best_candidate
        proposal.after_content_height_hwpunit = after_height
        proposal.after_overflow_hwpunit = after_overflow
        proposal.after_estimated_page_count = after_page_count
        proposal.changed_para_pr_ids = sorted(
            target_para_pr_ids,
            key=lambda value: int(value) if value.isdigit() else 0,
        )
        proposal.changed_paragraph_count = target_paragraph_count
    return proposal


def propose_overflow_preview(source: str | Path) -> ReportFitPreview:
    """Return the Phase 2 report fit preview for *source* without writing artifacts."""

    source_path = Path(source)
    height_estimate = estimate_hwpx_document_height(source_path)
    line_spacing_proposal = propose_line_spacing_fit(source_path)
    manual_review_required = line_spacing_proposal.policy == "manual_review"
    return ReportFitPreview(
        source_path=str(source_path),
        height_estimate=height_estimate,
        line_spacing_proposal=line_spacing_proposal,
        rewrite_preview_count=0,
        manual_review_required=manual_review_required,
        warnings=list(line_spacing_proposal.warnings),
    )


def _validate_hwpx_source(source_path: Path) -> None:
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")
    if source_path.suffix.lower() != ".hwpx":
        raise DocumentReadError(f"Line-spacing fit requires an HWPX source: {source_path}")


def _candidate_line_spacing_values(before, min_line_spacing_percent: int, step: int) -> list[int]:
    body_values = sorted(
        {
            item.line_spacing_value
            for item in before.paragraph_estimates
            if item.included
            and item.line_spacing_type == "PERCENT"
            and item.font_size_pt <= 15.5
            and item.line_spacing_value > min_line_spacing_percent
        },
        reverse=True,
    )
    if not body_values:
        return []
    start = body_values[0] - step
    return list(range(start, min_line_spacing_percent - 1, -step))


def _policy_for_line_spacing(
    target_percent: int,
    preferred_min_percent: int,
) -> Literal["safe", "manual_review", "blocked"]:
    if target_percent < LINE_SPACING_POLICY_FLOOR_PERCENT:
        return "blocked"
    if target_percent < preferred_min_percent:
        return "manual_review"
    return "safe"


def _blocked_line_spacing_proposal(
    *,
    source_path: Path,
    before,
    reason: str,
    warnings: list[str],
) -> LineSpacingFitProposal:
    return LineSpacingFitProposal(
        source_path=str(source_path),
        status="blocked",
        policy="blocked",
        reason=reason,
        before_estimated_page_count=before.estimated_page_count,
        before_content_height_hwpunit=before.estimated_content_height_hwpunit,
        usable_page_height_hwpunit=before.usable_page_height_hwpunit,
        before_overflow_hwpunit=before.overflow_hwpunit,
        warnings=warnings,
    )


def _read_section_roots(source_path: Path) -> list[etree._Element]:
    with ZipFile(source_path) as archive:
        section_names = sorted(
            (
                info.filename
                for info in archive.infolist()
                if info.filename.startswith("Contents/section")
                and info.filename.endswith(".xml")
            ),
            key=section_sort_key,
        )
        return [etree.fromstring(archive.read(name)) for name in section_names]


def _count_paragraphs_with_para_pr(
    section_roots: list[etree._Element],
    para_pr_ids: set[str],
) -> int:
    count = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            if paragraph.get("paraPrIDRef") in para_pr_ids:
                count += 1
    return count


def _estimate_content_height_with_line_spacing(
    before,
    *,
    section_roots: list[etree._Element],
    target_para_pr_ids: set[str],
    target_percent: int,
) -> int:
    paragraph_by_index: dict[int, etree._Element] = {}
    index = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            paragraph_by_index[index] = paragraph
            index += 1

    total = 0
    for item in before.paragraph_estimates:
        if not item.included:
            continue
        paragraph = paragraph_by_index.get(item.source_index)
        para_pr_id = paragraph.get("paraPrIDRef") if paragraph is not None else None
        if (
            para_pr_id in target_para_pr_ids
            and item.line_spacing_type == "PERCENT"
            and item.line_spacing_value > target_percent
        ):
            line_height_hwpunit = pt_to_hwpunit(item.font_size_pt * target_percent / 100.0)
            total += (
                item.predicted_line_count * line_height_hwpunit
                + item.margin_top_hwpunit
                + item.margin_bottom_hwpunit
            )
            continue
        total += item.estimated_height_hwpunit
    return total


def _write_line_spacing_variant(
    source_path: Path,
    *,
    output_path: Path,
    target_percent: int,
    before,
) -> LineSpacingFitResult:
    with ZipFile(source_path) as archive:
        archive_entries = {
            info.filename: archive.read(info.filename) for info in archive.infolist()
        }
        header_root = etree.fromstring(archive_entries["Contents/header.xml"])
        section_names = sorted(
            (
                name
                for name in archive_entries
                if name.startswith("Contents/section") and name.endswith(".xml")
            ),
            key=section_sort_key,
        )
        section_roots = [etree.fromstring(archive_entries[name]) for name in section_names]

    para_pr_ids = _target_para_pr_ids(before, section_roots)
    changed_para_pr_ids = _set_para_pr_line_spacing(
        header_root,
        para_pr_ids=para_pr_ids,
        target_percent=target_percent,
    )
    changed_paragraph_count = _strip_affected_linesegarrays(section_roots, changed_para_pr_ids)
    preview_text = build_preview_text(section_roots)
    updated_content_hpf = update_content_hpf_modified_date(
        archive_entries.get("Contents/content.hpf"),
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(source_path) as archive, ZipFile(output_path, "w") as output_archive:
        for info in archive.infolist():
            if info.filename == "Contents/header.xml":
                output_archive.writestr(
                    info,
                    etree.tostring(
                        header_root,
                        encoding="UTF-8",
                        xml_declaration=True,
                        standalone=True,
                    ),
                )
                continue
            if info.filename in section_names:
                section_index = section_names.index(info.filename)
                output_archive.writestr(
                    info,
                    etree.tostring(
                        section_roots[section_index],
                        encoding="UTF-8",
                        xml_declaration=True,
                        standalone=True,
                    ),
                )
                continue
            if info.filename == "Preview/PrvText.txt":
                output_archive.writestr(info, preview_text.encode("utf-8"))
                continue
            if info.filename == "Contents/content.hpf" and updated_content_hpf is not None:
                output_archive.writestr(info, updated_content_hpf)
                continue
            output_archive.writestr(info, archive.read(info.filename))

    after = estimate_hwpx_document_height(output_path)
    return LineSpacingFitResult(
        source_path=str(source_path),
        output_path=str(output_path),
        before_estimated_page_count=before.estimated_page_count,
        after_estimated_page_count=after.estimated_page_count,
        before_content_height_hwpunit=before.estimated_content_height_hwpunit,
        after_content_height_hwpunit=after.estimated_content_height_hwpunit,
        usable_page_height_hwpunit=after.usable_page_height_hwpunit,
        before_overflow_hwpunit=before.overflow_hwpunit,
        after_overflow_hwpunit=after.overflow_hwpunit,
        applied_line_spacing_percent=target_percent,
        changed_para_pr_ids=changed_para_pr_ids,
        changed_paragraph_count=changed_paragraph_count,
    )


def _target_para_pr_ids(before, section_roots: list[etree._Element]) -> set[str]:
    paragraph_by_index: dict[int, etree._Element] = {}
    index = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            paragraph_by_index[index] = paragraph
            index += 1

    target_ids: set[str] = set()
    for item in before.paragraph_estimates:
        if not item.included:
            continue
        if item.line_spacing_type != "PERCENT" or item.font_size_pt > 15.5:
            continue
        paragraph = paragraph_by_index.get(item.source_index)
        if paragraph is None:
            continue
        para_pr_id = paragraph.get("paraPrIDRef")
        if para_pr_id:
            target_ids.add(para_pr_id)
    return target_ids


def _set_para_pr_line_spacing(
    header_root: etree._Element,
    *,
    para_pr_ids: set[str],
    target_percent: int,
) -> list[str]:
    changed: list[str] = []
    for para_pr_id in sorted(para_pr_ids, key=lambda value: int(value) if value.isdigit() else 0):
        para_pr_nodes = header_root.xpath(f".//*[local-name()='paraPr' and @id='{para_pr_id}']")
        if not para_pr_nodes:
            continue
        line_spacing_nodes = para_pr_nodes[0].xpath(".//*[local-name()='lineSpacing']")
        node_changed = False
        for line_spacing in line_spacing_nodes:
            if line_spacing.get("type", "PERCENT") != "PERCENT":
                continue
            current_value = _int_attr(line_spacing, "value")
            if current_value <= target_percent:
                continue
            line_spacing.set("value", str(target_percent))
            node_changed = True
        if node_changed:
            changed.append(para_pr_id)
    return changed


def _strip_affected_linesegarrays(
    section_roots: list[etree._Element],
    changed_para_pr_ids: list[str],
) -> int:
    changed_ids = set(changed_para_pr_ids)
    count = 0
    for section_root in section_roots:
        for paragraph in section_root.xpath(".//hp:p", namespaces=NS):
            if paragraph.get("paraPrIDRef") not in changed_ids:
                continue
            strip_linesegarray(paragraph)
            count += 1
    return count


def _copy_without_changes(
    source_path: Path,
    *,
    output_path: Path,
    before,
    warning: str,
) -> LineSpacingFitResult:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(source_path.read_bytes())
    return LineSpacingFitResult(
        source_path=str(source_path),
        output_path=str(output_path),
        before_estimated_page_count=before.estimated_page_count,
        after_estimated_page_count=before.estimated_page_count,
        before_content_height_hwpunit=before.estimated_content_height_hwpunit,
        after_content_height_hwpunit=before.estimated_content_height_hwpunit,
        usable_page_height_hwpunit=before.usable_page_height_hwpunit,
        before_overflow_hwpunit=before.overflow_hwpunit,
        after_overflow_hwpunit=before.overflow_hwpunit,
        warnings=[warning],
    )


def _int_attr(element: etree._Element, name: str, *, default: int = 0) -> int:
    raw_value = element.get(name)
    if raw_value in (None, ""):
        return default
    try:
        return int(raw_value)
    except ValueError:
        return default
