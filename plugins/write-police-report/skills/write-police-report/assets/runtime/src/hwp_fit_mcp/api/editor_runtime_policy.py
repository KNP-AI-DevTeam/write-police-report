"""Editor runtime policy helpers shared by API surfaces."""

from __future__ import annotations

from typing import Literal

from hwp_fit_mcp.api.capabilities import EDITOR_RUNTIME_RHWP_STUDIO, load_editor_runtime

TemplateAssemblyMode = Literal["legacy_profile", "template_raw"]


def editor_runtime_uses_template_raw() -> bool:
    return load_editor_runtime() == EDITOR_RUNTIME_RHWP_STUDIO


def template_assembly_mode_for_editor_runtime() -> TemplateAssemblyMode:
    if editor_runtime_uses_template_raw():
        return "template_raw"
    return "legacy_profile"
