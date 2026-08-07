"""Small OpenAI-compatible LLM provider used by document generators."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.runtime_paths import project_root

StructuredModelT = TypeVar("StructuredModelT", bound=BaseModel)
DEFAULT_EMBEDDING_MODEL = "text-embedding-qwen3-embedding-0.6b"
STRUCTURED_OUTPUT_MODE_ENV = "HWP_PRETEXT_STRUCTURED_OUTPUT_MODE"
STRUCTURED_JSON_ONLY_SYSTEM_PROMPT = (
    "Return ONLY a valid JSON object. "
    "Do NOT wrap JSON in markdown blocks. "
    "Do NOT write ```json. "
    "Do NOT add preamble, explanation, or thinking text. "
    "Do NOT repeat keys or array items. "
    "Do NOT add whitespace padding after the JSON object. "
    "Start with { and stop immediately after the final }."
)


class LLMProvider:
    """OpenAI/OpenAI-compatible chat wrapper with structured JSON support."""

    def __init__(self, profile: Any, *, client: Any | None = None):
        self.profile = profile
        if client is not None:
            self.client = client
            return

        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - dependency is present in normal env
            raise OptionalDependencyError("OpenAI SDK가 설치되어 있지 않아요.") from exc

        api_key = _env_value(str(profile.api_key_env or "OPENAI_API_KEY")) or "DUMMY_API_KEY"
        base_url = profile.base_url or None
        client_kwargs = {
            "api_key": api_key,
            "base_url": base_url,
            "timeout": profile.timeout_seconds,
            "max_retries": 1,
        }
        if _is_local_base_url(base_url):
            try:
                import httpx
            except ImportError as exc:  # pragma: no cover - openai depends on httpx in normal env
                raise OptionalDependencyError(
                    "로컬 모델 호출에 필요한 httpx가 설치되어 있지 않아요."
                ) from exc
            client_kwargs["http_client"] = httpx.Client(trust_env=False)
        self.client = OpenAI(**client_kwargs)

    def generate_text(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> str:
        if cancel_checker is not None:
            return "".join(
                self.stream_text(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    cancel_checker=cancel_checker,
                )
            )
        request_kwargs: dict[str, Any] = {
            "model": self.profile.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            request_kwargs[
                _chat_completion_token_limit_parameter(
                    model=str(getattr(self.profile, "model", "") or ""),
                    base_url=str(getattr(self.profile, "base_url", "") or ""),
                )
            ] = max_tokens
        response = self.client.chat.completions.create(**request_kwargs)
        choice = response.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            raise StructuredOutputLengthError(
                "LLM 텍스트 응답이 길이 제한으로 중단됐어요.",
                diagnostics={
                    "schema_name": "chat_completion_text",
                    "finish_reason": "length",
                    "max_tokens": max_tokens,
                },
            )
        return choice.message.content or ""

    def stream_text(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> Iterator[str]:
        request_kwargs: dict[str, Any] = {
            "model": self.profile.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens is not None:
            request_kwargs[
                _chat_completion_token_limit_parameter(
                    model=str(getattr(self.profile, "model", "") or ""),
                    base_url=str(getattr(self.profile, "base_url", "") or ""),
                )
            ] = max_tokens
        stream = self.client.chat.completions.create(**request_kwargs)
        finish_reason = ""
        try:
            for chunk in stream:
                if _cancel_requested(cancel_checker):
                    _close_stream(stream)
                    raise GenerationCancelledError("문서 작성을 중단했어요.")
                choice = _first_choice(chunk)
                if choice is None:
                    continue
                chunk_finish_reason = _value_from_object(choice, "finish_reason")
                if chunk_finish_reason:
                    finish_reason = str(chunk_finish_reason)
                delta = _value_from_object(choice, "delta")
                content = _value_from_object(delta, "content") if delta is not None else None
                if content:
                    yield str(content)
            if finish_reason == "length":
                raise StructuredOutputLengthError(
                    "LLM Markdown 응답이 길이 제한으로 중단됐어요.",
                    diagnostics={
                        "schema_name": "chat_completion_stream",
                        "finish_reason": finish_reason,
                        "max_tokens": max_tokens,
                    },
                )
        finally:
            _close_stream(stream)

    def generate_structured(
        self,
        messages: list[dict[str, Any]],
        *,
        response_schema: type[StructuredModelT],
        temperature: float = 0.2,
        max_tokens: int | None = None,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> StructuredModelT:
        output_mode = structured_output_mode(self.profile)
        schema = _openai_strict_json_schema(response_schema.model_json_schema(by_alias=True))
        request_kwargs: dict[str, Any] = {
            "model": self.profile.model,
            "messages": _with_json_only_system_prompt(messages),
            "temperature": temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.__name__,
                    "schema": schema,
                    "strict": True,
                },
            },
        }
        if cancel_checker is not None:
            request_kwargs["stream"] = True
        if max_tokens is not None:
            request_kwargs[
                _chat_completion_token_limit_parameter(
                    model=str(getattr(self.profile, "model", "") or ""),
                    base_url=str(getattr(self.profile, "base_url", "") or ""),
                )
            ] = max_tokens
        started = time.perf_counter()
        response = self.client.chat.completions.create(**request_kwargs)
        elapsed_seconds = round(time.perf_counter() - started, 3)
        if cancel_checker is not None:
            content, finish_reason, usage = _consume_chat_completion_stream(
                response,
                cancel_checker=cancel_checker,
            )
            if finish_reason == "length":
                raise StructuredOutputLengthError(
                    "LLM 구조화 응답이 길이 제한으로 중단됐어요.",
                    diagnostics=structured_output_diagnostics(
                        content,
                        schema_name=response_schema.__name__,
                        finish_reason=finish_reason,
                        max_tokens=max_tokens,
                        usage=usage,
                    ),
                )
            return _parse_structured_content(
                content,
                response_schema,
                allow_markdown_fence=output_mode == "compat",
            )
        choice = response.choices[0]
        content = choice.message.content or ""
        finish_reason = getattr(choice, "finish_reason", None)
        diagnostics = structured_output_diagnostics(
            content,
            schema_name=response_schema.__name__,
            model=str(getattr(self.profile, "model", "") or ""),
            profile_id=str(getattr(self.profile, "profile_id", "") or ""),
            finish_reason=str(finish_reason or ""),
            max_tokens=max_tokens,
            usage=getattr(response, "usage", None),
            elapsed_seconds=elapsed_seconds,
        )
        if getattr(choice, "finish_reason", None) == "length":
            raise StructuredOutputLengthError(
                "LLM 구조화 응답이 길이 제한으로 중단됐어요.",
                diagnostics=diagnostics,
            )
        return _parse_structured_content(
            content or "{}",
            response_schema,
            allow_markdown_fence=output_mode == "compat",
        )

    def embed_texts(
        self,
        texts: list[str],
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
    ) -> list[list[float]]:
        if not texts:
            return []
        response = self.client.embeddings.create(
            model=model,
            input=texts,
        )
        embeddings = [list(item.embedding) for item in response.data]
        if len(embeddings) != len(texts):
            raise ValueError("임베딩 응답 개수가 요청 개수와 맞지 않아요.")
        return [_normalize_embedding(embedding) for embedding in embeddings]

    def rerank_texts(
        self,
        query: str,
        documents: list[str],
        *,
        model: str = "",
    ) -> list[float]:
        """Score query-document relevance through a rerank endpoint when available."""

        if not documents:
            return []
        resolved_model = model or str(getattr(self.profile, "model", "") or "")
        if not resolved_model:
            raise ValueError("reranker model is not configured.")
        base_url = str(getattr(self.profile, "base_url", "") or "").strip()
        if base_url:
            direct_scores = _rerank_texts_with_endpoint(
                base_url=base_url,
                api_key=_env_value(str(getattr(self.profile, "api_key_env", "") or "")),
                timeout_seconds=getattr(self.profile, "timeout_seconds", None),
                model=resolved_model,
                query=query,
                documents=documents,
            )
            if direct_scores is not None:
                return direct_scores
        scores: list[float] = []
        for document in documents:
            response = self.client.completions.create(
                model=resolved_model,
                prompt=_reranker_completion_prompt(query=query, document=document),
                temperature=0,
                max_tokens=8,
                stop=["\n", "<|im_end|>"],
            )
            text = response.choices[0].text or ""
            scores.append(_reranker_completion_score(text))
        return scores


def _rerank_texts_with_endpoint(
    *,
    base_url: str,
    api_key: str | None,
    timeout_seconds: float | None,
    model: str,
    query: str,
    documents: list[str],
) -> list[float] | None:
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover - openai normally provides httpx
        raise OptionalDependencyError(
            "reranker endpoint 호출에 필요한 httpx가 설치되어 있지 않아요."
        ) from exc

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    with httpx.Client(timeout=timeout_seconds or 90.0, trust_env=False) as client:
        for url in _rerank_endpoint_urls(base_url):
            payload = _rerank_endpoint_payload(
                url,
                model=model,
                query=query,
                documents=documents,
            )
            try:
                response = client.post(url, json=payload, headers=headers)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                message = exc.response.text.lower()
                if "unexpected endpoint" in message or exc.response.status_code == 404:
                    continue
                raise
            return _scores_from_rerank_response(
                response.json(),
                document_count=len(documents),
            )
    return None


def _rerank_endpoint_payload(
    url: str,
    *,
    model: str,
    query: str,
    documents: list[str],
) -> dict[str, Any]:
    if url.rstrip("/").endswith("/score"):
        return {
            "model": model,
            "text_1": [query for _document in documents],
            "text_2": documents,
        }
    return {
        "model": model,
        "query": query,
        "documents": documents,
    }


def _scores_from_rerank_response(
    data: Any,
    *,
    document_count: int,
) -> list[float] | None:
    results = data.get("results") if isinstance(data, dict) else data
    if not isinstance(results, list):
        return None
    scores_by_index: dict[int, float] = {}
    for fallback_index, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index", fallback_index))
        except (TypeError, ValueError):
            index = fallback_index
        raw_score = item.get("relevance_score", item.get("score"))
        if raw_score is None:
            continue
        scores_by_index[index] = float(raw_score)
    if len(scores_by_index) != document_count:
        raise ValueError("reranker endpoint 응답 개수가 요청 문서 수와 맞지 않아요.")
    return [scores_by_index[index] for index in range(document_count)]


def _rerank_endpoint_urls(base_url: str) -> list[str]:
    stripped = base_url.rstrip("/")
    urls: list[str] = []

    def add(url: str) -> None:
        if url not in urls:
            urls.append(url)

    if stripped.endswith("/v1"):
        root = stripped[: -len("/v1")]
        add(f"{stripped}/rerank")
        add(f"{stripped}/score")
        add(f"{root}/rerank")
        add(f"{root}/score")
        add(f"{root}/v2/rerank")
        add(f"{root}/v2/score")
        return urls
    if stripped.endswith("/v2"):
        root = stripped[: -len("/v2")]
        add(f"{stripped}/rerank")
        add(f"{stripped}/score")
        add(f"{root}/v1/rerank")
        add(f"{root}/v1/score")
        add(f"{root}/rerank")
        add(f"{root}/score")
        return urls
    add(f"{stripped}/rerank")
    add(f"{stripped}/score")
    add(f"{stripped}/v1/rerank")
    add(f"{stripped}/v1/score")
    add(f"{stripped}/v2/rerank")
    add(f"{stripped}/v2/score")
    return urls


def _openai_strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    strict_schema = json.loads(json.dumps(schema))
    _apply_openai_strict_schema_rules(strict_schema)
    return strict_schema


def structured_output_mode(profile: Any) -> str:
    profile_id = str(getattr(profile, "profile_id", "") or "").strip().lower()
    configured = os.environ.get(STRUCTURED_OUTPUT_MODE_ENV, "").strip().lower()
    if configured in {"json_schema", "schema", "strict"}:
        return "json_schema"
    if configured in {"compat", "json_schema_compat", "best_effort"}:
        return "compat"
    if configured in {"json_object", "object"}:
        raise ValueError(
            f"{STRUCTURED_OUTPUT_MODE_ENV}=json_object는 지원하지 않습니다. "
            "vLLM structured output은 json_schema로 호출해야 합니다."
        )
    if configured and configured != "auto":
        raise ValueError(
            f"{STRUCTURED_OUTPUT_MODE_ENV} 값은 auto, json_schema 또는 compat여야 합니다."
        )
    if profile_id.startswith("internal_"):
        return "json_schema"
    return "json_schema"


def _with_json_only_system_prompt(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    if not messages:
        return [{"role": "system", "content": STRUCTURED_JSON_ONLY_SYSTEM_PROMPT}]
    first = messages[0]
    if first.get("role") == "system":
        content = str(first.get("content") or "")
        if STRUCTURED_JSON_ONLY_SYSTEM_PROMPT in content:
            return list(messages)
        return [
            {
                **first,
                "content": f"{STRUCTURED_JSON_ONLY_SYSTEM_PROMPT}\n\n{content}".strip(),
            },
            *messages[1:],
        ]
    return [
        {"role": "system", "content": STRUCTURED_JSON_ONLY_SYSTEM_PROMPT},
        *messages,
    ]


def _is_local_base_url(base_url: str | None) -> bool:
    if not base_url:
        return False
    host = urlparse(base_url).hostname or ""
    return host in {"127.0.0.1", "localhost", "::1"}


def _chat_completion_token_limit_parameter(*, model: str, base_url: str) -> str:
    host = (urlparse(base_url).hostname or "").lower()
    model_name = model.lower()
    if host in {"", "api.openai.com"} and model_name.startswith(("gpt-5", "o1", "o3", "o4")):
        return "max_completion_tokens"
    return "max_tokens"


def _reranker_completion_prompt(*, query: str, document: str) -> str:
    return (
        "Query: "
        f"{query.strip()}\n"
        "Document: "
        f"{document.strip()}\n"
        "Is the document relevant to the query? Answer only yes or no.\n"
        "Answer:"
    )


def _reranker_completion_score(text: str) -> float:
    normalized = re.sub(r"\s+", " ", text.strip().lower())
    number_match = re.search(r"\b(?:100|[1-9]?\d)(?:\.\d+)?\b", normalized)
    if number_match:
        value = float(number_match.group(0))
        return min(max(value / 100.0, 0.0), 1.0) if value > 1 else max(value, 0.0)
    if normalized.startswith(("yes", ": yes", "relevant")):
        return 1.0
    if normalized.startswith(("no", ": no", "irrelevant", "not relevant")):
        return 0.0
    if "not relevant" in normalized:
        return 0.0
    if "yes" in normalized and "no" not in normalized:
        return 1.0
    return 0.0


def _apply_openai_strict_schema_rules(node: Any) -> None:
    if isinstance(node, list):
        for item in node:
            _apply_openai_strict_schema_rules(item)
        return
    if not isinstance(node, dict):
        return

    node.pop("default", None)
    properties = node.get("properties")
    if isinstance(properties, dict):
        node["required"] = list(properties.keys())
        node.setdefault("additionalProperties", False)
        for child in properties.values():
            _apply_openai_strict_schema_rules(child)

    for key in ("$defs", "defs"):
        defs = node.get(key)
        if isinstance(defs, dict):
            for child in defs.values():
                _apply_openai_strict_schema_rules(child)

    for key in ("items", "anyOf", "oneOf", "allOf"):
        _apply_openai_strict_schema_rules(node.get(key))


def _parse_structured_content[StructuredModelT: BaseModel](
    content: str,
    response_schema: type[StructuredModelT],
    *,
    allow_markdown_fence: bool = False,
) -> StructuredModelT:
    normalized_content = _strip_json_markdown_fence(content) if allow_markdown_fence else content
    try:
        payload: Any = json.loads(normalized_content)
    except json.JSONDecodeError as exc:
        raise ValueError("LLM 응답이 JSON 형식이 아니에요.") from exc
    return response_schema.model_validate(payload)


def _strip_json_markdown_fence(content: str) -> str:
    stripped = content.strip()
    lines = stripped.splitlines()
    if (
        len(lines) >= 3
        and lines[0].strip().lower() in {"```", "```json"}
        and lines[-1].strip() == "```"
    ):
        return "\n".join(lines[1:-1]).strip()
    return content


class StructuredOutputLengthError(ValueError):
    """Raised when a structured LLM response is cut off by token limits."""

    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class GenerationCancelledError(RuntimeError):
    """Raised when a user-visible generation request is cancelled."""


def _consume_chat_completion_stream(
    stream: Any,
    *,
    cancel_checker: Callable[[], bool] | None,
) -> tuple[str, str, Any | None]:
    chunks: list[str] = []
    finish_reason = ""
    usage = None
    try:
        for chunk in stream:
            if _cancel_requested(cancel_checker):
                _close_stream(stream)
                raise GenerationCancelledError("문서 작성을 중단했어요.")
            chunk_usage = _value_from_object(chunk, "usage")
            if chunk_usage is not None:
                usage = chunk_usage
            choice = _first_choice(chunk)
            if choice is None:
                continue
            chunk_finish_reason = _value_from_object(choice, "finish_reason")
            if chunk_finish_reason:
                finish_reason = str(chunk_finish_reason)
            delta = _value_from_object(choice, "delta")
            content = _value_from_object(delta, "content") if delta is not None else None
            if content:
                chunks.append(str(content))
    finally:
        _close_stream(stream)
    return "".join(chunks), finish_reason, usage


def _cancel_requested(cancel_checker: Callable[[], bool] | None) -> bool:
    if cancel_checker is None:
        return False
    return bool(cancel_checker())


def _close_stream(stream: Any) -> None:
    close = getattr(stream, "close", None)
    if callable(close):
        close()


def _first_choice(chunk: Any) -> Any | None:
    choices = _value_from_object(chunk, "choices")
    if not choices:
        return None
    try:
        return choices[0]
    except (KeyError, IndexError, TypeError):
        return None


def _value_from_object(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def structured_output_diagnostics(
    content: str,
    *,
    schema_name: str = "",
    model: str = "",
    profile_id: str = "",
    finish_reason: str = "",
    max_tokens: int | None = None,
    usage: Any | None = None,
    elapsed_seconds: float | None = None,
) -> dict[str, Any]:
    repeat = _tail_repeat_summary(content[-2000:])
    brace_state = _brace_state(content)
    usage_dict = _usage_dict(usage)
    completion_tokens = usage_dict.get("completion_tokens")
    max_token_reached = (
        isinstance(completion_tokens, int)
        and max_tokens is not None
        and completion_tokens >= max_tokens
    )
    suspected_whitespace_loop = (
        finish_reason == "length"
        and repeat["whitespace_only"]
        and int(repeat["repeat_count"]) >= 5
        and (
            max_token_reached
            or brace_state["open_brace_balance"] > 0
            or brace_state["open_bracket_balance"] > 0
        )
    )
    return {
        "schema_name": schema_name,
        "model": model,
        "profile_id": profile_id,
        "finish_reason": finish_reason,
        "max_tokens": max_tokens,
        "elapsed_seconds": elapsed_seconds,
        "usage": usage_dict,
        "char_count": len(content),
        "stripped_char_count": len(content.strip()),
        "thinking_markers": _thinking_markers(content),
        "max_repeated_char_run": _max_repeated_char_run(content),
        "tail_repeat": repeat,
        "brace_state": brace_state,
        "max_token_reached": max_token_reached,
        "suspected_whitespace_loop": suspected_whitespace_loop,
    }


def _thinking_markers(content: str) -> list[str]:
    lowered = content.lower()
    return [
        marker
        for marker in ("<think", "</think", "reasoning", "```", "```json", "생각")
        if marker in lowered
    ]


def _max_repeated_char_run(content: str) -> dict[str, Any]:
    best_char = ""
    best_len = 0
    current_char = ""
    current_len = 0
    for char in content:
        if char == current_char:
            current_len += 1
        else:
            current_char = char
            current_len = 1
        if current_len > best_len:
            best_char = char
            best_len = current_len
    return {
        "repr": repr(best_char),
        "length": best_len,
        "whitespace": bool(best_char and best_char.isspace()),
    }


def _tail_repeat_summary(tail: str) -> dict[str, Any]:
    compact = tail[-1000:]
    best = {
        "unit_length": 0,
        "repeat_count": 0,
        "repeated_tail_chars": 0,
        "whitespace_only": False,
        "unit_repr": "",
    }
    for unit_length in (1, 2, 3, 4, 5, 8, 12, 16, 24, 32, 48, 64, 96, 128):
        if len(compact) < unit_length * 3:
            continue
        unit = compact[-unit_length:]
        count = 0
        cursor = len(compact)
        while cursor >= unit_length and compact[cursor - unit_length : cursor] == unit:
            count += 1
            cursor -= unit_length
        if count > int(best["repeat_count"]):
            whitespace_only = bool(unit) and all(char.isspace() for char in unit)
            best = {
                "unit_length": unit_length,
                "repeat_count": count,
                "repeated_tail_chars": count * unit_length,
                "whitespace_only": whitespace_only,
                "unit_repr": repr(unit) if whitespace_only else "",
            }
    return best


def _brace_state(content: str) -> dict[str, Any]:
    in_string = False
    escaped = False
    braces = 0
    brackets = 0
    for char in content:
        if escaped:
            escaped = False
            continue
        if char == "\\" and in_string:
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            brackets -= 1
    last_non_space = content.rstrip()[-1:] if content.strip() else ""
    return {
        "open_brace_balance": braces,
        "open_bracket_balance": brackets,
        "inside_string_at_end": in_string,
        "last_non_space_kind": _char_kind(last_non_space),
    }


def _char_kind(char: str) -> str:
    if not char:
        return ""
    if char in "{}[]":
        return char
    if char.isspace():
        return "whitespace"
    if re.match(r"[A-Za-z0-9가-힣]", char):
        return "alnum"
    return "punctuation"


def _usage_dict(usage: Any | None) -> dict[str, Any]:
    if usage is None:
        return {}
    return {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
    }


def _normalize_embedding(values: list[float]) -> list[float]:
    if not values:
        raise ValueError("임베딩 벡터가 비어 있어요.")
    norm = sum(float(value) * float(value) for value in values) ** 0.5
    if norm <= 0:
        raise ValueError("임베딩 벡터 크기가 0이에요.")
    return [float(value) / norm for value in values]


def _env_value(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    env_path = project_root() / ".env"
    if not env_path.exists():
        return ""
    try:
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw_value = line.split("=", 1)
            if key.strip() != name:
                continue
            return raw_value.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""
