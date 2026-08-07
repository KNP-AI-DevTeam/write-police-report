"""Document generation and patch workflows."""

from hwp_fit_mcp.generation.apply_patch import apply_document_patch, apply_patch
from hwp_fit_mcp.generation.edit_rewrite import (
    EditRewriteProvider,
    EditRewriteRequest,
    EditRewriteResult,
    OpenAIEditRewriteProvider,
    get_edit_rewrite_provider,
)
from hwp_fit_mcp.generation.preview_patch import build_patch, preview_patch, reverse_patch
from hwp_fit_mcp.generation.propose_ratio import propose_ratio_fix, propose_ratio_for_paragraph
from hwp_fit_mcp.generation.propose_rewrite import propose_llm_rewrite_fix, propose_rewrite_fix
from hwp_fit_mcp.generation.propose_spacing import (
    propose_spacing_fix,
    propose_spacing_for_paragraph,
)
from hwp_fit_mcp.generation.region_police_report import (
    RegionPoliceReportDraft,
    region_police_draft_to_payload,
)
from hwp_fit_mcp.generation.speech_material import (
    GeneratedSpeechMaterialDraft,
    SpeechMaterialContext,
    SpeechMaterialEventBrief,
    extract_speech_material_event_brief,
    generate_speech_material_payload,
)
from hwp_fit_mcp.generation.table_transpose import (
    TableTransposeResult,
    transpose_general_report_tables,
    transpose_table_payload,
)
from hwp_fit_mcp.generation.text_replacement import replace_paragraph_text, replace_sentence_text


def __getattr__(name: str):
    if name == "generate_general_report_draft":
        from hwp_fit_mcp.generation.openai_report_draft import generate_general_report_draft

        return generate_general_report_draft
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "RegionPoliceReportDraft",
    "TableTransposeResult",
    "apply_document_patch",
    "apply_patch",
    "build_patch",
    "EditRewriteProvider",
    "EditRewriteRequest",
    "EditRewriteResult",
    "generate_general_report_draft",
    "GeneratedSpeechMaterialDraft",
    "SpeechMaterialEventBrief",
    "extract_speech_material_event_brief",
    "generate_speech_material_payload",
    "get_edit_rewrite_provider",
    "OpenAIEditRewriteProvider",
    "preview_patch",
    "propose_ratio_fix",
    "propose_ratio_for_paragraph",
    "propose_llm_rewrite_fix",
    "propose_rewrite_fix",
    "propose_spacing_fix",
    "propose_spacing_for_paragraph",
    "region_police_draft_to_payload",
    "replace_paragraph_text",
    "replace_sentence_text",
    "reverse_patch",
    "SpeechMaterialContext",
    "transpose_general_report_tables",
    "transpose_table_payload",
]
