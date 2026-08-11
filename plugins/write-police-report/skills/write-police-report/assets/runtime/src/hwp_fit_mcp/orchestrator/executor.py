"""Small preview-first executor helpers for tool plans."""

from __future__ import annotations

from hwp_fit_mcp.orchestrator.models import ToolPlan
from hwp_fit_mcp.orchestrator.tools import validate_page_fit_steps


class ToolExecutionError(ValueError):
    """Raised when a tool plan cannot be executed safely."""


def validate_tool_plan(plan: ToolPlan) -> None:
    """Validate a page-fit plan before service execution."""

    if plan.intent != "page_fit":
        raise ToolExecutionError(f"지원하지 않는 계획 의도입니다: {plan.intent}")
    validate_page_fit_steps(plan.steps)
