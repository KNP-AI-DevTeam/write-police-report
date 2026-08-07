"""Provider-backed explanation generation for general report annotations."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.llm_provider import LLMProvider, StructuredOutputLengthError
from hwp_fit_mcp.generation.style_prompts import public_document_style_rules
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.templates.identity import GENERAL_REPORT_TEMPLATE_ID, is_template_id

DEFAULT_EXPLANATION_ANNOTATION_MODEL = "gpt-5"
DEFAULT_EXPLANATION_ANNOTATION_MAX_OUTPUT_TOKENS = 500
EXPLANATION_ANNOTATION_MAX_OUTPUT_TOKENS_ENV = (
    "HWP_PRETEXT_EXPLANATION_ANNOTATION_MAX_OUTPUT_TOKENS"
)
_MARKDOWN_TABLE_ROW_PATTERN = re.compile(r"^\s*\|.+\|\s*$", re.MULTILINE)
_LEADING_PREFIX_PATTERN = re.compile(r"^\s*(?:※|[-*•◦]+\s*)")
_TRAILING_SENTENCE_PUNCT_PATTERN = re.compile(r"[.!。．]+$")
_UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN = re.compile(
    r"(?P<connector>(?:으로|로|통해|통하여))\s+"
    r"(?P<item>[^▵·,.;:!?。．]+?)\s+▵"
)


class ExplanationAnnotationError(ValueError):
    """Raised when an explanation annotation cannot be produced safely."""


@dataclass(frozen=True)
class ExplanationAnnotationRequest:
    current_text: str
    instruction: str
    json_path: str
    template_id: str | None = None
    reference_snippets: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExplanationAnnotationResult:
    explanation_text: str
    provider: str
    model: str | None = None
    reason: str | None = None
    warnings: list[str] = field(default_factory=list)


class ExplanationAnnotationProvider(Protocol):
    provider_name: str

    def generate_explanation(
        self,
        request: ExplanationAnnotationRequest,
    ) -> ExplanationAnnotationResult:
        """Return one explanation sentence for the selected upper item."""


class ExplanationAnnotationStructuredOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    explanation_text: str = Field(
        description="One supplemental explanation sentence without template prefixes."
    )

    @field_validator("explanation_text")
    @classmethod
    def _normalize_explanation_text(cls, value: str) -> str:
        normalized = _normalize_explanation_text(value)
        if not normalized:
            raise ValueError("explanation_text must not be empty.")
        if "```" in normalized or _MARKDOWN_TABLE_ROW_PATTERN.search(normalized):
            raise ValueError("explanation_text must not contain markdown.")
        return normalized


class OpenAIExplanationAnnotationProvider:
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

    def generate_explanation(
        self,
        request: ExplanationAnnotationRequest,
    ) -> ExplanationAnnotationResult:
        _validate_explanation_request(request)
        role_profile = _configured_role_profile("explanation_annotation")
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_EXPLANATION_ANNOTATION_MODEL")
            or _load_env_value("OPENAI_EDIT_REWRITE_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_EXPLANATION_ANNOTATION_MODEL
        )
        client = self.client if self.client is not None else _build_openai_client(role_profile)
        responses = getattr(client, "responses", None)
        if responses is None:
            raise ExplanationAnnotationError("OpenAI client must expose a responses API.")

        input_items = [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": _user_prompt(request)},
        ]
        max_output_tokens = _effective_max_output_tokens(self.max_output_tokens)
        try:
            if self.client is None and _should_use_chat_structured_provider(role_profile):
                parsed = _generate_structured_chat_explanation(
                    role_profile=role_profile,
                    model=resolved_model,
                    input_items=input_items,
                    timeout_seconds=self.timeout_seconds,
                    max_tokens=max_output_tokens,
                )
            elif hasattr(responses, "parse"):
                request_kwargs: dict[str, Any] = {
                    "model": resolved_model,
                    "input": input_items,
                    "text_format": ExplanationAnnotationStructuredOutput,
                    "store": False,
                    "timeout": self.timeout_seconds,
                }
                if max_output_tokens is not None:
                    request_kwargs["max_output_tokens"] = max_output_tokens
                response = responses.parse(**request_kwargs)
                parsed = _parse_structured_response(response)
            else:
                request_kwargs = {
                    "model": resolved_model,
                    "input": input_items,
                    "text": {
                        "format": {
                            "type": "json_schema",
                            "name": "explanation_annotation",
                            "strict": True,
                            "schema": ExplanationAnnotationStructuredOutput.model_json_schema(),
                        }
                    },
                    "store": False,
                    "timeout": self.timeout_seconds,
                }
                if max_output_tokens is not None:
                    request_kwargs["max_output_tokens"] = max_output_tokens
                response = responses.create(**request_kwargs)
                parsed = _parse_structured_response(response)
        except ValidationError as exc:
            _raise_if_structured_parse_stopped_early(exc)
            raise
        except StructuredOutputLengthError as exc:
            raise ExplanationAnnotationError(
                "AI 설명이 길이 제한으로 중단됐어요. "
                "선택 범위나 요청 내용을 줄여 다시 시도해 주세요."
            ) from exc
        except Exception as exc:
            if _is_timeout_error(exc):
                raise ExplanationAnnotationError(
                    "AI 설명 생성 시간이 길어 중단했어요. "
                    "선택 범위나 요청 내용을 줄여 다시 시도해 주세요."
                ) from exc
            raise
        return ExplanationAnnotationResult(
            explanation_text=parsed.explanation_text,
            provider=self.provider_name,
            model=resolved_model,
            reason=None,
            warnings=[],
        )


class LocalLLMExplanationAnnotationProvider:
    provider_name = "local_llm"

    def generate_explanation(
        self,
        request: ExplanationAnnotationRequest,
    ) -> ExplanationAnnotationResult:
        _validate_explanation_request(request)
        raise OptionalDependencyError(
            "로컬 LLM 설명 추가 기능은 아직 연결되지 않았어요. "
            "OPENAI_API_KEY나 편집 설정을 확인해 주세요."
        )


def get_explanation_annotation_provider(
    provider_name: str | None = None,
) -> ExplanationAnnotationProvider:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_EXPLANATION_ANNOTATION_PROVIDER")
        or _load_env_value("HWP_PRETEXT_EDIT_REWRITE_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIExplanationAnnotationProvider()
    if resolved in {"local", "local_llm"}:
        return LocalLLMExplanationAnnotationProvider()
    raise OptionalDependencyError(f"지원하지 않는 설명 추가 방식이에요: {resolved}")


def _validate_explanation_request(request: ExplanationAnnotationRequest) -> None:
    if not is_template_id(request.template_id, GENERAL_REPORT_TEMPLATE_ID):
        raise ExplanationAnnotationError("설명 추가는 일반보고 문서에서만 사용할 수 있어요.")
    if not request.current_text.strip():
        raise ExplanationAnnotationError("선택한 문단이 비어 있어요.")
    if not request.instruction.strip():
        raise ExplanationAnnotationError("설명 추가 요청을 입력해 주세요.")


def _system_prompt() -> str:
    return (
        "당신은 한국어 일반보고 문서 편집자입니다. 선택된 문단 본문은 바꾸지 않고, "
        "바로 아래 '※' 설명 줄에 들어갈 보충 설명 어구 1개만 작성합니다.\n\n"
        f"{public_document_style_rules()}\n\n"
        "explanation_text에는 설명 문구만 넣으세요. 문장 끝 마침표나 온점을 붙이지 말고, "
        "가능하면 '단축', '완화', '강화', '구축' 같은 보고서식 명사형 어구로 끝내세요. "
        "'※', bullet 기호, markdown, 따옴표, 괄호형 처리 메모를 붙이지 마세요. "
        "원문이나 참고 자료에 없는 수치, 기관명, 일자, 고유명사는 새로 만들지 마세요."
    )


def _user_prompt(request: ExplanationAnnotationRequest) -> str:
    payload = {
        "json_path": request.json_path,
        "template_id": request.template_id,
        "current_text": request.current_text,
        "instruction": request.instruction,
        "reference_snippets": request.reference_snippets,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _normalize_explanation_text(value: str) -> str:
    normalized = " ".join(value.strip().strip("\"'“”‘’").split())
    while True:
        updated = _LEADING_PREFIX_PATTERN.sub("", normalized).strip()
        if updated == normalized:
            break
        normalized = updated
    normalized = _normalize_unmarked_first_triangle_item(normalized)
    normalized = _TRAILING_SENTENCE_PUNCT_PATTERN.sub("", normalized).strip()
    return normalized


def _normalize_unmarked_first_triangle_item(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        item = " ".join(match.group("item").split())
        return f"{match.group('connector')} ▵{item} ▵"

    return _UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN.sub(replace, value)


def _parse_structured_response(response: Any) -> ExplanationAnnotationStructuredOutput:
    _raise_if_response_incomplete(response)
    parsed = getattr(response, "output_parsed", None)
    if parsed is not None:
        if isinstance(parsed, ExplanationAnnotationStructuredOutput):
            return parsed
        return ExplanationAnnotationStructuredOutput.model_validate(parsed)

    output_text = getattr(response, "output_text", None)
    if output_text is None:
        output_text = _extract_output_text(response)
    if not output_text:
        raise ExplanationAnnotationError("설명 추가 응답에 구조화된 텍스트가 없어요.")
    try:
        payload = json.loads(output_text)
    except json.JSONDecodeError as exc:
        raise ExplanationAnnotationError("설명 추가 응답이 올바른 JSON이 아니에요.") from exc
    return ExplanationAnnotationStructuredOutput.model_validate(payload)


def _raise_if_response_incomplete(response: Any) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise ExplanationAnnotationError(
            "AI 설명이 길이 제한으로 중단됐어요. "
            "선택 범위나 요청 내용을 줄여 다시 시도해 주세요."
        )
    raise ExplanationAnnotationError(
        "AI 설명 생성이 완료되지 않았어요. 모델 설정을 확인한 뒤 다시 시도해 주세요."
    )


def _raise_if_structured_parse_stopped_early(exc: ValidationError) -> None:
    message = str(exc).lower()
    if "invalid json" not in message:
        return
    if "eof while parsing" not in message and "unterminated string" not in message:
        return
    raise ExplanationAnnotationError(
        "AI 설명이 완성되기 전에 중단됐어요. "
        "선택 범위나 요청 내용을 줄여 다시 시도해 주세요."
    ) from exc


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _effective_max_output_tokens(explicit_max_output_tokens: int | None) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    return _env_positive_int(
        EXPLANATION_ANNOTATION_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_EXPLANATION_ANNOTATION_MAX_OUTPUT_TOKENS,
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


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    return config.role_profile(role) if config is not None else None


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(
            f"{api_key_env}가 설정되어 있지 않아 설명 추가를 실행할 수 없어요."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "OpenAI SDK가 설치되어 있지 않아 설명 추가를 실행할 수 없어요."
        ) from exc
    return OpenAI(
        api_key=api_key,
        base_url=base_url or None,
        timeout=getattr(profile, "timeout_seconds", None),
        max_retries=1,
    )


def _should_use_chat_structured_provider(profile: Any | None) -> bool:
    if profile is None:
        return False
    provider = str(getattr(profile, "provider", "") or "").strip().lower()
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    return bool(base_url) and provider in {"openai-compatible", "vllm"}


def _generate_structured_chat_explanation(
    *,
    role_profile: Any,
    model: str,
    input_items: list[dict[str, str]],
    timeout_seconds: float | None,
    max_tokens: int | None,
) -> ExplanationAnnotationStructuredOutput:
    provider = LLMProvider(
        SimpleNamespace(
            profile_id=str(getattr(role_profile, "profile_id", "") or "explanation_annotation"),
            label=str(getattr(role_profile, "label", "") or "explanation_annotation"),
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
    return provider.generate_structured(
        input_items,
        response_schema=ExplanationAnnotationStructuredOutput,
        temperature=0.2,
        max_tokens=max_tokens,
    )


def _load_env_value(key: str) -> str | None:
    env_value = os.environ.get(key)
    if env_value:
        return env_value
    env_path = _find_env_file()
    if env_path is None:
        return None
    return _read_env_file(env_path).get(key)


def _find_env_file() -> Path | None:
    for directory in [Path.cwd(), *Path.cwd().parents]:
        env_path = directory / ".env"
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
