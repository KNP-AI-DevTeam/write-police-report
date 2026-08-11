"""Title recommendation helpers for general-report documents."""

from __future__ import annotations

import os
import re
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS = 800
GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS_ENV = (
    "HWP_PRETEXT_GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS"
)


class _StructuredTitleProvider(Protocol):
    def generate_structured(
        self,
        messages: list[dict[str, str]],
        *,
        response_schema: type[BaseModel],
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> BaseModel:
        ...


class GeneralReportTitleCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    rationale: str = ""


class GeneralReportTitleRecommendation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[GeneralReportTitleCandidate] = Field(default_factory=list)
    summary: str = ""


def recommend_general_report_titles(
    *,
    provider: _StructuredTitleProvider,
    current_title: str,
    body_text: str,
    instruction: str,
) -> GeneralReportTitleRecommendation:
    recommendation = provider.generate_structured(
        [
            {
                "role": "system",
                "content": (
                    "당신은 경찰 내부 일반보고 제목을 다듬는 에디터다. "
                    "현재 보고서 내용에 있는 사실만 사용해 제목 후보 3개를 제안하라. "
                    "없는 수치, 기관명, 성과, 일정, 정책명을 만들지 말라. "
                    "각 후보는 일반보고 제목으로 바로 쓸 수 있는 간결한 한국어 제목이어야 한다. "
                    "summary는 정확히 '제목 후보 3개를 제안합니다'로 작성하라. "
                    "rationale은 마크다운 굵게 표시 없이 20자 안팎의 짧은 추천 이유로 작성하라."
                ),
            },
            {
                "role": "user",
                "content": "\n\n".join(
                    [
                        f"[현재 제목]\n{current_title or '미입력'}",
                        f"[현재 보고서 내용]\n{body_text or '미입력'}",
                        f"[제목 수정 요청]\n{instruction or '일반보고 제목 후보를 추천해 주세요.'}",
                    ]
                ),
            },
        ],
        response_schema=GeneralReportTitleRecommendation,
        temperature=0.2,
        max_tokens=_general_report_title_max_tokens(),
    )
    return GeneralReportTitleRecommendation(
        candidates=[
            candidate.model_copy(update={"rationale": _clean_title_rationale(candidate.rationale)})
            for candidate in recommendation.candidates
            if candidate.title.strip()
        ][:3],
        summary="제목 후보 3개를 제안합니다",
    )


def _clean_title_rationale(value: str) -> str:
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", str(value or "")).strip()
    text = re.sub(r"^[\s:：-]*(추천\s*이유|이유)\s*[:：-]\s*", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _general_report_title_max_tokens() -> int:
    raw_value = os.getenv(GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS_ENV, "").strip()
    if not raw_value:
        return DEFAULT_GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_GENERAL_REPORT_TITLE_MAX_OUTPUT_TOKENS
    return max(200, min(value, 2000))
