"""User-scoped template prompt slot overrides."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.postgres import postgres_connect
from hwp_fit_mcp.api.render_settings import resolve_user_id
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT, _read_json, _write_json
from hwp_fit_mcp.generation.prompt_slots import (
    default_template_style_flow_prompt,
    effective_template_style_flow_prompt,
    normalize_template_style_flow_prompt,
)
from hwp_fit_mcp.templates.identity import canonical_template_id


def load_user_template_prompt_overrides(
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, str]:
    """Return only prompts that the user changed from product defaults."""

    if using_postgres():
        _ensure_postgres_user_template_prompt_settings()
        with postgres_connect() as conn:
            rows = conn.execute(
                """
                SELECT template_id, prompt_text
                FROM user_template_prompt_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                ORDER BY template_id
                """,
                (_normalize_tenant_id(tenant_id), resolve_user_id(user_id)),
            ).fetchall()
        return _normalize_prompt_map({row["template_id"]: row["prompt_text"] for row in rows})

    path = user_template_prompt_settings_path(user_id=user_id, session_root=session_root)
    if not path.exists():
        return {}
    try:
        stored = _read_json(path)
    except Exception:
        return {}
    return _normalize_prompt_map(stored if isinstance(stored, dict) else {})


def save_user_template_prompt_overrides(
    prompts: dict[str, Any],
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> dict[str, str]:
    """Persist only non-default prompt slot overrides for one user."""

    overrides = _non_default_prompt_map(prompts)
    if using_postgres():
        _ensure_postgres_user_template_prompt_settings()
        owner_user_id = resolve_user_id(user_id)
        normalized_tenant_id = _normalize_tenant_id(tenant_id)
        with postgres_connect() as conn:
            conn.execute(
                """
                DELETE FROM user_template_prompt_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                """,
                (normalized_tenant_id, owner_user_id),
            )
            now = _utc_now()
            for template_id, prompt_text in sorted(overrides.items()):
                conn.execute(
                    """
                    INSERT INTO user_template_prompt_settings (
                      tenant_id, owner_user_id, template_id, prompt_text, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (normalized_tenant_id, owner_user_id, template_id, prompt_text, now),
                )
        return overrides

    path = user_template_prompt_settings_path(user_id=user_id, session_root=session_root)
    if overrides:
        _write_json(path, overrides)
    elif path.exists():
        path.unlink()
    return overrides


def effective_user_template_prompt(
    template_id: str,
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> str:
    overrides = load_user_template_prompt_overrides(
        user_id=user_id,
        tenant_id=tenant_id,
        session_root=session_root,
    )
    canonical_id = canonical_template_id(template_id)
    return effective_template_style_flow_prompt(canonical_id, overrides.get(canonical_id, ""))


def template_prompt_settings_items(
    template_summaries: list[Any],
    *,
    user_id: str | None = None,
    tenant_id: str = "local_tenant",
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> list[dict[str, Any]]:
    overrides = load_user_template_prompt_overrides(
        user_id=user_id,
        tenant_id=tenant_id,
        session_root=session_root,
    )
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for summary in template_summaries:
        template_id = canonical_template_id(str(getattr(summary, "template_id", "") or ""))
        if not template_id or template_id in seen:
            continue
        seen.add(template_id)
        default_prompt = default_template_style_flow_prompt(template_id)
        saved_prompt = overrides.get(template_id)
        effective_prompt = saved_prompt or default_prompt
        items.append(
            {
                "template_id": template_id,
                "template_name": str(getattr(summary, "template_name", "") or template_id),
                "default_prompt": default_prompt,
                "saved_prompt": saved_prompt,
                "effective_prompt": effective_prompt,
                "uses_default": not bool(saved_prompt),
            }
        )
    return items


def user_template_prompt_settings_path(
    *,
    user_id: str | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> Path:
    return session_root / "_user_settings" / resolve_user_id(user_id) / "template_prompt_settings.json"


def _normalize_prompt_map(value: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_template_id, raw_prompt in value.items():
        template_id = canonical_template_id(str(raw_template_id or ""))
        prompt_text = normalize_template_style_flow_prompt(raw_prompt)
        if template_id and prompt_text:
            result[template_id] = prompt_text
    return result


def _non_default_prompt_map(value: dict[str, Any]) -> dict[str, str]:
    normalized = _normalize_prompt_map(value)
    result: dict[str, str] = {}
    for template_id, prompt_text in normalized.items():
        default_prompt = normalize_template_style_flow_prompt(
            default_template_style_flow_prompt(template_id)
        )
        if prompt_text and prompt_text != default_prompt:
            result[template_id] = prompt_text
    return result


def _ensure_postgres_user_template_prompt_settings() -> None:
    with postgres_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_template_prompt_settings (
              tenant_id TEXT NOT NULL,
              owner_user_id TEXT NOT NULL,
              template_id TEXT NOT NULL,
              prompt_text TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (tenant_id, owner_user_id, template_id)
            )
            """
        )


def _normalize_tenant_id(tenant_id: str | None) -> str:
    return str(tenant_id or "local_tenant").strip() or "local_tenant"


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()
