"""Provider-backed text rewrite for interactive editing."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.llm_provider import LLMProvider, StructuredOutputLengthError
from hwp_fit_mcp.generation.style_prompts import (
    press_release_rewrite_style_rules,
    public_document_style_rules,
    speech_material_style_rules,
)
from hwp_fit_mcp.model_config import load_model_endpoint_config
from hwp_fit_mcp.template_engine.markdown_utils import extract_markdown_document
from hwp_fit_mcp.templates.identity import (
    PRESS_RELEASE_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    is_template_id,
)

DEFAULT_EDIT_REWRITE_MODEL = "gpt-5"
DEFAULT_EDIT_REWRITE_MAX_OUTPUT_TOKENS = 800
EDIT_REWRITE_MAX_OUTPUT_TOKENS_ENV = "HWP_PRETEXT_EDIT_REWRITE_MAX_OUTPUT_TOKENS"
EDIT_REWRITE_TIMEOUT_SECONDS_ENV = "HWP_PRETEXT_EDIT_REWRITE_TIMEOUT_SECONDS"
_UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN = re.compile(
    r"(?P<connector>(?:으로|로|통해|통하여))\s+"
    r"(?P<item>[^▵·,.;:!?。．]+?)\s+▵"
)


class EditRewriteError(ValueError):
    """Raised when an edit rewrite cannot be produced safely."""


@dataclass(frozen=True)
class EditRewriteRequest:
    current_text: str
    instruction: str
    json_path: str
    template_id: str | None = None
    selected_text: str | None = None
    reference_snippets: list[str] = field(default_factory=list)
    cancel_checker: Callable[[], bool] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class EditRewriteResult:
    replacement_text: str
    provider: str
    model: str | None = None
    reason: str | None = None
    warnings: list[str] = field(default_factory=list)


class EditRewriteProvider(Protocol):
    provider_name: str

    def rewrite(self, request: EditRewriteRequest) -> EditRewriteResult:
        """Return a replacement string for one selected text field."""


class OpenAIEditRewriteProvider:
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

    def rewrite(self, request: EditRewriteRequest) -> EditRewriteResult:
        _validate_rewrite_request(request)
        role_profile = _configured_role_profile("edit_rewrite")
        resolved_model = (
            self.model
            or getattr(role_profile, "model", None)
            or _load_env_value("OPENAI_EDIT_REWRITE_MODEL")
            or _load_env_value("OPENAI_MODEL")
            or DEFAULT_EDIT_REWRITE_MODEL
        )
        client = self.client if self.client is not None else _build_openai_client(role_profile)
        responses = getattr(client, "responses", None)
        if responses is None:
            raise EditRewriteError("OpenAI client must expose a responses API.")

        input_items = [
            {"role": "system", "content": _system_prompt(request.template_id)},
            {"role": "user", "content": _user_prompt(request)},
        ]
        timeout_seconds = _effective_timeout_seconds(self.timeout_seconds, role_profile)
        max_output_tokens = _effective_max_output_tokens(self.max_output_tokens)
        try:
            if self.client is None and _should_use_chat_text_provider(role_profile):
                replacement_text = _generate_markdown_chat_rewrite(
                    role_profile=role_profile,
                    model=resolved_model,
                    input_items=input_items,
                    timeout_seconds=timeout_seconds,
                    max_tokens=max_output_tokens,
                    cancel_checker=request.cancel_checker,
                )
            else:
                if not hasattr(responses, "create"):
                    raise EditRewriteError("OpenAI client must expose a responses API.")
                request_kwargs: dict[str, Any] = {
                    "model": resolved_model,
                    "input": input_items,
                    "store": False,
                    "timeout": timeout_seconds,
                }
                if max_output_tokens is not None:
                    request_kwargs["max_output_tokens"] = max_output_tokens
                response = responses.create(**request_kwargs)
                replacement_text = _parse_markdown_response(response)
        except StructuredOutputLengthError as exc:
            raise EditRewriteError(
                "AI 수정안이 길이 제한으로 중단됐어요. "
                "선택 범위를 줄이거나 요청을 더 짧게 입력해 다시 시도해 주세요."
            ) from exc
        except Exception as exc:
            if _is_timeout_error(exc):
                raise EditRewriteError(
                    "AI 수정안 생성 시간이 길어 중단했어요. "
                    "선택 범위를 줄이거나 요청을 더 짧게 입력해 다시 시도해 주세요."
                ) from exc
            raise
        replacement_text = _normalize_markdown_replacement_text(replacement_text)
        if _uses_public_document_style(request.template_id):
            replacement_text = _normalize_unmarked_first_triangle_item(replacement_text)
        if replacement_text == request.current_text.strip():
            raise EditRewriteError("선택한 텍스트와 동일한 수정안이 생성되었어요.")
        return EditRewriteResult(
            replacement_text=replacement_text,
            provider=self.provider_name,
            model=resolved_model,
            reason=None,
            warnings=[],
        )


class LocalLLMEditRewriteProvider:
    provider_name = "local_llm"

    def rewrite(self, request: EditRewriteRequest) -> EditRewriteResult:
        _validate_rewrite_request(request)
        raise OptionalDependencyError(
            "로컬 LLM 편집 기능은 아직 연결되지 않았어요. "
            "OPENAI_API_KEY나 편집 설정을 확인해 주세요."
        )


def get_edit_rewrite_provider(provider_name: str | None = None) -> EditRewriteProvider:
    resolved = (
        provider_name
        or _load_env_value("HWP_PRETEXT_EDIT_REWRITE_PROVIDER")
        or "openai"
    ).strip()
    if resolved == "openai":
        return OpenAIEditRewriteProvider()
    if resolved in {"local", "local_llm"}:
        return LocalLLMEditRewriteProvider()
    raise OptionalDependencyError(f"지원하지 않는 편집 방식이에요: {resolved}")


def _validate_rewrite_request(request: EditRewriteRequest) -> None:
    if not request.current_text.strip():
        raise EditRewriteError("선택한 텍스트가 비어 있어요.")
    if not request.instruction.strip():
        raise EditRewriteError("수정 요청을 입력해 주세요.")


def _configured_role_profile(role: str) -> Any | None:
    config = load_model_endpoint_config()
    return config.role_profile(role) if config is not None else None


def _build_openai_client(profile: Any | None = None) -> Any:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "").strip()
    api_key = _load_env_value(api_key_env) or ("DUMMY_API_KEY" if base_url else None)
    if not api_key:
        raise OptionalDependencyError(
            f"{api_key_env}가 설정되어 있지 않아 편집 rewrite를 실행할 수 없어요."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise OptionalDependencyError(
            "OpenAI SDK가 설치되어 있지 않아 편집 rewrite를 실행할 수 없어요."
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


def _generate_markdown_chat_rewrite(
    *,
    role_profile: Any,
    model: str,
    input_items: list[dict[str, str]],
    timeout_seconds: float | None,
    max_tokens: int | None,
    cancel_checker: Callable[[], bool] | None = None,
) -> str:
    provider = LLMProvider(
        SimpleNamespace(
            profile_id=str(getattr(role_profile, "profile_id", "") or "edit_rewrite"),
            label=str(getattr(role_profile, "label", "") or "edit_rewrite"),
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


def _system_prompt(template_id: str | None = None) -> str:
    if _is_press_release_template(template_id):
        return (
            "당신은 경찰청 보도자료 전문 에디터입니다. 선택된 텍스트 필드 하나만 다시 씁니다. "
            "대외 배포용 보도자료 문체와 사용자의 수정 요청을 함께 반영하되 "
            "문서 구조, bullet 기호, 표 구조, JSON 경로는 바꾸지 않습니다.\n\n"
            f"{press_release_rewrite_style_rules()}\n\n"
            "출력은 JSON이 아니라 Markdown/일반 텍스트입니다. 응답 전체가 선택 텍스트 "
            "전체를 대체할 최종 본문이어야 합니다. 코드펜스, 제목 라벨, 설명, "
            "괄호형 처리 메모를 붙이지 마세요. "
            "사용자가 직접 인용문 형식을 요청한 경우 본문에 필요한 큰따옴표는 사용할 수 있습니다."
        )
    if _is_speech_material_template(template_id):
        return (
            "당신은 경찰 지휘부 말씀자료 전문 에디터입니다. 선택된 텍스트 필드 하나만 다시 씁니다. "
            "행사장에서 실제로 읽는 존댓말 원고의 흐름과 사용자의 수정 요청을 함께 반영하되 "
            "문서 구조, 표 구조, JSON 경로는 바꾸지 않습니다.\n\n"
            f"{speech_material_style_rules()}\n\n"
            "출력은 JSON이 아니라 Markdown/일반 텍스트입니다. 응답 전체가 선택 텍스트 "
            "전체를 대체할 최종 본문이어야 합니다. 코드펜스, 제목 라벨, 설명, "
            "괄호형 처리 메모를 붙이지 마세요."
        )
    return (
        "당신은 한국어 템플릿 문서 편집자입니다. 선택된 텍스트 필드 하나만 다시 씁니다. "
        "범용 템플릿 재작성에서는 원문 의미, 템플릿 용도, 사용자 요청을 함께 반영하되 "
        "문서 구조, bullet 기호, 표 구조, JSON 경로는 바꾸지 않습니다.\n\n"
        f"{public_document_style_rules()}\n\n"
        "출력은 JSON이 아니라 Markdown/일반 텍스트입니다. 응답 전체가 선택 텍스트 "
        "전체를 대체할 최종 본문이어야 합니다. 코드펜스, 제목 라벨, 설명, "
        "감싸는 따옴표, 괄호형 처리 메모를 붙이지 마세요."
    )


def _user_prompt(request: EditRewriteRequest) -> str:
    parts = [
        f"## 수정 요청\n{request.instruction.strip()}",
        f"## 템플릿\n{request.template_id or '미지정'}",
        f"## 대상 경로\n{request.json_path}",
        f"## 현재 텍스트\n{_fenced_text_block(request.current_text)}",
        f"## 선택 텍스트\n{_fenced_text_block(request.selected_text or request.current_text)}",
    ]
    if request.reference_snippets:
        references = "\n\n".join(
            f"{index}. {_fenced_text_block(snippet)}"
            for index, snippet in enumerate(request.reference_snippets, start=1)
        )
        parts.append(f"## 참고 자료\n{references}")
    return "\n\n".join(parts)


def _fenced_text_block(value: str) -> str:
    text = str(value or "").strip()
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}text\n{text}\n{fence}"


def _is_press_release_template(template_id: str | None) -> bool:
    return is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID)


def _is_speech_material_template(template_id: str | None) -> bool:
    return is_template_id(template_id, SPEECH_MATERIAL_TEMPLATE_ID)


def _uses_public_document_style(template_id: str | None) -> bool:
    return not (
        _is_press_release_template(template_id)
        or _is_speech_material_template(template_id)
    )


def _normalize_unmarked_first_triangle_item(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        item = " ".join(match.group("item").split())
        return f"{match.group('connector')} ▵{item} ▵"

    return _UNMARKED_FIRST_TRIANGLE_ITEM_PATTERN.sub(replace, value)


def _parse_markdown_response(response: Any) -> str:
    _raise_if_response_incomplete(response)
    output_text = getattr(response, "output_text", None)
    if output_text is None:
        output_text = _extract_output_text(response)
    if not output_text:
        raise EditRewriteError("편집 rewrite 응답에 Markdown 본문이 없어요.")
    return str(output_text)


def _normalize_markdown_replacement_text(value: str) -> str:
    replacement_text = extract_markdown_document(value).lstrip("\ufeff").strip()
    if not replacement_text:
        raise EditRewriteError("편집 rewrite 응답에 대체 본문이 없어요.")
    return replacement_text


def _raise_if_response_incomplete(response: Any) -> None:
    status = str(_response_attr(response, "status") or "").strip().lower()
    if status != "incomplete":
        return
    details = _response_attr(response, "incomplete_details")
    reason = str(_response_attr(details, "reason") or "").strip()
    if reason in {"max_output_tokens", "length"}:
        raise EditRewriteError(
            "AI 수정안이 길이 제한으로 중단됐어요. "
            "선택 범위를 줄이거나 요청을 더 짧게 입력해 다시 시도해 주세요."
        )
    raise EditRewriteError(
        "AI 수정안 생성이 완료되지 않았어요. 모델 설정을 확인한 뒤 다시 시도해 주세요."
    )


def _response_attr(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _effective_timeout_seconds(explicit_timeout: float | None, profile: Any | None) -> float | None:
    if explicit_timeout is not None:
        return explicit_timeout
    env_timeout = _env_positive_float(EDIT_REWRITE_TIMEOUT_SECONDS_ENV)
    if env_timeout is not None:
        return env_timeout
    return getattr(profile, "timeout_seconds", None)


def _effective_max_output_tokens(explicit_max_output_tokens: int | None) -> int | None:
    if explicit_max_output_tokens is not None:
        return explicit_max_output_tokens if explicit_max_output_tokens > 0 else None
    return _env_positive_int(
        EDIT_REWRITE_MAX_OUTPUT_TOKENS_ENV,
        DEFAULT_EDIT_REWRITE_MAX_OUTPUT_TOKENS,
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


def _env_positive_float(name: str) -> float | None:
    raw_value = (_load_env_value(name) or "").strip()
    if not raw_value:
        return None
    try:
        value = float(raw_value)
    except ValueError:
        return None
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
