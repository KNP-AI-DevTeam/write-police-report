"""Reference-grounded press-release paragraph append generation."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation.style_prompts import press_release_rewrite_style_rules

DEFAULT_PRESS_RELEASE_APPEND_LABEL = "예방 수칙"
DEFAULT_PRESS_RELEASE_APPEND_MAX_TOKENS = 1200
PRESS_RELEASE_APPEND_MAX_TOKENS_ENV = "HWP_PRETEXT_PRESS_RELEASE_APPEND_MAX_TOKENS"


class PressReleaseParagraphAppendError(ValueError):
    """Raised when an append paragraph cannot be generated safely."""


@dataclass(frozen=True)
class PressReleaseParagraphAppendRequest:
    current_payload: dict[str, Any]
    instruction: str
    reference_snippets: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PressReleaseParagraphAppendResult:
    paragraph_label: str
    paragraph_text: str
    provider: str
    model: str | None = None
    reason: str | None = None
    warnings: list[str] = field(default_factory=list)


class PressReleaseParagraphAppendOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    문단명: str = Field(default="", description="Short side label for the new paragraph.")
    내용: str = Field(description="One complete press-release prose paragraph.")
    reason: str = Field(default="", description="Short explanation of the append decision.")
    warnings: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("내용")
    @classmethod
    def _content_must_be_single_paragraph(cls, value: str) -> str:
        text = _normalize_generated_paragraph(value)
        if not text:
            raise ValueError("내용이 비어 있어요.")
        return text


def generate_press_release_append_paragraph(
    *,
    provider: Any,
    request: PressReleaseParagraphAppendRequest,
) -> PressReleaseParagraphAppendResult:
    if not request.instruction.strip():
        raise PressReleaseParagraphAppendError("추가할 문단 요청을 입력해 주세요.")
    if not request.reference_snippets:
        raise PressReleaseParagraphAppendError("참고 보도자료 원문을 찾지 못했어요.")
    if not hasattr(provider, "generate_structured"):
        raise OptionalDependencyError("보도자료 문단 추가 provider가 구조화 생성을 지원하지 않아요.")

    output = provider.generate_structured(
        _append_messages(request),
        response_schema=PressReleaseParagraphAppendOutput,
        temperature=0.2,
        max_tokens=_press_release_append_max_tokens(),
    )
    label = output.문단명.strip() or DEFAULT_PRESS_RELEASE_APPEND_LABEL
    text = _normalize_generated_paragraph(output.내용)
    if not text:
        raise PressReleaseParagraphAppendError("추가할 문단을 만들지 못했어요.")
    return PressReleaseParagraphAppendResult(
        paragraph_label=label,
        paragraph_text=text,
        provider=str(getattr(provider, "provider_name", None) or getattr(getattr(provider, "profile", None), "provider", "") or "llm"),
        model=getattr(getattr(provider, "profile", None), "model", None),
        reason=output.reason.strip() or None,
        warnings=list(output.warnings),
    )


def _append_messages(request: PressReleaseParagraphAppendRequest) -> list[dict[str, str]]:
    payload = {
        "instruction": request.instruction,
        "current_title": str(request.current_payload.get("제목") or ""),
        "current_body": str(request.current_payload.get("본문") or ""),
        "reference_snippets": request.reference_snippets,
    }
    return [
        {
            "role": "system",
            "content": (
                "당신은 경찰청 보도자료 전문 에디터입니다. 사용자의 요청에 따라 현재 "
                "보도자료 마지막에 붙일 문단 하나만 작성합니다. HWPX XML이나 전체 payload를 "
                "만들지 마세요. bullet, 번호 목록, 표, JSON, 여러 문단을 반환하지 말고 "
                "완결된 기사형 문단 한 개만 내용에 넣으세요.\n\n"
                "참고 보도자료 원문과 사용자 입력에 근거한 사실만 사용하세요. 사용자가 직접 "
                "제공한 대표번호, 기관명, 수치 등은 사용할 수 있지만, 참고자료나 사용자 입력에 "
                "없는 고유명사, 수치, 전화번호는 만들지 마세요.\n\n"
                f"{press_release_rewrite_style_rules()}"
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
    ]


def _normalize_generated_paragraph(value: str) -> str:
    raw = str(value or "").strip()
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) > 1:
        raise ValueError("내용은 문단 하나여야 해요.")
    if lines and re.match(r"^(?:[-*·•◦▪□]|\d+[.)])\s*", lines[0]):
        raise ValueError("내용은 목록이 아닌 문단이어야 해요.")
    return re.sub(r"\s+", " ", raw).strip()


def _press_release_append_max_tokens() -> int | None:
    raw_value = (os.getenv(PRESS_RELEASE_APPEND_MAX_TOKENS_ENV) or "").strip()
    if not raw_value:
        return DEFAULT_PRESS_RELEASE_APPEND_MAX_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_PRESS_RELEASE_APPEND_MAX_TOKENS
    return value if value > 0 else None
