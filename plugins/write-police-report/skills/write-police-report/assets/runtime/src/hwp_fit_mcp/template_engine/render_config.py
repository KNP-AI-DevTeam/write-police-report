"""Config-backed rendering policy resolution for template assembly."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from hwp_fit_mcp.template_engine.models import (
    DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR,
    TemplateRenderOptions,
)
from hwp_fit_mcp.templates.identity import (
    PRESS_RELEASE_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)
from hwp_fit_mcp.runtime_paths import project_path

_HEX_COLOR_PATTERN = re.compile(r"^#?[0-9A-Fa-f]{6}$")
DEFAULT_TEMPLATE_RENDER_CONFIG_PATH = (
    project_path("config", "template_rendering.toml")
)


def _normalize_hex_color(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized or normalized.lower() == "none":
        return None
    if _HEX_COLOR_PATTERN.fullmatch(normalized) is None:
        raise ValueError("Color values must be hex RGB strings like '#4962A0' or 'none'.")
    if not normalized.startswith("#"):
        normalized = f"#{normalized}"
    return normalized.upper()


class SpacingReductionConfig(BaseModel):
    enabled: bool = True
    min_spacing: int = -10
    step: int = 1
    target_line_delta: int = 1

    @field_validator("step", "target_line_delta")
    @classmethod
    def _validate_positive_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Spacing config values must be positive integers.")
        return value

    @field_validator("min_spacing")
    @classmethod
    def _validate_min_spacing(cls, value: int) -> int:
        if not -30 <= value <= 0:
            raise ValueError("min_spacing must be between -30 and 0.")
        return value


class LeadingParentheticalConfig(BaseModel):
    enabled: bool = True
    bold: bool = True
    text_color: str | None = DEFAULT_LEADING_PARENTHETICAL_TEXT_COLOR

    @field_validator("text_color")
    @classmethod
    def _validate_text_color(cls, value: str | None) -> str | None:
        return _normalize_hex_color(value)


class SecondaryParentheticalConfig(BaseModel):
    shrink_enabled: bool = True
    font_delta_pt: float = 2.0

    @field_validator("font_delta_pt")
    @classmethod
    def _validate_non_negative_delta(cls, value: float) -> float:
        if value < 0:
            raise ValueError("font_delta_pt must be zero or positive.")
        return value


class ParentheticalConfig(BaseModel):
    leading: LeadingParentheticalConfig = Field(default_factory=LeadingParentheticalConfig)
    secondary: SecondaryParentheticalConfig = Field(default_factory=SecondaryParentheticalConfig)


class HangingIndentConfig(BaseModel):
    enabled: bool = True
    include_bullets: bool = True
    include_footnotes: bool = True


class FootnoteConfig(BaseModel):
    marker_style: Literal["stars", "arabic_paren"] = "stars"
    inline_marker_superscript: bool = True


class VerticalFitConfig(BaseModel):
    enabled: bool = False
    target_page_count: int = 1
    default_line_spacing_percent: int = 160
    min_line_spacing_percent: int = 150
    max_line_spacing_percent: int = 160
    manual_review_min_line_spacing_percent: int = 135
    step: int = 5

    @field_validator(
        "target_page_count",
        "default_line_spacing_percent",
        "min_line_spacing_percent",
        "max_line_spacing_percent",
        "manual_review_min_line_spacing_percent",
        "step",
    )
    @classmethod
    def _validate_positive_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Vertical fit config values must be positive integers.")
        return value

    @model_validator(mode="after")
    def _validate_line_spacing_bounds(self) -> VerticalFitConfig:
        if self.min_line_spacing_percent > self.max_line_spacing_percent:
            raise ValueError("min_line_spacing_percent must be <= max_line_spacing_percent.")
        if self.default_line_spacing_percent > self.max_line_spacing_percent:
            raise ValueError("default_line_spacing_percent must be <= max_line_spacing_percent.")
        if self.manual_review_min_line_spacing_percent > self.min_line_spacing_percent:
            raise ValueError(
                "manual_review_min_line_spacing_percent must be <= min_line_spacing_percent."
            )
        return self


class MarkdownTableConfig(BaseModel):
    column_width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    treat_as_char: bool = True


class RepeatMarkdownTableWidthConfig(BaseModel):
    mode: Literal["prototype", "previous_bullet_indent"] = "previous_bullet_indent"
    fallback: Literal["prototype"] = "prototype"
    page_width_basis: Literal["page_minus_side_margins"] = "page_minus_side_margins"


class RepeatMarkdownTableConfig(BaseModel):
    insert_before_footnotes: bool = True
    column_width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    treat_as_char: bool = True
    width: RepeatMarkdownTableWidthConfig = Field(default_factory=RepeatMarkdownTableWidthConfig)


class TableRenderingConfig(BaseModel):
    markdown_block: MarkdownTableConfig = Field(default_factory=MarkdownTableConfig)
    repeat_markdown: RepeatMarkdownTableConfig = Field(default_factory=RepeatMarkdownTableConfig)


class TemplateRenderingPolicy(BaseModel):
    spacing: SpacingReductionConfig = Field(default_factory=SpacingReductionConfig)
    vertical_fit: VerticalFitConfig = Field(default_factory=VerticalFitConfig)
    parenthetical: ParentheticalConfig = Field(default_factory=ParentheticalConfig)
    hanging_indent: HangingIndentConfig = Field(default_factory=HangingIndentConfig)
    footnote: FootnoteConfig = Field(default_factory=FootnoteConfig)
    tables: TableRenderingConfig = Field(default_factory=TableRenderingConfig)


class ResolvedTemplateRenderPolicy(TemplateRenderingPolicy):
    """Fully merged rendering policy used by the assembly pipeline."""


class TemplateRenderingOverride(BaseModel):
    template_dir_name: str | None = None
    template_id: str | None = None
    spacing: SpacingReductionConfig | None = None
    vertical_fit: VerticalFitConfig | None = None
    parenthetical: ParentheticalConfig | None = None
    hanging_indent: HangingIndentConfig | None = None
    footnote: FootnoteConfig | None = None
    tables: TableRenderingConfig | None = None

    @model_validator(mode="after")
    def _validate_selector_presence(self) -> TemplateRenderingOverride:
        if not (self.template_dir_name or self.template_id):
            raise ValueError(
                "Each template override must set template_dir_name and/or template_id."
            )
        return self

    def matches(self, *, template_dir_name: str, template_id: str) -> bool:
        if self.template_dir_name is not None and self.template_dir_name != template_dir_name:
            return False
        if self.template_id is not None and canonical_template_id(self.template_id) != canonical_template_id(template_id):
            return False
        return True


class TemplateRenderingConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    global_: TemplateRenderingPolicy = Field(
        default_factory=TemplateRenderingPolicy,
        alias="global",
    )
    template_overrides: list[TemplateRenderingOverride] = Field(default_factory=list)


_RENDER_OPTION_PATHS: dict[str, tuple[str, ...]] = {
    "shrink_parenthetical_text": ("parenthetical", "secondary", "shrink_enabled"),
    "parenthetical_font_delta_pt": ("parenthetical", "secondary", "font_delta_pt"),
    "leading_parenthetical_enabled": ("parenthetical", "leading", "enabled"),
    "leading_parenthetical_bold": ("parenthetical", "leading", "bold"),
    "leading_parenthetical_text_color": ("parenthetical", "leading", "text_color"),
    "auto_hanging_indent": ("hanging_indent", "enabled"),
    "hanging_indent_include_bullets": ("hanging_indent", "include_bullets"),
    "hanging_indent_include_footnotes": ("hanging_indent", "include_footnotes"),
    "footnote_marker_style": ("footnote", "marker_style"),
    "inline_footnote_marker_superscript": ("footnote", "inline_marker_superscript"),
    "auto_spacing_line_reduction": ("spacing", "enabled"),
    "auto_spacing_step": ("spacing", "step"),
    "auto_spacing_target_line_delta": ("spacing", "target_line_delta"),
    "max_negative_spacing": ("spacing", "min_spacing"),
    "markdown_table_column_width_policy": ("tables", "markdown_block", "column_width_policy"),
    "markdown_table_treat_as_char": ("tables", "markdown_block", "treat_as_char"),
    "repeat_markdown_table_insert_before_footnotes": (
        "tables",
        "repeat_markdown",
        "insert_before_footnotes",
    ),
    "repeat_markdown_table_column_width_policy": (
        "tables",
        "repeat_markdown",
        "column_width_policy",
    ),
    "repeat_markdown_table_treat_as_char": ("tables", "repeat_markdown", "treat_as_char"),
    "repeat_markdown_table_width_mode": ("tables", "repeat_markdown", "width", "mode"),
    "repeat_markdown_table_width_fallback": (
        "tables",
        "repeat_markdown",
        "width",
        "fallback",
    ),
    "repeat_markdown_table_page_width_basis": (
        "tables",
        "repeat_markdown",
        "width",
        "page_width_basis",
    ),
}


def load_template_render_config(
    source: TemplateRenderingConfig | str | Path | None = None,
) -> TemplateRenderingConfig:
    """Load template rendering config from a TOML file or return defaults."""

    if isinstance(source, TemplateRenderingConfig):
        return source

    if source is None:
        config_path = DEFAULT_TEMPLATE_RENDER_CONFIG_PATH
        if not config_path.is_file():
            return TemplateRenderingConfig()
    else:
        config_path = Path(source).expanduser().resolve()
        if not config_path.is_file():
            raise FileNotFoundError(f"Render config file was not found: {config_path}")

    payload = tomllib.loads(config_path.read_text(encoding="utf-8"))
    return TemplateRenderingConfig.model_validate(payload)


def resolve_template_render_policy(
    *,
    template_dir_name: str,
    template_id: str,
    render_config: TemplateRenderingConfig | str | Path | None = None,
    render_options: TemplateRenderOptions | None = None,
) -> ResolvedTemplateRenderPolicy:
    """Resolve the final rendering policy for one template invocation."""

    config = load_template_render_config(render_config)
    resolved = ResolvedTemplateRenderPolicy.model_validate(config.global_.model_dump())
    for override in config.template_overrides:
        if override.matches(template_dir_name=template_dir_name, template_id=template_id):
            resolved = _overlay_model_fields(resolved, override)
    if render_options is not None:
        resolved = _apply_render_option_overrides(resolved, render_options)
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID) or is_template_id(
        template_id,
        SPEECH_MATERIAL_TEMPLATE_ID,
    ):
        resolved = _disable_spacing_reduction(resolved)
    return resolved


def _overlay_model_fields(base_model: BaseModel, override_model: BaseModel) -> Any:
    data = base_model.model_dump()
    for field_name in override_model.model_fields_set:
        if field_name not in data:
            continue
        override_value = getattr(override_model, field_name)
        base_value = getattr(base_model, field_name)
        if isinstance(base_value, BaseModel) and isinstance(override_value, BaseModel):
            data[field_name] = _overlay_model_fields(base_value, override_value).model_dump()
            continue
        data[field_name] = override_value
    return type(base_model).model_validate(data)


def _apply_render_option_overrides(
    policy: ResolvedTemplateRenderPolicy,
    render_options: TemplateRenderOptions,
) -> ResolvedTemplateRenderPolicy:
    if not render_options.model_fields_set:
        return policy

    data = policy.model_dump()
    for field_name in render_options.model_fields_set:
        path = _RENDER_OPTION_PATHS.get(field_name)
        if path is None:
            continue
        _assign_nested_value(data, path, getattr(render_options, field_name))
    return ResolvedTemplateRenderPolicy.model_validate(data)


def _assign_nested_value(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cursor = payload
    for segment in path[:-1]:
        next_cursor = cursor.get(segment)
        if not isinstance(next_cursor, dict):
            next_cursor = {}
            cursor[segment] = next_cursor
        cursor = next_cursor
    cursor[path[-1]] = value


def _disable_spacing_reduction(
    policy: ResolvedTemplateRenderPolicy,
) -> ResolvedTemplateRenderPolicy:
    data = policy.model_dump()
    spacing = data.get("spacing")
    if not isinstance(spacing, dict):
        spacing = {}
        data["spacing"] = spacing
    spacing["enabled"] = False
    return ResolvedTemplateRenderPolicy.model_validate(data)
