"""Provider-backed whole-document payload rewrite for chat editing."""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hwp_fit_mcp.editor import parse_markdown_table
from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.llm_provider import LLMProvider, StructuredOutputLengthError
from hwp_fit_mcp.generation.style_prompts import (
    press_release_rewrite_style_rules,
    public_document_style_rules,
    speech_material_style_rules,
)
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.template_engine.general_report_markdown import (
    parse_general_report_markdown_payload,
)
from hwp_fit_mcp.template_engine.markdown_utils import extract_markdown_document
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    is_template_id,
)

DEFAULT_DOCUMENT_REWRITE_MODEL = "gpt-5"
DEFAULT_DOCUMENT_REWRITE_MAX_OUTPUT_TOKENS = 8000
DOCUMENT_REWRITE_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_DOCUMENT_REWRITE_MAX_OUTPUT_TOKENS"
MARKDOWN_PROJECTION_VERSION = "payload_markdown_v1"
ADD_GENERAL_REPORT_APPENDIX_TOOL = "add_general_report_appendix"
UPSERT_GENERAL_REPORT_BODY_TOOL = "upsert_general_report_body_content"
_MARKDOWN_TITLE_PATTERN = re.compile(r"^\*\*(?P<title>.+?)\*\*$")
_MARKDOWN_HEADING_PATTERN = re.compile(r"^#{1,6}\s+(?P<title>.+?)\s*$")
_SECTION_MARKER_PATTERN = re.compile(r"^(?:□\s*|#{1,6}\s+)(?P<label>.+?)\s*$")
_ROLE_TAG_SUFFIX_PATTERN = re.compile(r"\s+\[[^\]]+\]\s*$")


class DocumentRewriteError(ValueError):
    """Raised when a whole-document rewrite cannot be produced safely."""


@dataclass(frozen=True)
class DocumentToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class DocumentRewriteRequest:
    current_payload: dict[str, Any]
    content_schema: dict[str, Any]
    instruction: str
    template_id: str | None = None
    reference_snippets: list[str] = field(default_factory=list)
    cancel_checker: Callable[[], bool] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DocumentRewriteResult:
    provider: str
    replacement_payload: dict[str, Any] | None = None
    model: str | None = None
    reason: str | None = None
    change_summary: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tool_calls: list[DocumentToolCall] = field(default_factory=list)


@dataclass(frozen=True)
class _ParagraphMarkdownBlock:
    label: str
    text: str


class DocumentRewriteProvider(Protocol):
    provider_name: str

    def rewrite_document(self, request: DocumentRewriteRequest) -> DocumentRewriteResult:
        """Return a complete replacement payload for the current document."""


def payload_to_markdown(payload: dict[str, Any], template_id: str | None = None) -> str:
    """Return the stable markdown projection used for whole-document chat rewrites."""

    return _current_payload_as_markdown(payload, template_id)


class DocumentRewriteStructuredOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replacement_payload: dict[str, Any] | None = Field(
        default=None,
        description="The complete replacement payload for the template."
    )
    tool_calls: list[DocumentToolCallOutput] = Field(default_factory=list, max_length=2)
    reason: str = Field(default="", description="Short explanation of the rewrite decision.")
    change_summary: list[str] = Field(default_factory=list, max_length=5)
    warnings: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("replacement_payload")
    @classmethod
    def _payload_must_not_be_empty(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and not value:
            raise ValueError("replacement_payload must not be empty.")
        return value

    @field_validator("tool_calls")
    @classmethod
    def _tool_calls_must_be_supported(
        cls,
        value: list[DocumentToolCallOutput],
    ) -> list[DocumentToolCallOutput]:
        for tool_call in value:
            if tool_call.name not in {
                ADD_GENERAL_REPORT_APPENDIX_TOOL,
                UPSERT_GENERAL_REPORT_BODY_TOOL,
            }:
                raise ValueError(f"Unsupported document edit tool: {tool_call.name}")
        return value


class DocumentToolCallOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Literal["add_general_report_appendix", "upsert_general_report_body_content"]
    arguments: GeneralReportToolArguments


class GeneralReportToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    appendices: list[GeneralReportAppendixOutput] = Field(default_factory=list)
    body_updates: GeneralReportBodyUpdatesOutput | None = None
    content_update: GeneralReportBodyContentUpdateOutput | None = None
    reason: str = ""
    warnings: list[str] = Field(default_factory=list, max_length=3)


class GeneralReportBodyContentUpdateOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "append_headlines",
        "replace_headlines",
        "update_metadata_only",
    ] = "append_headlines"
    보고서_제목: str = ""
    부서명: str = ""
    작성일자: str = ""
    헤드라인목록: list[GeneralReportHeadlineOutput] = Field(default_factory=list)


class GeneralReportBodyUpdatesOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    보고서_제목: str = ""
    본문: list[GeneralReportBodySectionOutput] = Field(default_factory=list)
    헤드라인목록: list[GeneralReportHeadlineOutput] = Field(default_factory=list)


class GeneralReportBodySectionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    헤드라인목록: list[GeneralReportHeadlineOutput] = Field(default_factory=list)


class GeneralReportAppendixOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    붙임명: str
    헤드라인목록: list[GeneralReportHeadlineOutput] = Field(default_factory=list)


class GeneralReportHeadlineOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    헤드라인: str
    상위항목목록: list[GeneralReportUpperItemOutput] = Field(default_factory=list)


class GeneralReportUpperItemOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    상위항목: str = ""
    하위항목목록: list[GeneralReportLowerItemOutput] = Field(default_factory=list)
    상위_부가설명: list[str] = Field(default_factory=list)
    상위_각주: list[str] = Field(default_factory=list)
    tables: list[GeneralReportTableOutput] = Field(default_factory=list)


class GeneralReportLowerItemOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    하위항목: str = ""
    하위_부가설명: list[str] = Field(default_factory=list)
    하위_각주: list[str] = Field(default_factory=list)
    tables: list[GeneralReportTableOutput] = Field(default_factory=list)


class GeneralReportTableOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table_id: str
    rows: list[list[str]] = Field(default_factory=list)
    cell_aligns: list[list[Literal["left", "center", "right"] | None]] | None = None
    header_row_count: int = 1
    header_col_count: int = 0
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    style_transform: Literal["none", "transpose"] = "none"
    treat_as_char: bool = True


class OpenAIDocumentRewriteProvider:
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

    def rewrite_document(self, request: DocumentRewriteRequest) -> DocumentRewriteResult:
        _validate_document_rewrite_request(request)
        role_profile = _configured_role_profile("document_rewrite")
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_DOCUMENT_REWRITE_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_DOCUMENT_REWRITE_MODEL
        )
        max_output_tokens = _effective_max_output_tokens(self.max_output_tokens)
        try:
            markdown = _generate_markdown_document_rewrite(
                role_profile=role_profile,
                model=resolved_model,
                request=request,
                client=self.client,
                timeout_seconds=self.timeout_seconds,
                max_tokens=max_output_tokens,
                cancel_checker=request.cancel_checker,
            )
            return _markdown_rewrite_result(
                markdown,
                request=request,
                provider_name=self.provider_name,
                model=resolved_model,
            )
        except StructuredOutputLengthError as exc:
            raise DocumentRewriteError(
                "AI 문서 수정안이 길이 제한으로 중단됐어요. "
                "수정 범위나 요청 내용을 줄여 다시 시도해 주세요."
            ) from exc
        except Exception as exc:
            if _is_timeout_error(exc):
                raise DocumentRewriteError(
                    "AI 문서 수정 시간이 길어 중단했어요. "
                    "수정 범위나 요청 내용을 줄여 다시 시도해 주세요."
                ) from exc
            raise


class LocalLLMDocumentRewriteProvider:
    provider_name = "local_llm"

    def rewrite_document(self, request: DocumentRewriteRequest) -> DocumentRewriteResult:
        _validate_document_rewrite_request(request)
        raise OptionalDependencyError(
            "로컬 LLM 문서 전체 편집 provider는 아직 연결되지 않았어요. "
            "OPENAI_API_KEY를 설정하거나 provider 설정을 확인해 주세요."
        )


def get_document_rewrite_provider(
    provider_name: str | None = None,
) -> DocumentRewriteProvider:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_DOCUMENT_REWRITE_PROVIDER")
        or _load_env_value("HWP_PRETEXT_EDIT_REWRITE_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIDocumentRewriteProvider()
    if resolved in {"local", "local_llm"}:
        return LocalLLMDocumentRewriteProvider()
    raise OptionalDependencyError(f"지원하지 않는 문서 전체 rewrite provider입니다: {resolved}")


def _validate_document_rewrite_request(request: DocumentRewriteRequest) -> None:
    if not request.instruction.strip():
        raise DocumentRewriteError("수정 요청을 입력해 주세요.")
    if not request.current_payload:
        raise DocumentRewriteError("현재 문서 입력값이 비어 있어요.")


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    return config.role_profile(role) if config is not None else None


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(
            f"{api_key_env}가 설정되어 있지 않아 문서 전체 편집을 실행할 수 없어요."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "OpenAI SDK가 설치되어 있지 않아 문서 전체 편집을 실행할 수 없어요."
        ) from exc
    return OpenAI(
        api_key=api_key,
        base_url=base_url or None,
        timeout=getattr(profile, "timeout_seconds", None),
        max_retries=1,
    )


def _should_use_chat_text_provider(profile: Any | None) -> bool:
    if profile is None:
        return False
    provider = str(getattr(profile, "provider", "") or "").strip().lower()
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    return bool(base_url) and provider in {"openai-compatible", "vllm"}


def _is_table_spec_schema(schema: dict[str, Any]) -> bool:
    if not isinstance(schema, dict):
        return False
    title = str(schema.get("title") or "").strip()
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return False
    return title == "TableSpec" and {"table_id", "rows"}.issubset(properties)


def _generate_markdown_document_rewrite(
    *,
    role_profile: Any | None,
    model: str,
    request: DocumentRewriteRequest,
    client: Any | None,
    timeout_seconds: float | None,
    max_tokens: int | None,
    cancel_checker: Callable[[], bool] | None = None,
) -> str:
    input_items = [
        {"role": "system", "content": _markdown_system_prompt(request)},
        {"role": "user", "content": _markdown_user_prompt(request)},
    ]
    if client is None and _should_use_chat_text_provider(role_profile):
        provider = LLMProvider(
            SimpleNamespace(
                profile_id=str(getattr(role_profile, "profile_id", "") or "document_rewrite"),
                label=str(getattr(role_profile, "label", "") or "document_rewrite"),
                provider=str(getattr(role_profile, "provider", "") or "openai-compatible"),
                model=model,
                base_url=str(getattr(role_profile, "base_url", "") or ""),
                timeout_seconds=(
                    timeout_seconds
                    if timeout_seconds is not None
                    else getattr(role_profile, "timeout_seconds", None)
                ),
                api_key_env=str(getattr(role_profile, "api_key_env", "") or "OPENAI_API_KEY"),
            )
        )
        request_kwargs: dict[str, Any] = {
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
        if cancel_checker is not None:
            request_kwargs["cancel_checker"] = cancel_checker
        return provider.generate_text(input_items, **request_kwargs)

    resolved_client = client if client is not None else _build_openai_client(role_profile)
    responses = getattr(resolved_client, "responses", None)
    if responses is None or not hasattr(responses, "create"):
        raise DocumentRewriteError("OpenAI client must expose a responses API.")
    request_kwargs: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "store": False,
        "timeout": timeout_seconds,
    }
    if max_tokens is not None:
        request_kwargs["max_output_tokens"] = max_tokens
    response = responses.create(**request_kwargs)
    _raise_if_response_incomplete(response)
    output_text = getattr(response, "output_text", None)
    if output_text is None:
        output_text = _extract_output_text(response)
    if not output_text:
        raise DocumentRewriteError("문서 전체 편집 응답에 Markdown 본문이 없어요.")
    return str(output_text)


def _markdown_rewrite_result(
    markdown: str,
    *,
    request: DocumentRewriteRequest,
    provider_name: str,
    model: str,
) -> DocumentRewriteResult:
    if _is_table_spec_schema(request.content_schema):
        payload = _table_spec_markdown_rewrite_payload(markdown, request=request)
        return DocumentRewriteResult(
            replacement_payload=payload,
            provider=provider_name,
            model=model,
            reason="Markdown table rewrite",
            warnings=[],
        )
    if _is_general_report_template(request.template_id):
        payload, warnings = parse_general_report_markdown_payload(
            markdown,
            scalar_overrides=_general_report_scalar_overrides(request.current_payload),
            max_table_body_rows=6,
        )
        _validate_markdown_rewrite_payload(payload, template_label="일반보고")
        payload = _preserve_general_report_metadata(request.current_payload, payload)
        return DocumentRewriteResult(
            replacement_payload=payload,
            provider=provider_name,
            model=model,
            reason="Markdown rewrite",
            warnings=warnings[:3],
        )
    if _is_press_release_template(request.template_id):
        from hwp_fit_mcp.generation.press_release import (
            press_release_markdown_to_template_payload,
        )

        payload, warnings = press_release_markdown_to_template_payload(
            markdown,
            base_payload=request.current_payload,
            source_title=str(request.current_payload.get("제목") or ""),
            category_major=_press_release_category_from_payload(request.current_payload),
            table_generation_requested=True,
        )
        _validate_markdown_rewrite_payload(payload, template_label="보도자료")
        return DocumentRewriteResult(
            replacement_payload=payload,
            provider=provider_name,
            model=model,
            reason="Markdown rewrite",
            warnings=warnings[:3],
        )
    payload, warnings = _parse_paragraph_markdown_payload(
        markdown,
        base_payload=request.current_payload,
        template_id=request.template_id,
    )
    template_label = "말씀자료" if _is_speech_material_template(request.template_id) else "문서"
    _validate_markdown_rewrite_payload(payload, template_label=template_label)
    return DocumentRewriteResult(
        replacement_payload=payload,
        provider=provider_name,
        model=model,
        reason="Markdown rewrite",
        warnings=warnings[:3],
    )


def _table_spec_markdown_rewrite_payload(
    markdown: str,
    *,
    request: DocumentRewriteRequest,
) -> dict[str, Any]:
    table_markdown = _extract_first_markdown_table(markdown)
    if not table_markdown:
        raise DocumentRewriteError("Markdown 수정안에서 표를 찾지 못했어요.")
    current = request.current_payload
    table_id = str(current.get("table_id") or "selected_text_table").strip()
    header_row_count = _coerce_nonnegative_int(current.get("header_row_count"), default=1)
    width_policy = str(current.get("width_policy") or "measured_text_width")
    if width_policy not in {"measured_text_width", "equal_split"}:
        width_policy = "measured_text_width"
    table_spec = parse_markdown_table(
        table_markdown,
        table_id=table_id,
        header_row_count=header_row_count,
        width_policy=width_policy,
        treat_as_char=bool(current.get("treat_as_char", True)),
        repair=True,
    )
    payload = table_spec.model_dump(mode="json")
    payload["header_col_count"] = _coerce_nonnegative_int(
        current.get("header_col_count"),
        default=payload.get("header_col_count", 0),
    )
    style_transform = str(
        current.get("style_transform") or payload.get("style_transform") or "none"
    )
    if style_transform in {"none", "transpose"}:
        payload["style_transform"] = style_transform
    return payload


def _extract_first_markdown_table(markdown: str) -> str:
    normalized_markdown = extract_markdown_document(markdown).lstrip("\ufeff")
    lines = normalized_markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for start_index, line in enumerate(lines):
        if not _looks_like_markdown_table_row(line):
            continue
        table_lines: list[str] = []
        for candidate in lines[start_index:]:
            if not _looks_like_markdown_table_row(candidate):
                break
            table_lines.append(candidate.strip())
        if len(table_lines) >= 2:
            return "\n".join(table_lines)
    return ""


def _looks_like_markdown_table_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2


def _coerce_nonnegative_int(value: Any, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _markdown_system_prompt(request: DocumentRewriteRequest | str | None = None) -> str:
    if isinstance(request, DocumentRewriteRequest):
        if _is_table_spec_schema(request.content_schema):
            return (
                "당신은 선택된 텍스트를 표로 정리하는 한국어 문서 편집자입니다. "
                "선택 텍스트와 참고 자료에서 확인되는 사실만 사용해 Markdown 파이프 표 하나로 "
                "작성합니다.\n\n"
                "출력은 JSON이 아니라 Markdown입니다. 응답 전체는 하나의 `md` fenced code "
                "block 안에만 작성하고, 코드블록 밖 설명은 쓰지 마세요. 첫 번째 행은 표 "
                "머리글, 두 번째 행은 Markdown 구분선이어야 합니다. table_id, rows, "
                "header_row_count 같은 JSON 필드명은 출력하지 마세요. 원문에 없는 사실, "
                "수치, 기관명, 일정, 인용을 만들지 마세요."
            )
        template_id = request.template_id
    else:
        template_id = request
    if _is_press_release_template(template_id):
        return (
            "당신은 경찰청 보도자료 전문 에디터입니다. 현재 문서를 사용자 요청에 맞게 "
            "대외 배포용 보도자료 Markdown으로 다시 작성합니다.\n\n"
            f"{press_release_rewrite_style_rules()}\n\n"
            "출력은 JSON이 아니라 파서 친화적 Markdown입니다. 응답 전체는 하나의 "
            "`md` fenced code block 안에만 작성하고, 코드블록 밖 설명은 쓰지 마세요. "
            "첫 번째 non-empty 줄은 반드시 `**제목**` 형식입니다. 본문 문단은 "
            "`□ 도입 [lead]`, `□ 본문 [body]`, `□ 향후 계획 [plan]`, "
            "`□ 기관 입장 [statement]`처럼 `□` 섹션으로 나누세요. "
            "표가 필요하거나 현재 문서의 표를 유지해야 하면 JSON 배열이 아니라 "
            "Markdown 파이프 표로만 작성하세요. 표는 직전 `□` 문단 아래에 두고, "
            "모든 행의 열 수를 맞추세요. 원문에 없는 사실, 수치, 기관명, 일정, "
            "인용을 만들지 마세요."
        )
    if _is_speech_material_template(template_id):
        return (
            "당신은 경찰 지휘부 말씀자료 전문 에디터입니다. 현재 문서를 사용자 요청에 맞게 "
            "연설 원고 Markdown으로 다시 작성합니다.\n\n"
            f"{speech_material_style_rules()}\n\n"
            "출력은 JSON이 아니라 파서 친화적 Markdown입니다. 응답 전체는 하나의 "
            "`md` fenced code block 안에만 작성하고, 코드블록 밖 설명은 쓰지 마세요. "
            "첫 번째 non-empty 줄은 반드시 `**제목**` 형식입니다. 본문은 자연스러운 "
            "말씀자료 문단으로 작성하되, 필요하면 `□ 인사`, `□ 주요 내용`, `□ 마무리`처럼 "
            "`□` 섹션으로 나눌 수 있습니다. 표가 필요하거나 현재 문서의 표를 유지해야 하면 "
            "JSON 배열이 아니라 Markdown 파이프 표로만 작성하세요. 모든 행의 열 수를 맞추고, "
            "원문에 없는 사실, 수치, 기관명, 일정, 인용을 만들지 마세요."
        )
    if not _is_general_report_template(template_id):
        return (
            "당신은 한국어 HWPX 템플릿 문서 편집자입니다. 현재 문서를 사용자 요청에 맞게 "
            "Markdown으로 다시 작성합니다.\n\n"
            f"{public_document_style_rules()}\n\n"
            "출력은 JSON이 아니라 파서 친화적 Markdown입니다. 응답 전체는 하나의 "
            "`md` fenced code block 안에만 작성하고, 코드블록 밖 설명은 쓰지 마세요. "
            "첫 번째 non-empty 줄은 반드시 `**제목**` 형식입니다. 본문은 `□` 섹션과 "
            "일반 문단으로 구성하세요. 표가 필요하거나 현재 문서의 표를 유지해야 하면 "
            "JSON 배열이 아니라 Markdown 파이프 표로만 작성하세요. 모든 행의 열 수를 맞추고, "
            "HWPX XML, JSON payload, schema key 설명을 출력하지 마세요. 원문에 없는 사실, "
            "수치, 기관명, 일정, 인용을 만들지 마세요."
        )
    return (
        "당신은 한국어 HWPX 일반보고 문서 편집자입니다. 현재 문서를 사용자 요청에 "
        "맞게 일반보고 Markdown으로 다시 작성합니다.\n\n"
        f"{public_document_style_rules()}\n\n"
        "출력은 JSON이 아니라 파서 친화적 Markdown입니다. 응답 전체는 하나의 "
        "`md` fenced code block 안에만 작성하고, 코드블록 밖 설명은 쓰지 마세요. "
        "첫 번째 non-empty 줄은 반드시 `**제목**` 형식입니다. 각 개요는 `□`, "
        "상위 항목은 `◦`, 하위 항목은 `-`, 세부 목록은 `▸`, 부가설명은 `※`, "
        "각주는 `* `로 시작하세요. 붙임은 `붙임` 줄 다음에 `<붙임 1: 제목>` "
        "형식으로 작성할 수 있습니다. 표가 필요하거나 현재 문서의 표를 유지해야 하면 "
        "JSON 배열이 아니라 Markdown 파이프 표로만 작성하세요. 표는 직전 `◦` 또는 "
        "`-` 항목 아래에 두고, 모든 행의 열 수를 맞추세요. HWPX XML, JSON payload, "
        "schema key 설명을 출력하지 마세요."
    )


def _markdown_user_prompt(request: DocumentRewriteRequest) -> str:
    if _is_table_spec_schema(request.content_schema):
        parts = [
            f"## 수정 요청\n{request.instruction.strip()}",
            f"## 템플릿\n{request.template_id or '미지정'}",
            "## 선택 텍스트",
            _fenced_markdown_text(str(request.current_payload.get("selected_text") or "")),
        ]
        table_title = str(request.current_payload.get("table_title") or "").strip()
        if table_title:
            parts.extend(["## 표 제목", table_title])
        if request.reference_snippets:
            references = "\n\n".join(
                f"{index}. {_fenced_markdown_text(snippet)}"
                for index, snippet in enumerate(request.reference_snippets, start=1)
            )
            parts.extend(["## 참고 자료", references])
        return "\n\n".join(parts)
    payload = {
        "instruction": request.instruction,
        "template_id": request.template_id,
        "current_document_markdown": _current_payload_as_markdown(
            request.current_payload,
            request.template_id,
        ),
        "reference_snippets": request.reference_snippets,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _fenced_markdown_text(value: str) -> str:
    text = str(value or "").strip()
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}text\n{text}\n{fence}"


def _current_payload_as_markdown(payload: dict[str, Any], template_id: str | None) -> str:
    if _is_press_release_template(template_id):
        return _press_release_payload_to_markdown(payload)
    if _is_general_report_template(template_id):
        return _general_report_payload_to_markdown(payload)
    return _paragraph_payload_to_markdown(payload, template_id)


def _is_press_release_template(template_id: str | None) -> bool:
    return is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID)


def _is_general_report_template(template_id: str | None) -> bool:
    return is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID)


def _is_speech_material_template(template_id: str | None) -> bool:
    return is_template_id(template_id, SPEECH_MATERIAL_TEMPLATE_ID)


def _general_report_scalar_overrides(payload: dict[str, Any]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for key in ("보고서_제목", "부서명", "작성일자"):
        value = str(payload.get(key) or "").strip()
        if value:
            overrides[key] = value
    return overrides


def _preserve_general_report_metadata(
    current_payload: dict[str, Any],
    parsed_payload: dict[str, Any],
) -> dict[str, Any]:
    preserved = {
        key: value
        for key, value in current_payload.items()
        if key.startswith("_") and key not in parsed_payload
    }
    return {**preserved, **parsed_payload}


def _validate_markdown_rewrite_payload(payload: dict[str, Any], *, template_label: str) -> None:
    if not payload:
        raise DocumentRewriteError(
            f"{template_label} Markdown 수정안에서 문서 내용을 찾지 못했어요."
        )
    if "본문" not in payload and "문단목록" not in payload:
        raise DocumentRewriteError(
            f"{template_label} Markdown 수정안에서 본문 내용을 찾지 못했어요."
        )


def _press_release_category_from_payload(payload: dict[str, Any]) -> str:
    generation = payload.get("_press_release_generation")
    if isinstance(generation, dict):
        classification = generation.get("classification")
        if isinstance(classification, dict):
            category = str(classification.get("category_major") or "").strip()
            if category in {"행사", "수사", "정책", "홍보"}:
                return category
    category = str(payload.get("category_major") or payload.get("분류") or "").strip()
    return category if category in {"행사", "수사", "정책", "홍보"} else "정책"


def _parse_paragraph_markdown_payload(
    markdown: str,
    *,
    base_payload: dict[str, Any],
    template_id: str | None,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    normalized_markdown = extract_markdown_document(markdown).lstrip("\ufeff")
    lines = normalized_markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty_lines = [line for line in lines if line.strip()]
    title = _extract_markdown_title(nonempty_lines)
    content_lines = _drop_markdown_title_line(lines, title=title)
    blocks = _split_paragraph_markdown_blocks(content_lines)
    if not blocks:
        raise DocumentRewriteError("Markdown 수정안에서 문단 내용을 찾지 못했어요.")

    payload = copy.deepcopy(base_payload)
    if title:
        _set_payload_title(payload, title)
    elif not _payload_title(payload):
        warnings.append("문서 제목을 찾지 못했어요. 기존 제목을 유지합니다.")

    paragraph_items = _paragraph_blocks_to_payload_items(
        blocks,
        base_payload=base_payload,
        template_id=template_id,
    )
    payload["문단목록"] = paragraph_items
    if isinstance(base_payload.get("본문"), str):
        payload["본문"] = _paragraph_blocks_to_body_text(blocks, template_id=template_id)
    return payload, warnings


def _extract_markdown_title(nonempty_lines: list[str]) -> str | None:
    if not nonempty_lines:
        return None
    first = nonempty_lines[0].strip()
    explicit = _extract_explicit_markdown_title(first)
    if explicit:
        return explicit
    if _extract_section_label(first) is not None:
        return None
    if _looks_like_structural_or_table_line(first):
        return None
    return _strip_markdown_emphasis(first)


def _extract_explicit_markdown_title(line: str) -> str | None:
    stripped = line.strip()
    bold_match = _MARKDOWN_TITLE_PATTERN.match(stripped)
    if bold_match is not None:
        return _strip_markdown_emphasis(bold_match.group("title"))
    heading_match = _MARKDOWN_HEADING_PATTERN.match(stripped)
    if heading_match is not None:
        return _strip_markdown_emphasis(heading_match.group("title"))
    return None


def _drop_markdown_title_line(lines: list[str], *, title: str | None) -> list[str]:
    if not title:
        return lines
    remaining: list[str] = []
    dropped = False
    for line in lines:
        if not dropped:
            candidate = _extract_explicit_markdown_title(line.strip())
            if candidate is None and line.strip():
                candidate = _strip_markdown_emphasis(line.strip())
            if candidate == title:
                dropped = True
                continue
        remaining.append(line)
    return remaining


def _split_paragraph_markdown_blocks(lines: list[str]) -> list[_ParagraphMarkdownBlock]:
    section_blocks: list[_ParagraphMarkdownBlock] = []
    current_label = ""
    current_lines: list[str] = []
    saw_section = False

    def flush_section() -> None:
        nonlocal current_label, current_lines
        text = _trim_markdown_lines(current_lines)
        if text:
            section_blocks.append(_ParagraphMarkdownBlock(label=current_label, text=text))
        elif current_label:
            section_blocks.append(_ParagraphMarkdownBlock(label=current_label, text=current_label))
        current_label = ""
        current_lines = []

    for line in lines:
        stripped = line.strip()
        label = _extract_section_label(stripped) if stripped else None
        if label is not None:
            flush_section()
            current_label = label
            current_lines = []
            saw_section = True
            continue
        if not saw_section and not stripped and not current_lines:
            continue
        current_lines.append(line.rstrip())
    flush_section()
    if saw_section:
        return section_blocks

    body = _trim_markdown_lines(lines)
    if not body:
        return []
    return [
        _ParagraphMarkdownBlock(label="", text=paragraph)
        for paragraph in re.split(r"\n\s*\n+", body)
        if paragraph.strip()
    ]


def _extract_section_label(line: str) -> str | None:
    match = _SECTION_MARKER_PATTERN.match(line.strip())
    if match is None:
        return None
    label = _ROLE_TAG_SUFFIX_PATTERN.sub("", match.group("label")).strip()
    label = _strip_markdown_emphasis(label)
    return label or None


def _paragraph_blocks_to_payload_items(
    blocks: list[_ParagraphMarkdownBlock],
    *,
    base_payload: dict[str, Any],
    template_id: str | None,
) -> list[dict[str, Any]]:
    exemplar = _paragraph_item_exemplar(base_payload)
    has_label_field = "문단명" in exemplar
    is_speech = _is_speech_material_template(template_id)
    items: list[dict[str, Any]] = []
    for block in blocks:
        item = _empty_paragraph_item_from_exemplar(exemplar)
        content = block.text
        if block.label and not has_label_field and not is_speech:
            content = f"{block.label}\n{content}".strip()
        item["내용"] = content
        if block.label and (has_label_field or not is_speech):
            item["문단명"] = block.label
        items.append(item)
    return items


def _paragraph_item_exemplar(payload: dict[str, Any]) -> dict[str, Any]:
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list):
        for item in paragraphs:
            if isinstance(item, dict):
                return item
    return {}


def _empty_paragraph_item_from_exemplar(exemplar: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {}
    for key, value in exemplar.items():
        if key == "내용":
            continue
        if key == "tables" and isinstance(value, list):
            item[key] = []
            continue
        if isinstance(value, str):
            item[key] = ""
            continue
        item[key] = copy.deepcopy(value)
    return item


def _paragraph_blocks_to_body_text(
    blocks: list[_ParagraphMarkdownBlock],
    *,
    template_id: str | None,
) -> str:
    parts: list[str] = []
    is_speech = _is_speech_material_template(template_id)
    for block in blocks:
        if block.label and not is_speech:
            parts.append(f"{block.label}\n{block.text}".strip())
        else:
            parts.append(block.text)
    return "\n\n".join(part for part in parts if part.strip()).strip()


def _set_payload_title(payload: dict[str, Any], title: str) -> None:
    for key in ("제목", "보고서_제목", "title"):
        if key in payload:
            payload[key] = title
            return
    payload["제목"] = title


def _payload_title(payload: dict[str, Any]) -> str:
    for key in ("제목", "보고서_제목", "title"):
        value = _payload_text(payload.get(key))
        if value:
            return value
    return ""


def _strip_markdown_emphasis(value: str) -> str:
    text = value.strip()
    while len(text) >= 4 and text.startswith("**") and text.endswith("**"):
        text = text[2:-2].strip()
    return text


def _looks_like_structural_or_table_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith(
        ("□", "◦", "∙", "•", "○", "ㅇ", "-", "–", "—", "▸", "▶", "※", "* ", "|")
    )


def _trim_markdown_lines(lines: list[str]) -> str:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end]).strip()


def _paragraph_payload_to_markdown(payload: dict[str, Any], template_id: str | None) -> str:
    title = _payload_title(payload) or (
        "말씀자료" if _is_speech_material_template(template_id) else "문서"
    )
    lines: list[str] = [f"**{title}**", ""]
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list) and paragraphs:
        for index, item in enumerate(paragraphs, start=1):
            if not isinstance(item, dict):
                continue
            label = _payload_text(item.get("문단명"))
            if label:
                lines.append(f"□ {label}")
            text = _payload_text(item.get("내용"))
            if text:
                lines.extend(text.splitlines())
            for table in item.get("tables") or []:
                rows = _table_rows_for_markdown(table)
                if rows:
                    lines.extend(_markdown_table_lines(rows))
            if not label and not text:
                lines.append(f"□ 문단 {index}")
            lines.append("")
        return "\n".join(lines).strip()

    body = _payload_text(payload.get("본문"))
    if body:
        lines.append("□ 본문")
        lines.extend(body.splitlines())
        return "\n".join(lines).strip()

    for key, value in payload.items():
        if key.startswith("_") or key in {"제목", "보고서_제목", "title"}:
            continue
        text = _payload_text(value)
        if not text:
            continue
        lines.append(f"□ {key}")
        lines.extend(text.splitlines())
        lines.append("")
    return "\n".join(lines).strip()


def _general_report_payload_to_markdown(payload: dict[str, Any]) -> str:
    lines: list[str] = [f"**{_payload_text(payload.get('보고서_제목')) or '일반보고'}**", ""]
    for headline in _general_report_headlines(payload):
        heading = _payload_text(headline.get("헤드라인")) or "주요 내용"
        lines.append(f"□ {heading}")
        _append_general_report_upper_items(lines, headline.get("상위항목목록"))
        lines.append("")
    appendices = payload.get("붙임목록")
    if isinstance(appendices, list) and appendices:
        lines.append("붙임")
        for index, appendix in enumerate(appendices, start=1):
            if not isinstance(appendix, dict):
                continue
            title = _payload_text(appendix.get("붙임명")) or f"붙임 {index}"
            lines.append(f"<붙임 {index}: {title}>")
            for headline in appendix.get("헤드라인목록") or []:
                if not isinstance(headline, dict):
                    continue
                heading = _payload_text(headline.get("헤드라인")) or "세부 내용"
                lines.append(f"□ {heading}")
                _append_general_report_upper_items(lines, headline.get("상위항목목록"))
            lines.append("")
    return "\n".join(lines).strip()


def _general_report_headlines(payload: dict[str, Any]) -> list[dict[str, Any]]:
    body = payload.get("본문")
    if isinstance(body, list) and body:
        first_body = body[0]
        if isinstance(first_body, dict):
            headlines = first_body.get("헤드라인목록")
            if isinstance(headlines, list):
                return [item for item in headlines if isinstance(item, dict)]
    headlines = payload.get("헤드라인목록")
    if isinstance(headlines, list):
        return [item for item in headlines if isinstance(item, dict)]
    return []


def _append_general_report_upper_items(lines: list[str], raw_items: Any) -> None:
    if not isinstance(raw_items, list):
        return
    for upper in raw_items:
        if not isinstance(upper, dict):
            continue
        text = _payload_text(upper.get("상위항목"))
        if text:
            lines.append(f"◦ {text}")
        _append_general_report_tables(lines, upper.get("tables"))
        _append_text_list(
            lines,
            upper.get("리스트블록"),
            marker="▸",
            nested_key="리스트항목목록",
            text_key="리스트항목",
        )
        _append_plain_list(lines, upper.get("상위_부가설명"), marker="※")
        _append_plain_list(lines, upper.get("상위_각주"), marker="*")
        lower_items = upper.get("하위항목목록")
        if isinstance(lower_items, list):
            for lower in lower_items:
                if not isinstance(lower, dict):
                    continue
                lower_text = _payload_text(lower.get("하위항목"))
                if lower_text:
                    lines.append(f"- {lower_text}")
                _append_general_report_tables(lines, lower.get("tables"))
                _append_plain_list(lines, lower.get("하위_부가설명"), marker="※")
                _append_plain_list(lines, lower.get("하위_각주"), marker="*")


def _append_text_list(
    lines: list[str],
    value: Any,
    *,
    marker: str,
    nested_key: str,
    text_key: str,
) -> None:
    if not isinstance(value, list):
        return
    for block in value:
        if not isinstance(block, dict):
            continue
        raw_items = block.get(nested_key)
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            text = _payload_text(item.get(text_key))
            if text:
                lines.append(f"{marker} {text}")


def _append_plain_list(lines: list[str], value: Any, *, marker: str) -> None:
    if not isinstance(value, list):
        return
    for item in value:
        text = _payload_text(item)
        if text:
            lines.append(f"{marker} {text}")


def _append_general_report_tables(lines: list[str], value: Any) -> None:
    if not isinstance(value, list):
        return
    for table in value:
        rows = _table_rows_for_markdown(table)
        if rows:
            lines.extend(_markdown_table_lines(rows))


def _press_release_payload_to_markdown(payload: dict[str, Any]) -> str:
    lines: list[str] = [f"**{_payload_text(payload.get('제목')) or '보도자료'}**", ""]
    subtitle = _payload_text(payload.get("부제"))
    if subtitle:
        lines.extend([f"- {subtitle}", ""])
    paragraphs = payload.get("문단목록")
    if isinstance(paragraphs, list) and paragraphs:
        for index, item in enumerate(paragraphs):
            if not isinstance(item, dict):
                continue
            label = _payload_text(item.get("문단명")) or _press_release_default_section_label(index)
            role = _press_release_default_role(index, len(paragraphs))
            lines.append(f"□ {label} [{role}]")
            text = _payload_text(item.get("내용"))
            if text:
                lines.extend(text.splitlines())
            for table in item.get("tables") or []:
                rows = _table_rows_for_markdown(table)
                if rows:
                    lines.extend(_markdown_table_lines(rows))
            lines.append("")
    else:
        body = _payload_text(payload.get("본문"))
        lines.append("□ 본문 [body]")
        if body:
            lines.extend(body.splitlines())
    return "\n".join(lines).strip()


def _press_release_default_section_label(index: int) -> str:
    return ["도입", "본문", "향후 계획", "기관 입장"][min(index, 3)]


def _press_release_default_role(index: int, count: int) -> str:
    if index == 0:
        return "lead"
    if index == count - 1:
        return "statement"
    return "body"


def _table_rows_for_markdown(table: Any) -> list[list[str]]:
    if not isinstance(table, dict):
        return []
    headers = table.get("headers")
    if isinstance(headers, list):
        header_row = [_table_cell_text(cell) for cell in headers]
        body_rows = table.get("rows")
        normalized_body_rows = [
            [_table_cell_text(cell) for cell in row]
            for row in (body_rows if isinstance(body_rows, list) else [])
            if isinstance(row, list)
        ]
        return [header_row, *normalized_body_rows] if header_row else []
    rows = table.get("rows")
    if isinstance(rows, list) and rows:
        normalized_rows = [_string_row(row) for row in rows if isinstance(row, list)]
        return [row for row in normalized_rows if row]
    return []


def _string_row(row: list[Any]) -> list[str]:
    return [_table_cell_text(cell) for cell in row]


def _table_cell_text(cell: Any) -> str:
    if isinstance(cell, dict):
        parts = [_payload_text(cell.get("text"))]
        parts.extend(_payload_text(line) for line in cell.get("lines") or [])
        parts.extend(_payload_text(item) for item in cell.get("bullet_items") or [])
        return "<br>".join(part for part in parts if part)
    return _payload_text(cell)


def _markdown_table_lines(rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    column_count = max(len(row) for row in rows)
    if column_count <= 0:
        return []
    rectangular = [
        [*_escape_markdown_table_row(row), *([""] * (column_count - len(row)))]
        for row in rows
    ]
    header = rectangular[0]
    body = rectangular[1:] or [["" for _ in range(column_count)]]
    return [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in range(column_count)) + " |",
        *["| " + " | ".join(row) + " |" for row in body],
    ]


def _escape_markdown_table_row(row: list[str]) -> list[str]:
    return [cell.replace("|", "\\|").strip() for cell in row]


def _payload_text(value: Any) -> str:
    return str(value or "").strip()


def _raise_if_response_incomplete(response: Any) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise DocumentRewriteError(
            "AI 문서 수정안이 길이 제한으로 중단됐어요. "
            "수정 범위나 요청 내용을 줄여 다시 시도해 주세요."
        )
    raise DocumentRewriteError(
        "AI 문서 수정안 생성이 완료되지 않았어요. 모델 설정을 확인한 뒤 다시 시도해 주세요."
    )


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _effective_max_output_tokens(explicit_max_output_tokens: int | None) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    return _env_positive_int(
        DOCUMENT_REWRITE_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_DOCUMENT_REWRITE_MAX_OUTPUT_TOKENS,
    )


def _env_positive_int(name: str, default: int) -> int | None:
    raw_value = (_load_env_value(name) or "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return value if value > 0 else None


def _is_timeout_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        name = current.__class__.__name__.lower()
        if "timeout" in name or "timedout" in name:
            return True
        current = current.__cause__ or current.__context__
    return False


def _extract_output_text(response: Any) -> str | None:
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        return None
    fragments: list[str] = []
    for item in output:
        content = getattr(item, "content", None)
        if not isinstance(content, list):
            continue
        for part in content:
            text = getattr(part, "text", None)
            if isinstance(text, str):
                fragments.append(text)
    return "".join(fragments) if fragments else None


def _load_env_value(key: str) -> str | None:
    value = os.getenv(key)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None
