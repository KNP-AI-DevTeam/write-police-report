"""Backward-compatible import shim for template catalog models."""

from hwp_fit_mcp.templates.models import (
    PageNumberDisplayOn,
    PageNumberPosition,
    PlaceholderOccurrence,
    ResolvedPlaceholderStyle,
    TableCellContext,
    TemplateCatalog,
    TemplateContentSchema,
    TemplateFieldSchema,
    TemplateHeaderPolicy,
    TemplateFieldStyleProfile,
    TemplateManifest,
    TemplatePageLayout,
    TemplateRepeatBlockSchema,
    TemplatePageNumberPolicy,
    TemplateStyleProfile,
)

__all__ = [
    "PageNumberDisplayOn",
    "PageNumberPosition",
    "PlaceholderOccurrence",
    "ResolvedPlaceholderStyle",
    "TableCellContext",
    "TemplateCatalog",
    "TemplateContentSchema",
    "TemplateFieldSchema",
    "TemplateHeaderPolicy",
    "TemplateFieldStyleProfile",
    "TemplateManifest",
    "TemplatePageLayout",
    "TemplateRepeatBlockSchema",
    "TemplatePageNumberPolicy",
    "TemplateStyleProfile",
]
