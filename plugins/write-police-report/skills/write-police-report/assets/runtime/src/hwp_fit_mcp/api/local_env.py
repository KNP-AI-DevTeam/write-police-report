"""Local environment loading for the editor API."""

from __future__ import annotations

import os
from pathlib import Path


def load_local_env(*, repo_root: Path | None = None) -> Path | None:
    """Load the nearest `.env` file without overriding existing variables."""

    env_path = _find_env_file(repo_root=repo_root)
    if env_path is None:
        return None
    for key, value in _read_env_file(env_path).items():
        os.environ.setdefault(key, value)
    return env_path


def _find_env_file(*, repo_root: Path | None = None) -> Path | None:
    seen: set[Path] = set()
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.extend([repo_root, *repo_root.parents])
    candidates.extend([Path.cwd(), *Path.cwd().parents])
    for directory in candidates:
        resolved = directory.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        env_path = resolved / ".env"
        if env_path.is_file():
            return env_path
    return None


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        normalized_key = key.strip().lstrip("\ufeff")
        if not normalized_key:
            continue
        values[normalized_key] = value.strip().strip("\"'")
    return values
