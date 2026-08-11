"""Allowlist registry for page-fit orchestration tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from hwp_fit_mcp.orchestrator.models import ToolStep


@dataclass(frozen=True)
class ToolSpec:
    """Runtime tool metadata used for validation."""

    name: str
    description: str
    side_effect: str = "none"


PAGE_FIT_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("inspect_document", "Summarize the current editor document."),
    ToolSpec("estimate_page_count", "Estimate current page count from local HWPX geometry."),
    ToolSpec("select_compression_candidates", "Choose text leaves to shorten."),
    ToolSpec("rewrite_text_for_fit", "Rewrite selected text leaves conservatively."),
    ToolSpec("propose_spacing_patch", "Create a spacing patch proposal for one paragraph."),
    ToolSpec("preview_payload_patch", "Build a candidate payload preview."),
    ToolSpec("verify_page_fit", "Estimate page count for the candidate artifact."),
)

PAGE_FIT_TOOL_NAMES = frozenset(spec.name for spec in PAGE_FIT_TOOL_SPECS)


class ToolPlanValidationError(ValueError):
    """Raised when a planner emits unsupported steps."""


def validate_page_fit_steps(steps: list[ToolStep]) -> None:
    """Validate that every step stays inside the page-fit preview allowlist."""

    if not steps:
        raise ToolPlanValidationError("문서 맞춤 계획에 실행 단계가 없어요.")
    for step in steps:
        if step.tool not in PAGE_FIT_TOOL_NAMES:
            raise ToolPlanValidationError(f"지원하지 않는 문서 맞춤 도구입니다: {step.tool}")
        if "apply" in step.tool:
            raise ToolPlanValidationError("적용 도구는 미리보기 계획에서 사용할 수 없어요.")


def ordered_page_fit_tool_names() -> list[str]:
    """Return the canonical tool order for planner prompts and tests."""

    return [spec.name for spec in PAGE_FIT_TOOL_SPECS]
