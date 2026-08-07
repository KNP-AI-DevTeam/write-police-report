"""Fire-and-forget ops telemetry for document generation."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from hwp_fit_mcp.api.current_user import CurrentUser
from hwp_fit_mcp.templates.identity import PRESS_RELEASE_TEMPLATE_ID, is_template_id

_EVENT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "police-ai/report/ops-log")


def _executor_workers() -> int:
    try:
        workers = int(os.getenv("OPS_LOG_EMIT_WORKERS", "4") or "4")
    except ValueError:
        workers = 4
    return min(16, max(1, workers))


_EXECUTOR = ThreadPoolExecutor(max_workers=_executor_workers(), thread_name_prefix="report-ops-log")


def ops_log_started_at() -> float:
    return time.perf_counter()


def schedule_document_generation_ops_log(
    *,
    event_seed: str,
    template_id: str,
    current_user: CurrentUser | None,
    started_at: float,
    status: str,
    event_kind: str,
    endpoint_kind: str,
    model: str | None = None,
    prompt_text: str | None = None,
    completion_text: str | None = None,
    warning_count: int = 0,
    error_code: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    if not _enabled():
        return
    endpoint = os.getenv("OPS_LOG_ENDPOINT", "").strip()
    token = os.getenv("OPS_LOG_INGEST_TOKEN", "").strip()
    if not endpoint or not token:
        return
    latency_ms = max(0, round((time.perf_counter() - started_at) * 1000))
    prompt_tokens = _estimate_tokens(prompt_text)
    completion_tokens = _estimate_tokens(completion_text)
    workflow_type = "press_release" if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID) else "report"
    safe_metadata = {
        "event_kind": event_kind,
        "endpoint_kind": endpoint_kind,
        "template_kind": workflow_type,
    }
    for key, value in (metadata or {}).items():
        if isinstance(value, bool) or value is None or isinstance(value, int | float | str):
            safe_metadata[str(key)] = value
    payload = {
        "log": {
            "event_id": _stable_event_id(event_seed, event_kind),
            "occurred_at": datetime.now(UTC).isoformat(),
            "service_key": "report",
            "route_target": "report",
            "workflow_type": workflow_type,
            "model": model or "",
            "status": status,
            "latency_ms": latency_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "token_source": "estimated",
            "warning_count": max(0, int(warning_count or 0)),
            "error_code": error_code or None,
            "user_hash": _hash_identifier(getattr(current_user, "user_id", "")),
            "department_hash": _hash_identifier(
                getattr(current_user, "department_path", "") or getattr(current_user, "department", "")
            ),
            "metadata": safe_metadata,
        }
    }
    _submit_payload(endpoint, token, payload)


def _submit_payload(endpoint: str, token: str, payload: dict[str, Any]) -> None:
    try:
        _EXECUTOR.submit(_post_payload, endpoint, token, payload)
    except RuntimeError:
        return


def _enabled() -> bool:
    return os.getenv("OPS_LOG_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}


def _stable_event_id(*parts: str) -> str:
    seed = ":".join(str(part or "").strip() for part in parts if str(part or "").strip())
    return str(uuid.uuid5(_EVENT_NAMESPACE, seed or str(uuid.uuid4())))


def _estimate_tokens(value: str | None) -> int:
    cleaned = str(value or "").strip()
    if not cleaned:
        return 0
    return max(1, round(len(cleaned) / 4))


def _hash_identifier(value: str | None) -> str | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    secret = os.getenv("OPS_LOG_HASH_SECRET", "").strip()
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), cleaned.encode("utf-8"), hashlib.sha256).hexdigest()


def _post_payload(endpoint: str, token: str, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib_request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Internal-Log-Token": token,
        },
        method="POST",
    )
    try:
        timeout = float(os.getenv("OPS_LOG_TIMEOUT_SECONDS", "0.25") or "0.25")
        with urllib_request.urlopen(req, timeout=timeout):
            return
    except (OSError, ValueError, urllib_error.URLError):
        return
