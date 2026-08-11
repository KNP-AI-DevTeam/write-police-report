"""Template-scoped customizable prompt slots for draft generation."""

from __future__ import annotations

from hwp_fit_mcp.generation.style_prompts import (
    public_document_style_rules,
    speech_material_style_rules,
)
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID,
    canonical_template_id,
)

MAX_TEMPLATE_PROMPT_CHARS = 2000


def default_template_style_flow_prompt(template_id: str | None) -> str:
    """Return the product default for the user-customizable style/flow slot."""

    normalized = canonical_template_id(template_id)
    if normalized == GENERAL_REPORT_TEMPLATE_ID:
        return _without_leading_prompt_slot_heading(public_document_style_rules())
    if normalized == PRESS_RELEASE_TEMPLATE_ID:
        return (
            "- 제목은 내부 보고 제목을 그대로 복사하지 말고 경찰청 보도자료 제목처럼 다시 작성합니다.\n"
            "- 본문은 리드, 주요 내용, 기대 효과, 향후 계획, 기관 입장 흐름을 우선합니다.\n"
            "- 문장은 '~이다/~한다/~할 계획이다/~방침이다' 체계의 보도자료 평서문으로 작성합니다.\n"
            "- 문단은 글머리표 목록이 아니라 완결된 기사형 문단으로 씁니다.\n"
            "- 원문에 있는 항목 꼬리표나 내부 보고서식 나열은 자연스러운 기사형 문장으로 바꿉니다."
        )
    if normalized == SPEECH_MATERIAL_TEMPLATE_ID:
        return _without_leading_prompt_slot_heading(speech_material_style_rules())
    if normalized == REGIONAL_POLICE_BUSAN_TEMPLATE_ID:
        return (
            "- 원페이지 보고서에 맞게 객관적이고 절제된 경찰 보고서 문체로 씁니다.\n"
            "- 사건개요는 주체, 일시, 장소, 확인된 상황, 조치 결과가 한 문단에 드러나게 작성합니다.\n"
            "- 시간대별 조치사항은 실제 흐름을 따르고, 주요 본문 문장은 명사형 어구로 마무리합니다.\n"
            "- 요약은 확인된 사실과 조치 의미가 제목 아래 표에서 충분히 보이도록 압축합니다.\n"
            "- 부가설명 박스는 현장상황이나 사용자가 요청한 잘한 점을 꼭 필요한 범위에서만 담습니다."
        )
    if normalized == MAJOR_WORK_TEMPLATE_ID:
        return (
            "- 다음 주 국·관 보고용 주요업무 초안에 맞게 간결한 행정 보고 문체로 씁니다.\n"
            "- 업무명은 핵심 업무가 바로 보이도록 짧게 정리합니다.\n"
            "- 지난 업무의 진행 중, 예정, 후속 조치에서 자연스럽게 이어지는 범위로 다음 주 표현을 작성합니다.\n"
            "- 하나의 업무 안에 하위 트랙이나 세부 항목이 있으면 본문줄목록 안에 보존합니다.\n"
            "- 일정이 불명확한 내용은 임의로 만들지 않고 비워 둡니다."
        )
    return (
        "- 선택한 양식의 구조를 따르되 사용자가 읽기 쉬운 공공문서 문체로 정리합니다.\n"
        "- 핵심 사실, 근거, 조치, 기대 결과가 자연스럽게 이어지도록 구성합니다.\n"
        "- 과장된 수식이나 불필요한 반복은 줄이고, 확인된 내용 중심으로 씁니다."
    )


def _without_leading_prompt_slot_heading(text: str) -> str:
    lines = text.strip().splitlines()
    if lines and lines[0].strip().endswith(":"):
        return "\n".join(lines[1:]).strip()
    return text.strip()


def normalize_template_style_flow_prompt(value: object) -> str:
    """Normalize a user-authored style/flow slot without changing intent."""

    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_TEMPLATE_PROMPT_CHARS:
        text = text[:MAX_TEMPLATE_PROMPT_CHARS].rstrip()
    return text


def effective_template_style_flow_prompt(
    template_id: str | None,
    user_prompt: object = "",
) -> str:
    normalized = normalize_template_style_flow_prompt(user_prompt)
    return normalized or default_template_style_flow_prompt(template_id)


def template_style_flow_prompt_block(
    template_id: str | None,
    user_prompt: object = "",
) -> str:
    """Return the customizable prompt slot plus immutable precedence rules."""

    effective_prompt = effective_template_style_flow_prompt(template_id, user_prompt)
    return (
        "[문체와 구성 흐름]\n"
        f"{effective_prompt}\n\n"
        "[고정 계약 우선]\n"
        "- 위 문체와 구성 흐름은 문장 어조와 전개 방식에만 적용합니다.\n"
        "- JSON schema, 구조화 출력 형식, 템플릿 필드, 표 구조, 원문 근거, 민감정보 보호, 창작 금지 규칙과 충돌하면 이 설정은 무시합니다.\n"
        "- 이번 문서의 추가 요청 사항이 더 구체적이면 추가 요청 사항을 우선합니다."
    )
