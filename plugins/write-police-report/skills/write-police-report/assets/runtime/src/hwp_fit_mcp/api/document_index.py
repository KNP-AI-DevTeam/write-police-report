"""Document history, generation runs, and model settings stores."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.document_titles import document_title_from_payload_manifest
from hwp_fit_mcp.api.postgres import jsonb_param, postgres_connect
from hwp_fit_mcp.api.storage import LocalFilesystemStorage
from hwp_fit_mcp.model_config import ModelEndpointConfig, load_model_endpoint_config
from hwp_fit_mcp.templates.identity import (
    PRESS_RELEASE_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)

DEFAULT_DB_FILENAME = "document_index.db"

_DOCUMENT_SESSION_COLUMNS = (
    "session_id",
    "template_id",
    "title",
    "saved_at",
    "updated_at",
    "preview_version",
    "warning_count",
    "attachment_count",
    "user_id",
    "owner_user_id",
    "tenant_id",
    "user_department",
    "user_team",
    "revision",
    "model_profile_id",
    "model_provider",
    "model_name",
    "generation_mode",
    "source_summary",
    "status",
    "missing_reason",
    "missing_detected_at",
    "manifest_key",
    "payload_key",
    "hwpx_key",
    "manifest_path",
    "payload_path",
    "hwpx_path",
)
DEFAULT_PROFILE_ID = "default-local"
DEFAULT_TEMPLATE_PROFILE_ID = "__default__"
DEFAULT_DOCUMENT_HISTORY_LIMIT = 100
MAIN_CHAT_TOOLS_SETTING_ID = "main_chat_tools"
DEFAULT_MAIN_CHAT_TOOLS_ENABLED = True
DEFAULT_GENERAL_REPORT_TARGET_PAGE_COUNT = 2
DEFAULT_LEGACY_JSON_GENERATION_ENABLED = False
ALLOWED_MODEL_ROLE_IDS = {
    "retrieval_embedding",
    "retrieval_reranker",
    "general_report_embedding",
    "general_report_reranker",
    "general_report_image_analysis",
    "major_work_embedding",
    "press_release_embedding",
    "press_release_reranker",
    "speech_material_embedding",
}
MODEL_ROLE_RESOLUTION_FALLBACKS = {
    "general_report_embedding": (
        "retrieval_embedding",
        "general_report_embedding",
        "press_release_embedding",
        "major_work_embedding",
    ),
    "press_release_embedding": (
        "retrieval_embedding",
        "press_release_embedding",
    ),
    "speech_material_embedding": (
        "retrieval_embedding",
        "speech_material_embedding",
        "press_release_embedding",
    ),
    "major_work_embedding": (
        "retrieval_embedding",
        "major_work_embedding",
        "press_release_embedding",
    ),
    "general_report_reranker": (
        "retrieval_reranker",
        "general_report_reranker",
        "press_release_reranker",
    ),
    "press_release_reranker": (
        "retrieval_reranker",
        "press_release_reranker",
        "general_report_reranker",
    ),
}
_MAJOR_WORK_SHARED_RAWDATA_NAMESPACE = "shared:rawdata"
DEFAULT_MODEL_LABEL_ENV = "HWP_PRETEXT_DEFAULT_MODEL_LABEL"
DEFAULT_MODEL_PROVIDER_ENV = "HWP_PRETEXT_DEFAULT_MODEL_PROVIDER"
DEFAULT_MODEL_ENV = "HWP_PRETEXT_DEFAULT_MODEL"
DEFAULT_MODEL_BASE_URL_ENV = "HWP_PRETEXT_DEFAULT_MODEL_BASE_URL"
DEFAULT_MODEL_TIMEOUT_SECONDS_ENV = "HWP_PRETEXT_DEFAULT_MODEL_TIMEOUT_SECONDS"
DEFAULT_MODEL_API_KEY_ENV_ENV = "HWP_PRETEXT_DEFAULT_MODEL_API_KEY_ENV"
_DEFAULT_MODEL_PROFILE_ENV_KEYS = {
    DEFAULT_MODEL_LABEL_ENV,
    DEFAULT_MODEL_PROVIDER_ENV,
    DEFAULT_MODEL_ENV,
    DEFAULT_MODEL_BASE_URL_ENV,
    DEFAULT_MODEL_TIMEOUT_SECONDS_ENV,
    DEFAULT_MODEL_API_KEY_ENV_ENV,
}


@dataclass(frozen=True)
class ModelProfile:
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


def document_index_path(session_root: Path) -> Path:
    return session_root / DEFAULT_DB_FILENAME


def init_document_index(db_path: Path) -> None:
    if using_postgres():
        with _connect(db_path) as conn:
            _ensure_default_model_settings(conn)
            _scrub_persisted_generation_source_text(conn)
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS document_sessions (
              session_id TEXT PRIMARY KEY,
              template_id TEXT NOT NULL,
              title TEXT NOT NULL DEFAULT '',
              saved_at TEXT,
              updated_at TEXT NOT NULL,
              preview_version TEXT NOT NULL DEFAULT '',
              warning_count INTEGER NOT NULL DEFAULT 0,
              attachment_count INTEGER NOT NULL DEFAULT 0,
              user_id TEXT NOT NULL DEFAULT '',
              owner_user_id TEXT NOT NULL DEFAULT '',
              tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
              user_department TEXT NOT NULL DEFAULT '',
              user_team TEXT NOT NULL DEFAULT '',
              revision INTEGER NOT NULL DEFAULT 0,
              model_profile_id TEXT NOT NULL DEFAULT '',
              model_provider TEXT NOT NULL DEFAULT '',
              model_name TEXT NOT NULL DEFAULT '',
              generation_mode TEXT NOT NULL DEFAULT '',
              source_summary TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'ready',
              missing_reason TEXT NOT NULL DEFAULT '',
              missing_detected_at TEXT NOT NULL DEFAULT '',
              manifest_key TEXT NOT NULL DEFAULT '',
              payload_key TEXT NOT NULL DEFAULT '',
              hwpx_key TEXT NOT NULL DEFAULT '',
              manifest_path TEXT NOT NULL DEFAULT '',
              payload_path TEXT NOT NULL DEFAULT '',
              hwpx_path TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS session_artifacts (
              artifact_id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL,
              kind TEXT NOT NULL,
              storage_key TEXT NOT NULL,
              size_bytes INTEGER NOT NULL DEFAULT 0,
              sha256 TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'ready'
            );

            CREATE TABLE IF NOT EXISTS document_generation_runs (
              run_id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT,
              template_id TEXT NOT NULL,
              status TEXT NOT NULL,
              source_text TEXT NOT NULL DEFAULT '',
              attachment_ids_json TEXT NOT NULL DEFAULT '[]',
              model_profile_id TEXT NOT NULL DEFAULT '',
              model_provider TEXT NOT NULL DEFAULT '',
              model_name TEXT NOT NULL DEFAULT '',
              generation_mode TEXT NOT NULL DEFAULT '',
              artifact_path TEXT NOT NULL DEFAULT '',
              error TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_profiles (
              profile_id TEXT PRIMARY KEY,
              label TEXT NOT NULL,
              provider TEXT NOT NULL,
              model TEXT NOT NULL,
              base_url TEXT NOT NULL DEFAULT '',
              timeout_seconds REAL NOT NULL DEFAULT 90,
              api_key_env TEXT NOT NULL DEFAULT 'OPENAI_API_KEY',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS template_model_settings (
              template_id TEXT PRIMARY KEY,
              profile_id TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_template_model_settings (
              tenant_id TEXT NOT NULL,
              owner_user_id TEXT NOT NULL,
              template_id TEXT NOT NULL,
              profile_id TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (tenant_id, owner_user_id, template_id)
            );

            CREATE TABLE IF NOT EXISTS role_model_settings (
              role_id TEXT PRIMARY KEY,
              profile_id TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_runtime_settings (
              setting_id TEXT PRIMARY KEY,
              value_json TEXT NOT NULL DEFAULT '{}',
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS document_audit_events (
              event_id TEXT PRIMARY KEY,
              event_type TEXT NOT NULL,
              actor_user_id TEXT NOT NULL,
              tenant_id TEXT NOT NULL,
              session_id TEXT NOT NULL DEFAULT '',
              session_revision INTEGER,
              job_id TEXT NOT NULL DEFAULT '',
              changed_paths_json TEXT NOT NULL DEFAULT '[]',
              metadata_json TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS press_release_reference_index (
              sample_id TEXT PRIMARY KEY,
              title TEXT NOT NULL DEFAULT '',
              category TEXT NOT NULL DEFAULT '',
              sub_category TEXT NOT NULL DEFAULT '',
              reference_excerpt TEXT NOT NULL DEFAULT '',
              keywords_json TEXT NOT NULL DEFAULT '[]',
              risk_flags_json TEXT NOT NULL DEFAULT '[]',
              quality_score INTEGER NOT NULL DEFAULT 0,
              review_status TEXT NOT NULL DEFAULT '',
              structure_path TEXT NOT NULL DEFAULT '',
              source_path TEXT NOT NULL DEFAULT '',
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS press_release_reference_embedding (
              sample_id TEXT NOT NULL,
              embedding_model TEXT NOT NULL,
              embedding_dim INTEGER NOT NULL DEFAULT 0,
              content_hash TEXT NOT NULL DEFAULT '',
              embedding_json TEXT NOT NULL DEFAULT '[]',
              indexed_at TEXT NOT NULL,
              source_updated_at TEXT NOT NULL DEFAULT '',
              PRIMARY KEY (sample_id, embedding_model)
            );

            CREATE TABLE IF NOT EXISTS speech_material_reference_index (
              sample_id TEXT PRIMARY KEY,
              title TEXT NOT NULL DEFAULT '',
              source_name TEXT NOT NULL DEFAULT '',
              speaker_title TEXT NOT NULL DEFAULT '',
              event_type TEXT NOT NULL DEFAULT '',
              audience_type TEXT NOT NULL DEFAULT '',
              reference_excerpt TEXT NOT NULL DEFAULT '',
              keywords_json TEXT NOT NULL DEFAULT '[]',
              risk_flags_json TEXT NOT NULL DEFAULT '[]',
              quality_score INTEGER NOT NULL DEFAULT 0,
              review_status TEXT NOT NULL DEFAULT '',
              structure_path TEXT NOT NULL DEFAULT '',
              source_path TEXT NOT NULL DEFAULT '',
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS speech_material_reference_embedding (
              sample_id TEXT NOT NULL,
              embedding_model TEXT NOT NULL,
              embedding_dim INTEGER NOT NULL DEFAULT 0,
              content_hash TEXT NOT NULL DEFAULT '',
              embedding_json TEXT NOT NULL DEFAULT '[]',
              indexed_at TEXT NOT NULL,
              source_updated_at TEXT NOT NULL DEFAULT '',
              PRIMARY KEY (sample_id, embedding_model)
            );

            CREATE TABLE IF NOT EXISTS major_work_block_index (
              block_id TEXT NOT NULL,
              embedding_model TEXT NOT NULL,
              title TEXT NOT NULL DEFAULT '',
	              work_type TEXT NOT NULL DEFAULT '',
	              department TEXT NOT NULL DEFAULT '',
	              team TEXT NOT NULL DEFAULT '',
	              user_id TEXT NOT NULL DEFAULT '',
	              tenant_id TEXT NOT NULL DEFAULT 'local_tenant',
	              index_namespace TEXT NOT NULL DEFAULT '',
	              basis_start_date TEXT NOT NULL DEFAULT '',
	              basis_end_date TEXT NOT NULL DEFAULT '',
	              source_scope TEXT NOT NULL DEFAULT '',
              source_label TEXT NOT NULL DEFAULT '',
              source_session_id TEXT NOT NULL DEFAULT '',
              source_path TEXT NOT NULL DEFAULT '',
              updated_at TEXT NOT NULL DEFAULT '',
              body_text TEXT NOT NULL DEFAULT '',
              lines_json TEXT NOT NULL DEFAULT '[]',
              structure_json TEXT NOT NULL DEFAULT '{}',
              keywords_json TEXT NOT NULL DEFAULT '[]',
              embedding_dim INTEGER NOT NULL DEFAULT 0,
              embedding_json TEXT NOT NULL DEFAULT '[]',
              indexed_at TEXT NOT NULL,
              PRIMARY KEY (block_id, embedding_model)
            );

            CREATE INDEX IF NOT EXISTS document_sessions_history_lookup_idx
            ON document_sessions (
              tenant_id,
              COALESCE(NULLIF(owner_user_id, ''), user_id, ''),
              updated_at DESC,
              session_id
            )
            WHERE COALESCE(saved_at, '') != '';

            CREATE INDEX IF NOT EXISTS document_sessions_saved_cleanup_idx
            ON document_sessions (updated_at, session_id)
            WHERE COALESCE(saved_at, '') != '';

            CREATE INDEX IF NOT EXISTS document_generation_runs_updated_idx
            ON document_generation_runs (updated_at, run_id);

            CREATE INDEX IF NOT EXISTS document_audit_events_session_created_idx
            ON document_audit_events (tenant_id, session_id, created_at DESC, event_id);

            CREATE INDEX IF NOT EXISTS press_release_reference_embedding_model_idx
            ON press_release_reference_embedding (embedding_model, embedding_dim, indexed_at DESC, sample_id);

            CREATE INDEX IF NOT EXISTS speech_material_reference_embedding_model_idx
            ON speech_material_reference_embedding (embedding_model, embedding_dim, indexed_at DESC, sample_id);

            CREATE INDEX IF NOT EXISTS major_work_block_namespace_model_idx
            ON major_work_block_index (embedding_model, index_namespace, block_id);
            """
        )
        _ensure_press_release_reference_columns(conn)
        _ensure_document_session_columns(conn)
        _ensure_major_work_block_columns(conn)
        _ensure_default_model_settings(conn)
        _scrub_persisted_generation_source_text(conn)


def list_document_sessions(
    db_path: Path,
    *,
    user_id: str | None = None,
    tenant_id: str | None = None,
    limit: int = DEFAULT_DOCUMENT_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    if not _db_is_available(db_path):
        return []
    init_document_index(db_path)
    with _connect(db_path) as conn:
        filters = ["COALESCE(saved_at, '') != ''"]
        params: list[Any] = []
        if user_id is not None:
            filters.append("COALESCE(NULLIF(owner_user_id, ''), user_id, '') = ?")
            params.append(user_id)
        if tenant_id is not None:
            filters.append("COALESCE(tenant_id, 'local_tenant') = ?")
            params.append(tenant_id or "local_tenant")
        bounded_limit = _bounded_limit(limit, default=DEFAULT_DOCUMENT_HISTORY_LIMIT, maximum=500)
        params.append(bounded_limit)
        rows = conn.execute(
            f"""
            SELECT session_id, template_id, title, saved_at, updated_at, preview_version,
                   warning_count, attachment_count, user_id, owner_user_id, tenant_id,
                   user_department, user_team, revision,
                   model_profile_id, model_provider,
                   model_name, generation_mode, source_summary,
                   status, missing_reason, missing_detected_at,
                   manifest_key, payload_key, hwpx_key, manifest_path
            FROM document_sessions
            WHERE {" AND ".join(filters)}
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        missing_session_ids = [
            str(row["session_id"])
            for row in rows
            if str(row["status"] or "ready") != "missing"
            and _indexed_manifest_is_missing(
                db_path,
                manifest_key=str(row["manifest_key"] or ""),
                manifest_path=str(row["manifest_path"] or ""),
            )
        ]
        if missing_session_ids:
            detected_at = _utc_now()
            conn.executemany(
                """
                UPDATE document_sessions
                SET status = 'missing',
                    missing_reason = 'manifest_missing',
                    missing_detected_at = ?,
                    updated_at = ?
                WHERE session_id = ?
                """,
                [(detected_at, detected_at, session_id) for session_id in missing_session_ids],
            )
            rows = conn.execute(
                f"""
                SELECT session_id, template_id, title, saved_at, updated_at, preview_version,
                       warning_count, attachment_count, user_id, owner_user_id, tenant_id,
                       user_department, user_team, revision,
                       model_profile_id, model_provider,
                       model_name, generation_mode, source_summary,
                       status, missing_reason, missing_detected_at,
                       manifest_key, payload_key, hwpx_key, manifest_path
                FROM document_sessions
                WHERE {" AND ".join(filters)}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
    return [
        {
            key: value
            for key, value in dict(row).items()
            if key not in {"manifest_path", "manifest_key", "payload_key", "hwpx_key"}
        }
        for row in rows
    ]


def upsert_document_session(
    db_path: Path,
    *,
    manifest: dict[str, Any],
    payload: dict[str, Any] | None = None,
    attachment_count: int = 0,
) -> None:
    init_document_index(db_path)
    metadata = dict(manifest.get("generation_metadata") or {})
    now = _utc_now()
    title = _document_title(payload or {}, manifest)
    manifest_key = str(manifest.get("manifest_key") or "")
    payload_key = str(manifest.get("payload_key") or "")
    hwpx_key = str(manifest.get("assembled_hwpx_key") or manifest.get("hwpx_key") or "")
    legacy_manifest_path = "" if manifest_key else str(manifest.get("manifest_path") or "")
    legacy_payload_path = "" if payload_key else str(manifest.get("payload_path") or "")
    legacy_hwpx_path = "" if hwpx_key else str(manifest.get("assembled_hwpx_path") or "")
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO document_sessions (
              session_id, template_id, title, saved_at, updated_at, preview_version,
                  warning_count, attachment_count, user_id, owner_user_id, tenant_id,
                  user_department, user_team, revision,
                  model_profile_id, model_provider,
                  model_name, generation_mode, source_summary,
                  status, missing_reason, missing_detected_at,
                  manifest_key, payload_key, hwpx_key,
                  manifest_path, payload_path, hwpx_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
              template_id=excluded.template_id,
              title=excluded.title,
              saved_at=excluded.saved_at,
              updated_at=excluded.updated_at,
              preview_version=excluded.preview_version,
              warning_count=excluded.warning_count,
              attachment_count=excluded.attachment_count,
              user_id=excluded.user_id,
              owner_user_id=excluded.owner_user_id,
              tenant_id=excluded.tenant_id,
              user_department=excluded.user_department,
              user_team=excluded.user_team,
              revision=excluded.revision,
              model_profile_id=excluded.model_profile_id,
              model_provider=excluded.model_provider,
              model_name=excluded.model_name,
              generation_mode=excluded.generation_mode,
              source_summary=excluded.source_summary,
              status=excluded.status,
              missing_reason=excluded.missing_reason,
              missing_detected_at=excluded.missing_detected_at,
              manifest_key=excluded.manifest_key,
              payload_key=excluded.payload_key,
              hwpx_key=excluded.hwpx_key,
              manifest_path=excluded.manifest_path,
              payload_path=excluded.payload_path,
              hwpx_path=excluded.hwpx_path
            """,
            (
                str(manifest.get("session_id") or ""),
                canonical_template_id(str(manifest.get("template_id") or "")),
                title,
                _string_or_none(manifest.get("saved_at")),
                str(manifest.get("updated_at") or now),
                str(manifest.get("preview_version") or ""),
                len(manifest.get("warnings") or []),
                int(attachment_count),
                str(manifest.get("user_id") or ""),
                str(manifest.get("owner_user_id") or manifest.get("user_id") or ""),
                str(manifest.get("tenant_id") or "local_tenant"),
                str(manifest.get("user_department") or ""),
                str(manifest.get("user_team") or ""),
                int(manifest.get("revision") or 0),
                str(metadata.get("model_profile_id") or ""),
                str(metadata.get("model_provider") or ""),
                str(metadata.get("model_name") or ""),
                str(metadata.get("generation_mode") or ""),
                "",
                str(manifest.get("status") or "ready"),
                str(manifest.get("missing_reason") or ""),
                str(manifest.get("missing_detected_at") or ""),
                manifest_key,
                payload_key,
                hwpx_key,
                legacy_manifest_path,
                legacy_payload_path,
                legacy_hwpx_path,
            ),
        )


def delete_document_session(db_path: Path, session_id: str) -> None:
    if not _db_is_available(db_path):
        return
    init_document_index(db_path)
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM document_sessions WHERE session_id = ?", (session_id,))


def delete_saved_document_sessions_updated_before(db_path: Path, cutoff_iso: str) -> int:
    if not _db_is_available(db_path):
        return 0
    init_document_index(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            DELETE FROM document_sessions
            WHERE COALESCE(saved_at, '') != ''
              AND updated_at < ?
            """,
            (cutoff_iso,),
        )
        return int(cursor.rowcount or 0)


def delete_document_generation_runs_updated_before(db_path: Path, cutoff_iso: str) -> int:
    if not _db_is_available(db_path):
        return 0
    init_document_index(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            DELETE FROM document_generation_runs
            WHERE updated_at < ?
            """,
            (cutoff_iso,),
        )
        return int(cursor.rowcount or 0)


def get_document_session_record(db_path: Path, session_id: str) -> dict[str, Any] | None:
    if not _db_is_available(db_path):
        return None
    init_document_index(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            f"""
            SELECT {", ".join(_DOCUMENT_SESSION_COLUMNS)}
            FROM document_sessions
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def restore_document_session_record(
    db_path: Path,
    *,
    session_id: str,
    record: dict[str, Any] | None,
) -> None:
    """Restore the exact indexed session row captured before a failed publication."""

    init_document_index(db_path)
    with _connect(db_path) as conn:
        if record is None:
            conn.execute("DELETE FROM document_sessions WHERE session_id = ?", (session_id,))
            return
        if str(record.get("session_id") or "") != session_id:
            raise ValueError("Document session index snapshot does not match the session id")
        update_columns = _DOCUMENT_SESSION_COLUMNS[1:]
        conn.execute(
            f"""
            INSERT INTO document_sessions ({", ".join(_DOCUMENT_SESSION_COLUMNS)})
            VALUES ({", ".join("?" for _ in _DOCUMENT_SESSION_COLUMNS)})
            ON CONFLICT(session_id) DO UPDATE SET
              {", ".join(f"{column}=excluded.{column}" for column in update_columns)}
            """,
            tuple(record.get(column) for column in _DOCUMENT_SESSION_COLUMNS),
        )


def _indexed_manifest_is_missing(
    db_path: Path,
    *,
    manifest_key: str,
    manifest_path: str,
) -> bool:
    if manifest_key:
        return not LocalFilesystemStorage(db_path.parent).exists(manifest_key)
    return bool(manifest_path) and not Path(manifest_path).exists()


def create_generation_run(
    db_path: Path,
    *,
    template_id: str,
    source_text: str,
    attachment_ids: list[str],
    model_profile: ModelProfile | None,
    generation_mode: str,
) -> int:
    init_document_index(db_path)
    template_id = canonical_template_id(template_id)
    now = _utc_now()
    profile = model_profile or default_model_profile()
    stored_source_text = ""
    stored_attachment_ids: list[str] = []
    with _connect(db_path) as conn:
        if using_postgres():
            cursor = conn.execute(
                """
                INSERT INTO document_generation_runs (
                  template_id, status, source_text, attachment_ids_json, model_profile_id,
                  model_provider, model_name, generation_mode, created_at, updated_at
                ) VALUES (?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING run_id
                """,
                (
                    template_id,
                    stored_source_text,
                    _json_storage(stored_attachment_ids),
                    profile.profile_id,
                    profile.provider,
                    profile.model,
                    generation_mode,
                    now,
                    now,
                ),
            )
            row = cursor.fetchone()
            return int(row["run_id"])
        cursor = conn.execute(
            """
            INSERT INTO document_generation_runs (
              template_id, status, source_text, attachment_ids_json, model_profile_id,
              model_provider, model_name, generation_mode, created_at, updated_at
            ) VALUES (?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                template_id,
                stored_source_text,
                _json_storage(stored_attachment_ids),
                profile.profile_id,
                profile.provider,
                profile.model,
                generation_mode,
                now,
                now,
            ),
        )
        return int(cursor.lastrowid)


def finish_generation_run(
    db_path: Path,
    run_id: int,
    *,
    session_id: str | None,
    status: str,
    artifact_path: str = "",
    error: str | None = None,
) -> None:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE document_generation_runs
            SET session_id = ?, status = ?, artifact_path = ?, error = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (session_id, status, artifact_path, error, _utc_now(), run_id),
        )


def record_document_audit_event(
    db_path: Path,
    *,
    event_type: str,
    actor_user_id: str,
    tenant_id: str,
    session_id: str = "",
    session_revision: int | None = None,
    job_id: str = "",
    changed_paths: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    init_document_index(db_path)
    event_id = f"audit-{uuid.uuid4().hex[:16]}"
    safe_metadata = {
        str(key): value
        for key, value in (metadata or {}).items()
        if key not in {"source_text", "attachment_text", "api_key", "api_key_env"}
    }
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO document_audit_events (
              event_id, event_type, actor_user_id, tenant_id, session_id,
              session_revision, job_id, changed_paths_json, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                event_type,
                actor_user_id,
                tenant_id or "local_tenant",
                session_id,
                session_revision,
                job_id,
                _json_storage(changed_paths or []),
                _json_storage(safe_metadata),
                _utc_now(),
            ),
        )
    return event_id


def list_document_audit_events(
    db_path: Path,
    *,
    session_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    init_document_index(db_path)
    params: list[Any] = []
    where = ""
    if session_id is not None:
        where = "WHERE session_id = ?"
        params.append(session_id)
    params.append(max(1, min(500, int(limit))))
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT event_id, event_type, actor_user_id, tenant_id, session_id,
                   session_revision, job_id, changed_paths_json, metadata_json, created_at
            FROM document_audit_events
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["changed_paths"] = _loads_json_value(item.pop("changed_paths_json"), [])
        item["metadata"] = _loads_json_value(item.pop("metadata_json"), {})
        events.append(item)
    return events


def default_model_profile() -> ModelProfile:
    configured = _configured_default_model_profile()
    if configured is not None:
        return configured
    return ModelProfile(
        profile_id=DEFAULT_PROFILE_ID,
        label=_env_value(DEFAULT_MODEL_LABEL_ENV) or "기본 로컬 모델",
        provider=_env_value(DEFAULT_MODEL_PROVIDER_ENV) or "openai-compatible",
        model=_env_value(DEFAULT_MODEL_ENV) or "google/gemma-4-26b-a4b",
        base_url=_env_value(DEFAULT_MODEL_BASE_URL_ENV) or "http://127.0.0.1:1234/v1",
        timeout_seconds=_env_float(DEFAULT_MODEL_TIMEOUT_SECONDS_ENV, 90.0),
        api_key_env=_env_value(DEFAULT_MODEL_API_KEY_ENV_ENV) or "OPENAI_API_KEY",
    )


def _configured_default_model_profile() -> ModelProfile | None:
    config = load_model_endpoint_config()
    profile = config.default_profile() if config is not None else None
    return _model_profile_from_config_profile(profile) if profile is not None else None


def _model_profile_from_config_profile(profile: Any) -> ModelProfile:
    return ModelProfile(
        profile_id=profile.profile_id,
        label=profile.label,
        provider=profile.provider,
        model=profile.model,
        base_url=profile.base_url,
        timeout_seconds=profile.timeout_seconds,
        api_key_env=profile.api_key_env,
    )


def _env_value(name: str) -> str:
    return os.environ.get(name, "").strip()


def _env_float(name: str, default: float) -> float:
    value = _env_value(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _has_default_model_env_override() -> bool:
    return any(_env_value(name) for name in _DEFAULT_MODEL_PROFILE_ENV_KEYS)


def list_model_profiles(db_path: Path) -> list[dict[str, Any]]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT profile_id, label, provider, model, base_url, timeout_seconds, api_key_env
            FROM model_profiles
            ORDER BY label, profile_id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_model_profile(db_path: Path, payload: dict[str, Any]) -> ModelProfile:
    init_document_index(db_path)
    profile = ModelProfile(
        profile_id=_safe_id(str(payload.get("profile_id") or payload.get("label") or "")),
        label=str(payload.get("label") or payload.get("profile_id") or "모델").strip(),
        provider=str(payload.get("provider") or "openai-compatible").strip(),
        model=str(payload.get("model") or "").strip(),
        base_url=str(payload.get("base_url") or "").strip(),
        timeout_seconds=float(payload.get("timeout_seconds") or 90.0),
        api_key_env=str(payload.get("api_key_env") or "OPENAI_API_KEY").strip(),
    )
    if not profile.profile_id or not profile.model:
        raise ValueError("모델 프로필 ID와 모델 이름을 입력해 주세요.")
    now = _utc_now()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO model_profiles (
              profile_id, label, provider, model, base_url, timeout_seconds,
              api_key_env, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              label=excluded.label,
              provider=excluded.provider,
              model=excluded.model,
              base_url=excluded.base_url,
              timeout_seconds=excluded.timeout_seconds,
              api_key_env=excluded.api_key_env,
              updated_at=excluded.updated_at
            """,
            (
                profile.profile_id,
                profile.label,
                profile.provider,
                profile.model,
                profile.base_url,
                profile.timeout_seconds,
                profile.api_key_env,
                now,
                now,
            ),
        )
    return profile


def get_model_settings(
    db_path: Path,
    *,
    owner_user_id: str = "",
    tenant_id: str = "",
) -> dict[str, Any]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT template_id, profile_id FROM template_model_settings ORDER BY template_id"
        ).fetchall()
        user_rows = []
        if owner_user_id:
            user_rows = conn.execute(
                """
                SELECT template_id, profile_id
                FROM user_template_model_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                ORDER BY template_id
                """,
                (tenant_id or "local_tenant", owner_user_id),
            ).fetchall()
        runtime_settings = _load_runtime_settings(conn)
    template_profiles = {
        canonical_template_id(row["template_id"]): row["profile_id"]
        for row in rows
        if row["template_id"] != DEFAULT_TEMPLATE_PROFILE_ID
    }
    default_profile_id = next(
        (row["profile_id"] for row in rows if row["template_id"] == DEFAULT_TEMPLATE_PROFILE_ID),
        DEFAULT_PROFILE_ID,
    )
    if owner_user_id:
        for row in user_rows:
            if row["template_id"] == DEFAULT_TEMPLATE_PROFILE_ID:
                default_profile_id = row["profile_id"]
            else:
                template_profiles[canonical_template_id(row["template_id"])] = row["profile_id"]
    return {
        "default_profile_id": default_profile_id,
        "template_profiles": template_profiles,
        "role_profiles": get_role_model_settings(db_path),
        "profiles": list_model_profiles(db_path),
        "main_chat_tools_enabled": runtime_settings["main_chat_tools_enabled"],
        "general_report_default_target_page_count": runtime_settings[
            "general_report_default_target_page_count"
        ],
        "legacy_json_generation_enabled": runtime_settings[
            "legacy_json_generation_enabled"
        ],
    }


def save_model_settings(
    db_path: Path,
    payload: dict[str, Any],
    *,
    owner_user_id: str = "",
    tenant_id: str = "",
) -> dict[str, Any]:
    init_document_index(db_path)
    default_profile_id = str(payload.get("default_profile_id") or DEFAULT_PROFILE_ID).strip()
    template_profiles = payload.get("template_profiles") or {}
    if not isinstance(template_profiles, dict):
        raise ValueError("template_profiles must be an object.")
    role_profiles_provided = "role_profiles" in payload
    role_profiles = payload.get("role_profiles") if role_profiles_provided else {}
    if role_profiles is None:
        role_profiles = {}
    if not isinstance(role_profiles, dict):
        raise ValueError("role_profiles must be an object.")
    valid_role_profiles = list(_valid_role_profile_items(role_profiles))
    now = _utc_now()
    with _connect(db_path) as conn:
        if owner_user_id:
            scope_tenant_id = tenant_id or "local_tenant"
            conn.execute(
                """
                INSERT INTO user_template_model_settings
                  (tenant_id, owner_user_id, template_id, profile_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, owner_user_id, template_id) DO UPDATE SET
                  profile_id=excluded.profile_id,
                  updated_at=excluded.updated_at
                """,
                (scope_tenant_id, owner_user_id, DEFAULT_TEMPLATE_PROFILE_ID, default_profile_id, now),
            )
            for template_id, profile_id in template_profiles.items():
                conn.execute(
                    """
                    INSERT INTO user_template_model_settings
                      (tenant_id, owner_user_id, template_id, profile_id, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, owner_user_id, template_id) DO UPDATE SET
                      profile_id=excluded.profile_id,
                      updated_at=excluded.updated_at
                    """,
                    (
                        scope_tenant_id,
                        owner_user_id,
                        canonical_template_id(str(template_id)),
                        str(profile_id),
                        now,
                    ),
                )
        else:
            conn.execute(
                """
                INSERT INTO template_model_settings (template_id, profile_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(template_id) DO UPDATE SET
                  profile_id=excluded.profile_id,
                  updated_at=excluded.updated_at
                """,
                (DEFAULT_TEMPLATE_PROFILE_ID, default_profile_id, now),
            )
            for template_id, profile_id in template_profiles.items():
                conn.execute(
                    """
                    INSERT INTO template_model_settings (template_id, profile_id, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(template_id) DO UPDATE SET
                      profile_id=excluded.profile_id,
                      updated_at=excluded.updated_at
                    """,
                    (canonical_template_id(str(template_id)), str(profile_id), now),
                )
            if role_profiles_provided:
                incoming_role_ids = {role_id for role_id, _ in valid_role_profiles}
                stale_role_ids = sorted(ALLOWED_MODEL_ROLE_IDS - incoming_role_ids)
                conn.executemany(
                    "DELETE FROM role_model_settings WHERE role_id = ?",
                    [(role_id,) for role_id in stale_role_ids],
                )
            for role_id, profile_id in valid_role_profiles:
                conn.execute(
                    """
                    INSERT INTO role_model_settings (role_id, profile_id, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(role_id) DO UPDATE SET
                      profile_id=excluded.profile_id,
                      updated_at=excluded.updated_at
                    """,
                    (role_id, profile_id, now),
                )
            if "main_chat_tools_enabled" in payload:
                _save_runtime_settings(
                    conn,
                    {"main_chat_tools_enabled": bool(payload.get("main_chat_tools_enabled"))},
                    updated_at=now,
                )
            if "general_report_default_target_page_count" in payload:
                _save_runtime_settings(
                    conn,
                    {
                        "general_report_default_target_page_count": payload.get(
                            "general_report_default_target_page_count"
                        )
                    },
                    updated_at=now,
                )
            if "legacy_json_generation_enabled" in payload:
                _save_runtime_settings(
                    conn,
                    {
                        "legacy_json_generation_enabled": bool(
                            payload.get("legacy_json_generation_enabled")
                        )
                    },
                    updated_at=now,
                )
    return get_model_settings(db_path, owner_user_id=owner_user_id, tenant_id=tenant_id)


def get_main_chat_tools_enabled(db_path: Path) -> bool:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        return _load_runtime_settings(conn)["main_chat_tools_enabled"]


def get_general_report_default_target_page_count(db_path: Path) -> int:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        return _load_runtime_settings(conn)["general_report_default_target_page_count"]


def get_legacy_json_generation_enabled(db_path: Path) -> bool:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        return _load_runtime_settings(conn)["legacy_json_generation_enabled"]


def get_role_model_settings(db_path: Path) -> dict[str, str]:
    init_document_index(db_path)
    config = load_model_endpoint_config()
    role_profiles = {
        role_id: profile_id
        for role_id, profile_id in (config.role_profiles if config is not None else {}).items()
        if role_id in ALLOWED_MODEL_ROLE_IDS and profile_id
    }
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT role_id, profile_id FROM role_model_settings ORDER BY role_id"
        ).fetchall()
    for row in rows:
        role_id = str(row["role_id"] or "")
        profile_id = str(row["profile_id"] or "")
        if role_id in ALLOWED_MODEL_ROLE_IDS and profile_id:
            role_profiles[role_id] = profile_id
    return role_profiles


def resolve_role_model_profile(
    db_path: Path,
    role_id: str,
) -> ModelProfile | None:
    normalized_role = str(role_id or "").strip()
    if normalized_role not in ALLOWED_MODEL_ROLE_IDS:
        return None
    role_profiles = get_role_model_settings(db_path)
    profile_id = next(
        (
            role_profiles.get(candidate_role)
            for candidate_role in _role_resolution_order(normalized_role)
            if role_profiles.get(candidate_role)
        ),
        "",
    )
    if not profile_id:
        return None
    profiles = {
        str(profile.get("profile_id") or ""): profile
        for profile in list_model_profiles(db_path)
    }
    profile = profiles.get(profile_id)
    if not profile:
        return None
    return ModelProfile(
        profile_id=str(profile["profile_id"]),
        label=str(profile["label"]),
        provider=str(profile["provider"]),
        model=str(profile["model"]),
        base_url=str(profile.get("base_url") or ""),
        timeout_seconds=float(profile.get("timeout_seconds") or 90),
        api_key_env=str(profile.get("api_key_env") or "OPENAI_API_KEY"),
    )


def _valid_role_profile_items(role_profiles: dict[str, Any]):
    for role_id, profile_id in role_profiles.items():
        normalized_role = str(role_id or "").strip()
        normalized_profile_id = str(profile_id or "").strip()
        if normalized_role in ALLOWED_MODEL_ROLE_IDS and normalized_profile_id:
            yield normalized_role, normalized_profile_id


def _role_resolution_order(role_id: str) -> tuple[str, ...]:
    return MODEL_ROLE_RESOLUTION_FALLBACKS.get(role_id, (role_id,))


def _load_runtime_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT value_json FROM app_runtime_settings WHERE setting_id = ?",
        (MAIN_CHAT_TOOLS_SETTING_ID,),
    ).fetchone()
    payload = _loads_json_value(row["value_json"], {}) if row else {}
    return {
        "main_chat_tools_enabled": bool(
            payload.get("main_chat_tools_enabled", DEFAULT_MAIN_CHAT_TOOLS_ENABLED)
        ),
        "general_report_default_target_page_count": _normalize_general_report_target_page_count(
            payload.get(
                "general_report_default_target_page_count",
                DEFAULT_GENERAL_REPORT_TARGET_PAGE_COUNT,
            )
        ),
        "legacy_json_generation_enabled": bool(
            payload.get(
                "legacy_json_generation_enabled",
                DEFAULT_LEGACY_JSON_GENERATION_ENABLED,
            )
        ),
    }


def _save_runtime_settings(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    updated_at: str,
) -> None:
    settings = _load_runtime_settings(conn)
    if "main_chat_tools_enabled" in payload:
        settings["main_chat_tools_enabled"] = bool(
            payload.get("main_chat_tools_enabled", DEFAULT_MAIN_CHAT_TOOLS_ENABLED)
        )
    if "general_report_default_target_page_count" in payload:
        settings["general_report_default_target_page_count"] = (
            _normalize_general_report_target_page_count(
                payload.get("general_report_default_target_page_count")
            )
        )
    if "legacy_json_generation_enabled" in payload:
        settings["legacy_json_generation_enabled"] = bool(
            payload.get(
                "legacy_json_generation_enabled",
                DEFAULT_LEGACY_JSON_GENERATION_ENABLED,
            )
        )
    conn.execute(
        """
        INSERT INTO app_runtime_settings (setting_id, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(setting_id) DO UPDATE SET
          value_json=excluded.value_json,
          updated_at=excluded.updated_at
        """,
        (MAIN_CHAT_TOOLS_SETTING_ID, _json_storage(settings), updated_at),
    )


def _normalize_general_report_target_page_count(value: Any) -> int:
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return DEFAULT_GENERAL_REPORT_TARGET_PAGE_COUNT
    return min(3, max(1, numeric))


def resolve_model_profile(
    db_path: Path,
    template_id: str,
    *,
    owner_user_id: str = "",
    tenant_id: str = "",
) -> ModelProfile:
    template_id = canonical_template_id(template_id)
    settings = get_model_settings(db_path, owner_user_id=owner_user_id, tenant_id=tenant_id)
    profile_id = settings["template_profiles"].get(template_id) or settings["default_profile_id"]
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID) and not settings["template_profiles"].get(template_id):
        profile_id = "openai-test"
    for raw_profile in settings["profiles"]:
        if raw_profile["profile_id"] == profile_id:
            return ModelProfile(**raw_profile)
    return default_model_profile()


def index_press_release_references(db_path: Path, catalog_path: Path) -> int:
    init_document_index(db_path)
    if not catalog_path.exists():
        return 0
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    items = payload.get("items") or []
    now = _utc_now()
    with _connect(db_path) as conn:
        for item in items:
            conn.execute(
                """
                INSERT INTO press_release_reference_index (
                  sample_id, title, category, sub_category, reference_excerpt,
                  keywords_json, risk_flags_json, quality_score, review_status,
                  structure_path, source_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_id) DO UPDATE SET
                  title=excluded.title,
                  category=excluded.category,
                  sub_category=excluded.sub_category,
                  reference_excerpt=excluded.reference_excerpt,
                  keywords_json=excluded.keywords_json,
                  risk_flags_json=excluded.risk_flags_json,
                  quality_score=excluded.quality_score,
                  review_status=excluded.review_status,
                  structure_path=excluded.structure_path,
                  source_path=excluded.source_path,
                  updated_at=excluded.updated_at
                """,
                (
                    str(item.get("sample_id") or item.get("id") or ""),
                    str(item.get("title") or ""),
                    str(item.get("category") or item.get("category_major") or ""),
                    str(item.get("sub_category") or ""),
                    str(item.get("reference_excerpt") or ""),
                    _json_storage(item.get("keywords") or []),
                    _json_storage(item.get("risk_flags") or []),
                    int(item.get("quality_score") or 0),
                    str(item.get("review_status") or ""),
                    str(item.get("structure_path") or ""),
                    str(catalog_path),
                    now,
                ),
            )
    return len(items)


def upsert_press_release_reference_embeddings(
    db_path: Path,
    rows: list[dict[str, Any]],
) -> None:
    init_document_index(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        for row in rows:
            embedding = [float(value) for value in list(row.get("embedding") or [])]
            sample_id = str(row.get("sample_id") or "")
            embedding_model = str(row.get("embedding_model") or "")
            if not sample_id or not embedding_model or not embedding:
                raise ValueError("보도자료 참고자료 색인 row에 sample_id, embedding_model, embedding이 필요해요.")
            if using_postgres():
                conn.execute(
                    """
                    INSERT INTO press_release_reference_embedding (
                      sample_id, embedding_model, embedding_dim, content_hash,
                      embedding, indexed_at, source_updated_at
                    ) VALUES (?, ?, ?, ?, ?::vector, ?, ?)
                    ON CONFLICT(sample_id, embedding_model) DO UPDATE SET
                      embedding_dim=excluded.embedding_dim,
                      content_hash=excluded.content_hash,
                      embedding=excluded.embedding,
                      indexed_at=excluded.indexed_at,
                      source_updated_at=excluded.source_updated_at
                    """,
                    (
                        sample_id,
                        embedding_model,
                        len(embedding),
                        str(row.get("content_hash") or ""),
                        _vector_literal(embedding),
                        now,
                        str(row.get("source_updated_at") or ""),
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO press_release_reference_embedding (
                      sample_id, embedding_model, embedding_dim, content_hash,
                      embedding_json, indexed_at, source_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sample_id, embedding_model) DO UPDATE SET
                      embedding_dim=excluded.embedding_dim,
                      content_hash=excluded.content_hash,
                      embedding_json=excluded.embedding_json,
                      indexed_at=excluded.indexed_at,
                      source_updated_at=excluded.source_updated_at
                    """,
                    (
                        sample_id,
                        embedding_model,
                        len(embedding),
                        str(row.get("content_hash") or ""),
                        _json_storage(embedding),
                        now,
                        str(row.get("source_updated_at") or ""),
                    ),
                )


def list_press_release_reference_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
) -> list[dict[str, Any]]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        if using_postgres():
            rows = conn.execute(
                """
                SELECT sample_id, embedding_model, embedding_dim, content_hash,
                       embedding::text AS embedding_text, indexed_at, source_updated_at
                FROM press_release_reference_embedding
                WHERE embedding_model = ?
                """,
                (embedding_model,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sample_id, embedding_model, embedding_dim, content_hash,
                       embedding_json, indexed_at, source_updated_at
                FROM press_release_reference_embedding
                WHERE embedding_model = ?
                """,
                (embedding_model,),
            ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if "embedding_text" in item:
            item["embedding"] = _loads_vector_literal(item.pop("embedding_text"), [])
        else:
            item["embedding"] = _loads_json_value(item.pop("embedding_json"), [])
        result.append(item)
    return result


def delete_stale_press_release_reference_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
    valid_content_hashes: dict[str, str],
) -> int:
    init_document_index(db_path)
    existing = list_press_release_reference_embeddings(db_path, embedding_model=embedding_model)
    stale_sample_ids = [
        str(row.get("sample_id") or "")
        for row in existing
        if valid_content_hashes.get(str(row.get("sample_id") or "")) != str(row.get("content_hash") or "")
    ]
    stale_sample_ids = [sample_id for sample_id in stale_sample_ids if sample_id]
    if not stale_sample_ids:
        return 0
    with _connect(db_path) as conn:
        for sample_id in stale_sample_ids:
            conn.execute(
                """
                DELETE FROM press_release_reference_embedding
                WHERE sample_id = ? AND embedding_model = ?
                """,
                (sample_id, embedding_model),
            )
    return len(stale_sample_ids)


def upsert_speech_material_reference_embeddings(
    db_path: Path,
    rows: list[dict[str, Any]],
) -> None:
    init_document_index(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        for row in rows:
            embedding = [float(value) for value in list(row.get("embedding") or [])]
            sample_id = str(row.get("sample_id") or "")
            embedding_model = str(row.get("embedding_model") or "")
            if not sample_id or not embedding_model or not embedding:
                raise ValueError(
                    "말씀자료 참고자료 색인 row에 sample_id, embedding_model, embedding이 필요해요."
                )
            if using_postgres():
                conn.execute(
                    """
                    INSERT INTO speech_material_reference_embedding (
                      sample_id, embedding_model, embedding_dim, content_hash,
                      embedding, indexed_at, source_updated_at
                    ) VALUES (?, ?, ?, ?, ?::vector, ?, ?)
                    ON CONFLICT(sample_id, embedding_model) DO UPDATE SET
                      embedding_dim=excluded.embedding_dim,
                      content_hash=excluded.content_hash,
                      embedding=excluded.embedding,
                      indexed_at=excluded.indexed_at,
                      source_updated_at=excluded.source_updated_at
                    """,
                    (
                        sample_id,
                        embedding_model,
                        len(embedding),
                        str(row.get("content_hash") or ""),
                        _vector_literal(embedding),
                        now,
                        str(row.get("source_updated_at") or ""),
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO speech_material_reference_embedding (
                      sample_id, embedding_model, embedding_dim, content_hash,
                      embedding_json, indexed_at, source_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sample_id, embedding_model) DO UPDATE SET
                      embedding_dim=excluded.embedding_dim,
                      content_hash=excluded.content_hash,
                      embedding_json=excluded.embedding_json,
                      indexed_at=excluded.indexed_at,
                      source_updated_at=excluded.source_updated_at
                    """,
                    (
                        sample_id,
                        embedding_model,
                        len(embedding),
                        str(row.get("content_hash") or ""),
                        _json_storage(embedding),
                        now,
                        str(row.get("source_updated_at") or ""),
                    ),
                )


def list_speech_material_reference_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
) -> list[dict[str, Any]]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        if using_postgres():
            rows = conn.execute(
                """
                SELECT sample_id, embedding_model, embedding_dim, content_hash,
                       embedding::text AS embedding_text, indexed_at, source_updated_at
                FROM speech_material_reference_embedding
                WHERE embedding_model = ?
                """,
                (embedding_model,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sample_id, embedding_model, embedding_dim, content_hash,
                       embedding_json, indexed_at, source_updated_at
                FROM speech_material_reference_embedding
                WHERE embedding_model = ?
                """,
                (embedding_model,),
            ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if "embedding_text" in item:
            item["embedding"] = _loads_vector_literal(item.pop("embedding_text"), [])
        else:
            item["embedding"] = _loads_json_value(item.pop("embedding_json"), [])
        result.append(item)
    return result


def delete_stale_speech_material_reference_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
    valid_content_hashes: dict[str, str],
) -> int:
    init_document_index(db_path)
    existing = list_speech_material_reference_embeddings(
        db_path,
        embedding_model=embedding_model,
    )
    stale_sample_ids = [
        str(row.get("sample_id") or "")
        for row in existing
        if valid_content_hashes.get(str(row.get("sample_id") or ""))
        != str(row.get("content_hash") or "")
    ]
    stale_sample_ids = [sample_id for sample_id in stale_sample_ids if sample_id]
    if not stale_sample_ids:
        return 0
    with _connect(db_path) as conn:
        for sample_id in stale_sample_ids:
            conn.execute(
                """
                DELETE FROM speech_material_reference_embedding
                WHERE sample_id = ? AND embedding_model = ?
                """,
                (sample_id, embedding_model),
            )
    return len(stale_sample_ids)


def index_speech_material_references(db_path: Path, catalog_path: Path) -> int:
    init_document_index(db_path)
    if not catalog_path.exists():
        return 0
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    items = payload.get("items") or []
    now = _utc_now()
    with _connect(db_path) as conn:
        for item in items:
            conn.execute(
                """
                INSERT INTO speech_material_reference_index (
                  sample_id, title, source_name, speaker_title, event_type,
                  audience_type, reference_excerpt, keywords_json, risk_flags_json,
                  quality_score, review_status, structure_path, source_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_id) DO UPDATE SET
                  title=excluded.title,
                  source_name=excluded.source_name,
                  speaker_title=excluded.speaker_title,
                  event_type=excluded.event_type,
                  audience_type=excluded.audience_type,
                  reference_excerpt=excluded.reference_excerpt,
                  keywords_json=excluded.keywords_json,
                  risk_flags_json=excluded.risk_flags_json,
                  quality_score=excluded.quality_score,
                  review_status=excluded.review_status,
                  structure_path=excluded.structure_path,
                  source_path=excluded.source_path,
                  updated_at=excluded.updated_at
                """,
                (
                    str(item.get("sample_id") or item.get("id") or ""),
                    str(item.get("title") or ""),
                    str(item.get("source_name") or ""),
                    str(item.get("speaker_title") or ""),
                    str(item.get("event_type") or ""),
                    str(item.get("audience_type") or ""),
                    str(item.get("reference_excerpt") or ""),
                    _json_storage(item.get("keywords") or []),
                    _json_storage(item.get("risk_flags") or []),
                    int(item.get("quality_score") or 0),
                    str(item.get("review_status") or ""),
                    str(item.get("structure_path") or ""),
                    str(catalog_path),
                    now,
                ),
            )
    return len(items)


def list_speech_material_reference_rows(db_path: Path) -> list[dict[str, Any]]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT sample_id, title, source_name, speaker_title, event_type,
                   audience_type, reference_excerpt, keywords_json, risk_flags_json,
                   quality_score, review_status, structure_path, source_path, updated_at
            FROM speech_material_reference_index
            """
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["keywords"] = _loads_json_value(item.pop("keywords_json"), [])
        item["risk_flags"] = _loads_json_value(item.pop("risk_flags_json"), [])
        result.append(item)
    return result


def delete_stale_speech_material_references(
    db_path: Path,
    *,
    valid_sample_ids: set[str],
) -> int:
    init_document_index(db_path)
    existing = list_speech_material_reference_rows(db_path)
    stale_sample_ids = [
        str(row.get("sample_id") or "")
        for row in existing
        if str(row.get("sample_id") or "") not in valid_sample_ids
    ]
    stale_sample_ids = [sample_id for sample_id in stale_sample_ids if sample_id]
    if not stale_sample_ids:
        return 0
    with _connect(db_path) as conn:
        for sample_id in stale_sample_ids:
            conn.execute(
                """
                DELETE FROM speech_material_reference_index
                WHERE sample_id = ?
                """,
                (sample_id,),
            )
    return len(stale_sample_ids)


def upsert_major_work_block_embeddings(
    db_path: Path,
    rows: list[dict[str, Any]],
) -> None:
    init_document_index(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        for row in rows:
            embedding = list(row.get("embedding") or [])
            if not row.get("block_id") or not row.get("embedding_model") or not embedding:
                raise ValueError("주요업무 RAG 색인 row에 block_id, embedding_model, embedding이 필요해요.")
            conn.execute(
                """
                INSERT INTO major_work_block_index (
	                  block_id, embedding_model, title, work_type, department, team,
	                  user_id, tenant_id, index_namespace, basis_start_date, basis_end_date, source_scope,
	                  source_label, source_session_id, source_path, updated_at,
	                  body_text, lines_json, structure_json, keywords_json,
	                  embedding_dim, embedding_json, indexed_at
	                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	                ON CONFLICT(block_id, embedding_model) DO UPDATE SET
	                  title=excluded.title,
	                  work_type=excluded.work_type,
	                  department=excluded.department,
	                  team=excluded.team,
	                  user_id=excluded.user_id,
	                  tenant_id=excluded.tenant_id,
	                  index_namespace=excluded.index_namespace,
	                  basis_start_date=excluded.basis_start_date,
                  basis_end_date=excluded.basis_end_date,
                  source_scope=excluded.source_scope,
                  source_label=excluded.source_label,
                  source_session_id=excluded.source_session_id,
                  source_path=excluded.source_path,
                  updated_at=excluded.updated_at,
                  body_text=excluded.body_text,
                  lines_json=excluded.lines_json,
                  structure_json=excluded.structure_json,
                  keywords_json=excluded.keywords_json,
                  embedding_dim=excluded.embedding_dim,
                  embedding_json=excluded.embedding_json,
                  indexed_at=excluded.indexed_at
                """,
                (
                    str(row.get("block_id") or ""),
                    str(row.get("embedding_model") or ""),
                    str(row.get("title") or ""),
	                    str(row.get("work_type") or ""),
	                    str(row.get("department") or ""),
	                    str(row.get("team") or ""),
	                    str(row.get("user_id") or ""),
	                    str(row.get("tenant_id") or "local_tenant"),
	                    str(row.get("index_namespace") or _major_work_index_namespace(row)),
	                    str(row.get("basis_start_date") or ""),
                    str(row.get("basis_end_date") or ""),
                    str(row.get("source_scope") or ""),
                    str(row.get("source_label") or ""),
                    str(row.get("source_session_id") or ""),
                    str(row.get("source_path") or ""),
                    str(row.get("updated_at") or ""),
                    str(row.get("body_text") or ""),
                    _json_storage(row.get("lines") or []),
                    _json_storage(row.get("structure") or {}),
                    _json_storage(row.get("keywords") or []),
                    len(embedding),
                    _json_storage(embedding),
                    now,
                ),
            )


def list_major_work_block_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
    user_id: str | None = None,
    tenant_id: str | None = None,
    include_shared: bool = False,
) -> list[dict[str, Any]]:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        if include_shared and user_id is not None:
            rows = conn.execute(
                """
                SELECT block_id, embedding_model, title, work_type, department, team,
	                       user_id, tenant_id, index_namespace, basis_start_date, basis_end_date, source_scope,
	                       source_label, source_session_id, source_path, updated_at,
                       body_text, lines_json, structure_json, keywords_json, embedding_dim,
                       embedding_json, indexed_at
                FROM major_work_block_index
                WHERE embedding_model = ?
	                  AND index_namespace IN (?, ?)
	                """,
	                (
	                    embedding_model,
	                    _major_work_user_namespace(user_id=user_id, tenant_id=tenant_id),
	                    _MAJOR_WORK_SHARED_RAWDATA_NAMESPACE,
	                ),
	            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT block_id, embedding_model, title, work_type, department, team,
	                       user_id, tenant_id, index_namespace, basis_start_date, basis_end_date, source_scope,
	                       source_label, source_session_id, source_path, updated_at,
                       body_text, lines_json, structure_json, keywords_json, embedding_dim,
                       embedding_json, indexed_at
                FROM major_work_block_index
                WHERE embedding_model = ?
	                  AND (? IS NULL OR index_namespace = ?)
	                """,
	                (
	                    embedding_model,
	                    _major_work_user_namespace(user_id=user_id, tenant_id=tenant_id) if user_id is not None else None,
	                    _major_work_user_namespace(user_id=user_id, tenant_id=tenant_id) if user_id is not None else None,
	                ),
	            ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["lines"] = _loads_json_value(item.pop("lines_json"), [])
        item["structure"] = _loads_json_value(item.pop("structure_json"), {})
        item["keywords"] = _loads_json_value(item.pop("keywords_json"), [])
        item["embedding"] = _loads_json_value(item.pop("embedding_json"), [])
        result.append(item)
    return result


def delete_stale_major_work_block_embeddings(
    db_path: Path,
    *,
    embedding_model: str,
    valid_block_ids: set[str],
    embedding_dim: int,
    user_id: str | None = None,
    tenant_id: str | None = None,
    include_shared: bool = False,
) -> int:
    init_document_index(db_path)
    with _connect(db_path) as conn:
        if valid_block_ids:
            placeholders = ",".join("?" for _item in valid_block_ids)
            params: list[Any] = [embedding_model, embedding_dim, *sorted(valid_block_ids)]
            scope_sql = ""
            if user_id is not None:
                if include_shared:
                    scope_sql = "AND index_namespace IN (?, ?)"
                    params.extend([
                        _major_work_user_namespace(user_id=user_id, tenant_id=tenant_id),
                        _MAJOR_WORK_SHARED_RAWDATA_NAMESPACE,
                    ])
                else:
                    scope_sql = "AND index_namespace = ?"
                    params.append(_major_work_user_namespace(user_id=user_id, tenant_id=tenant_id))
            cursor = conn.execute(
                f"""
                DELETE FROM major_work_block_index
                WHERE embedding_model = ?
                  AND (embedding_dim != ? OR block_id NOT IN ({placeholders}))
                  {scope_sql}
                """,
                params,
            )
        else:
            params = [embedding_model]
            scope_sql = ""
            if user_id is not None:
                if include_shared:
                    scope_sql = "AND index_namespace IN (?, ?)"
                    params.extend([
                        _major_work_user_namespace(user_id=user_id, tenant_id=tenant_id),
                        _MAJOR_WORK_SHARED_RAWDATA_NAMESPACE,
                    ])
                else:
                    scope_sql = "AND index_namespace = ?"
                    params.append(_major_work_user_namespace(user_id=user_id, tenant_id=tenant_id))
            cursor = conn.execute(
                f"""
                DELETE FROM major_work_block_index
                WHERE embedding_model = ?
                  {scope_sql}
                """,
                params,
            )
        return int(cursor.rowcount or 0)


def _ensure_press_release_reference_columns(conn: sqlite3.Connection) -> None:
    if using_postgres():
        return
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(press_release_reference_index)").fetchall()}
    migrations = {
        "keywords_json": "ALTER TABLE press_release_reference_index ADD COLUMN keywords_json TEXT NOT NULL DEFAULT '[]'",
        "risk_flags_json": "ALTER TABLE press_release_reference_index ADD COLUMN risk_flags_json TEXT NOT NULL DEFAULT '[]'",
        "review_status": "ALTER TABLE press_release_reference_index ADD COLUMN review_status TEXT NOT NULL DEFAULT ''",
        "structure_path": "ALTER TABLE press_release_reference_index ADD COLUMN structure_path TEXT NOT NULL DEFAULT ''",
    }
    for column, sql in migrations.items():
        if column not in columns:
            conn.execute(sql)


def _ensure_document_session_columns(conn: sqlite3.Connection) -> None:
    if using_postgres():
        return
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(document_sessions)").fetchall()}
    migrations = {
        "user_id": "ALTER TABLE document_sessions ADD COLUMN user_id TEXT NOT NULL DEFAULT ''",
        "owner_user_id": "ALTER TABLE document_sessions ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''",
        "tenant_id": "ALTER TABLE document_sessions ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'local_tenant'",
        "user_department": "ALTER TABLE document_sessions ADD COLUMN user_department TEXT NOT NULL DEFAULT ''",
        "user_team": "ALTER TABLE document_sessions ADD COLUMN user_team TEXT NOT NULL DEFAULT ''",
        "revision": "ALTER TABLE document_sessions ADD COLUMN revision INTEGER NOT NULL DEFAULT 0",
        "status": "ALTER TABLE document_sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'",
        "missing_reason": "ALTER TABLE document_sessions ADD COLUMN missing_reason TEXT NOT NULL DEFAULT ''",
        "missing_detected_at": "ALTER TABLE document_sessions ADD COLUMN missing_detected_at TEXT NOT NULL DEFAULT ''",
        "manifest_key": "ALTER TABLE document_sessions ADD COLUMN manifest_key TEXT NOT NULL DEFAULT ''",
        "payload_key": "ALTER TABLE document_sessions ADD COLUMN payload_key TEXT NOT NULL DEFAULT ''",
        "hwpx_key": "ALTER TABLE document_sessions ADD COLUMN hwpx_key TEXT NOT NULL DEFAULT ''",
    }
    for column, sql in migrations.items():
        if column not in columns:
            conn.execute(sql)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS document_sessions_history_lookup_idx
        ON document_sessions (
          tenant_id,
          COALESCE(NULLIF(owner_user_id, ''), user_id, ''),
          updated_at DESC,
          session_id
        )
        WHERE COALESCE(saved_at, '') != ''
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS document_sessions_saved_cleanup_idx
        ON document_sessions (updated_at, session_id)
        WHERE COALESCE(saved_at, '') != ''
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS document_generation_runs_updated_idx
        ON document_generation_runs (updated_at, run_id)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS document_audit_events_session_created_idx
        ON document_audit_events (tenant_id, session_id, created_at DESC, event_id)
        """
    )


def _ensure_major_work_block_columns(conn: sqlite3.Connection) -> None:
    if using_postgres():
        return
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(major_work_block_index)").fetchall()}
    migrations = {
        "user_id": "ALTER TABLE major_work_block_index ADD COLUMN user_id TEXT NOT NULL DEFAULT ''",
        "tenant_id": "ALTER TABLE major_work_block_index ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'local_tenant'",
        "index_namespace": "ALTER TABLE major_work_block_index ADD COLUMN index_namespace TEXT NOT NULL DEFAULT ''",
        "basis_start_date": "ALTER TABLE major_work_block_index ADD COLUMN basis_start_date TEXT NOT NULL DEFAULT ''",
        "basis_end_date": "ALTER TABLE major_work_block_index ADD COLUMN basis_end_date TEXT NOT NULL DEFAULT ''",
        "source_scope": "ALTER TABLE major_work_block_index ADD COLUMN source_scope TEXT NOT NULL DEFAULT ''",
        "structure_json": "ALTER TABLE major_work_block_index ADD COLUMN structure_json TEXT NOT NULL DEFAULT '{}'",
    }
    for column, sql in migrations.items():
        if column not in columns:
            conn.execute(sql)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS major_work_block_namespace_model_idx
        ON major_work_block_index (embedding_model, index_namespace, block_id)
        """
    )


def _bounded_limit(value: int | None, *, default: int, maximum: int) -> int:
    try:
        parsed = int(value if value is not None else default)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(maximum, parsed))


def _major_work_index_namespace(row: dict[str, Any]) -> str:
    source_scope = str(row.get("source_scope") or "").strip()
    user_id = str(row.get("user_id") or "").strip()
    if source_scope == "shared" or not user_id:
        return _MAJOR_WORK_SHARED_RAWDATA_NAMESPACE
    return _major_work_user_namespace(
        user_id=user_id,
        tenant_id=str(row.get("tenant_id") or "local_tenant"),
    )


def _major_work_user_namespace(*, user_id: str | None, tenant_id: str | None) -> str:
    return f"tenant:{tenant_id or 'local_tenant'}:user:{user_id or 'local_user'}"


def _scrub_persisted_generation_source_text(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        UPDATE document_generation_runs
        SET source_text = ''
        WHERE COALESCE(source_text, '') != ''
        """
    )
    conn.execute(
        """
        UPDATE document_generation_runs
        SET attachment_ids_json = '[]'
        WHERE COALESCE(attachment_ids_json, '[]') != '[]'
        """
    )
    conn.execute(
        """
        UPDATE document_sessions
        SET source_summary = ''
        WHERE COALESCE(source_summary, '') != ''
        """
    )


def _connect(db_path: Path) -> sqlite3.Connection:
    if using_postgres():
        return postgres_connect()
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _db_is_available(db_path: Path) -> bool:
    return using_postgres() or db_path.exists()


def _loads_json_value(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or json.dumps(default, ensure_ascii=False))
    except json.JSONDecodeError:
        return default


def _vector_literal(values: list[float]) -> str:
    return "[" + ",".join(str(float(value)) for value in values) + "]"


def _loads_vector_literal(value: Any, default: Any) -> Any:
    text = str(value or "").strip()
    if not text:
        return default
    try:
        return [float(item) for item in json.loads(text)]
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _json_storage(value: Any) -> Any:
    if using_postgres():
        return jsonb_param(value)
    return json.dumps(value, ensure_ascii=False)


def _ensure_default_model_settings(conn: sqlite3.Connection) -> None:
    now = _utc_now()
    config = load_model_endpoint_config()
    if config is not None:
        _ensure_configured_model_profiles(conn, config, now=now)
    profile = default_model_profile()
    if config is not None and config.default_profile_id:
        conn.execute(
            """
            INSERT INTO template_model_settings (template_id, profile_id, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(template_id) DO UPDATE SET
              profile_id=excluded.profile_id,
              updated_at=excluded.updated_at
            """,
            (DEFAULT_TEMPLATE_PROFILE_ID, config.default_profile_id, now),
        )
    for template_id, profile_id in (config.template_profiles if config is not None else {}).items():
        conn.execute(
            """
            INSERT INTO template_model_settings (template_id, profile_id, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(template_id) DO UPDATE SET
              profile_id=excluded.profile_id,
              updated_at=excluded.updated_at
            """,
            (canonical_template_id(template_id), profile_id, now),
        )
    for role_id, profile_id in _valid_role_profile_items(config.role_profiles if config is not None else {}):
        conn.execute(
            """
            INSERT OR IGNORE INTO role_model_settings (role_id, profile_id, updated_at)
            VALUES (?, ?, ?)
            """,
            (role_id, profile_id, now),
        )
    if config is not None:
        conn.execute(
            """
            INSERT OR IGNORE INTO model_profiles (
              profile_id, label, provider, model, base_url, timeout_seconds,
              api_key_env, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.profile_id,
                profile.label,
                profile.provider,
                profile.model,
                profile.base_url,
                profile.timeout_seconds,
                profile.api_key_env,
                now,
                now,
            ),
        )
    elif _has_default_model_env_override():
        conn.execute(
            """
            INSERT INTO model_profiles (
              profile_id, label, provider, model, base_url, timeout_seconds,
              api_key_env, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              label=excluded.label,
              provider=excluded.provider,
              model=excluded.model,
              base_url=excluded.base_url,
              timeout_seconds=excluded.timeout_seconds,
              api_key_env=excluded.api_key_env,
              updated_at=excluded.updated_at
            """,
            (
                profile.profile_id,
                profile.label,
                profile.provider,
                profile.model,
                profile.base_url,
                profile.timeout_seconds,
                profile.api_key_env,
                now,
                now,
            ),
        )
    else:
        conn.execute(
            """
            INSERT OR IGNORE INTO model_profiles (
              profile_id, label, provider, model, base_url, timeout_seconds,
              api_key_env, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.profile_id,
                profile.label,
                profile.provider,
                profile.model,
                profile.base_url,
                profile.timeout_seconds,
                profile.api_key_env,
                now,
                now,
            ),
        )
    conn.execute(
        """
        INSERT OR IGNORE INTO model_profiles (
          profile_id, label, provider, model, base_url, timeout_seconds,
          api_key_env, created_at, updated_at
        ) VALUES (
          'openai-test', 'OpenAI 테스트', 'openai', 'gpt-5.4-mini', '', 90,
          'OPENAI_API_KEY', ?, ?
        )
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO template_model_settings (template_id, profile_id, updated_at)
        VALUES (?, ?, ?)
        """,
        (
            DEFAULT_TEMPLATE_PROFILE_ID,
            (
                config.default_profile_id
                if config is not None and config.default_profile_id
                else DEFAULT_PROFILE_ID
            ),
            now,
        ),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO template_model_settings (template_id, profile_id, updated_at)
        VALUES (?, 'openai-test', ?)
        """,
        (PRESS_RELEASE_TEMPLATE_ID, now),
    )


def _ensure_configured_model_profiles(
    conn: sqlite3.Connection,
    config: ModelEndpointConfig,
    *,
    now: str,
) -> None:
    for profile in config.profiles.values():
        conn.execute(
            """
            INSERT INTO model_profiles (
              profile_id, label, provider, model, base_url, timeout_seconds,
              api_key_env, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              label=excluded.label,
              provider=excluded.provider,
              model=excluded.model,
              base_url=excluded.base_url,
              timeout_seconds=excluded.timeout_seconds,
              api_key_env=excluded.api_key_env,
              updated_at=excluded.updated_at
            """,
            (
                profile.profile_id,
                profile.label,
                profile.provider,
                profile.model,
                profile.base_url,
                profile.timeout_seconds,
                profile.api_key_env,
                now,
                now,
            ),
        )
def _document_title(payload: dict[str, Any], manifest: dict[str, Any]) -> str:
    return document_title_from_payload_manifest(payload, manifest)


def _safe_id(value: str) -> str:
    normalized = "".join(char if char.isalnum() or char in "._-" else "-" for char in value.strip())
    return normalized.strip(".-_")


def _string_or_none(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()
