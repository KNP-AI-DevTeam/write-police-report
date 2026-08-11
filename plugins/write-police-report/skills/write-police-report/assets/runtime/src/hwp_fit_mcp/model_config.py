"""Central model endpoint configuration for OpenAI-compatible providers."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODEL_ENDPOINT_CONFIG_ENV = "HWP_PRETEXT_MODEL_ENDPOINT_CONFIG"
DEFAULT_MODEL_ENDPOINT_CONFIG = Path("config") / "model_endpoints.toml"


@dataclass(frozen=True)
class ModelEndpointProfile:
    profile_id: str
    label: str
    provider: str
    model: str
    base_url: str = ""
    timeout_seconds: float = 90.0
    api_key_env: str = "OPENAI_API_KEY"

    def model_dump(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "label": self.label,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "timeout_seconds": self.timeout_seconds,
            "api_key_env": self.api_key_env,
        }


@dataclass(frozen=True)
class ModelEndpointConfig:
    path: Path
    profiles: dict[str, ModelEndpointProfile]
    default_profile_id: str | None = None
    template_profiles: dict[str, str] | None = None
    role_profiles: dict[str, str] | None = None

    def profile(self, profile_id: str | None) -> ModelEndpointProfile | None:
        if not profile_id:
            return None
        return self.profiles.get(profile_id)

    def role_profile(self, role: str) -> ModelEndpointProfile | None:
        profile_id = (self.role_profiles or {}).get(role)
        return self.profile(profile_id)

    def default_profile(self) -> ModelEndpointProfile | None:
        return self.profile(self.default_profile_id)


def load_model_endpoint_config(*, repo_root: Path | None = None) -> ModelEndpointConfig | None:
    config_path = _find_config_path(repo_root=repo_root)
    if config_path is None:
        return None
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"모델 endpoint 설정 TOML을 읽을 수 없어요: {config_path}") from exc
    return _parse_model_endpoint_config(raw, path=config_path)


def _find_config_path(*, repo_root: Path | None = None) -> Path | None:
    configured = os.environ.get(MODEL_ENDPOINT_CONFIG_ENV, "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = _repo_root(repo_root) / path
        if not path.is_file():
            raise FileNotFoundError(f"모델 endpoint 설정 파일을 찾을 수 없어요: {path}")
        return path

    default_path = _repo_root(repo_root) / DEFAULT_MODEL_ENDPOINT_CONFIG
    return default_path if default_path.is_file() else None


def _repo_root(repo_root: Path | None) -> Path:
    return repo_root or Path(__file__).resolve().parents[2]


def _parse_model_endpoint_config(raw: dict[str, Any], *, path: Path) -> ModelEndpointConfig:
    endpoints = _table(raw.get("endpoints"), name="endpoints")
    profiles_raw = _table(raw.get("profiles"), name="profiles")
    defaults = _table(raw.get("defaults"), name="defaults")
    template_profiles = _string_map(raw.get("template_profiles"), name="template_profiles")
    role_profiles = _string_map(raw.get("roles"), name="roles")
    profiles: dict[str, ModelEndpointProfile] = {}
    for profile_id, profile_raw in profiles_raw.items():
        if not isinstance(profile_raw, dict):
            raise ValueError(f"profiles.{profile_id} 설정은 TOML table이어야 합니다.")
        endpoint_id = str(profile_raw.get("endpoint") or "").strip()
        endpoint_raw = _endpoint(endpoint_id, endpoints)
        profile = _profile_from_raw(profile_id, profile_raw, endpoint_raw)
        profiles[profile.profile_id] = profile

    default_profile_id = str(
        defaults.get("default_profile")
        or defaults.get("chat_profile")
        or defaults.get("default_chat_profile")
        or ""
    ).strip() or None
    _validate_profile_ref(default_profile_id, profiles, label="defaults.default_profile")
    for template_id, profile_id in template_profiles.items():
        _validate_profile_ref(profile_id, profiles, label=f"template_profiles.{template_id}")
    for role, profile_id in role_profiles.items():
        _validate_profile_ref(profile_id, profiles, label=f"roles.{role}")

    return ModelEndpointConfig(
        path=path,
        profiles=profiles,
        default_profile_id=default_profile_id,
        template_profiles=template_profiles,
        role_profiles=role_profiles,
    )


def _profile_from_raw(
    profile_id: str,
    profile_raw: dict[str, Any],
    endpoint_raw: dict[str, Any],
) -> ModelEndpointProfile:
    model = str(profile_raw.get("model") or "").strip()
    if not model:
        raise ValueError(f"profiles.{profile_id}.model을 입력해 주세요.")
    return ModelEndpointProfile(
        profile_id=str(profile_id).strip(),
        label=str(profile_raw.get("label") or profile_id).strip(),
        provider=_first_str(profile_raw, endpoint_raw, "provider", default="openai-compatible"),
        model=model,
        base_url=_first_str(profile_raw, endpoint_raw, "base_url", default=""),
        timeout_seconds=_first_float(profile_raw, endpoint_raw, "timeout_seconds", default=90.0),
        api_key_env=_first_str(profile_raw, endpoint_raw, "api_key_env", default="OPENAI_API_KEY"),
    )


def _endpoint(endpoint_id: str, endpoints: dict[str, Any]) -> dict[str, Any]:
    if not endpoint_id:
        return {}
    endpoint_raw = endpoints.get(endpoint_id)
    if not isinstance(endpoint_raw, dict):
        raise ValueError(f"profiles.*.endpoint가 알 수 없는 endpoint를 가리켜요: {endpoint_id}")
    return endpoint_raw


def _table(value: Any, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} 설정은 TOML table이어야 합니다.")
    return value


def _string_map(value: Any, *, name: str) -> dict[str, str]:
    table = _table(value, name=name)
    return {str(key).strip(): str(raw_value).strip() for key, raw_value in table.items()}


def _first_str(
    primary: dict[str, Any],
    fallback: dict[str, Any],
    key: str,
    *,
    default: str,
) -> str:
    for source in (primary, fallback):
        value = source.get(key)
        if value is None:
            continue
        normalized = str(value).strip()
        if normalized:
            return normalized
    return default


def _first_float(
    primary: dict[str, Any],
    fallback: dict[str, Any],
    key: str,
    *,
    default: float,
) -> float:
    for source in (primary, fallback):
        value = source.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 값은 숫자여야 합니다.") from None
    return default


def _validate_profile_ref(
    profile_id: str | None,
    profiles: dict[str, ModelEndpointProfile],
    *,
    label: str,
) -> None:
    if profile_id and profile_id not in profiles:
        raise ValueError(f"{label}가 알 수 없는 모델 profile을 가리켜요: {profile_id}")
