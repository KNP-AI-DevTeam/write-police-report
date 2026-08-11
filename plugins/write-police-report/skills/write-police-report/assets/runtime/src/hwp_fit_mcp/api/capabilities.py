"""Product capability profile loading for dev and internal deployment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hwp_fit_mcp.templates.identity import (
    ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
    GENERAL_REPORT_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    canonical_template_id,
)
from hwp_fit_mcp.runtime_paths import project_root

PRODUCT_PROFILE_ENV = "HWP_PRETEXT_PRODUCT_PROFILE"
PRODUCT_CAPABILITIES_ENV = "HWP_PRETEXT_PRODUCT_CAPABILITIES"
PRODUCT_PROMOTIONS_ENV = "HWP_PRETEXT_PRODUCT_PROMOTIONS"
EDITOR_RUNTIME_ENV = "HWP_PRETEXT_EDITOR_RUNTIME"
DEFAULT_PROFILE_ID = "dev"
INTERNAL_PROD_PROFILE_ID = "internal-prod"
EDITOR_RUNTIME_RHWP_STUDIO = "rhwp-studio"
EDITOR_RUNTIME_LEGACY_PREVIEW = "legacy-preview"
EDITOR_RUNTIME_VALUES = (
    EDITOR_RUNTIME_RHWP_STUDIO,
    EDITOR_RUNTIME_LEGACY_PREVIEW,
)
DEFAULT_CAPABILITIES_PATH = Path("config") / "product_capabilities.toml"
DEFAULT_PROMOTIONS_PATH = Path("config") / "product_promotions.toml"
DEFAULT_TEMPLATE_ORDER = [
    PRESS_RELEASE_TEMPLATE_ID,
    GENERAL_REPORT_TEMPLATE_ID,
    ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
]
DEFAULT_INTERNAL_PROD_BLOCKED_TEMPLATES = [
    SPEECH_MATERIAL_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
]


@dataclass(frozen=True)
class ProductCapabilities:
    profile: str
    enabled_features: tuple[str, ...]
    template_order: tuple[str, ...]
    incomplete_templates: tuple[str, ...]
    blocked_entry_templates: tuple[str, ...]
    editor_runtime: str = EDITOR_RUNTIME_RHWP_STUDIO

    def is_feature_enabled(self, feature_id: str) -> bool:
        return "*" in self.enabled_features or feature_id in self.enabled_features

    def is_template_blocked(self, template_id: str | None) -> bool:
        return canonical_template_id(template_id) in self.blocked_entry_templates

    def model_dump(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "enabled_features": list(self.enabled_features),
            "template_order": list(self.template_order),
            "incomplete_templates": list(self.incomplete_templates),
            "blocked_entry_templates": list(self.blocked_entry_templates),
            "editor_runtime": self.editor_runtime,
        }


def load_product_capabilities(*, repo_root: Path | None = None) -> ProductCapabilities:
    """Load the current product capability profile and optional promotion overlay."""

    root = repo_root or _repo_root()
    raw = _read_toml(_capabilities_path(root)) or _default_capabilities_raw()
    profile_id = (
        os.environ.get(PRODUCT_PROFILE_ENV) or DEFAULT_PROFILE_ID
    ).strip() or DEFAULT_PROFILE_ID
    profile_raw = _profile(raw, profile_id)
    promotions = _read_toml(_promotions_path(root))

    enabled = _string_list(profile_raw.get("enabled"), default=["*"])
    template_order = _template_id_list(
        profile_raw.get("template_order"),
        default=DEFAULT_TEMPLATE_ORDER,
    )
    incomplete_templates = set(
        _template_id_list(profile_raw.get("incomplete_templates"), default=[])
    )
    blocked_entry_templates = set(
        _template_id_list(profile_raw.get("blocked_entry_templates"), default=[])
    )

    promoted_templates = _promoted_templates(promotions)
    incomplete_templates.difference_update(promoted_templates)
    blocked_entry_templates.difference_update(promoted_templates)
    enabled.extend(_enabled_features(promotions))

    return ProductCapabilities(
        profile=profile_id,
        enabled_features=tuple(_dedupe(enabled)),
        template_order=tuple(_dedupe(template_order)),
        incomplete_templates=tuple(sorted(incomplete_templates)),
        blocked_entry_templates=tuple(sorted(blocked_entry_templates)),
        editor_runtime=load_editor_runtime(),
    )


def blocked_template_message() -> str:
    return "이 양식은 현재 운영 환경에서 사용할 수 없어요. 다른 양식을 선택해 주세요."


def load_editor_runtime() -> str:
    configured = os.environ.get(EDITOR_RUNTIME_ENV, "").strip()
    if not configured:
        return EDITOR_RUNTIME_RHWP_STUDIO
    if configured in EDITOR_RUNTIME_VALUES:
        return configured
    allowed = ", ".join(EDITOR_RUNTIME_VALUES)
    raise ValueError(f"{EDITOR_RUNTIME_ENV} must be one of: {allowed}")


def _repo_root() -> Path:
    return project_root()


def _capabilities_path(repo_root: Path) -> Path:
    configured = os.environ.get(PRODUCT_CAPABILITIES_ENV, "").strip()
    return (
        _resolve_config_path(configured, repo_root=repo_root)
        or repo_root / DEFAULT_CAPABILITIES_PATH
    )


def _promotions_path(repo_root: Path) -> Path:
    configured = os.environ.get(PRODUCT_PROMOTIONS_ENV, "").strip()
    return (
        _resolve_config_path(configured, repo_root=repo_root)
        or repo_root / DEFAULT_PROMOTIONS_PATH
    )


def _resolve_config_path(value: str, *, repo_root: Path) -> Path | None:
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else repo_root / path


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _profile(raw: dict[str, Any], profile_id: str) -> dict[str, Any]:
    profiles = raw.get("profiles")
    if not isinstance(profiles, dict):
        return _default_profile(profile_id)
    profile_raw = profiles.get(profile_id)
    if isinstance(profile_raw, dict):
        return profile_raw
    return _default_profile(profile_id)


def _default_capabilities_raw() -> dict[str, Any]:
    return {
        "profiles": {
            DEFAULT_PROFILE_ID: _default_profile(DEFAULT_PROFILE_ID),
            INTERNAL_PROD_PROFILE_ID: _default_profile(INTERNAL_PROD_PROFILE_ID),
        }
    }


def _default_profile(profile_id: str) -> dict[str, Any]:
    if profile_id == INTERNAL_PROD_PROFILE_ID:
        return {
            "enabled": [
                "document.generate",
                "document.preview",
                "document.patch",
                "document.download",
                "template.catalog",
                "settings.model.basic",
            ],
            "template_order": DEFAULT_TEMPLATE_ORDER,
            "incomplete_templates": DEFAULT_INTERNAL_PROD_BLOCKED_TEMPLATES,
            "blocked_entry_templates": DEFAULT_INTERNAL_PROD_BLOCKED_TEMPLATES,
        }
    return {
        "enabled": ["*"],
        "template_order": DEFAULT_TEMPLATE_ORDER,
        "incomplete_templates": [],
        "blocked_entry_templates": [],
    }


def _string_list(value: Any, *, default: list[str]) -> list[str]:
    if value is None:
        return list(default)
    if not isinstance(value, list):
        return list(default)
    return [str(item).strip() for item in value if str(item).strip()]


def _template_id_list(value: Any, *, default: list[str]) -> list[str]:
    return [canonical_template_id(item) for item in _string_list(value, default=default)]


def _promoted_templates(promotions: dict[str, Any]) -> set[str]:
    raw = promotions.get("promote_templates")
    if not isinstance(raw, dict):
        return set()
    promoted: set[str] = set()
    for template_id, value in raw.items():
        if _is_promotion_enabled(value):
            promoted.add(canonical_template_id(str(template_id)))
    return promoted


def _enabled_features(promotions: dict[str, Any]) -> list[str]:
    raw = promotions.get("enable_features")
    if not isinstance(raw, dict):
        return []
    return _enabled_feature_items(raw)


def _enabled_feature_items(raw: dict[str, Any], *, prefix: str = "") -> list[str]:
    feature_ids: list[str] = []
    for key, value in raw.items():
        feature_id = f"{prefix}.{key}" if prefix else str(key).strip()
        if isinstance(value, dict):
            feature_ids.extend(_enabled_feature_items(value, prefix=feature_id))
        elif _is_promotion_enabled(value):
            feature_ids.append(feature_id)
    return feature_ids


def _is_promotion_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    return normalized in {"1", "true", "yes", "enabled", "production"}


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result
