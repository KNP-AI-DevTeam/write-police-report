"""Preview patch effects without writing back to disk."""

from __future__ import annotations

from pathlib import Path
import uuid

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.domain import DocumentPatch, ParagraphIR, PatchOperation, PatchPreview, PatchTarget
from hwp_fit_mcp.generation.propose_ratio import propose_ratio_for_paragraph
from hwp_fit_mcp.generation.propose_spacing import propose_spacing_for_paragraph
from hwp_fit_mcp.layout.rewrite_rules import propose_rewrites


def build_patch(
    paragraph: ParagraphIR,
    *,
    suggested_spacing: int | None = None,
    suggested_ratio: int | None = None,
    replacement_text: str | None = None,
    allow_ratio: bool = False,
    min_ratio: int = 90,
) -> DocumentPatch:
    """Create a patch for *paragraph* from the provided inputs."""

    operations: list[PatchOperation] = []
    reasons: list[str] = []

    spacing_proposal = None
    if suggested_spacing is None and replacement_text is None and suggested_ratio is None:
        spacing_proposal = propose_spacing_for_paragraph(paragraph)
        suggested_spacing = spacing_proposal.suggested_spacing
        if spacing_proposal.suggested_spacing is not None:
            reasons.append(spacing_proposal.reason)

    if suggested_spacing is not None and suggested_spacing != paragraph.style_profile.spacing:
        operations.append(
            PatchOperation(
                op="set_spacing",
                field="style_profile.spacing",
                from_value=paragraph.style_profile.spacing,
                to_value=suggested_spacing,
            )
        )
        reasons.append("문단이 넘치지 않도록 자간을 조금 줄입니다.")

    ratio_proposal = None
    if (
        not operations
        and suggested_ratio is None
        and allow_ratio
        and replacement_text is None
        and (
            spacing_proposal is None
            or not spacing_proposal.fits_after_spacing
        )
    ):
        ratio_proposal = propose_ratio_for_paragraph(paragraph, min_ratio=min_ratio)
        suggested_ratio = ratio_proposal.suggested_ratio
        if ratio_proposal.suggested_ratio is not None:
            reasons.append(ratio_proposal.reason)

    if suggested_ratio is not None and suggested_ratio != paragraph.style_profile.ratio:
        operations.append(
            PatchOperation(
                op="set_ratio",
                field="style_profile.ratio",
                from_value=paragraph.style_profile.ratio,
                to_value=suggested_ratio,
            )
        )
        reasons.append("허용된 범위 안에서 장평을 줄여 문단을 맞춥니다.")

    if replacement_text is None and not operations:
        upstream_failure_reason = None
        if spacing_proposal is not None and not spacing_proposal.fits_after_spacing:
            upstream_failure_reason = spacing_proposal.reason
        if ratio_proposal is not None and not ratio_proposal.fits_after_ratio:
            upstream_failure_reason = " ".join(
                part for part in [upstream_failure_reason, ratio_proposal.reason] if part
            )
        rewrites = propose_rewrites(
            paragraph,
            upstream_failure_reason=upstream_failure_reason,
        )
        if rewrites:
            replacement_text = rewrites[0].proposed_text
            reasons.append(rewrites[0].reason)

    if replacement_text is not None and replacement_text != paragraph.text:
        operations.append(
            PatchOperation(
                op="replace_text",
                field="text",
                from_value=paragraph.text,
                to_value=replacement_text,
            )
        )
        reasons.append("원래 뜻을 유지하면서 문장을 더 짧게 다듬습니다.")

    if not operations:
        reasons.append("자동으로 제안할 수 있는 수정 사항을 찾지 못했어요.")

    return DocumentPatch(
        patch_id=f"patch-{uuid.uuid4().hex[:8]}",
        target=PatchTarget(paragraph_id=paragraph.paragraph_id),
        operations=operations,
        reason=" ".join(reasons),
    )


def reverse_patch(patch: DocumentPatch) -> DocumentPatch | None:
    """Return a reverse patch that can roll back *patch* when supported."""

    if not patch.operations:
        return None
    return DocumentPatch(
        patch_id=f"{patch.patch_id}-reverse",
        target=patch.target.model_copy(deep=True),
        operations=[
            PatchOperation(
                op=operation.op,
                field=operation.field,
                from_value=operation.to_value,
                to_value=operation.from_value,
            )
            for operation in reversed(patch.operations)
        ],
        reason=f"Reverse patch for {patch.patch_id}.",
    )


def preview_for_patch(paragraph: ParagraphIR, patch: DocumentPatch) -> PatchPreview:
    """Return an in-memory preview for *patch* against *paragraph*."""

    after_text = paragraph.text
    after_spacing = paragraph.style_profile.spacing
    after_ratio = paragraph.style_profile.ratio
    changed_fields: list[str] = []
    for operation in patch.operations:
        if operation.op == "replace_text":
            after_text = str(operation.to_value)
        if operation.op == "set_spacing":
            after_spacing = int(operation.to_value)
        if operation.op == "set_ratio":
            after_ratio = int(operation.to_value)
        changed_fields.append(operation.field)

    return PatchPreview(
        paragraph_id=paragraph.paragraph_id,
        before_text=paragraph.text,
        after_text=after_text,
        before_spacing=paragraph.style_profile.spacing,
        after_spacing=after_spacing,
        before_ratio=paragraph.style_profile.ratio,
        after_ratio=after_ratio,
        changed_fields=changed_fields,
    )


def preview_patch(
    source: str | Path,
    paragraph_id: str,
    *,
    suggested_spacing: int | None = None,
    suggested_ratio: int | None = None,
    replacement_text: str | None = None,
    allow_ratio: bool = False,
    min_ratio: int = 90,
) -> PatchPreview:
    """Return an in-memory preview for a prospective patch."""

    document = load_document_from_source(source)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    patch = build_patch(
        paragraph,
        suggested_spacing=suggested_spacing,
        suggested_ratio=suggested_ratio,
        replacement_text=replacement_text,
        allow_ratio=allow_ratio,
        min_ratio=min_ratio,
    )
    return preview_for_patch(paragraph, patch)
