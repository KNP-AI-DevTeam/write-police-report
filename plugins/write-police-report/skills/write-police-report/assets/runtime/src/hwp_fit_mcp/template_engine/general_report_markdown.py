"""Bullet-oriented markdown parsing for the general report template."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from hwp_fit_mcp.editor import parse_markdown_table
from hwp_fit_mcp.template_engine.markdown_utils import extract_markdown_document
from hwp_fit_mcp.text.section_annotations import split_section_role_annotation

_TITLE_PATTERN = re.compile(r"^\*\*(?P<title>.+?)\*\*$")
_MARKDOWN_HEADING_PATTERN = re.compile(r"^#{1,6}\s+(?P<title>.+?)\s*$")
_HTML_BREAK_PATTERN = re.compile(r"<br\s*/?>", re.IGNORECASE)
_SEPARATOR_PATTERN = re.compile(r"^(?:\*{3,}|-{3,}|_{3,})$")
_APPENDIX_TITLE_PATTERN = re.compile(r"^<\s*붙임(?:\s*\d+)?\s*:\s*(?P<title>.+?)\s*>$")
_LATEX_SYMBOL_PATTERN = re.compile(
    r"\$\s*\\(?P<wrapped_name>rightarrow|to|Rightarrow|leftarrow|Leftarrow|leftrightarrow|Leftrightarrow|cdot|times|uparrow|downarrow|leq|geq)\s*\$"
    r"|\$\s*(?P<wrapped_bare_name>uparrow|downarrow|leq|geq)\s*\$"
    r"|\\(?P<bare_name>rightarrow|to|Rightarrow|leftarrow|Leftarrow|leftrightarrow|Leftrightarrow|cdot|times|uparrow|downarrow|leq|geq)(?![A-Za-z])"
)
_LATEX_SYMBOLS = {
    "rightarrow": "→",
    "to": "→",
    "Rightarrow": "⇒",
    "leftarrow": "←",
    "Leftarrow": "⇐",
    "leftrightarrow": "↔",
    "Leftrightarrow": "⇔",
    "cdot": "·",
    "times": "×",
    "uparrow": "↑",
    "downarrow": "↓",
    "leq": "≤",
    "geq": "≥",
}


def parse_general_report_markdown_payload(
    markdown: str,
    *,
    scalar_overrides: Mapping[str, str] | None = None,
    max_table_body_rows: int | None = 6,
) -> tuple[dict[str, Any], list[str]]:
    """Convert heading/bullet markdown into a nested assembly payload."""

    overrides = dict(scalar_overrides or {})
    warnings: list[str] = []
    normalized_markdown = extract_markdown_document(markdown).lstrip("\ufeff")
    lines = normalized_markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty_lines = [line for line in lines if line.strip()]

    payload: dict[str, Any] = {}
    title = _extract_title(nonempty_lines)
    if title is not None:
        payload["보고서_제목"] = title
    elif "보고서_제목" in overrides:
        payload["보고서_제목"] = overrides["보고서_제목"]
    else:
        warnings.append("문서 제목을 찾지 못했어요. 제목 필드는 비워 두었습니다.")

    for key in ("부서명", "작성일자"):
        if key in overrides:
            payload[key] = overrides[key]

    headline_items: list[dict[str, Any]] = []
    appendix_items: list[dict[str, Any]] = []
    current_target_headlines: list[dict[str, Any]] | None = headline_items
    current_appendix: dict[str, Any] | None = None
    current_headline: dict[str, Any] | None = None
    current_upper_item: dict[str, Any] | None = None
    current_lower_item: dict[str, Any] | None = None
    saw_structured_content = False
    table_counter = 0

    def reset_active_items() -> None:
        nonlocal current_headline, current_upper_item, current_lower_item
        current_headline = None
        current_upper_item = None
        current_lower_item = None

    def append_structured_table(target: dict[str, Any], markdown_table: str) -> bool:
        nonlocal table_counter
        try:
            table_spec = parse_markdown_table(
                markdown_table,
                table_id=f"general-report-source-table-{table_counter}",
                width_policy="measured_text_width",
                repair=True,
                max_body_rows=max_table_body_rows,
            )
        except ValueError:
            warnings.append("표 형식이 맞지 않아 해당 표는 넣지 않았어요.")
            return False
        table_counter += 1
        target.setdefault("tables", []).append(table_spec.model_dump(mode="json"))
        return True

    line_index = 0
    while line_index < len(lines):
        raw_line = lines[line_index]
        stripped = raw_line.strip()
        if not stripped:
            line_index += 1
            continue
        if _is_separator_line(stripped):
            line_index += 1
            continue

        if title is not None:
            title_candidate = _extract_explicit_title(stripped)
            if title_candidate == title:
                line_index += 1
                continue

        if _is_appendix_section_marker(stripped):
            current_target_headlines = None
            current_appendix = None
            reset_active_items()
            saw_structured_content = True
            line_index += 1
            continue

        appendix_title = _extract_appendix_title(stripped)
        if appendix_title is not None:
            current_appendix = {"붙임명": appendix_title, "헤드라인목록": []}
            appendix_items.append(current_appendix)
            current_target_headlines = current_appendix["헤드라인목록"]
            reset_active_items()
            saw_structured_content = True
            line_index += 1
            continue

        table_capture = _capture_markdown_table(lines, start_index=line_index)
        if table_capture is not None:
            table_lines, next_index = table_capture
            table_markdown = "\n".join(table_lines)
            if current_lower_item is not None:
                append_structured_table(current_lower_item, table_markdown)
            elif current_upper_item is not None:
                append_structured_table(current_upper_item, table_markdown)
            elif current_headline is not None:
                current_upper_item = {
                    "_suppress_marker_only_paragraphs": True,
                }
                if append_structured_table(current_upper_item, table_markdown):
                    current_headline.setdefault("상위항목목록", []).append(current_upper_item)
                current_lower_item = None
            elif current_target_headlines is None:
                warnings.append("붙임 제목을 먼저 찾지 못해 표 하나를 문서에 넣지 않았어요.")
            else:
                warnings.append("표를 연결할 상위 항목을 찾지 못해 표 하나를 문서에 넣지 않았어요.")
            saw_structured_content = True
            line_index = next_index
            continue

        heading_text = _strip_marker(_normalize_structural_line(stripped), "□")
        if heading_text is not None:
            heading_text = split_section_role_annotation(heading_text)[0]
            if current_target_headlines is None:
                warnings.append(f"붙임 제목 앞에 있는 헤드라인은 넣지 않았어요: {heading_text}")
                line_index += 1
                continue
            current_headline = {"헤드라인": heading_text, "상위항목목록": []}
            current_target_headlines.append(current_headline)
            current_upper_item = None
            current_lower_item = None
            saw_structured_content = True
            line_index += 1
            continue

        upper_bullet_text = _match_any_marker(
            _normalize_structural_line(stripped),
            ("◦", "∙", "•", "○", "ㅇ"),
        )
        if upper_bullet_text is not None:
            if current_headline is None:
                if current_target_headlines is None:
                    warnings.append(
                        f"붙임 제목 앞에 있는 항목은 넣지 않았어요: {upper_bullet_text}"
                    )
                else:
                    warnings.append(
                        f"연결할 헤드라인이 없어 항목을 넣지 않았어요: {upper_bullet_text}"
                    )
                line_index += 1
                continue
            current_upper_item = {"상위항목": upper_bullet_text}
            current_headline["상위항목목록"].append(current_upper_item)
            current_lower_item = None
            saw_structured_content = True
            line_index += 1
            continue

        lower_bullet_text = _match_any_marker(
            _unescape_leading_bullet(_normalize_structural_line(stripped)),
            ("-", "–", "—", "ㆍ", "·", "▪"),
        )
        if lower_bullet_text is not None:
            if current_upper_item is None:
                warnings.append(
                    f"연결할 상위 항목이 없어 하위 항목을 넣지 않았어요: {lower_bullet_text}"
                )
                line_index += 1
                continue
            current_lower_item = {"하위항목": lower_bullet_text}
            current_upper_item.setdefault("하위항목목록", []).append(current_lower_item)
            saw_structured_content = True
            line_index += 1
            continue

        list_item_text = _match_any_marker(
            _normalize_structural_line(stripped),
            ("▸", "▶", "►", "▹"),
        )
        if list_item_text is not None:
            if current_upper_item is None:
                warnings.append(
                    f"연결할 상위 항목이 없어 목록 항목을 넣지 않았어요: {list_item_text}"
                )
                line_index += 1
                continue
            list_blocks = current_upper_item.setdefault("리스트블록", [])
            if not list_blocks:
                list_blocks.append({"리스트항목목록": []})
            list_blocks[0].setdefault("리스트항목목록", []).append({"리스트항목": list_item_text})
            current_lower_item = None
            saw_structured_content = True
            line_index += 1
            continue

        note_text = _strip_marker(_normalize_structural_line(stripped), "※")
        if note_text is not None:
            if current_lower_item is not None:
                current_lower_item.setdefault("하위_부가설명", []).append(note_text)
            elif current_upper_item is not None:
                current_upper_item.setdefault("상위_부가설명", []).append(note_text)
            else:
                warnings.append(f"연결할 항목이 없어 참고 문구를 넣지 않았어요: {note_text}")
            saw_structured_content = True
            line_index += 1
            continue

        footnote_text = _strip_footnote_marker(_normalize_structural_line(stripped))
        if footnote_text is not None:
            if current_lower_item is not None:
                current_lower_item.setdefault("하위_각주", []).append(footnote_text)
            elif current_upper_item is not None:
                current_upper_item.setdefault("상위_각주", []).append(footnote_text)
            else:
                warnings.append(f"연결할 항목이 없어 각주 문구를 넣지 않았어요: {footnote_text}")
            saw_structured_content = True
            line_index += 1
            continue

        normalized_continuation = _normalize_inline_breaks(stripped)
        if current_lower_item is not None:
            current_lower_item["하위항목"] = (
                f"{current_lower_item['하위항목']} {normalized_continuation}".strip()
            )
        elif current_upper_item is not None:
            current_upper_item["상위항목"] = (
                f"{current_upper_item['상위항목']} {normalized_continuation}".strip()
            )
        elif saw_structured_content:
            warnings.append(
                f"문서 구조에 연결되지 않은 문장은 넣지 않았어요: {normalized_continuation}"
            )
        line_index += 1

    if headline_items:
        payload["본문"] = [{"헤드라인목록": [_drop_empty_values(item) for item in headline_items]}]
    if appendix_items:
        payload["붙임목록"] = [_drop_empty_values(item) for item in appendix_items]

    return _drop_empty_values(payload), warnings


def _extract_title(nonempty_lines: list[str]) -> str | None:
    candidate_title: str | None = None
    for raw_line in nonempty_lines:
        stripped = raw_line.strip()
        if _is_separator_line(stripped):
            continue
        explicit_title = _extract_explicit_title(stripped)
        if explicit_title is not None:
            return explicit_title
        normalized_line = _normalize_structural_line(stripped)
        if _starts_structural_block(normalized_line):
            return candidate_title
        if candidate_title is None:
            candidate_title = _normalize_inline_breaks(stripped).strip()
    return candidate_title


def _capture_markdown_table(lines: list[str], *, start_index: int) -> tuple[list[str], int] | None:
    table_lines: list[str] = []
    cursor = start_index
    while cursor < len(lines):
        stripped = lines[cursor].strip()
        if not stripped.startswith("|"):
            break
        table_lines.append(stripped)
        cursor += 1
    if len(table_lines) < 2:
        return None
    return table_lines, cursor


def _match_any_marker(stripped: str, markers: tuple[str, ...]) -> str | None:
    for marker in markers:
        text = _strip_marker(stripped, marker)
        if text is not None:
            return text
    return None


def _strip_marker(stripped: str, marker: str) -> str | None:
    if not stripped.startswith(marker):
        return None
    return _normalize_inline_breaks(stripped[len(marker) :]).strip()


def _strip_footnote_marker(stripped: str) -> str | None:
    if stripped.startswith("**"):
        return None
    if not stripped.startswith("* "):
        return None
    return _normalize_inline_breaks(stripped[2:]).strip()


def _unescape_leading_bullet(stripped: str) -> str:
    if stripped.startswith("\\-"):
        return f"-{stripped[2:]}"
    return stripped


def _normalize_inline_breaks(text: str) -> str:
    normalized = _HTML_BREAK_PATTERN.sub("\n", text)
    return _LATEX_SYMBOL_PATTERN.sub(_replace_latex_symbol, normalized)


def _replace_latex_symbol(match: re.Match[str]) -> str:
    name = (
        match.group("wrapped_name")
        or match.group("wrapped_bare_name")
        or match.group("bare_name")
    )
    return _LATEX_SYMBOLS[name]


def _extract_explicit_title(stripped: str) -> str | None:
    heading_match = _MARKDOWN_HEADING_PATTERN.match(stripped)
    if heading_match is not None:
        return _normalize_inline_breaks(heading_match.group("title")).strip()

    bold_match = _TITLE_PATTERN.match(stripped)
    if bold_match is None:
        return None

    unwrapped = _normalize_inline_breaks(bold_match.group("title")).strip()
    if _starts_structural_block(unwrapped):
        return None
    return unwrapped


def _normalize_structural_line(stripped: str) -> str:
    bold_match = _TITLE_PATTERN.match(stripped)
    if bold_match is None:
        return stripped
    return _normalize_inline_breaks(bold_match.group("title")).strip()


def _starts_structural_block(stripped: str) -> bool:
    normalized = stripped.strip()
    if not normalized:
        return False
    if normalized.startswith(
        ("□", "◦", "∙", "•", "○", "ㅇ", "-", "–", "—", "ㆍ", "·", "▪", "▸", "▶", "►", "▹", "※", "|")
    ):
        return True
    return (
        _strip_footnote_marker(normalized) is not None
        or _is_appendix_section_marker(normalized)
        or _extract_appendix_title(normalized) is not None
    )


def _is_appendix_section_marker(stripped: str) -> bool:
    return _normalize_structural_line(stripped).strip() == "붙임"


def _extract_appendix_title(stripped: str) -> str | None:
    normalized = _normalize_structural_line(stripped).strip()
    match = _APPENDIX_TITLE_PATTERN.match(normalized)
    if match is None:
        return None
    return _normalize_inline_breaks(match.group("title")).strip()


def _is_separator_line(stripped: str) -> bool:
    normalized = stripped.replace(" ", "")
    return _SEPARATOR_PATTERN.match(normalized) is not None


def _drop_empty_values(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, child in value.items():
            normalized_child = _drop_empty_values(child)
            if normalized_child in (None, "", [], {}):
                continue
            cleaned[key] = normalized_child
        return cleaned
    if isinstance(value, list):
        cleaned_list = [_drop_empty_values(child) for child in value]
        return [child for child in cleaned_list if child not in (None, "", [], {})]
    return value
