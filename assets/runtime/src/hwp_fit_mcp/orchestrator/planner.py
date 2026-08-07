"""LLM-backed planner for page-fit editing tasks."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.llm_provider import _openai_strict_json_schema
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.orchestrator.models import ToolPlan
from hwp_fit_mcp.orchestrator.tools import ordered_page_fit_tool_names, validate_page_fit_steps

DEFAULT_PAGE_FIT_PLANNER_MODEL = "gpt-5"
DEFAULT_PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS = 1000
PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS"


class PageFitPlannerError(ValueError):
    """Raised when a page-fit plan cannot be produced or validated."""


@dataclass(frozen=True)
class PageFitPlannerRequest:
    instruction: str
    template_id: str
    current_page_count: int
    target_page_count: int | None = None
    has_selected_target: bool = False
    reference_snippets: list[str] = field(default_factory=list)


class PageFitPlanner(Protocol):
    provider_name: str

    def plan(self, request: PageFitPlannerRequest) -> ToolPlan:
        """Return a validated page-fit tool plan."""


class PageFitPlanOutput(BaseModel):
    """Strict structured output wrapper for OpenAI responses."""

    model_config = ConfigDict(extra="forbid")

    plan: ToolPlan = Field(description="The preview-first page-fit plan.")


class OpenAIPageFitPlanner:
    provider_name = "openai"

    def __init__(
        self,
        *,
        model: str | None = None,
        client: Any | None = None,
        timeout_seconds: float | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        self.model = model
        self.client = client
        self.timeout_seconds = timeout_seconds
        self.max_output_tokens = max_output_tokens

    def plan(self, request: PageFitPlannerRequest) -> ToolPlan:
        _validate_planner_request(request)
        role_profile = _configured_role_profile("page_fit_planner")
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_DOCUMENT_REWRITE_MODEL")
            or _load_env_value("OPENAI_EDIT_REWRITE_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_PAGE_FIT_PLANNER_MODEL
        )
        client = self.client if self.client is not None else _build_openai_client(role_profile)
        responses = getattr(client, "responses", None)
        if responses is None:
            raise PageFitPlannerError("OpenAI client must expose a responses API.")
        input_items = [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": _user_prompt(request)},
        ]
        response = responses.create(
            model=resolved_model,
            input=input_items,
            text={
                "format": {
                    "type": "json_schema",
                    "name": "page_fit_plan",
                    "strict": True,
                    "schema": _page_fit_plan_response_schema(),
                }
            },
            store=False,
            timeout=self.timeout_seconds,
            max_output_tokens=_effective_max_output_tokens(self.max_output_tokens),
        )
        parsed = _parse_structured_response(response)
        validate_page_fit_steps(parsed.plan.steps)
        return parsed.plan


def get_page_fit_planner(provider_name: str | None = None) -> PageFitPlanner:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_PAGE_FIT_PLANNER_PROVIDER")
        or _load_env_value("HWP_PRETEXT_DOCUMENT_REWRITE_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIPageFitPlanner()
    raise OptionalDependencyError(f"지원하지 않는 문서 맞춤 planner입니다: {resolved}")


def _validate_planner_request(request: PageFitPlannerRequest) -> None:
    if not request.instruction.strip():
        raise PageFitPlannerError("문서 맞춤 요청을 입력해 주세요.")
    if request.current_page_count < 1:
        raise PageFitPlannerError("현재 문서 페이지 수를 확인하지 못했어요.")


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    return config.role_profile(role) if config is not None else None


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(
            f"{api_key_env}가 설정되어 있지 않아 문서 맞춤 계획을 만들 수 없어요."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "OpenAI SDK가 설치되어 있지 않아 문서 맞춤 계획을 만들 수 없어요."
        ) from exc
    return OpenAI(
        api_key=api_key,
        base_url=base_url or None,
        timeout=getattr(profile, "timeout_seconds", None),
        max_retries=1,
    )


def _system_prompt() -> str:
    return (
        "당신은 HWPX 템플릿 문서를 안전하게 줄이기 위한 planning agent입니다. "
        "HWPX XML을 직접 수정하지 않고, preview-first tool만 고릅니다. "
        "허용 도구만 사용하세요: "
        f"{', '.join(ordered_page_fit_tool_names())}. "
        "apply, save, direct XML mutation 도구는 절대 계획에 넣지 마세요. "
        "각 step의 input은 빈 객체 {}로 두세요."
    )


def _user_prompt(request: PageFitPlannerRequest) -> str:
    return json.dumps(
        {
            "instruction": request.instruction,
            "template_id": request.template_id,
            "current_page_count": request.current_page_count,
            "target_page_count": request.target_page_count,
            "has_selected_target": request.has_selected_target,
            "reference_snippets": request.reference_snippets,
            "required_defaults": {
                "target_scope": "document",
                "preview_first": True,
                "candidate_strategy": "balanced_text_compression",
            },
        },
        ensure_ascii=False,
        indent=2,
    )


def _parse_structured_response(response: Any) -> PageFitPlanOutput:
    _raise_if_response_incomplete(response)
    parsed = getattr(response, "output_parsed", None)
    if parsed is not None:
        return parsed if isinstance(parsed, PageFitPlanOutput) else PageFitPlanOutput.model_validate(parsed)
    output_text = getattr(response, "output_text", None) or _extract_output_text(response)
    if not output_text:
        raise PageFitPlannerError("문서 맞춤 계획 응답이 비어 있어요.")
    try:
        payload = json.loads(output_text)
    except json.JSONDecodeError as exc:
        raise PageFitPlannerError("문서 맞춤 계획 응답이 올바른 JSON이 아니에요.") from exc
    return PageFitPlanOutput.model_validate(payload)


def _raise_if_response_incomplete(response: Any) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise PageFitPlannerError(
            "문서 맞춤 계획이 길이 제한으로 중단됐어요. 요청을 더 짧게 입력해 다시 시도해 주세요."
        )
    raise PageFitPlannerError(
        "문서 맞춤 계획 생성이 완료되지 않았어요. 모델 설정을 확인한 뒤 다시 시도해 주세요."
    )


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _effective_max_output_tokens(explicit_max_output_tokens: int | None) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    raw_value = (_load_env_value(PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS_ENV) or "").strip()
    if not raw_value:
        return DEFAULT_PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_PAGE_FIT_PLANNER_MAX_OUTPUT_TOKENS
    return value if value > 0 else None


def _page_fit_plan_response_schema() -> dict[str, Any]:
    schema = _openai_strict_json_schema(PageFitPlanOutput.model_json_schema())
    _force_tool_step_input_to_empty_object(schema)
    return schema


def _force_tool_step_input_to_empty_object(node: Any) -> None:
    if isinstance(node, list):
        for item in node:
            _force_tool_step_input_to_empty_object(item)
        return
    if not isinstance(node, dict):
        return
    properties = node.get("properties")
    if isinstance(properties, dict) and "input" in properties:
        properties["input"] = {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
            "description": "Reserved for future tool arguments. Emit an empty object.",
        }
    for value in node.values():
        _force_tool_step_input_to_empty_object(value)


def _extract_output_text(response: Any) -> str | None:
    output = getattr(response, "output", None)
    if not output:
        return None
    parts: list[str] = []
    for item in output:
        for content in getattr(item, "content", []) or []:
            text = getattr(content, "text", None)
            if text:
                parts.append(text)
    return "\n".join(parts) if parts else None


def _load_env_value(name: str) -> str | None:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else None
