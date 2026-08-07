"""Canonical template identity helpers."""

from __future__ import annotations

import re

GENERAL_REPORT_TEMPLATE_ID = "general-report"
PRESS_RELEASE_TEMPLATE_ID = "press-release"
MAJOR_WORK_TEMPLATE_ID = "major-work"
ISSUE_ANALYSIS_TEMPLATE_ID = "issue-analysis"
PRESS_RESULT_ANALYSIS_TEMPLATE_ID = "press-result-analysis"
REGIONAL_POLICE_BUSAN_TEMPLATE_ID = "regional-police-busan"
SPEECH_MATERIAL_TEMPLATE_ID = "speech-material"
ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID = "assembly-request-answer"
UPLOADED_HWPX_TEMPLATE_ID = "uploaded-hwpx"

DEFAULT_TEMPLATE_ID = GENERAL_REPORT_TEMPLATE_ID

BUILTIN_TEMPLATE_ALIASES: dict[str, str] = {
    GENERAL_REPORT_TEMPLATE_ID: GENERAL_REPORT_TEMPLATE_ID,
    "일반보고": GENERAL_REPORT_TEMPLATE_ID,
    PRESS_RELEASE_TEMPLATE_ID: PRESS_RELEASE_TEMPLATE_ID,
    "보도자료": PRESS_RELEASE_TEMPLATE_ID,
    MAJOR_WORK_TEMPLATE_ID: MAJOR_WORK_TEMPLATE_ID,
    "주요업무": MAJOR_WORK_TEMPLATE_ID,
    ISSUE_ANALYSIS_TEMPLATE_ID: ISSUE_ANALYSIS_TEMPLATE_ID,
    "이슈분석": ISSUE_ANALYSIS_TEMPLATE_ID,
    PRESS_RESULT_ANALYSIS_TEMPLATE_ID: PRESS_RESULT_ANALYSIS_TEMPLATE_ID,
    "보도결과분석": PRESS_RESULT_ANALYSIS_TEMPLATE_ID,
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID: REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    "지역경찰_부산청": REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    "지역경찰(부산청)": REGIONAL_POLICE_BUSAN_TEMPLATE_ID,
    SPEECH_MATERIAL_TEMPLATE_ID: SPEECH_MATERIAL_TEMPLATE_ID,
    "말씀자료": SPEECH_MATERIAL_TEMPLATE_ID,
    ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID: ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
    "국회요구자료답변": ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID,
}

LEGACY_TEMPLATE_DIR_NAMES: dict[str, tuple[str, ...]] = {
    GENERAL_REPORT_TEMPLATE_ID: ("일반보고",),
    PRESS_RELEASE_TEMPLATE_ID: ("보도자료",),
    MAJOR_WORK_TEMPLATE_ID: ("주요업무",),
    ISSUE_ANALYSIS_TEMPLATE_ID: ("이슈분석",),
    PRESS_RESULT_ANALYSIS_TEMPLATE_ID: ("보도결과분석",),
    REGIONAL_POLICE_BUSAN_TEMPLATE_ID: ("지역경찰_부산청", "지역경찰(부산청)"),
    SPEECH_MATERIAL_TEMPLATE_ID: ("말씀자료",),
    ASSEMBLY_REQUEST_ANSWER_TEMPLATE_ID: ("국회요구자료답변",),
}

_TEMPLATE_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def canonical_template_id(template_id: str | None) -> str:
    """Return the canonical template id for built-in legacy aliases."""

    normalized = (template_id or "").strip()
    return BUILTIN_TEMPLATE_ALIASES.get(normalized, normalized)


def is_template_id(template_id: str | None, expected_template_id: str) -> bool:
    """Compare template IDs after canonical alias normalization."""

    return canonical_template_id(template_id) == canonical_template_id(expected_template_id)


def is_valid_template_id(template_id: str) -> bool:
    """Return whether *template_id* is an ASCII kebab-case template id."""

    return bool(_TEMPLATE_ID_PATTERN.fullmatch(template_id.strip()))


def validate_template_id(template_id: str) -> str:
    """Normalize and validate an external template id."""

    normalized = canonical_template_id(template_id)
    if not normalized or normalized in {".", ".."}:
        raise ValueError("template_id is required.")
    if "/" in normalized or "\\" in normalized or normalized.startswith("."):
        raise ValueError(f"Invalid template_id: {template_id}")
    if not is_valid_template_id(normalized):
        raise ValueError(
            "template_id는 영문 소문자, 숫자, 하이픈만 사용할 수 있어요. "
            "예: general-report"
        )
    return normalized
