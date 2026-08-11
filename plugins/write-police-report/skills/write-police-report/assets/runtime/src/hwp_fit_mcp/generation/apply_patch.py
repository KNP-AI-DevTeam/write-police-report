"""Apply patch operations and materialize patched HWPX artifacts when possible."""

from __future__ import annotations

from pathlib import Path

from hwp_fit_mcp.analysis.analyze import get_paragraph_by_id, load_document_from_source
from hwp_fit_mcp.domain import ApplyResult, DocumentIR, DocumentPatch, TextRun
from hwp_fit_mcp.editor.hwpx_patch_editor import materialize_patch_to_hwpx
from hwp_fit_mcp.generation.preview_patch import build_patch, preview_for_patch, reverse_patch


def apply_patch(
    source: str | Path,
    paragraph_id: str,
    *,
    suggested_spacing: int | None = None,
    suggested_ratio: int | None = None,
    replacement_text: str | None = None,
    allow_ratio: bool = False,
    min_ratio: int = 90,
    output_path: str | Path | None = None,
) -> ApplyResult:
    """Build and apply a patch for one paragraph."""

    source_path = Path(source)
    document = load_document_from_source(source_path)
    paragraph = get_paragraph_by_id(document, paragraph_id)
    patch = build_patch(
        paragraph,
        suggested_spacing=suggested_spacing,
        suggested_ratio=suggested_ratio,
        replacement_text=replacement_text,
        allow_ratio=allow_ratio,
        min_ratio=min_ratio,
    )
    return apply_document_patch(source_path, patch, output_path=output_path)


def apply_document_patch(
    source: str | Path,
    patch: DocumentPatch,
    *,
    output_path: str | Path | None = None,
) -> ApplyResult:
    """Apply *patch* to *source* and materialize a patched HWPX artifact when supported."""

    source_path = Path(source)
    document = load_document_from_source(source_path)
    paragraph = get_paragraph_by_id(document, patch.target.paragraph_id)
    preview = preview_for_patch(paragraph, patch)
    updated_document = _apply_patch_to_document(document, patch)
    warnings = list(updated_document.warnings)
    reverse_document_patch = reverse_patch(patch)
    if patch.operations and source_path.suffix.lower() == ".hwpx":
        materialized_output_path = materialize_patch_to_hwpx(
            source_path,
            patch,
            output_path=output_path,
        )
        warnings.append(f"수정본을 새 파일로 만들었어요: {materialized_output_path}")
        warnings.append("원본 문서는 그대로 두었습니다.")
        return ApplyResult(
            status="ok",
            dry_run=False,
            output_path=str(materialized_output_path),
            patch=patch,
            reverse_patch=reverse_document_patch,
            preview=preview,
            warnings=warnings,
        )

    warnings.append("미리보기만 확인했어요. 원본 문서는 그대로 두었습니다.")
    return ApplyResult(
        status="ok",
        dry_run=True,
        output_path=None,
        patch=patch,
        reverse_patch=reverse_document_patch,
        preview=preview,
        warnings=warnings,
    )


def _apply_patch_to_document(document: DocumentIR, patch: DocumentPatch) -> DocumentIR:
    updated = document.model_copy(deep=True)
    paragraph = get_paragraph_by_id(updated, patch.target.paragraph_id)
    for operation in patch.operations:
        if operation.op == "replace_text":
            paragraph.text = str(operation.to_value)
            if paragraph.runs:
                paragraph.runs[0].text = paragraph.text
                for run in paragraph.runs[1:]:
                    run.text = ""
            else:
                paragraph.runs = [
                    TextRun(
                        text=paragraph.text,
                        style_profile=paragraph.style_profile.model_copy(deep=True),
                    )
                ]
        elif operation.op == "set_spacing":
            paragraph.style_profile.spacing = int(operation.to_value)
            for run in paragraph.runs:
                if run.style_profile is not None:
                    run.style_profile.spacing = int(operation.to_value)
        elif operation.op == "set_ratio":
            paragraph.style_profile.ratio = int(operation.to_value)
            for run in paragraph.runs:
                if run.style_profile is not None:
                    run.style_profile.ratio = int(operation.to_value)
    return updated
