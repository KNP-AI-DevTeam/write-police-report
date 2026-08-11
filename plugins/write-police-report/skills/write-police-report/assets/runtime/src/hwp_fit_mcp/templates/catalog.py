"""Helpers for loading extracted template catalogs from disk."""

from __future__ import annotations

import json
from pathlib import Path

from hwp_fit_mcp.templates.identity import canonical_template_id
from hwp_fit_mcp.templates.extract_package import extract_template_catalog_from_hwpx
from hwp_fit_mcp.templates.models import (
    TemplateCatalog,
    TemplateContentSchema,
    TemplateManifest,
    TemplateStyleProfile,
)


def load_template_catalog(template_dir: Path | str) -> TemplateCatalog:
    """Load a previously extracted template catalog from *template_dir*."""

    template_path = Path(template_dir).expanduser().resolve()
    manifest = _load_manifest(template_path)
    content_schema = _load_content_schema(template_path)
    style_profile = _load_style_profile(template_path)
    return TemplateCatalog(
        source_hwpx_path=manifest.source_hwpx_path,
        manifest=manifest,
        content_schema=content_schema,
        style_profile=style_profile,
    )


def load_template_raw_catalog(template_dir: Path | str) -> TemplateCatalog:
    """Load manifest/schema from disk and derive placeholder styles from template_raw.hwpx."""

    template_path = Path(template_dir).expanduser().resolve()
    manifest = _load_manifest(template_path)
    content_schema = _load_content_schema(template_path)
    template_raw_path = template_path / "template_raw.hwpx"
    raw_catalog = extract_template_catalog_from_hwpx(
        template_raw_path,
        template_dir=template_path,
        default_table_style_source=manifest.default_table_style_source,
    )
    style_profile = raw_catalog.style_profile.model_copy(
        update={
            "template_id": manifest.template_id,
            "template_name": manifest.template_name,
            "source_hwpx_path": str(template_raw_path),
        }
    )
    return TemplateCatalog(
        source_hwpx_path=str(template_raw_path),
        manifest=manifest,
        content_schema=content_schema,
        style_profile=style_profile,
    )


def _load_manifest(template_path: Path) -> TemplateManifest:
    manifest = TemplateManifest.model_validate(
        _read_json(template_path / "manifest.json"),
    )
    return manifest.model_copy(
        update={"template_id": canonical_template_id(manifest.template_id)}
    )


def _load_content_schema(template_path: Path) -> TemplateContentSchema:
    content_schema = TemplateContentSchema.model_validate(
        _read_json(template_path / "content_schema.json"),
    )
    return content_schema.model_copy(
        update={"template_id": canonical_template_id(content_schema.template_id)}
    )


def _load_style_profile(template_path: Path) -> TemplateStyleProfile:
    style_profile = TemplateStyleProfile.model_validate(
        _read_json(template_path / "style_profile.json"),
    )
    return style_profile.model_copy(
        update={"template_id": canonical_template_id(style_profile.template_id)}
    )


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
