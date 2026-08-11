"""User-facing payload defaults for editor document generation."""

from __future__ import annotations

import os
from copy import deepcopy
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from hwp_fit_mcp.template_engine.date_normalizer import (
    format_general_report_date,
    normalize_dates_in_text,
)

KST = ZoneInfo("Asia/Seoul")
PLACEHOLDER_VALUES = {
    "부서명": {"", "부서명", "{{부서명}}"},
    "작성일자": {"", "작성일자", "{{작성일자}}"},
}


def apply_user_metadata_defaults(
    payload: dict[str, Any],
    *,
    user_department: str | None = None,
    written_date: str | None = None,
    today: date | None = None,
    force_written_date: bool = False,
) -> dict[str, Any]:
    """Fill metadata placeholders without overwriting explicit template values."""

    updated = deepcopy(payload)
    department = user_department or os.environ.get("HWP_PRETEXT_USER_DEPARTMENT")
    if department:
        _set_if_placeholder(updated, "부서명", department)
    resolved_written_date = written_date or format_editor_date(
        today or datetime.now(KST).date()
    )
    if force_written_date:
        updated["작성일자"] = resolved_written_date
    else:
        _set_if_placeholder(updated, "작성일자", resolved_written_date)
    _normalize_metadata_date(updated, "작성일자")
    return updated


def format_editor_date(value: date) -> str:
    """Return HWP-style short Korean date, e.g. ’26. 2. 4. (수)."""

    return format_general_report_date(value)


def _set_if_placeholder(payload: dict[str, Any], key: str, value: str) -> None:
    current = payload.get(key)
    if not isinstance(current, str):
        return
    if current.strip() not in PLACEHOLDER_VALUES[key]:
        return
    payload[key] = value


def _normalize_metadata_date(payload: dict[str, Any], key: str) -> None:
    value = payload.get(key)
    if not isinstance(value, str):
        return
    payload[key] = normalize_dates_in_text(value.strip())
