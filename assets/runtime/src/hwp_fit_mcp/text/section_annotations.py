"""Helpers for parser-only section heading annotations."""

from __future__ import annotations

_ROLE_TOKEN_EXTRA_CHARS = {"_", "-"}


def split_section_role_annotation(value: str) -> tuple[str, str | None]:
    """Split a trailing ASCII role annotation from a human section heading.

    LLM-facing Markdown prompts may use headings such as ``도입 [lead]`` where
    the bracketed suffix is parser metadata, not display text.
    """

    text = str(value or "").strip()
    if not text.endswith("]"):
        return text, None

    open_index = text.rfind("[")
    if open_index <= 0:
        return text, None

    heading = text[:open_index].rstrip()
    role = text[open_index + 1 : -1].strip()
    if not heading or not _is_section_role_token(role):
        return text, None

    return heading, role.lower()


def section_heading_has_role_annotation(value: str) -> bool:
    """Return whether *value* ends with a parser role annotation."""

    return split_section_role_annotation(value)[1] is not None


def _is_section_role_token(value: str) -> bool:
    if not value:
        return False

    first = value[0]
    if not first.isascii() or not first.isalpha() or not first.islower():
        return False

    for char in value[1:]:
        if not char.isascii():
            return False
        if char.isdigit() or char in _ROLE_TOKEN_EXTRA_CHARS:
            continue
        if char.isalpha() and char.islower():
            continue
        return False
    return True
