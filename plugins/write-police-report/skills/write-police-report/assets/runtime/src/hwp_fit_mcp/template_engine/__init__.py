"""Template Engine public API."""

from hwp_fit_mcp.editor import TableSpec
from hwp_fit_mcp.template_engine.assemble import assemble_template
from hwp_fit_mcp.template_engine.table_assets import (
    render_merged_table_host_paragraph_from_markdown,
    render_merged_table_host_paragraph_from_spec,
)
from hwp_fit_mcp.template_engine.date_normalizer import (
    DateNormalizationResult,
    format_general_report_date,
    format_press_release_date,
    normalize_dates_in_text,
    normalize_dates_in_text_with_diagnostics,
    normalize_press_release_dates_in_text,
    normalize_press_release_dates_in_text_with_diagnostics,
)
from hwp_fit_mcp.template_engine.general_report_draft import (
    general_report_draft_to_payload,
    validate_general_report_draft,
)
from hwp_fit_mcp.template_engine.general_report_markdown import (
    parse_general_report_markdown_payload,
)
from hwp_fit_mcp.template_engine.models import (
    AssembledDocumentArtifact,
    AssemblyBlock,
    AssemblyOccurrence,
    RepeatBlockSpec,
    ScopedFieldRef,
    TemplateAssemblyPlan,
    TemplateRenderOptions,
)
from hwp_fit_mcp.template_engine.render_config import (
    DEFAULT_TEMPLATE_RENDER_CONFIG_PATH,
    FootnoteConfig,
    HangingIndentConfig,
    LeadingParentheticalConfig,
    MarkdownTableConfig,
    ParentheticalConfig,
    RepeatMarkdownTableConfig,
    RepeatMarkdownTableWidthConfig,
    ResolvedTemplateRenderPolicy,
    SecondaryParentheticalConfig,
    SpacingReductionConfig,
    TableRenderingConfig,
    TemplateRenderingConfig,
    TemplateRenderingOverride,
    TemplateRenderingPolicy,
    VerticalFitConfig,
    load_template_render_config,
    resolve_template_render_policy,
)

__all__ = [
    "AssembledDocumentArtifact",
    "AssemblyBlock",
    "AssemblyOccurrence",
    "DEFAULT_TEMPLATE_RENDER_CONFIG_PATH",
    "DateNormalizationResult",
    "FootnoteConfig",
    "HangingIndentConfig",
    "LeadingParentheticalConfig",
    "MarkdownTableConfig",
    "ParentheticalConfig",
    "RepeatBlockSpec",
    "RepeatMarkdownTableConfig",
    "RepeatMarkdownTableWidthConfig",
    "ResolvedTemplateRenderPolicy",
    "ScopedFieldRef",
    "SecondaryParentheticalConfig",
    "SpacingReductionConfig",
    "TableSpec",
    "TableRenderingConfig",
    "TemplateAssemblyPlan",
    "TemplateRenderOptions",
    "TemplateRenderingConfig",
    "TemplateRenderingOverride",
    "TemplateRenderingPolicy",
    "VerticalFitConfig",
    "assemble_template",
    "format_general_report_date",
    "format_press_release_date",
    "general_report_draft_to_payload",
    "load_template_render_config",
    "normalize_dates_in_text",
    "normalize_dates_in_text_with_diagnostics",
    "normalize_press_release_dates_in_text",
    "normalize_press_release_dates_in_text_with_diagnostics",
    "parse_general_report_markdown_payload",
    "render_merged_table_host_paragraph_from_markdown",
    "render_merged_table_host_paragraph_from_spec",
    "resolve_template_render_policy",
    "validate_general_report_draft",
]
