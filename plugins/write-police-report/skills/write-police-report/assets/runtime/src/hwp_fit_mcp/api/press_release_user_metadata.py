"""User-derived metadata for press-release template payloads."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

_DEPARTMENT_SPLIT_PATTERN = re.compile(r"\s*(?:[>/\\|]+|[-–—]+|,|·)\s*")
_WHITESPACE_PATTERN = re.compile(r"\s+")
_UPPER_DEPARTMENT_SUFFIXES = ("국", "본부", "대학", "관", "실", "경찰서")
_LOWER_DEPARTMENT_SUFFIXES = (
    "과",
    "담당관",
    "담당관실",
    "센터",
    "대응단",
    "단",
)
_NON_PRESS_RELEASE_DEPARTMENT_SUFFIXES = ("팀", "계")
_PRESS_RELEASE_USER_CONTACT_FIELDS = {
    "담당부서1": "",
    "담당부서2": "",
    "책임자명": "",
    "책임자직급": "",
    "담당자명": "",
    "담당자직급": "",
    "연락처": "",
    "부서1": "",
    "부서2": "",
    "부서3": "",
}


def apply_press_release_user_metadata(
    payload: dict[str, Any],
    *,
    current_user: Any | None = None,
) -> dict[str, Any]:
    """Fill press-release department fields from authenticated user metadata."""

    updated = deepcopy(payload)
    for key, value in _PRESS_RELEASE_USER_CONTACT_FIELDS.items():
        updated[key] = value
    department1, department2 = press_release_departments_from_user(current_user)
    level1, level2, level3 = press_release_department_levels_from_user(current_user)
    updated["담당부서1"] = department1
    updated["담당부서2"] = department2
    updated["부서1"] = level1
    updated["부서2"] = level2
    updated["부서3"] = level3
    return updated


def press_release_departments_from_user(current_user: Any | None) -> tuple[str, str]:
    if current_user is None:
        return "", ""
    department_path = _normalize_text(getattr(current_user, "department_path", ""))
    department_segments = _department_segments(
        department_path or getattr(current_user, "department", "")
    )
    team_segments = _department_segments(getattr(current_user, "team", ""))
    return _press_release_departments_from_segments(department_segments, team_segments)


def press_release_department_levels_from_user(current_user: Any | None) -> tuple[str, str, str]:
    if current_user is None:
        return "", "", ""
    department_path = _normalize_text(getattr(current_user, "department_path", ""))
    department_segments = _department_segments(
        department_path or getattr(current_user, "department", "")
    )
    team_segments = _department_segments(getattr(current_user, "team", ""))
    return _press_release_department_levels_from_segments(department_segments, team_segments)


def _press_release_departments_from_segments(
    department_segments: list[str],
    team_segments: list[str],
) -> tuple[str, str]:
    segments = department_segments + [
        segment for segment in team_segments if segment not in department_segments
    ]
    if not segments:
        return "", ""

    lower_index = _first_lower_department_index(segments)
    upper_index = _last_upper_department_index(
        segments[:lower_index] if lower_index is not None else segments
    )

    department1 = ""
    if upper_index is not None:
        department1 = " ".join(
            segments[_upper_department_start_index(segments, upper_index) : upper_index + 1]
        )

    department2 = ""
    if lower_index is not None:
        department2 = segments[lower_index]
    elif team_segments:
        department2 = _first_lower_department(team_segments)

    return department1, department2


def _press_release_department_levels_from_segments(
    department_segments: list[str],
    team_segments: list[str],
) -> tuple[str, str, str]:
    segments = department_segments + [
        segment for segment in team_segments if segment not in department_segments
    ]
    if not segments:
        return "", "", ""

    root_index = _first_root_department_index(segments)
    level1 = segments[root_index] if root_index is not None else ""
    search_start = (root_index + 1) if root_index is not None else 0
    middle_index = _first_middle_department_index(segments[search_start:])
    if middle_index is not None:
        middle_index += search_start

    level2 = segments[middle_index] if middle_index is not None else ""
    leaf_start = (middle_index + 1) if middle_index is not None else search_start
    level3 = _first_template_leaf_department(segments[leaf_start:])

    if not level2 and not level3:
        legacy_department1, legacy_department2 = _press_release_departments_from_segments(
            department_segments, team_segments
        )
        if legacy_department1:
            legacy_segments = _department_segments(legacy_department1)
            legacy_root_index = _first_root_department_index(legacy_segments)
            if legacy_root_index is not None:
                level1 = level1 or legacy_segments[legacy_root_index]
                remaining = legacy_segments[legacy_root_index + 1 :]
                level2 = " ".join(remaining)
            else:
                level2 = legacy_department1
        level3 = legacy_department2

    if not level3:
        level3 = _first_template_leaf_department(team_segments)
    return level1, level2, level3


def _department_segments(value: Any) -> list[str]:
    text = _normalize_text(value)
    if not text:
        return []
    raw_segments = [
        segment
        for segment in (_normalize_text(part) for part in _DEPARTMENT_SPLIT_PATTERN.split(text))
        if segment and segment not in {"police_hq", "top"}
    ]
    if len(raw_segments) != 1:
        return raw_segments
    return _split_compact_department_path(raw_segments[0])


def _split_compact_department_path(value: str) -> list[str]:
    parts = [_normalize_text(part) for part in value.split()]
    if len(parts) <= 1:
        return [value]
    if all(_looks_like_department_segment(part) for part in parts):
        return parts
    return [value]


def _first_lower_department_index(segments: list[str]) -> int | None:
    for index, segment in enumerate(segments):
        if _is_lower_department(segment):
            return index
    return None


def _first_root_department_index(segments: list[str]) -> int | None:
    for index, segment in enumerate(segments):
        if _is_root_department(segment):
            return index
    return None


def _first_middle_department_index(segments: list[str]) -> int | None:
    for index, segment in enumerate(segments):
        if _is_middle_department(segment):
            return index
    return None


def _last_upper_department_index(segments: list[str]) -> int | None:
    for index in range(len(segments) - 1, -1, -1):
        if _is_upper_department(segments[index]):
            return index
    return None


def _upper_department_start_index(segments: list[str], upper_index: int) -> int:
    start_index = upper_index
    for index in range(upper_index - 1, -1, -1):
        if _is_root_department(segments[index]) or _is_upper_department(segments[index]):
            start_index = index
            continue
        break
    return start_index


def _first_lower_department(segments: list[str]) -> str:
    for segment in segments:
        if _is_lower_department(segment):
            return segment
    return ""


def _is_upper_department(value: str) -> bool:
    if _is_lower_department(value):
        return False
    return value.endswith(_UPPER_DEPARTMENT_SUFFIXES)


def _is_root_department(value: str) -> bool:
    return value in {"경찰청", "본청"} or value.endswith("경찰청")


def _is_middle_department(value: str) -> bool:
    return _is_upper_department(value)


def _is_lower_department(value: str) -> bool:
    return value.endswith(_LOWER_DEPARTMENT_SUFFIXES)


def _is_template_leaf_department(value: str) -> bool:
    return _is_lower_department(value) or value.endswith(_NON_PRESS_RELEASE_DEPARTMENT_SUFFIXES)


def _first_template_leaf_department(segments: list[str]) -> str:
    for segment in segments:
        if _is_template_leaf_department(segment):
            return segment
    return ""


def _looks_like_department_segment(value: str) -> bool:
    return (
        _is_root_department(value)
        or _is_upper_department(value)
        or _is_lower_department(value)
        or value.endswith(_NON_PRESS_RELEASE_DEPARTMENT_SUFFIXES)
    )


def _normalize_text(value: Any) -> str:
    return _WHITESPACE_PATTERN.sub(" ", str(value or "")).strip()
