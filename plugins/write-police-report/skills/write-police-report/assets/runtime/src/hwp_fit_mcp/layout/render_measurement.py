"""Rendered HWPX measurement using the rhwp PageLayerTree sidecar."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.rhwp_layer import get_or_create_render_context


class RenderedParagraphMeasurement(BaseModel):
    """One paragraph-like rendered line group from an assembled HWPX artifact."""

    paragraph_id: str | None = None
    section_index: int | None = None
    paragraph_index: int | None = None
    json_path: str | None = None
    page_indices: list[int] = Field(default_factory=list)
    line_count: int
    text_preview: str
    line_bboxes_px: list[dict[str, float]] = Field(default_factory=list)


class RenderedHwpxMeasurement(BaseModel):
    """Document-level rhwp measurement for an assembled HWPX artifact."""

    status: Literal["ok"] = "ok"
    basis: Literal["rhwp_layer"] = "rhwp_layer"
    source_path: str
    target_page_count: int | None = None
    page_count: int
    target_met: bool | None = None
    page_delta: int | None = None
    page_overflows_target: bool | None = None
    paragraph_measurements: list[RenderedParagraphMeasurement] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)


def measure_rendered_hwpx(
    source: str | Path,
    *,
    target_page_count: int | None = None,
) -> RenderedHwpxMeasurement:
    """Measure an assembled HWPX document with rhwp-rendered page data."""

    source_path = Path(source)
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")
    if source_path.suffix.lower() != ".hwpx":
        raise DocumentReadError(f"Rendered measurement requires an HWPX source: {source_path}")
    if target_page_count is not None and target_page_count < 1:
        raise ValueError("target_page_count must be >= 1.")

    context = get_or_create_render_context(source_path)
    pages = context.render.pages
    if not pages:
        raise DocumentReadError(f"rhwp returned no rendered pages for {source_path}")

    page_count = len(pages)
    paragraph_measurements, warnings = _paragraph_measurements_from_pages(pages)
    target_met = None
    page_delta = None
    page_overflows_target = None
    if target_page_count is not None:
        page_delta = page_count - target_page_count
        target_met = page_delta == 0
        page_overflows_target = page_delta > 0

    diagnostics = dict(context.render.diagnostics or {})
    diagnostics.update(context.diagnostics)
    diagnostics["rendered_page_indices"] = [page.page_index for page in pages]
    diagnostics["line_overlay_count"] = sum(len(page.line_overlays) for page in pages)
    return RenderedHwpxMeasurement(
        source_path=str(source_path),
        target_page_count=target_page_count,
        page_count=page_count,
        target_met=target_met,
        page_delta=page_delta,
        page_overflows_target=page_overflows_target,
        paragraph_measurements=paragraph_measurements,
        warnings=warnings,
        diagnostics=diagnostics,
    )


def _paragraph_measurements_from_pages(pages: list[Any]) -> tuple[list[RenderedParagraphMeasurement], list[str]]:
    grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
    warnings: list[str] = []
    unmapped_line_count = 0
    for page in pages:
        for line in page.line_overlays:
            key = (
                line.section_index,
                line.paragraph_index,
                line.json_path,
                line.paragraph_id,
            )
            if key == (None, None, None, None):
                unmapped_line_count += 1
            item = grouped.setdefault(
                key,
                {
                    "paragraph_id": line.paragraph_id,
                    "section_index": line.section_index,
                    "paragraph_index": line.paragraph_index,
                    "json_path": line.json_path,
                    "page_indices": set(),
                    "texts": [],
                    "line_bboxes_px": [],
                    "line_count": 0,
                },
            )
            if line.page_index is not None:
                item["page_indices"].add(line.page_index)
            item["texts"].append(line.text)
            item["line_bboxes_px"].append(line.bbox)
            item["line_count"] += 1

    if unmapped_line_count:
        warnings.append(f"rhwp line overlay {unmapped_line_count}개를 문단 식별자에 매핑하지 못했어요.")

    measurements = [
        RenderedParagraphMeasurement(
            paragraph_id=item["paragraph_id"],
            section_index=item["section_index"],
            paragraph_index=item["paragraph_index"],
            json_path=item["json_path"],
            page_indices=sorted(item["page_indices"]),
            line_count=item["line_count"],
            text_preview=_preview("".join(item["texts"])),
            line_bboxes_px=item["line_bboxes_px"],
        )
        for item in grouped.values()
    ]
    measurements.sort(
        key=lambda item: (
            item.page_indices[0] if item.page_indices else 10**9,
            item.section_index if item.section_index is not None else 10**9,
            item.paragraph_index if item.paragraph_index is not None else 10**9,
            item.json_path or "",
        )
    )
    return measurements, warnings


def _preview(text: str, max_chars: int = 80) -> str:
    normalized = " ".join(str(text or "").split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 1] + "…"
