"""Small helpers shared by Markdown-backed generation paths."""

from __future__ import annotations

import re

_MARKDOWN_FENCE_PATTERN = re.compile(
    r"^\s*```(?:md|markdown)?[ \t]*\n(?P<body>.*?)(?:\n```)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def extract_markdown_document(value: str) -> str:
    """Return Markdown body text, accepting an optional single fenced block."""

    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    match = _MARKDOWN_FENCE_PATTERN.match(text)
    if match is not None:
        return match.group("body").strip()
    if text.lower().startswith("markdown\n"):
        return text.split("\n", 1)[1].strip()
    return text
