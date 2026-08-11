"""Shared style prompt assets for LLM generation and rewrite paths."""

from __future__ import annotations

from functools import lru_cache
from importlib import resources

_PROMPT_PACKAGE = "hwp_fit_mcp.assets.prompts"
_PUBLIC_DOCUMENT_STYLE_PROMPT = "public_document_style_ko.md"
_SPEECH_MATERIAL_STYLE_PROMPT = "speech_material_style_ko.md"


@lru_cache(maxsize=1)
def public_document_style_rules() -> str:
    """Return shared Korean public-document style rules."""

    return (
        resources.files(_PROMPT_PACKAGE)
        .joinpath(_PUBLIC_DOCUMENT_STYLE_PROMPT)
        .read_text(encoding="utf-8")
        .strip()
    )


@lru_cache(maxsize=1)
def speech_material_style_rules() -> str:
    """Return shared Korean speech-material style rules."""

    return (
        resources.files(_PROMPT_PACKAGE)
        .joinpath(_SPEECH_MATERIAL_STYLE_PROMPT)
        .read_text(encoding="utf-8")
        .strip()
    )


def press_release_rewrite_style_rules() -> str:
    """Return rewrite rules aligned with the press release generation prompt."""

    return (
        "보도자료 작성 규칙:\n"
        "- 내부 보고 원문을 대외 배포용 보도자료 문장으로 다시 작성합니다.\n"
        "- 제목은 내부 보고 제목을 그대로 복사하지 말고 경찰청 보도자료 제목처럼 정리합니다.\n"
        "- 문장은 '~이다/~한다/~할 계획이다/~방침이다' 체계의 보도자료 평서문으로 작성합니다.\n"
        "- 글머리표 목록이나 보고서식 명사형 나열이 아니라 완결된 기사형 문단으로 씁니다.\n"
        "- 리드에는 핵심 사실을 먼저 두고, 본문은 주요 내용, 기대 효과, 향후 계획, 기관 입장 흐름을 우선합니다.\n"
        "- 원문에 있는 '□', '◦', '(과제 선정)', '(배포)' 같은 항목 꼬리표를 문장 앞에 그대로 남기지 않습니다.\n"
        "- 원문이나 참고 자료에 없는 사실, 수치, 기관명, 일정, 인용을 추가하지 않습니다."
    )
