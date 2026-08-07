"""Layout backend registry."""

from __future__ import annotations

import os
from functools import lru_cache

from hwp_fit_mcp.layout_backends.base import LayoutBackend
from hwp_fit_mcp.layout_backends.models import LayoutBackendName

DEFAULT_LAYOUT_BACKEND: LayoutBackendName = "rhwp_layer"


@lru_cache(maxsize=4)
def get_layout_backend(name: LayoutBackendName | str | None = None) -> LayoutBackend:
    """Return a configured layout backend.

    Invalid backend names fail loudly because silently changing the typesetting
    basis would make preview/apply mismatches much harder to diagnose.
    """

    resolved = name or os.environ.get("HWP_PRETEXT_LAYOUT_BACKEND") or DEFAULT_LAYOUT_BACKEND
    if resolved == "heuristic":
        from hwp_fit_mcp.layout_backends.heuristic import HeuristicLayoutBackend

        return HeuristicLayoutBackend()
    if resolved == "rhwp_layer":
        from hwp_fit_mcp.layout_backends.rhwp_layer import RhwpLayerLayoutBackend

        return RhwpLayerLayoutBackend()
    raise ValueError(
        "Unsupported layout backend. Expected: heuristic, rhwp_layer; "
        f"received {resolved!r}."
    )
