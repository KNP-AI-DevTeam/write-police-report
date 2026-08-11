"""Runtime path resolution for source checkouts and installed deployments."""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

REPO_ROOT_ENV = "HWP_PRETEXT_REPO_ROOT"
TEMPLATE_ROOT_ENV = "HWP_PRETEXT_TEMPLATE_ROOT"


def package_root() -> Path:
    """Return the installed hwp_fit_mcp package directory."""

    return Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def project_root() -> Path:
    """Return the runtime root that owns templates/config/corpora."""

    return resolve_project_root()


def resolve_project_root(
    *,
    anchor_file: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve project root across editable checkouts and installed images."""

    resolved_env = env if env is not None else os.environ
    configured = str(resolved_env.get(REPO_ROOT_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()

    anchor = (anchor_file or Path(__file__)).resolve()
    start_cwd = (cwd or Path.cwd()).resolve()
    for candidate in _unique_paths(
        [
            start_cwd,
            *start_cwd.parents,
            anchor.parent,
            *anchor.parents,
        ]
    ):
        if _looks_like_project_root(candidate):
            return candidate
    return anchor.parents[2]


def template_root() -> Path:
    """Return the active template package root."""

    configured = os.environ.get(TEMPLATE_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return project_root() / "templates"


def package_asset_path(*parts: str) -> Path:
    """Return a path under hwp_fit_mcp/assets."""

    return package_root() / "assets" / Path(*parts)


def project_path(*parts: str) -> Path:
    """Return a path under the runtime project root."""

    return project_root() / Path(*parts)


def _looks_like_project_root(path: Path) -> bool:
    if not (path / "templates").is_dir():
        return False
    return any((path / marker).exists() for marker in ("pyproject.toml", "config", "apps", "src"))


def _unique_paths(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique
