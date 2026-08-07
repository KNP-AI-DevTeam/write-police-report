"""Markdown pipe-table adapters for dynamic table generation."""

from __future__ import annotations

import re

from hwp_fit_mcp.editor.table_models import MarkdownTableIR, TableSpec

_HTML_BREAK_PATTERN = re.compile(r"<br\s*/?>", re.IGNORECASE)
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


def parse_markdown_table_ir(
    markdown: str,
    *,
    repair: bool = False,
    max_body_rows: int | None = None,
) -> MarkdownTableIR:
    """Parse a GitHub-style pipe table into a normalized intermediate form."""

    raw_lines = [line.strip() for line in markdown.splitlines() if line.strip()]
    if len(raw_lines) < 2:
        raise ValueError("Markdown table must contain a header row and a separator row.")

    parsed_rows = [_split_pipe_row(_normalize_latex_symbols(line)) for line in raw_lines]
    header = [_normalize_table_cell_breaks(cell) for cell in parsed_rows[0]]
    separator = parsed_rows[1]
    body_start_index = 2
    if not _is_separator_row(separator, expected_columns=len(header)):
        if not repair:
            raise ValueError("Markdown table separator row is invalid.")
        body_start_index = 1

    body_rows = [
        [_normalize_table_cell_breaks(cell) for cell in row]
        for row in parsed_rows[body_start_index:]
    ]
    normalized_body_rows: list[list[str]] = []
    for row_index, row in enumerate(body_rows, start=body_start_index):
        if len(row) != len(header):
            if not repair:
                raise ValueError(
                    "Markdown table row "
                    f"{row_index + 1} has {len(row)} column(s); expected {len(header)}."
                )
            row = _repair_table_row(row, expected_columns=len(header))
        if normalized_body_rows and row == normalized_body_rows[-1]:
            continue
        normalized_body_rows.append(row)
        if max_body_rows is not None and len(normalized_body_rows) >= max_body_rows:
            break

    return MarkdownTableIR(headers=header, rows=normalized_body_rows)


def parse_markdown_table(
    markdown: str,
    *,
    table_id: str = "markdown_table",
    header_row_count: int = 1,
    width_policy: str = "measured_text_width",
    treat_as_char: bool = True,
    repair: bool = False,
    max_body_rows: int | None = None,
) -> TableSpec:
    """Parse a markdown pipe table and return a TableSpec."""

    return parse_markdown_table_ir(
        markdown,
        repair=repair,
        max_body_rows=max_body_rows,
    ).to_table_spec(
        table_id=table_id,
        header_row_count=header_row_count,
        width_policy=width_policy,
        treat_as_char=treat_as_char,
    )


def _repair_table_row(row: list[str], *, expected_columns: int) -> list[str]:
    if expected_columns <= 0:
        return row
    if len(row) < expected_columns:
        return [*row, *([""] * (expected_columns - len(row)))]
    if len(row) == expected_columns:
        return row
    return [*row[: expected_columns - 1], " | ".join(row[expected_columns - 1 :])]


def _split_pipe_row(line: str) -> list[str]:
    cells: list[str] = []
    fragments: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            fragments.append(char)
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "|":
            cells.append("".join(fragments).strip())
            fragments = []
            continue
        fragments.append(char)
    if escaped:
        fragments.append("\\")
    cells.append("".join(fragments).strip())

    if line.startswith("|"):
        cells = cells[1:]
    if line.endswith("|"):
        cells = cells[:-1]
    return cells


def _is_separator_row(row: list[str], *, expected_columns: int) -> bool:
    if len(row) != expected_columns:
        return False
    for cell in row:
        normalized = cell.replace(" ", "")
        if not normalized:
            return False
        stripped = normalized.strip(":")
        if not stripped or any(char != "-" for char in stripped):
            return False
    return True


def _normalize_table_cell_breaks(value: str) -> str:
    normalized = _HTML_BREAK_PATTERN.sub("\n", value)
    return _normalize_latex_symbols(normalized)


def _normalize_latex_symbols(value: str) -> str:
    return _LATEX_SYMBOL_PATTERN.sub(_replace_latex_symbol, value)


def _replace_latex_symbol(match: re.Match[str]) -> str:
    name = (
        match.group("wrapped_name")
        or match.group("wrapped_bare_name")
        or match.group("bare_name")
    )
    return _LATEX_SYMBOLS[name]
