"""Observed report generation duration baseline for queue estimates."""

from __future__ import annotations

import os
import time
from typing import Any

from hwp_fit_mcp.api.db_config import using_postgres
from hwp_fit_mcp.api.postgres import postgres_connect

REPORT_GENERATION_BASELINE_SETTING_KEY = "report_generation_estimated_seconds"
REPORT_GENERATION_BASELINE_ENABLED_ENV = "HWP_PRETEXT_REPORT_GENERATION_OBSERVED_SECONDS_ENABLED"
REPORT_GENERATION_BASELINE_CACHE_SECONDS_ENV = "HWP_PRETEXT_REPORT_GENERATION_OBSERVED_SECONDS_CACHE_TTL"
DEFAULT_REPORT_GENERATION_BASELINE_CACHE_SECONDS = 60

_CACHE: dict[str, Any] = {
    "expires_at": 0.0,
    "value": None,
}


def report_generation_estimation_seconds(default_seconds: int) -> int:
    """Return the observed queue-estimation baseline, falling back to env default."""

    fallback = max(1, int(default_seconds or 1))
    if not _observed_baseline_enabled() or not using_postgres():
        return fallback
    cached = _cached_value()
    if cached is not None:
        return cached
    value = _fetch_observed_baseline_seconds()
    if value is None:
        value = fallback
    _store_cached_value(value)
    return value


def _observed_baseline_enabled() -> bool:
    raw = os.getenv(REPORT_GENERATION_BASELINE_ENABLED_ENV, "1").strip().lower()
    if not raw:
        return True
    return raw in {"1", "true", "yes", "on"}


def _cached_value() -> int | None:
    if time.monotonic() >= float(_CACHE.get("expires_at") or 0):
        return None
    value = _CACHE.get("value")
    return value if isinstance(value, int) and value > 0 else None


def _store_cached_value(value: int) -> None:
    _CACHE["value"] = max(1, int(value))
    _CACHE["expires_at"] = time.monotonic() + _cache_ttl_seconds()


def _cache_ttl_seconds() -> int:
    raw = os.getenv(
        REPORT_GENERATION_BASELINE_CACHE_SECONDS_ENV,
        str(DEFAULT_REPORT_GENERATION_BASELINE_CACHE_SECONDS),
    ).strip()
    try:
        seconds = int(raw)
    except ValueError:
        seconds = DEFAULT_REPORT_GENERATION_BASELINE_CACHE_SECONDS
    return max(1, seconds)


def _fetch_observed_baseline_seconds() -> int | None:
    try:
        with postgres_connect() as conn:
            row = conn.execute(
                """
                SELECT value_int
                FROM shared.ops_runtime_settings
                WHERE setting_key = ?
                """,
                (REPORT_GENERATION_BASELINE_SETTING_KEY,),
            ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        value = int(row["value_int"])
    except (KeyError, TypeError, ValueError):
        return None
    return value if value > 0 else None
