"""User-scoped render settings for the local editor API."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.postgres import postgres_connect
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT, _read_json, _write_json
from hwp_fit_mcp.template_engine import TemplateRenderOptions

SAFE_RENDER_OPTION_FIELDS = tuple(
    field
    for field in TemplateRenderOptions.model_fields
    if field != "include_header_table"
)

_USER_ID_PATTERN = re.compile(r"[^0-9A-Za-z가-힣_.-]+")


def default_render_settings() -> dict[str, Any]:
    return TemplateRenderOptions().model_dump(mode="json", include=set(SAFE_RENDER_OPTION_FIELDS))


def render_settings_path(
    *,
    user_id: str | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> Path:
    return session_root / "_user_settings" / _normalize_user_id(user_id) / "render_settings.json"


def load_render_settings(
    *,
    user_id: str | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, Any]:
    defaults = default_render_settings()
    if using_postgres():
        with postgres_connect() as conn:
            row = conn.execute(
                """
                SELECT settings_json
                FROM user_render_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                """,
                (_tenant_id(), _normalize_user_id(user_id)),
            ).fetchone()
        if row is None:
            return defaults
        stored = _loads_settings(row["settings_json"])
        return normalize_render_settings({**defaults, **stored})
    path = render_settings_path(user_id=user_id, session_root=session_root)
    if not path.exists():
        return defaults
    try:
        stored = _read_json(path)
    except Exception:
        return defaults
    if not isinstance(stored, dict):
        return defaults
    return normalize_render_settings({**defaults, **stored})


def save_render_settings(
    payload: dict[str, Any],
    *,
    user_id: str | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, Any]:
    settings = normalize_render_settings({**default_render_settings(), **payload})
    if using_postgres():
        with postgres_connect() as conn:
            conn.execute(
                """
                INSERT INTO user_render_settings (
                  tenant_id, owner_user_id, settings_json, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(tenant_id, owner_user_id) DO UPDATE SET
                  settings_json=excluded.settings_json,
                  updated_at=excluded.updated_at
                """,
                (_tenant_id(), _normalize_user_id(user_id), settings, _utc_now()),
            )
        return settings
    _write_json(render_settings_path(user_id=user_id, session_root=session_root), settings)
    return settings


def normalize_render_settings(payload: dict[str, Any]) -> dict[str, Any]:
    filtered = {key: payload[key] for key in SAFE_RENDER_OPTION_FIELDS if key in payload}
    options = TemplateRenderOptions(**filtered)
    return options.model_dump(mode="json", include=set(SAFE_RENDER_OPTION_FIELDS))


def render_options_from_settings(settings: dict[str, Any]) -> TemplateRenderOptions:
    normalized = normalize_render_settings(settings)
    return TemplateRenderOptions(**normalized, include_header_table=True)


def resolve_user_id(header_user_id: str | None = None) -> str:
    return _normalize_user_id(header_user_id or os.environ.get("HWP_PRETEXT_USER_ID"))


def _normalize_user_id(user_id: str | None) -> str:
    candidate = (user_id or "local_user").strip() or "local_user"
    normalized = _USER_ID_PATTERN.sub("_", candidate).strip("._-")
    return normalized or "local_user"


def _tenant_id() -> str:
    return os.environ.get("HWP_PRETEXT_TENANT_ID", "").strip() or "local_tenant"


def _loads_settings(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        import json

        payload = json.loads(value)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()
