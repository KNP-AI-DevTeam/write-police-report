"""Date parsing and normalization helpers for template assembly."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
import re

KOREAN_WEEKDAY_LABELS = ("월", "화", "수", "목", "금", "토", "일")
RIGHT_SINGLE_QUOTATION_MARK = "’"

_DATE_PATTERN = re.compile(
    r"""
    (?<!\d)
    (?:(?P<quote>[’'‘])\s*)?
    (?P<year>\d{2}|\d{4})
    \s*
    (?:
        [./-]\s*(?P<month_numeric>\d{1,2})\s*[./-]\s*(?P<day_numeric>\d{1,2})(?:\s*\.)?
        |
        년\s*(?P<month_korean>\d{1,2})\s*월\s*(?P<day_korean>\d{1,2})(?:\s*일)?
    )
    (?:\s*\((?P<weekday>[월화수목금토일])\))?
    (?!\d)
    """,
    re.VERBOSE,
)
_MISSING_YEAR_DATE_PATTERN = re.compile(
    r"""
    (?<![\d./-])
    (?P<month>\d{1,2})
    \s*
    (?:
        [./-]\s*
        |
        월\s*
    )
    (?P<day>\d{1,2})
    (?:\s*(?:\.|일))?
    (?!\s*[./-]\s*\d)
    """,
    re.VERBOSE,
)
_DATE_CONTEXT_PATTERN = re.compile(
    r"(일시|일자|날짜|일정|시점|예정|보도|배포|온라인|방송|행사|회의|기간)"
)
_EXPLICIT_YEAR_PREFIX_PATTERN = re.compile(r"(?:[’'‘]\s*)?(?:\d{2}|\d{4})\s*[./-]\s*$")


@dataclass(frozen=True)
class DateNormalizationResult:
    """Result for reference-date based date normalization."""

    text: str
    changed: bool = False
    warnings: tuple[str, ...] = ()
    replacements: tuple[dict[str, str], ...] = ()


def format_general_report_date(value: date | datetime) -> str:
    """Return *value* in the canonical 일반보고 date format."""

    target_date = value.date() if isinstance(value, datetime) else value
    weekday_label = KOREAN_WEEKDAY_LABELS[target_date.weekday()]
    return (
        f"{RIGHT_SINGLE_QUOTATION_MARK}"
        f"{target_date.year % 100:02d}. "
        f"{target_date.month}. "
        f"{target_date.day}. "
        f"({weekday_label})"
    )


def format_press_release_date(value: date | datetime) -> str:
    """Return *value* in the canonical 보도자료 date format."""

    target_date = value.date() if isinstance(value, datetime) else value
    weekday_label = KOREAN_WEEKDAY_LABELS[target_date.weekday()]
    return (
        f"{target_date.year}. "
        f"{target_date.month}. "
        f"{target_date.day}. "
        f"({weekday_label})"
    )


def normalize_dates_in_text(text: str, *, reference_date: date | datetime | None = None) -> str:
    """Normalize recognized Korean date strings within *text*."""

    return normalize_dates_in_text_with_diagnostics(
        text,
        reference_date=reference_date,
    ).text


def normalize_press_release_dates_in_text(
    text: str,
    *,
    reference_date: date | datetime | None = None,
) -> str:
    """Normalize recognized date strings using the 보도자료 date format."""

    return normalize_press_release_dates_in_text_with_diagnostics(
        text,
        reference_date=reference_date,
    ).text


def normalize_dates_in_text_with_diagnostics(
    text: str,
    *,
    reference_date: date | datetime | None = None,
) -> DateNormalizationResult:
    """Normalize 일반보고 date strings and report reference-year assumptions."""

    return _normalize_dates_in_text_with_formatter(
        text,
        format_general_report_date,
        reference_date=reference_date,
    )


def normalize_press_release_dates_in_text_with_diagnostics(
    text: str,
    *,
    reference_date: date | datetime | None = None,
) -> DateNormalizationResult:
    """Normalize 보도자료 date strings and report reference-year assumptions."""

    return _normalize_dates_in_text_with_formatter(
        text,
        format_press_release_date,
        reference_date=reference_date,
    )


def _normalize_dates_in_text_with_formatter(
    text: str,
    formatter: Callable[[date | datetime], str],
    *,
    reference_date: date | datetime | None = None,
) -> DateNormalizationResult:
    warnings: list[str] = []
    replacements: list[dict[str, str]] = []
    resolved_reference_date = (
        reference_date.date() if isinstance(reference_date, datetime) else reference_date
    )

    if resolved_reference_date is not None:
        text = _normalize_missing_year_dates(
            text,
            formatter=formatter,
            reference_date=resolved_reference_date,
            warnings=warnings,
            replacements=replacements,
        )

    before_explicit = text

    def _replace(match: re.Match[str]) -> str:
        normalized = _match_to_date(match)
        if normalized is None:
            return match.group(0)
        return formatter(normalized)

    text = _DATE_PATTERN.sub(_replace, text)
    return DateNormalizationResult(
        text=text,
        changed=bool(replacements) or text != before_explicit,
        warnings=tuple(dict.fromkeys(warnings)),
        replacements=tuple(replacements),
    )


def _normalize_missing_year_dates(
    text: str,
    *,
    formatter: Callable[[date | datetime], str],
    reference_date: date,
    warnings: list[str],
    replacements: list[dict[str, str]],
) -> str:
    def _replace(match: re.Match[str]) -> str:
        if not _missing_year_date_has_context(text, match):
            return match.group(0)
        month = int(match.group("month"))
        day = int(match.group("day"))
        try:
            resolved = date(reference_date.year, month, day)
        except ValueError:
            warnings.append(
                f"날짜로 보기 어려운 값은 원문대로 두었어요: {match.group(0).strip()}"
            )
            return match.group(0)
        replacement = formatter(resolved)
        if replacement != match.group(0):
            replacements.append(
                {
                    "original": match.group(0),
                    "normalized": replacement,
                    "year_source": "reference_date",
                    "reference_date": reference_date.isoformat(),
                }
            )
            warnings.append(
                f"연도가 없어 작성 기준 연도 {reference_date.year}년으로 해석했어요."
            )
        return replacement

    return _MISSING_YEAR_DATE_PATTERN.sub(_replace, text)


def _missing_year_date_has_context(text: str, match: re.Match[str]) -> bool:
    line_start = text.rfind("\n", 0, match.start()) + 1
    prefix = text[line_start : match.start()]
    if _EXPLICIT_YEAR_PREFIX_PATTERN.search(prefix[-12:]):
        return False
    return bool(_DATE_CONTEXT_PATTERN.search(prefix[-24:]))


def _match_to_date(match: re.Match[str]) -> date | None:
    year = _expand_year(int(match.group("year")))
    month_text = match.group("month_numeric") or match.group("month_korean")
    day_text = match.group("day_numeric") or match.group("day_korean")
    if month_text is None or day_text is None:
        return None
    month = int(month_text)
    day = int(day_text)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _expand_year(year: int) -> int:
    if year >= 100:
        return year
    return 2000 + year if year < 70 else 1900 + year
