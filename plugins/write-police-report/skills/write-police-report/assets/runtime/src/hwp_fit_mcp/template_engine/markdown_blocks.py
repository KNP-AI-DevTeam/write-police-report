"""Mixed prose/markdown-table block parsing for template assembly."""

from __future__ import annotations

from dataclasses import dataclass

from hwp_fit_mcp.editor import MarkdownTableIR, parse_markdown_table_ir


@dataclass(frozen=True)
class TextBlock:
    text: str


@dataclass(frozen=True)
class MarkdownTableBlock:
    markdown: str
    table_ir: MarkdownTableIR


def parse_mixed_markdown_blocks(value: str) -> list[TextBlock | MarkdownTableBlock]:
    """Split prose and GitHub-style pipe tables from a scalar payload value."""

    lines = value.splitlines()
    if not lines:
        return [TextBlock(text=value)]

    blocks: list[TextBlock | MarkdownTableBlock] = []
    text_lines: list[str] = []
    fence_marker: str | None = None
    cursor = 0

    while cursor < len(lines):
        line = lines[cursor]
        stripped = line.strip()
        next_fence_marker = _next_fence_marker(stripped=stripped, current_marker=fence_marker)
        if next_fence_marker != fence_marker:
            text_lines.append(line)
            fence_marker = next_fence_marker
            cursor += 1
            continue

        if fence_marker is None:
            table_capture = _capture_table_block(lines=lines, start_index=cursor)
            if table_capture is not None:
                if text_lines:
                    blocks.append(TextBlock(text="\n".join(text_lines)))
                    text_lines = []
                markdown, next_index, table_ir = table_capture
                blocks.append(MarkdownTableBlock(markdown=markdown, table_ir=table_ir))
                cursor = next_index
                continue

        text_lines.append(line)
        cursor += 1

    if text_lines:
        blocks.append(TextBlock(text="\n".join(text_lines)))
    return blocks or [TextBlock(text=value)]


def split_text_block_into_paragraphs(text: str) -> list[str]:
    """Split a prose block into paragraphs using blank lines as separators."""

    paragraphs: list[str] = []
    current_lines: list[str] = []
    for line in text.splitlines():
        if line.strip():
            current_lines.append(line)
            continue
        if current_lines:
            paragraphs.append("\n".join(current_lines).strip())
            current_lines = []
    if current_lines:
        paragraphs.append("\n".join(current_lines).strip())
    return [paragraph for paragraph in paragraphs if paragraph]


def _capture_table_block(
    *,
    lines: list[str],
    start_index: int,
) -> tuple[str, int, MarkdownTableIR] | None:
    candidate_lines: list[str] = []
    cursor = start_index
    while cursor < len(lines):
        stripped = lines[cursor].strip()
        if not stripped or "|" not in stripped:
            break
        candidate_lines.append(stripped)
        cursor += 1

    if len(candidate_lines) < 3:
        return None

    markdown = "\n".join(candidate_lines)
    try:
        table_ir = parse_markdown_table_ir(markdown)
    except ValueError:
        return None
    if not table_ir.rows:
        return None
    return markdown, cursor, table_ir


def _next_fence_marker(*, stripped: str, current_marker: str | None) -> str | None:
    for marker in ("```", "~~~"):
        if not stripped.startswith(marker):
            continue
        if current_marker is None:
            return marker
        if current_marker == marker:
            return None
    return current_marker
