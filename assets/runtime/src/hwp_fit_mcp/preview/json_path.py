"""Small JSON path helpers for Korean template payload keys."""

from __future__ import annotations

import copy
import re
from typing import Any

_PATH_TOKEN_PATTERN = re.compile(r"(?P<key>[^\.\[\]]+)|\[(?P<index>\d+)\]")


def parse_json_path(path: str) -> list[str | int]:
    """Parse paths like ``헤드라인목록[0].상위항목목록[1].상위항목``."""

    tokens: list[str | int] = []
    for part in path.split("."):
        if not part:
            raise ValueError(f"Invalid empty JSON path segment in `{path}`.")
        offset = 0
        for match in _PATH_TOKEN_PATTERN.finditer(part):
            if match.start() != offset:
                raise ValueError(f"Invalid JSON path segment `{part}` in `{path}`.")
            key = match.group("key")
            index = match.group("index")
            tokens.append(int(index) if index is not None else str(key))
            offset = match.end()
        if offset != len(part):
            raise ValueError(f"Invalid JSON path segment `{part}` in `{path}`.")
    return tokens


def get_value_by_json_path(data: dict[str, Any], path: str) -> Any:
    """Return a nested value from *data* using the editor JSON path syntax."""

    current: Any = data
    for token in parse_json_path(path):
        if isinstance(token, int):
            if not isinstance(current, list):
                raise KeyError(f"Expected list before index [{token}] in `{path}`.")
            current = current[token]
            continue
        if not isinstance(current, dict):
            raise KeyError(f"Expected object before key `{token}` in `{path}`.")
        current = current[token]
    return current


def set_value_by_json_path(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Return a deep-copied payload with *path* replaced by *value*."""

    updated = copy.deepcopy(data)
    current: Any = updated
    tokens = parse_json_path(path)
    if not tokens:
        raise ValueError("JSON path must not be empty.")
    for token in tokens[:-1]:
        current = current[token]
    current[tokens[-1]] = value
    return updated
