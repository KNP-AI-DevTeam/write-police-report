"""OpenAI tool selection for editor chat requests."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.model_config import load_model_endpoint_config

DEFAULT_CHAT_TOOL_MODEL = "gpt-5"
DEFAULT_CHAT_TOOL_MAX_OUTPUT_TOKENS = 500
DEFAULT_CHAT_INTENT_MAX_OUTPUT_TOKENS = 500
CHAT_TOOL_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_CHAT_TOOL_MAX_OUTPUT_TOKENS"
CHAT_INTENT_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_CHAT_INTENT_MAX_OUTPUT_TOKENS"

INSPECT_DOCUMENT_CONTEXT_TOOL = "inspect_document_context"
REWRITE_DOCUMENT_PAYLOAD_TOOL = "rewrite_document_payload"
REWRITE_SELECTED_TEXT_TOOL = "rewrite_selected_text"
EDIT_TABLE_PAYLOAD_TOOL = "edit_table_payload"
CONVERT_SELECTED_TEXT_TO_TABLE_TOOL = "convert_selected_text_to_table"
TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL = "transform_selected_paragraph_style"
REDUCE_SELECTED_TEXT_ONE_LINE_TOOL = "reduce_selected_text_one_line"
ADJUST_SELECTED_TEXT_SPACING_TOOL = "adjust_selected_text_spacing"
DELETE_SELECTED_PARAGRAPH_TOOL = "delete_selected_paragraph"
DELETE_SELECTED_TABLE_TOOL = "delete_selected_table"
ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL = "add_explanation_to_selected_text"
APPEND_PRESS_RELEASE_PARAGRAPH_TOOL = "append_press_release_paragraph"
FIT_DOCUMENT_TO_PAGE_TOOL = "fit_document_to_page"
ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL = "adjust_payload_to_target_pages"
MEASURE_RENDERED_HWPX_TOOL = "measure_rendered_hwpx"
TRANSPOSE_SELECTED_TABLE_TOOL = "transpose_selected_table"
PREVIEW_PAYLOAD_PATCH_TOOL = "preview_payload_patch"
UNSUPPORTED_CHAT_REQUEST_TOOL = "unsupported_chat_request"
STRUCTURAL_SELECTED_STYLE_KEY_ORDER = [
    "title",
    "footnote",
    "upper-body",
    "lower-body",
    "list-block",
    "appendix-title",
]
STRUCTURAL_SELECTED_STYLE_KEYS = set(STRUCTURAL_SELECTED_STYLE_KEY_ORDER)

ChatIntentContextKind = Literal["selected_text", "selected_table", "whole_document"]


@dataclass(frozen=True)
class ChatToolSelectionRequest:
    """Context passed to the main chat model for choosing one editor tool."""

    instruction: str
    template_id: str
    has_attached_target: bool = False
    attached_target_kind: str | None = None
    current_page_count: int | None = None
    reference_snippet_count: int = 0
    candidate_tools: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ChatToolSelection:
    """One OpenAI-selected tool call."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    response_id: str | None = None


@dataclass(frozen=True)
class ChatIntentRequest:
    """Context-rich request used by the chat intent router."""

    instruction: str
    template_id: str
    context_kind: ChatIntentContextKind
    attached_target_kind: str | None = None
    attached_target_json_path: str | None = None
    selected_text_excerpt: str | None = None
    current_page_count: int | None = None
    reference_snippet_count: int = 0
    attachment_count: int = 0
    attachment_summaries: list[dict[str, Any]] = field(default_factory=list)
    candidate_tools: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ChatIntentSelection:
    """Validated intent routing result for one chat request."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    reason: str | None = None
    unsupported_reason: str | None = None
    response_id: str | None = None


class ChatToolSelector(Protocol):
    provider_name: str

    def select_tool(self, request: ChatToolSelectionRequest) -> ChatToolSelection:
        """Return the editor tool selected by the main chat model."""


class ChatIntentRouter(Protocol):
    provider_name: str

    def route(self, request: ChatIntentRequest) -> ChatIntentSelection:
        """Return the selected chat edit intent or unsupported_chat_request."""


class OpenAIChatToolSelector:
    """Responses API backed selector that uses real OpenAI function tools."""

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

    def select_tool(self, request: ChatToolSelectionRequest) -> ChatToolSelection:
        if not request.instruction.strip():
            raise ValueError("수정 요청을 입력해 주세요.")
        role_profile = _configured_role_profile("chat_tool_selection")
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_CHAT_TOOL_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_CHAT_TOOL_MODEL
        )
        client = self.client if self.client is not None else _build_openai_client(role_profile)
        responses = getattr(client, "responses", None)
        if responses is None:
            raise ValueError("OpenAI client must expose a responses API.")

        response = responses.create(
            model=resolved_model,
            input=[
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": _user_prompt(request)},
            ],
            tools=chat_tool_specs(),
            tool_choice="auto",
            store=False,
            timeout=self.timeout_seconds,
            max_output_tokens=_effective_max_output_tokens(
                self.max_output_tokens,
                CHAT_TOOL_MAX_OUTPUT_TOKENS_ENV,
                DEFAULT_CHAT_TOOL_MAX_OUTPUT_TOKENS,
            ),
        )
        _raise_if_response_incomplete(response, label="채팅 도구 선택")
        return _extract_first_tool_call(response)


def get_chat_tool_selector(provider_name: str | None = None) -> ChatToolSelector:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_CHAT_TOOL_SELECTOR_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIChatToolSelector()
    raise OptionalDependencyError(f"지원하지 않는 채팅 도구 선택 provider입니다: {resolved}")


class OpenAIChatIntentRouter:
    """Responses API backed router for preview-first chat editing intents."""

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

    def route(self, request: ChatIntentRequest) -> ChatIntentSelection:
        if not request.instruction.strip():
            return unsupported_chat_selection("empty_instruction")
        role_profile = _configured_role_profile("chat_intent_routing") or _configured_role_profile(
            "chat_tool_selection"
        )
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_CHAT_TOOL_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_CHAT_TOOL_MODEL
        )
        client = self.client if self.client is not None else _build_openai_client(role_profile)
        responses = getattr(client, "responses", None)
        if responses is None:
            raise ValueError("OpenAI client must expose a responses API.")
        candidate_tools = request.candidate_tools or candidate_chat_intent_tools(request.context_kind)
        response = responses.create(
            model=resolved_model,
            input=[
                {"role": "system", "content": _intent_system_prompt()},
                {"role": "user", "content": _intent_user_prompt(request, candidate_tools)},
            ],
            tools=chat_intent_tool_specs(candidate_tools),
            tool_choice="auto",
            store=False,
            timeout=self.timeout_seconds,
            max_output_tokens=_effective_max_output_tokens(
                self.max_output_tokens,
                CHAT_INTENT_MAX_OUTPUT_TOKENS_ENV,
                DEFAULT_CHAT_INTENT_MAX_OUTPUT_TOKENS,
            ),
        )
        _raise_if_response_incomplete(response, label="채팅 의도 판단")
        selection = _extract_first_intent_tool_call(response, candidate_tools)
        return validate_chat_intent_selection(request, selection)


def get_chat_intent_router(provider_name: str | None = None) -> ChatIntentRouter:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_CHAT_INTENT_ROUTER_PROVIDER")
        or _load_env_value("HWP_PRETEXT_CHAT_TOOL_SELECTOR_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIChatIntentRouter()
    raise OptionalDependencyError(f"지원하지 않는 채팅 intent router입니다: {resolved}")


def chat_tool_specs() -> list[dict[str, Any]]:
    """Return product chat tools exposed to the OpenAI Responses API."""

    return [
        {
            "type": "function",
            "name": INSPECT_DOCUMENT_CONTEXT_TOOL,
            "description": (
                "Inspect the current document context before deciding whether an edit is needed."
            ),
            "parameters": _object_schema(
                {
                    "reason": {"type": "string"},
                },
                required=[],
            ),
        },
        {
            "type": "function",
            "name": REWRITE_DOCUMENT_PAYLOAD_TOOL,
            "description": (
                "Rewrite the whole template payload for general document editing requests."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                }
            ),
        },
        {
            "type": "function",
            "name": REWRITE_SELECTED_TEXT_TOOL,
            "description": (
                "Rewrite the selected text block only. Use when the user has selected text."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "layout_intent": {
                        "type": "string",
                        "enum": ["default", "one_line_reduction"],
                        "description": (
                            "Use one_line_reduction only when the user asks the selected text "
                            "to occupy one fewer rendered line."
                        ),
                    },
                }
            ),
        },
        {
            "type": "function",
            "name": CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
            "description": (
                "Convert the selected text block into a dynamic table payload. "
                "Use when the user asks to summarize, organize, or convert selected text as a table."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "table_title": {"type": "string"},
                },
                required=["instruction"],
            ),
        },
        {
            "type": "function",
            "name": TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
            "description": (
                "Transform the selected general-report paragraph into a template-backed "
                "style target such as title, appendix-title, footnote, upper-body, lower-body, or list-block "
                "via a preview payload patch."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "target_style_key": {
                        "type": "string",
                        "enum": STRUCTURAL_SELECTED_STYLE_KEY_ORDER,
                    },
                },
                required=["target_style_key"],
            ),
        },
        {
            "type": "function",
            "name": ADJUST_SELECTED_TEXT_SPACING_TOOL,
            "description": "Adjust letter spacing for the selected text without changing payload text.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": DELETE_SELECTED_PARAGRAPH_TOOL,
            "description": "Delete the selected payload paragraph with a preview-first patch.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
            "description": "Add an explanatory note under the selected general-report item.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": EDIT_TABLE_PAYLOAD_TOOL,
            "description": (
                "Edit the selected dynamic table JSON only. "
                "Use when the selected target is a table."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                }
            ),
        },
        {
            "type": "function",
            "name": DELETE_SELECTED_TABLE_TOOL,
            "description": "Delete the selected dynamic table payload with a preview-first patch.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": TRANSPOSE_SELECTED_TABLE_TOOL,
            "description": "Transpose the selected structured general-report table.",
            "parameters": _object_schema({"instruction": {"type": "string"}}, required=[]),
        },
        {
            "type": "function",
            "name": ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
            "description": (
                "Rewrite the current payload toward a target page count, "
                "then preview and measure it."
            ),
            "parameters": _object_schema(
                {
                    "target_page_count": {"type": "integer", "minimum": 1, "maximum": 3},
                    "direction": {
                        "type": "string",
                        "enum": ["auto", "compress", "expand"],
                    },
                    "instruction": {"type": "string"},
                },
                required=["target_page_count"],
            ),
        },
        {
            "type": "function",
            "name": MEASURE_RENDERED_HWPX_TOOL,
            "description": "Measure the current assembled HWPX artifact with rhwp.",
            "parameters": _object_schema(
                {
                    "target_page_count": {"type": "integer", "minimum": 1, "maximum": 3},
                },
                required=[],
            ),
        },
        {
            "type": "function",
            "name": PREVIEW_PAYLOAD_PATCH_TOOL,
            "description": (
                "Build a preview for a candidate payload after another edit tool has prepared it."
            ),
            "parameters": _object_schema(
                {
                    "reason": {"type": "string"},
                },
                required=[],
            ),
        },
    ]


def chat_intent_tool_specs(candidate_tools: list[str] | None = None) -> list[dict[str, Any]]:
    """Return function tools for the chat intent router."""

    allowed = set(candidate_tools or _chat_intent_tool_names())
    return [
        spec
        for spec in _chat_intent_tool_definitions()
        if str(spec.get("name") or "") in allowed
    ]


def chat_tool_names() -> list[str]:
    return [spec["name"] for spec in chat_tool_specs()]


def candidate_chat_intent_tools(context_kind: ChatIntentContextKind) -> list[str]:
    """Return the supported intent allowlist for a chat context."""

    if context_kind == "selected_text":
        return [
            REWRITE_SELECTED_TEXT_TOOL,
            REDUCE_SELECTED_TEXT_ONE_LINE_TOOL,
            ADJUST_SELECTED_TEXT_SPACING_TOOL,
            DELETE_SELECTED_PARAGRAPH_TOOL,
            ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
            CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
            TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
            REWRITE_DOCUMENT_PAYLOAD_TOOL,
            INSPECT_DOCUMENT_CONTEXT_TOOL,
            UNSUPPORTED_CHAT_REQUEST_TOOL,
        ]
    if context_kind == "selected_table":
        return [
            EDIT_TABLE_PAYLOAD_TOOL,
            DELETE_SELECTED_TABLE_TOOL,
            TRANSPOSE_SELECTED_TABLE_TOOL,
            INSPECT_DOCUMENT_CONTEXT_TOOL,
            UNSUPPORTED_CHAT_REQUEST_TOOL,
        ]
    return [
        REWRITE_DOCUMENT_PAYLOAD_TOOL,
        APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
        FIT_DOCUMENT_TO_PAGE_TOOL,
        ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
        MEASURE_RENDERED_HWPX_TOOL,
        INSPECT_DOCUMENT_CONTEXT_TOOL,
        UNSUPPORTED_CHAT_REQUEST_TOOL,
    ]


def unsupported_chat_selection(reason: str) -> ChatIntentSelection:
    return ChatIntentSelection(
        name=UNSUPPORTED_CHAT_REQUEST_TOOL,
        arguments={},
        confidence=0.0,
        unsupported_reason=reason,
    )


def validate_chat_intent_selection(
    request: ChatIntentRequest,
    selection: ChatIntentSelection,
) -> ChatIntentSelection:
    """Validate and guard a router result before dispatch."""

    candidate_tools = request.candidate_tools or candidate_chat_intent_tools(request.context_kind)
    if selection.name == UNSUPPORTED_CHAT_REQUEST_TOOL:
        recovered = _recover_supported_edit_intent(request, selection, candidate_tools)
        if recovered is not None:
            return recovered
    if (
        request.context_kind == "selected_text"
        and selection.name == APPEND_PRESS_RELEASE_PARAGRAPH_TOOL
        and REWRITE_SELECTED_TEXT_TOOL in set(candidate_tools)
        and _looks_like_selected_text_content_addition(request.instruction)
    ):
        return ChatIntentSelection(
            name=REWRITE_SELECTED_TEXT_TOOL,
            arguments={"instruction": request.instruction, "layout_intent": "default"},
            confidence=selection.confidence,
            reason=selection.reason or "selected_text_append_mapped_to_rewrite",
            response_id=selection.response_id,
        )
    if (
        request.context_kind == "selected_text"
        and TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL in set(candidate_tools)
        and _is_general_report_template(request.template_id)
        and _looks_like_selected_style_transform_request(request.instruction)
    ):
        style_key = _selected_style_transform_key(request.instruction)
        if style_key is None:
            return selection
        return ChatIntentSelection(
            name=TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
            arguments={
                "instruction": request.instruction,
                "target_style_key": style_key,
            },
            confidence=selection.confidence,
            reason=selection.reason or "selected_style_transform_guarded",
            response_id=selection.response_id,
        )
    if request.context_kind == "selected_text" and selection.name == REWRITE_DOCUMENT_PAYLOAD_TOOL:
        if (
            _is_general_report_template(request.template_id)
            and _looks_like_general_report_appendix_request(request.instruction)
            and REWRITE_DOCUMENT_PAYLOAD_TOOL in set(candidate_tools)
        ):
            return ChatIntentSelection(
                name=REWRITE_DOCUMENT_PAYLOAD_TOOL,
                arguments={"instruction": request.instruction},
                confidence=selection.confidence,
                reason=selection.reason or "selected_text_appendix_mapped_to_document_rewrite",
                response_id=selection.response_id,
            )
        if REWRITE_SELECTED_TEXT_TOOL in set(candidate_tools) and _looks_like_document_payload_edit(
            request.instruction
        ):
            return ChatIntentSelection(
                name=REWRITE_SELECTED_TEXT_TOOL,
                arguments={"instruction": request.instruction, "layout_intent": "default"},
                confidence=selection.confidence,
                reason=selection.reason or "selected_text_document_rewrite_mapped_to_text_rewrite",
                response_id=selection.response_id,
            )
        return unsupported_chat_selection("selected_text_document_rewrite_requires_appendix_request")
    if _is_dangerous_tool_name(selection.name):
        return unsupported_chat_selection("unsafe_tool")
    if selection.name not in set(candidate_tools):
        return unsupported_chat_selection("tool_not_available_for_context")
    if not _tool_allowed_for_context(selection.name, request.context_kind):
        return unsupported_chat_selection("tool_context_mismatch")
    guarded_arguments = dict(selection.arguments)
    if selection.name == REDUCE_SELECTED_TEXT_ONE_LINE_TOOL:
        guarded_arguments["layout_intent"] = "one_line_reduction"
    if (
        selection.name == REWRITE_SELECTED_TEXT_TOOL
        and _looks_like_one_line_reduction(request.instruction)
    ):
        guarded_arguments["layout_intent"] = "one_line_reduction"
    if selection.name == UNSUPPORTED_CHAT_REQUEST_TOOL:
        return selection
    if selection.name == TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL:
        target_style_key = str(guarded_arguments.get("target_style_key") or "").strip()
        if target_style_key not in STRUCTURAL_SELECTED_STYLE_KEYS:
            if (
                request.context_kind == "selected_text"
                and REWRITE_SELECTED_TEXT_TOOL in set(candidate_tools)
            ):
                return ChatIntentSelection(
                    name=REWRITE_SELECTED_TEXT_TOOL,
                    arguments={"instruction": request.instruction, "layout_intent": "default"},
                    confidence=selection.confidence,
                    reason=selection.reason or "selected_body_style_transform_mapped_to_rewrite",
                    response_id=selection.response_id,
                )
            return unsupported_chat_selection("selected_style_transform_target_not_supported")
    return ChatIntentSelection(
        name=selection.name,
        arguments=guarded_arguments,
        confidence=selection.confidence,
        reason=selection.reason,
        unsupported_reason=selection.unsupported_reason,
        response_id=selection.response_id,
    )


def _object_schema(
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
) -> dict[str, Any]:
    resolved_required = list(properties) if required is None else required
    return {
        "type": "object",
        "properties": properties,
        "required": resolved_required,
        "additionalProperties": False,
    }


def _chat_intent_tool_names() -> list[str]:
    return [str(spec["name"]) for spec in _chat_intent_tool_definitions()]


def _chat_intent_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": INSPECT_DOCUMENT_CONTEXT_TOOL,
            "description": "Inspect the current document without changing it.",
            "parameters": _object_schema({"reason": {"type": "string"}}, required=[]),
        },
        {
            "type": "function",
            "name": REWRITE_DOCUMENT_PAYLOAD_TOOL,
            "description": "Rewrite the whole template payload for an explicit whole-document edit.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": REWRITE_SELECTED_TEXT_TOOL,
            "description": "Rewrite only the selected text block.",
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "layout_intent": {
                        "type": "string",
                        "enum": ["default", "one_line_reduction"],
                    },
                }
            ),
        },
        {
            "type": "function",
            "name": REDUCE_SELECTED_TEXT_ONE_LINE_TOOL,
            "description": "Reduce selected text so it occupies one fewer rendered line.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
            "description": "Convert selected text into a dynamic TableSpec payload.",
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "table_title": {"type": "string"},
                },
                required=["instruction"],
            ),
        },
        {
            "type": "function",
            "name": TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
            "description": (
                "Move the selected general-report paragraph into a template-backed style "
                "target without approximate table reconstruction."
            ),
            "parameters": _object_schema(
                {
                    "instruction": {"type": "string"},
                    "target_style_key": {
                        "type": "string",
                        "enum": STRUCTURAL_SELECTED_STYLE_KEY_ORDER,
                    },
                },
                required=["target_style_key"],
            ),
        },
        {
            "type": "function",
            "name": ADJUST_SELECTED_TEXT_SPACING_TOOL,
            "description": "Adjust selected text letter spacing without changing payload text.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": DELETE_SELECTED_PARAGRAPH_TOOL,
            "description": "Delete the selected payload paragraph when the user explicitly asks to remove the selected paragraph.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
            "description": "Add a supplemental explanation under the selected general-report item.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": EDIT_TABLE_PAYLOAD_TOOL,
            "description": "Edit only the selected dynamic table payload.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": DELETE_SELECTED_TABLE_TOOL,
            "description": "Delete the selected dynamic table when the user explicitly asks to remove the selected table.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": TRANSPOSE_SELECTED_TABLE_TOOL,
            "description": "Transpose the selected structured table.",
            "parameters": _object_schema({"instruction": {"type": "string"}}, required=[]),
        },
        {
            "type": "function",
            "name": ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
            "description": "Adjust the whole current payload toward a target page count.",
            "parameters": _object_schema(
                {
                    "target_page_count": {"type": "integer", "minimum": 1, "maximum": 3},
                    "direction": {"type": "string", "enum": ["auto", "compress", "expand"]},
                    "instruction": {"type": "string"},
                },
                required=["target_page_count"],
            ),
        },
        {
            "type": "function",
            "name": FIT_DOCUMENT_TO_PAGE_TOOL,
            "description": "Create a preview-first page-fit plan when no exact target page count is given.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
            "description": "Append one grounded paragraph to a press-release payload.",
            "parameters": _object_schema({"instruction": {"type": "string"}}),
        },
        {
            "type": "function",
            "name": MEASURE_RENDERED_HWPX_TOOL,
            "description": "Measure the current assembled HWPX artifact with rhwp.",
            "parameters": _object_schema(
                {"target_page_count": {"type": "integer", "minimum": 1, "maximum": 3}},
                required=[],
            ),
        },
        {
            "type": "function",
            "name": UNSUPPORTED_CHAT_REQUEST_TOOL,
            "description": "Use when no supported preview-first edit intent matches the request.",
            "parameters": _object_schema(
                {
                    "unsupported_reason": {"type": "string"},
                },
                required=[],
            ),
        },
    ]


def _system_prompt() -> str:
    return (
        "당신은 HWPX 템플릿 문서를 편집하는 main chat model입니다. "
        "사용자 요청을 직접 해결하려 하지 말고, 제공된 도구 중 하나를 선택하세요. "
        "문서 수정은 JSON payload 또는 template 계층에서만 수행해야 하며 HWPX XML을 직접 "
        "수정하는 도구는 없습니다. apply, save, download 같은 적용 도구는 선택할 수 없습니다. "
        "페이지 수 맞춤은 여러 편집 기능 중 하나일 뿐이며, 페이지 요청이 있을 때만 "
        "adjust_payload_to_target_pages를 선택하세요. 도구 인자는 사용자의 요청을 간결하게 "
        "선택 텍스트를 한 줄 덜 차지하게 줄이라는 요청은 "
        "rewrite_selected_text의 layout_intent를 one_line_reduction으로 설정하세요. "
        "선택 텍스트를 표로 정리하라는 요청은 convert_selected_text_to_table을 선택하세요. "
        "일반보고에서 선택 문단을 제목, 붙임 제목, 각주, 리스트블록 같은 템플릿 스타일로 "
        "바꾸라는 요청은 transform_selected_paragraph_style을 선택하세요. "
        "일반보고에서 선택 텍스트나 문서 내용을 붙임, 별첨, 첨부자료로 빼거나 분리하라는 "
        "요청은 rewrite_document_payload를 선택하세요. "
        "사용자가 말하지 않은 표, 섹션, 수치, 기관, 일정, 세부 편집 "
        "전략을 새로 만들지 마세요."
    )


def _intent_system_prompt() -> str:
    return (
        "당신은 HWPX 템플릿 문서 편집 intent router입니다. "
        "사용자 요청을 직접 해결하지 말고 제공된 도구 중 하나만 선택하세요. "
        "candidate_tools에 없는 도구, apply/save/download/direct XML mutation은 선택할 수 없습니다. "
        "요청이 지원 도구와 맞지 않으면 unsupported_chat_request를 선택하세요. "
        "선택 텍스트를 한 줄 덜 차지하게 하라는 요청은 reduce_selected_text_one_line을 선택하세요. "
        "선택 텍스트를 표로 정리하라는 요청은 convert_selected_text_to_table을 선택하세요. "
        "일반보고에서 선택 문단을 제목, 붙임 제목, 각주, 리스트블록 같은 템플릿 스타일로 "
        "바꾸라는 요청은 transform_selected_paragraph_style을 선택하세요. "
        "일반보고에서 선택 텍스트, 선택 문단, 또는 문서 내용을 붙임, 별첨, 첨부자료로 "
        "빼거나 분리하라는 요청은 rewrite_document_payload를 선택하세요. "
        "전체 문서를 요약, 정리, 작성, 문체 조정, 표현 개선, "
        "제목 수정, 재구성하거나 문서 안의 내용을 표로 묶으라는 요청은 "
        "rewrite_document_payload를 선택하세요. "
        "선택된 표의 행, 열, 내용, 제목, 분류를 고치라는 요청은 "
        "edit_table_payload를 선택하세요. "
        "선택 텍스트나 선택 문단에 내용을 추가, 보강, 포함하라는 요청은 새 문단 삽입이 아니라 "
        "rewrite_selected_text를 선택하세요. "
        "사용자가 말하지 않은 표, 수치, 기관, 일정, 편집 범위는 만들지 마세요."
    )


def _user_prompt(request: ChatToolSelectionRequest) -> str:
    return json.dumps(
        {
            "instruction": request.instruction,
            "template_id": request.template_id,
            "has_attached_target": request.has_attached_target,
            "attached_target_kind": request.attached_target_kind,
            "current_page_count": request.current_page_count,
            "reference_snippet_count": request.reference_snippet_count,
            "candidate_tools": request.candidate_tools or chat_tool_names(),
        },
        ensure_ascii=False,
        indent=2,
    )


def _intent_user_prompt(
    request: ChatIntentRequest,
    candidate_tools: list[str],
) -> str:
    return json.dumps(
        {
            "instruction": request.instruction,
            "template_id": request.template_id,
            "context_kind": request.context_kind,
            "attached_target_kind": request.attached_target_kind,
            "attached_target_json_path": request.attached_target_json_path,
            "selected_text_excerpt": request.selected_text_excerpt,
            "current_page_count": request.current_page_count,
            "reference_snippet_count": request.reference_snippet_count,
            "attachment_count": request.attachment_count,
            "attachments": request.attachment_summaries,
            "candidate_tools": candidate_tools,
        },
        ensure_ascii=False,
        indent=2,
    )


def _extract_first_tool_call(response: Any) -> ChatToolSelection:
    for item in getattr(response, "output", []) or []:
        if getattr(item, "type", None) != "function_call":
            continue
        name = getattr(item, "name", "")
        if not isinstance(name, str) or name not in set(chat_tool_names()):
            raise ValueError(f"지원하지 않는 채팅 도구입니다: {name}")
        raw_arguments = getattr(item, "arguments", "{}") or "{}"
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            raise ValueError("채팅 도구 인자가 올바른 JSON이 아니에요.") from exc
        if not isinstance(arguments, dict):
            raise ValueError("채팅 도구 인자가 JSON 객체가 아니에요.")
        return ChatToolSelection(
            name=name,
            arguments=arguments,
            response_id=getattr(response, "id", None),
        )
    raise ValueError("채팅 모델이 사용할 도구를 선택하지 않았어요.")


def _extract_first_intent_tool_call(
    response: Any,
    candidate_tools: list[str],
) -> ChatIntentSelection:
    for item in getattr(response, "output", []) or []:
        if getattr(item, "type", None) != "function_call":
            continue
        name = getattr(item, "name", "")
        if not isinstance(name, str):
            return unsupported_chat_selection("invalid_tool_name")
        if name not in set(candidate_tools) and name != APPEND_PRESS_RELEASE_PARAGRAPH_TOOL:
            return unsupported_chat_selection("tool_not_in_candidate_list")
        raw_arguments = getattr(item, "arguments", "{}") or "{}"
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            raise ValueError("채팅 intent 인자가 올바른 JSON이 아니에요.") from exc
        if not isinstance(arguments, dict):
            raise ValueError("채팅 intent 인자가 JSON 객체가 아니에요.")
        unsupported_reason = (
            str(arguments.get("unsupported_reason") or "").strip() or None
        )
        return ChatIntentSelection(
            name=name,
            arguments=arguments,
            confidence=1.0,
            reason=str(arguments.get("reason") or "").strip() or None,
            unsupported_reason=unsupported_reason,
            response_id=getattr(response, "id", None),
        )
    return unsupported_chat_selection("no_tool_call")


def _tool_allowed_for_context(name: str, context_kind: ChatIntentContextKind) -> bool:
    return name in set(candidate_chat_intent_tools(context_kind))


def _recover_supported_edit_intent(
    request: ChatIntentRequest,
    selection: ChatIntentSelection,
    candidate_tools: list[str],
) -> ChatIntentSelection | None:
    if request.context_kind == "whole_document":
        if (
            REWRITE_DOCUMENT_PAYLOAD_TOOL in set(candidate_tools)
            and _looks_like_document_payload_edit(request.instruction)
        ):
            return ChatIntentSelection(
                name=REWRITE_DOCUMENT_PAYLOAD_TOOL,
                arguments={"instruction": request.instruction},
                confidence=selection.confidence,
                reason=selection.reason or "unsupported_recovered_as_document_rewrite",
                response_id=selection.response_id,
            )
        return None
    if request.context_kind == "selected_text":
        if (
            REWRITE_DOCUMENT_PAYLOAD_TOOL in set(candidate_tools)
            and _is_general_report_template(request.template_id)
            and _looks_like_general_report_appendix_request(request.instruction)
        ):
            return ChatIntentSelection(
                name=REWRITE_DOCUMENT_PAYLOAD_TOOL,
                arguments={"instruction": request.instruction},
                confidence=selection.confidence,
                reason=selection.reason or "unsupported_recovered_as_selected_appendix_rewrite",
                response_id=selection.response_id,
            )
        if (
            TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL in set(candidate_tools)
            and _is_general_report_template(request.template_id)
            and _looks_like_selected_style_transform_request(request.instruction)
        ):
            style_key = _selected_style_transform_key(request.instruction)
            if style_key is None:
                return None
            return ChatIntentSelection(
                name=TRANSFORM_SELECTED_PARAGRAPH_STYLE_TOOL,
                arguments={
                    "instruction": request.instruction,
                    "target_style_key": style_key,
                },
                confidence=selection.confidence,
                reason=selection.reason or "unsupported_recovered_as_selected_style_transform",
                response_id=selection.response_id,
            )
        if (
            CONVERT_SELECTED_TEXT_TO_TABLE_TOOL in set(candidate_tools)
            and _looks_like_selected_text_table_request(request.instruction)
        ):
            return ChatIntentSelection(
                name=CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
                arguments={"instruction": request.instruction},
                confidence=selection.confidence,
                reason=selection.reason or "unsupported_recovered_as_selected_text_table",
                response_id=selection.response_id,
            )
        return None
    if request.context_kind == "selected_table":
        if (
            EDIT_TABLE_PAYLOAD_TOOL in set(candidate_tools)
            and _looks_like_selected_table_edit_request(request.instruction)
        ):
            return ChatIntentSelection(
                name=EDIT_TABLE_PAYLOAD_TOOL,
                arguments={"instruction": request.instruction},
                confidence=selection.confidence,
                reason=selection.reason or "unsupported_recovered_as_table_edit",
                response_id=selection.response_id,
            )
    return None


def _is_dangerous_tool_name(name: str) -> bool:
    lowered = (name or "").lower()
    return any(token in lowered for token in ("apply", "save", "download", "direct_xml", "xml_mutation"))


def _compact_instruction(instruction: str) -> str:
    return "".join(str(instruction or "").lower().split())


def _is_general_report_template(template_id: str) -> bool:
    normalized = _compact_instruction(template_id)
    return normalized in {"general-report", "general_report", "일반보고"}


def _looks_like_general_report_appendix_request(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    appendix_tokens = ("붙임", "별첨", "첨부자료", "appendix", "부록")
    action_tokens = (
        "빼",
        "분리",
        "옮겨",
        "이동",
        "돌려",
        "추가",
        "넣어",
        "작성",
        "만들",
        "묶",
    )
    return any(token in compact for token in appendix_tokens) and any(
        token in compact for token in action_tokens
    )


def _looks_like_document_payload_edit(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    if _looks_like_general_report_appendix_request(instruction):
        return True
    action_tokens = (
        "다듬",
        "수정",
        "바꿔",
        "변경",
        "고쳐",
        "요약",
        "정리",
        "보완",
        "업데이트",
        "추가",
        "넣어",
        "작성",
        "만들",
        "묶",
        "합쳐",
        "재구성",
        "다시써",
        "rewrite",
    )
    writing_tokens = (
        "톤",
        "어조",
        "문체",
        "표현",
        "문장",
        "문구",
        "제목",
        "본문",
        "꼭지",
        "항목",
        "문안",
        "초안",
        "보고서",
        "보도자료",
        "공식적",
        "자연스럽",
        "간결",
        "명확",
        "구체적",
        "쉽게",
        "부드럽",
        "강조",
        "축약",
    )
    return any(token in compact for token in action_tokens) or any(
        token in compact for token in writing_tokens
    )


def _looks_like_selected_text_table_request(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    table_tokens = ("표", "테이블", "table")
    action_tokens = ("정리", "만들", "변환", "바꿔", "요약", "구성", "묶")
    return any(token in compact for token in table_tokens) and any(
        token in compact for token in action_tokens
    )


def _looks_like_selected_style_transform_request(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    style_key = _selected_style_transform_key(instruction)
    if style_key is None:
        return False
    action_tokens = (
        "스타일",
        "양식",
        "서식",
        "바꿔",
        "변경",
        "변환",
        "적용",
        "옮겨",
        "만들",
        "style",
        "format",
    )
    return any(token in compact for token in action_tokens)


def _selected_style_transform_key(instruction: str) -> str | None:
    compact = _compact_instruction(instruction)
    if any(
        token in compact
        for token in (
            "붙임제목",
            "붙임명",
            "첨부제목",
            "부록제목",
            "appendixtitle",
            "appendixheading",
        )
    ):
        return "appendix-title"
    if any(token in compact for token in ("리스트블록", "리스트항목", "listblock", "listitem")):
        return "list-block"
    if any(token in compact for token in ("상위항목", "상위본문", "upperbody", "upperitem")):
        return "upper-body"
    if any(token in compact for token in ("하위항목", "하위본문", "lowerbody", "loweritem")):
        return "lower-body"
    if any(token in compact for token in ("각주", "footnote")):
        return "footnote"
    if any(token in compact for token in ("제목", "타이틀", "title")):
        return "title"
    return None


def _looks_like_selected_table_edit_request(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    table_tokens = ("표", "테이블", "table", "행", "열", "셀")
    action_tokens = (
        "다듬",
        "수정",
        "바꿔",
        "변경",
        "고쳐",
        "요약",
        "정리",
        "보완",
        "업데이트",
        "추가",
        "넣어",
        "작성",
        "묶",
        "합쳐",
        "재구성",
    )
    return any(token in compact for token in table_tokens) and any(
        token in compact for token in action_tokens
    )


def _looks_like_one_line_reduction(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    if not any(token in compact for token in ("1줄", "한줄", "1라인", "한라인", "oneline")):
        return False
    return any(token in compact for token in ("줄여", "줄이", "덜", "감소", "차지", "맞춰", "맞추"))


def _looks_like_selected_text_content_addition(instruction: str) -> bool:
    compact = _compact_instruction(instruction)
    if not compact:
        return False
    action_tokens = ("추가", "보강", "넣어", "넣고", "포함", "덧붙", "작성")
    target_tokens = ("내용", "문단", "선택", "여기", "부분", "텍스트", "paragraph")
    return any(token in compact for token in action_tokens) and (
        any(token in compact for token in target_tokens)
        or "append" in compact
        or "add" in compact
    )


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    return config.role_profile(role) if config is not None else None


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(
            f"{api_key_env}가 설정되어 있지 않아 채팅 도구를 선택할 수 없어요."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "OpenAI SDK가 설치되어 있지 않아 채팅 도구를 선택할 수 없어요."
        ) from exc
    return OpenAI(
        api_key=api_key,
        base_url=base_url or None,
        timeout=getattr(profile, "timeout_seconds", None),
        max_retries=1,
    )


def _raise_if_response_incomplete(response: Any, *, label: str) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise ValueError(
            f"{label}이 길이 제한으로 중단됐어요. 요청을 더 짧게 입력해 다시 시도해 주세요."
        )
    raise ValueError(f"{label}이 완료되지 않았어요. 모델 설정을 확인한 뒤 다시 시도해 주세요.")


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _effective_max_output_tokens(
    explicit_max_output_tokens: int | None,
    env_name: str,
    default: int,
) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    raw_value = (_load_env_value(env_name) or "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return value if value > 0 else None


def _load_env_value(name: str) -> str | None:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else None
