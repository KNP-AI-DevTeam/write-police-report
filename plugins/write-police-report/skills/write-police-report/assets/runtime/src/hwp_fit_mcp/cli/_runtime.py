"""Shared CLI runtime helpers."""

from __future__ import annotations

import sys
from collections.abc import Callable

from hwp_fit_mcp.errors import OptionalDependencyError


def run_cli(main_fn: Callable[[], None]) -> int:
    """Run one CLI entrypoint with consistent optional-dependency handling."""

    try:
        main_fn()
    except OptionalDependencyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def filter_user_visible_warnings(warnings: list[str]) -> list[str]:
    """Return warnings as-is for CLI visibility."""

    return warnings
