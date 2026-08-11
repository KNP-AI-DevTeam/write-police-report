"""User-scoped document defaults for generated reports."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.postgres import jsonb_param, postgres_connect
from hwp_fit_mcp.api.render_settings import resolve_user_id
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT, _read_json, _write_json

_DEPARTMENT_SPLIT_PATTERN = re.compile(r"\s*(?:[>/\\|]+|[-–—]+|,|·)\s*")
_DEPARTMENT_WHITESPACE_PATTERN = re.compile(r"\s+")
_REPORT_DEPARTMENT_SUFFIXES = ("팀", "과", "담당관", "관", "실")
_PLACEHOLDER_DEPARTMENT_VALUES = {"", "부서명", "{{부서명}}"}
_MAX_DEPARTMENT_NAME_LENGTH = 80
PRESS_RELEASE_EVIDENCE_AUDIT_DURING_GENERATION_KEY = (
    "press_release_evidence_audit_during_generation"
)


def default_user_document_settings() -> dict[str, Any]:
    return {
        "default_department_name": "",
        PRESS_RELEASE_EVIDENCE_AUDIT_DURING_GENERATION_KEY: True,
    }


def load_user_document_settings(
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, Any]:
    defaults = default_user_document_settings()
    if using_postgres():
        _ensure_postgres_user_document_settings()
        with postgres_connect() as conn:
            row = conn.execute(
                """
                SELECT settings_json
                FROM user_document_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                """,
                (_normalize_tenant_id(tenant_id), resolve_user_id(user_id)),
            ).fetchone()
        if row is None:
            return defaults
        return normalize_user_document_settings({**defaults, **_loads_settings(row["settings_json"])})
    path = user_document_settings_path(
        user_id=user_id,
        session_root=session_root,
    )
    if not path.exists():
        return defaults
    try:
        stored = _read_json(path)
    except Exception:
        return defaults
    if not isinstance(stored, dict):
        return defaults
    return normalize_user_document_settings({**defaults, **stored})


def save_user_document_settings(
    payload: dict[str, Any],
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, Any]:
    settings = normalize_user_document_settings({**default_user_document_settings(), **payload})
    if using_postgres():
        _ensure_postgres_user_document_settings()
        with postgres_connect() as conn:
            conn.execute(
                """
                INSERT INTO user_document_settings (
                  tenant_id, owner_user_id, settings_json, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(tenant_id, owner_user_id) DO UPDATE SET
                  settings_json=excluded.settings_json,
                  updated_at=excluded.updated_at
                """,
                (
                    _normalize_tenant_id(tenant_id),
                    resolve_user_id(user_id),
                    jsonb_param(settings),
                    _utc_now(),
                ),
            )
        return settings
    _write_json(
        user_document_settings_path(user_id=user_id, session_root=session_root),
        settings,
    )
    return settings


def user_document_settings_path(
    *,
    user_id: str | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> Path:
    return session_root / "_user_settings" / resolve_user_id(user_id) / "document_settings.json"


def normalize_user_document_settings(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "default_department_name": _normalize_department_text(
            payload.get("default_department_name")
        ),
        PRESS_RELEASE_EVIDENCE_AUDIT_DURING_GENERATION_KEY: _normalize_bool(
            payload.get(PRESS_RELEASE_EVIDENCE_AUDIT_DURING_GENERATION_KEY),
            default=True,
        ),
    }


def press_release_evidence_audit_during_generation(
    settings: dict[str, Any] | None = None,
) -> bool:
    normalized = normalize_user_document_settings(
        {**default_user_document_settings(), **(settings or {})}
    )
    return bool(normalized[PRESS_RELEASE_EVIDENCE_AUDIT_DURING_GENERATION_KEY])


def effective_department_name(
    settings: dict[str, Any] | None = None,
    *,
    request_department: str | None = None,
    current_user: Any | None = None,
) -> str:
    """Resolve the department name used for the document metadata field."""

    saved_settings = normalize_user_document_settings(settings or {})
    candidates = [
        saved_settings.get("default_department_name"),
        request_department,
        getattr(current_user, "team", None),
        getattr(current_user, "department", None),
        os.environ.get("HWP_PRETEXT_USER_DEPARTMENT"),
    ]
    for candidate in candidates:
        department_name = department_name_from_user_info(candidate)
        if department_name:
            return department_name
    return ""


def department_name_from_user_info(value: Any) -> str:
    text = _normalize_department_text(value)
    if text in _PLACEHOLDER_DEPARTMENT_VALUES:
        return ""
    segments = _department_segments(text)
    for segment in reversed(segments):
        if _is_report_department_segment(segment):
            return segment
    for segment in reversed(segments):
        if _has_korean(segment) and not segment.endswith("계"):
            return segment
    if len(segments) == 1 and _has_korean(segments[0]) and not segments[0].endswith("계"):
        return segments[0]
    return ""


def _department_segments(value: str) -> list[str]:
    if not value:
        return []
    return [
        segment
        for segment in (
            _normalize_department_text(part)
            for part in _DEPARTMENT_SPLIT_PATTERN.split(value)
        )
        if segment and segment not in {"police_hq", "top"}
    ]


def _is_report_department_segment(value: str) -> bool:
    return _has_korean(value) and value.endswith(_REPORT_DEPARTMENT_SUFFIXES)


def _has_korean(value: str) -> bool:
    return bool(re.search(r"[가-힣]", value or ""))


def _normalize_department_text(value: Any) -> str:
    text = _DEPARTMENT_WHITESPACE_PATTERN.sub(" ", str(value or "")).strip()
    if len(text) > _MAX_DEPARTMENT_NAME_LENGTH:
        text = text[:_MAX_DEPARTMENT_NAME_LENGTH].rstrip()
    return text


def _normalize_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _ensure_postgres_user_document_settings() -> None:
    with postgres_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_document_settings (
              tenant_id TEXT NOT NULL,
              owner_user_id TEXT NOT NULL,
              settings_json JSONB NOT NULL DEFAULT '{}'::jsonb,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (tenant_id, owner_user_id)
            )
            """
        )


def _normalize_tenant_id(tenant_id: str | None) -> str:
    return str(tenant_id or "local_tenant").strip() or "local_tenant"


def _loads_settings(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        payload = json.loads(value)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()
