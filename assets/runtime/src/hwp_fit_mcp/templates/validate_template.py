"""Template integrity validation for uploaded HWPX sources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree

from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.templates.inline_repeat_normalizer import normalize_inline_repeat_markers
from hwp_fit_mcp.templates.models import (
    ContainerType,
    TableCellContext,
    TemplateValidationIssue,
    TemplateValidationReport,
)


@dataclass(slots=True)
class _ValidationParagraphContext:
    """Paragraph metadata used for syntax and repeat-marker validation."""

    part_name: str
    section_index: int
    paragraph_index: int
    scope_path: str
    container_type: ContainerType
    table_context: TableCellContext | None
    full_text: str
    control_kind: str | None
    control_block_label: str | None
    control_block_key: str | None


def validate_hwpx_template_integrity(source: Path | str) -> TemplateValidationReport:
    """Validate package structure and template syntax for an HWPX source."""

    source_path = Path(source).expanduser().resolve()
    issues: list[TemplateValidationIssue] = []
    checked_parts: list[str] = []

    if not source_path.exists():
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="source_not_found",
                message=f"Template source does not exist: {source_path}",
            )
        )
        return _build_report(source_path, issues, checked_parts)

    try:
        with ZipFile(source_path) as archive:
            _validate_hwpx_package(source_path, issues)
            paragraph_contexts = _validate_archive(archive, issues, checked_parts)
    except BadZipFile:
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="invalid_zip",
                message="Source file is not a valid HWPX ZIP package.",
            )
        )
        return _build_report(source_path, issues, checked_parts)

    _validate_repeat_blocks(paragraph_contexts, issues)
    return _build_report(source_path, issues, checked_parts)


def format_template_validation_report(report: TemplateValidationReport) -> list[str]:
    """Render a compact human-readable validation summary."""

    lines = [
        (
            f"Template validation {'passed' if report.is_valid else 'failed'} "
            f"with {report.error_count} error(s) and {report.warning_count} warning(s)."
        )
    ]
    for issue in report.issues:
        location_parts: list[str] = []
        if issue.part_name:
            location_parts.append(issue.part_name)
        if issue.scope_path:
            location_parts.append(issue.scope_path)
        location = f" [{' | '.join(location_parts)}]" if location_parts else ""
        lines.append(f"[{issue.severity.upper()}] {issue.code}: {issue.message}{location}")
    return lines


def _build_report(
    source_path: Path,
    issues: list[TemplateValidationIssue],
    checked_parts: list[str],
) -> TemplateValidationReport:
    error_count = sum(1 for issue in issues if issue.severity == "error")
    warning_count = sum(1 for issue in issues if issue.severity == "warning")
    return TemplateValidationReport(
        source_hwpx_path=str(source_path),
        is_valid=error_count == 0,
        error_count=error_count,
        warning_count=warning_count,
        issues=issues,
        checked_parts=checked_parts,
    )


def _validate_hwpx_package(source_path: Path, issues: list[TemplateValidationIssue]) -> None:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    try:
        extract_package_module._validate_hwpx_package(source_path)
    except DocumentReadError:
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="hwpx_package_open_failed",
                message="HWPX package could not be opened for template validation.",
            )
        )


def _validate_archive(
    archive: ZipFile,
    issues: list[TemplateValidationIssue],
    checked_parts: list[str],
) -> list[_ValidationParagraphContext]:
    paragraph_contexts: list[_ValidationParagraphContext] = []

    _read_xml_part_with_report(archive, "Contents/header.xml", issues, checked_parts)
    section_names = sorted(
        (
            name
            for name in archive.namelist()
            if name.startswith("Contents/section") and name.endswith(".xml")
        ),
        key=_section_sort_key,
    )
    if not section_names:
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="missing_section",
                message="No section XML parts found in the HWPX package.",
            )
        )
        return paragraph_contexts

    for section_index, part_name in enumerate(section_names):
        section_root = _read_xml_part_with_report(archive, part_name, issues, checked_parts)
        if section_root is None:
            continue
        normalize_inline_repeat_markers(section_root)
        paragraph_contexts.extend(
            _collect_section_paragraph_contexts(
                section_root=section_root,
                part_name=part_name,
                section_index=section_index,
                issues=issues,
            )
        )
    return paragraph_contexts


def _read_xml_part_with_report(
    archive: ZipFile,
    part_name: str,
    issues: list[TemplateValidationIssue],
    checked_parts: list[str],
) -> etree._Element | None:
    try:
        payload = archive.read(part_name)
    except KeyError:
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="missing_part",
                message=f"Required HWPX part is missing: {part_name}",
                part_name=part_name,
            )
        )
        return None

    try:
        root = etree.fromstring(payload)
    except etree.XMLSyntaxError as exc:
        issues.append(
            TemplateValidationIssue(
                severity="error",
                code="malformed_xml",
                message=f"Malformed XML in {part_name}: {exc.msg}",
                part_name=part_name,
            )
        )
        return None

    checked_parts.append(part_name)
    return root


def _collect_section_paragraph_contexts(
    *,
    section_root: etree._Element,
    part_name: str,
    section_index: int,
    issues: list[TemplateValidationIssue],
) -> list[_ValidationParagraphContext]:
    paragraph_contexts: list[_ValidationParagraphContext] = []
    table_counter = [0]

    for paragraph_index, paragraph in enumerate(section_root.xpath("./hp:p", namespaces=_ns())):
        scope_path = _body_scope_path(section_index, paragraph_index)
        paragraph_contexts.extend(
            _collect_paragraph_context(
                paragraph=paragraph,
                part_name=part_name,
                section_index=section_index,
                paragraph_index=paragraph_index,
                scope_path=scope_path,
                table_context=None,
                table_counter=table_counter,
                issues=issues,
            )
        )
    return paragraph_contexts


def _collect_paragraph_context(
    *,
    paragraph: etree._Element,
    part_name: str,
    section_index: int,
    paragraph_index: int,
    scope_path: str,
    table_context: TableCellContext | None,
    table_counter: list[int],
    issues: list[TemplateValidationIssue],
) -> list[_ValidationParagraphContext]:
    full_text = _paragraph_text(paragraph)
    _validate_paragraph_text(
        full_text=full_text,
        part_name=part_name,
        section_index=section_index,
        paragraph_index=paragraph_index,
        scope_path=scope_path,
        issues=issues,
    )
    control_kind, control_block_label, control_block_key = _parse_block_control_marker(full_text)
    contexts = [
        _ValidationParagraphContext(
            part_name=part_name,
            section_index=section_index,
            paragraph_index=paragraph_index,
            scope_path=scope_path,
            container_type="table_cell" if table_context is not None else "body_paragraph",
            table_context=table_context,
            full_text=full_text,
            control_kind=control_kind,
            control_block_label=control_block_label,
            control_block_key=control_block_key,
        )
    ]

    for run in paragraph.xpath("./hp:run", namespaces=_ns()):
        for child in run:
            local_name = etree.QName(child).localname
            if local_name == "tbl":
                table_counter[0] += 1
                contexts.extend(
                    _collect_table_contexts(
                        table_element=child,
                        part_name=part_name,
                        section_index=section_index,
                        table_index=table_counter[0],
                        parent_scope_path=scope_path,
                        table_counter=table_counter,
                        issues=issues,
                    )
                )
                continue
            if local_name != "ctrl":
                continue
            for control_name in ("header", "footer"):
                for control_index, control in enumerate(
                    child.xpath(f"./hp:{control_name}", namespaces=_ns())
                ):
                    sub_list = _find_child(control, "subList")
                    if sub_list is None:
                        continue
                    for embedded_paragraph_index, embedded_paragraph in enumerate(
                        sub_list.xpath("./hp:p", namespaces=_ns())
                    ):
                        embedded_scope = (
                            f"section_{section_index:03d}/{control_name}_{control_index:03d}/"
                            f"paragraph_{embedded_paragraph_index:04d}"
                        )
                        contexts.extend(
                            _collect_paragraph_context(
                                paragraph=embedded_paragraph,
                                part_name=part_name,
                                section_index=section_index,
                                paragraph_index=embedded_paragraph_index,
                                scope_path=embedded_scope,
                                table_context=None,
                                table_counter=table_counter,
                                issues=issues,
                            )
                        )

    return contexts


def _collect_table_contexts(
    *,
    table_element: etree._Element,
    part_name: str,
    section_index: int,
    table_index: int,
    parent_scope_path: str,
    table_counter: list[int],
    issues: list[TemplateValidationIssue],
) -> list[_ValidationParagraphContext]:
    contexts: list[_ValidationParagraphContext] = []
    table_id = table_element.get("id") or f"table_{table_index:03d}"

    for row_index, row in enumerate(table_element.xpath("./hp:tr", namespaces=_ns())):
        for cell_index, cell in enumerate(row.xpath("./hp:tc", namespaces=_ns())):
            cell_addr = _find_child(cell, "cellAddr")
            cell_span = _find_child(cell, "cellSpan")
            cell_size = _find_child(cell, "cellSz")
            table_context = TableCellContext(
                table_id=table_id,
                table_index=table_index,
                row=_int_attr(cell_addr, "rowAddr", default=row_index),
                col=_int_attr(cell_addr, "colAddr", default=cell_index),
                row_span=_int_attr(cell_span, "rowSpan", default=1),
                col_span=_int_attr(cell_span, "colSpan", default=1),
                name=cell.get("name"),
                width_hwpunit=_int_attr(cell_size, "width"),
                height_hwpunit=_int_attr(cell_size, "height"),
            )
            sub_list = _find_child(cell, "subList")
            if sub_list is None:
                continue
            for nested_paragraph_index, paragraph in enumerate(sub_list.xpath("./hp:p", namespaces=_ns())):
                scope_path = _table_scope_path(
                    section_index,
                    table_context,
                    nested_paragraph_index,
                    parent_scope_path=parent_scope_path,
                )
                contexts.extend(
                    _collect_paragraph_context(
                        paragraph=paragraph,
                        part_name=part_name,
                        section_index=section_index,
                        paragraph_index=nested_paragraph_index,
                        scope_path=scope_path,
                        table_context=table_context,
                        table_counter=table_counter,
                        issues=issues,
                    )
                )
    return contexts


def _validate_paragraph_text(
    *,
    full_text: str,
    part_name: str,
    section_index: int,
    paragraph_index: int,
    scope_path: str,
    issues: list[TemplateValidationIssue],
) -> None:
    for token in _scan_template_tokens(full_text):
        if token["kind"] == "malformed":
            issues.append(
                TemplateValidationIssue(
                    severity="error",
                    code="malformed_placeholder",
                    message=token["message"],
                    part_name=part_name,
                    scope_path=scope_path,
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                )
            )
            continue

        normalized_body = " ".join(token["body"].split())
        if not normalized_body:
            issues.append(
                TemplateValidationIssue(
                    severity="error",
                    code="empty_placeholder_label",
                    message="Placeholder label cannot be empty.",
                    part_name=part_name,
                    scope_path=scope_path,
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                )
            )
            continue

        if normalized_body.startswith(("#", "/")):
            block_name = " ".join(normalized_body[1:].split())
            if not block_name:
                issues.append(
                    TemplateValidationIssue(
                        severity="error",
                        code="empty_block_name",
                        message="Repeat block marker must include a block name.",
                        part_name=part_name,
                        scope_path=scope_path,
                        section_index=section_index,
                        paragraph_index=paragraph_index,
                    )
                )
                continue
            if full_text.strip() != token["raw"]:
                issues.append(
                    TemplateValidationIssue(
                        severity="error",
                        code="invalid_control_marker",
                        message="Repeat block marker must occupy the entire paragraph by itself.",
                        part_name=part_name,
                        scope_path=scope_path,
                        section_index=section_index,
                        paragraph_index=paragraph_index,
                    )
                )
            continue

        label, _ = _parse_placeholder_body(token["body"])
        if label is None:
            issues.append(
                TemplateValidationIssue(
                    severity="error",
                    code="empty_placeholder_label",
                    message="Placeholder label cannot be empty.",
                    part_name=part_name,
                    scope_path=scope_path,
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                )
            )


def _scan_template_tokens(full_text: str) -> list[dict[str, str]]:
    tokens: list[dict[str, str]] = []
    cursor = 0

    while cursor < len(full_text):
        next_open = full_text.find("{{", cursor)
        next_close = full_text.find("}}", cursor)
        if next_close != -1 and (next_open == -1 or next_close < next_open):
            tokens.append(
                {
                    "kind": "malformed",
                    "message": "Found closing placeholder braces without a matching opening '{{'.",
                }
            )
            cursor = next_close + 2
            continue
        if next_open == -1:
            break

        close_index = full_text.find("}}", next_open + 2)
        if close_index == -1:
            tokens.append(
                {
                    "kind": "malformed",
                    "message": "Found opening placeholder braces '{{' without a matching closing '}}'.",
                }
            )
            break

        body = full_text[next_open + 2 : close_index]
        if "{{" in body or "}}" in body:
            tokens.append(
                {
                    "kind": "malformed",
                    "message": "Placeholder token contains nested or malformed braces.",
                }
            )
            cursor = close_index + 2
            continue

        tokens.append({"kind": "token", "raw": full_text[next_open : close_index + 2], "body": body})
        cursor = close_index + 2

    return tokens


def _validate_repeat_blocks(
    paragraph_contexts: list[_ValidationParagraphContext],
    issues: list[TemplateValidationIssue],
) -> None:
    matched_control_scope_paths: set[str] = set()
    reported_signatures: set[tuple[str, str, str | None]] = set()

    body_contexts = [context for context in paragraph_contexts if context.container_type == "body_paragraph"]
    _validate_grouped_repeat_blocks(
        contexts=body_contexts,
        issues=issues,
        matched_control_scope_paths=matched_control_scope_paths,
        reported_signatures=reported_signatures,
        report_unmatched=True,
    )

    table_cell_contexts = [context for context in paragraph_contexts if context.container_type == "table_cell"]
    _validate_grouped_repeat_blocks(
        contexts=table_cell_contexts,
        issues=issues,
        matched_control_scope_paths=matched_control_scope_paths,
        reported_signatures=reported_signatures,
        report_unmatched=False,
    )
    _validate_row_repeat_blocks(
        contexts=table_cell_contexts,
        issues=issues,
        matched_control_scope_paths=matched_control_scope_paths,
        reported_signatures=reported_signatures,
    )

    for context in table_cell_contexts:
        if context.control_kind is None or context.scope_path in matched_control_scope_paths:
            continue
        code = "unmatched_block_start" if context.control_kind == "start" else "unmatched_block_end"
        _append_issue(
            issues,
            reported_signatures,
            code=code,
            message=_control_message(code, context),
            context=context,
        )


def _validate_grouped_repeat_blocks(
    *,
    contexts: list[_ValidationParagraphContext],
    issues: list[TemplateValidationIssue],
    matched_control_scope_paths: set[str],
    reported_signatures: set[tuple[str, str, str | None]],
    report_unmatched: bool,
) -> None:
    grouped_contexts: dict[str, list[_ValidationParagraphContext]] = {}
    for context in sorted(
        contexts,
        key=lambda entry: (
            entry.section_index,
            entry.container_type,
            _parent_scope_path(entry.scope_path),
            entry.paragraph_index,
            entry.scope_path,
        ),
    ):
        grouped_contexts.setdefault(_parent_scope_path(context.scope_path), []).append(context)

    for grouped_items in grouped_contexts.values():
        stack: list[tuple[int, _ValidationParagraphContext]] = []
        for index, context in enumerate(grouped_items):
            if context.control_kind == "start":
                stack.append((index, context))
                continue
            if context.control_kind != "end":
                continue

            if not stack:
                if report_unmatched:
                    _append_issue(
                        issues,
                        reported_signatures,
                        code="unmatched_block_end",
                        message=_control_message("unmatched_block_end", context),
                        context=context,
                    )
                continue

            start_index, start_context = stack[-1]
            if start_context.control_block_key != context.control_block_key:
                _append_issue(
                    issues,
                    reported_signatures,
                    code="mismatched_block_close",
                    message=(
                        "Repeat block closes with a different name than the currently open block: "
                        f"opened '{start_context.control_block_label}', closed '{context.control_block_label}'."
                    ),
                    context=context,
                )
                continue

            stack.pop()
            matched_control_scope_paths.update({start_context.scope_path, context.scope_path})
            body_contexts = [
                candidate for candidate in grouped_items[start_index + 1 : index] if candidate.control_kind is None
            ]
            if not body_contexts:
                _append_issue(
                    issues,
                    reported_signatures,
                    code="empty_repeat_block",
                    message=f"Repeat block '{context.control_block_label}' has no body paragraphs between markers.",
                    context=context,
                )

        if not report_unmatched:
            continue
        for _, start_context in stack:
            _append_issue(
                issues,
                reported_signatures,
                code="unmatched_block_start",
                message=_control_message("unmatched_block_start", start_context),
                context=start_context,
            )


def _validate_row_repeat_blocks(
    *,
    contexts: list[_ValidationParagraphContext],
    issues: list[TemplateValidationIssue],
    matched_control_scope_paths: set[str],
    reported_signatures: set[tuple[str, str, str | None]],
) -> None:
    row_grouped_contexts: dict[str, list[_ValidationParagraphContext]] = {}
    for context in contexts:
        if context.table_context is None:
            continue
        row_grouped_contexts.setdefault(_table_row_scope_path(context.scope_path, context.table_context), []).append(
            context
        )

    for grouped_items in row_grouped_contexts.values():
        sorted_items = sorted(
            grouped_items,
            key=lambda entry: (
                entry.section_index,
                entry.table_context.table_index if entry.table_context else 0,
                entry.table_context.row if entry.table_context else 0,
                entry.table_context.col if entry.table_context else 0,
                entry.paragraph_index,
                entry.scope_path,
            ),
        )
        stack: list[tuple[int, _ValidationParagraphContext]] = []
        for index, context in enumerate(sorted_items):
            if context.control_kind is None or context.scope_path in matched_control_scope_paths:
                continue
            if context.control_kind == "start":
                stack.append((index, context))
                continue
            if not stack:
                _append_issue(
                    issues,
                    reported_signatures,
                    code="unmatched_block_end",
                    message=_control_message("unmatched_block_end", context),
                    context=context,
                )
                continue

            start_index, start_context = stack[-1]
            if start_context.control_block_key != context.control_block_key:
                _append_issue(
                    issues,
                    reported_signatures,
                    code="mismatched_block_close",
                    message=(
                        "Repeat block closes with a different name than the currently open block: "
                        f"opened '{start_context.control_block_label}', closed '{context.control_block_label}'."
                    ),
                    context=context,
                )
                continue
            if _parent_scope_path(start_context.scope_path) == _parent_scope_path(context.scope_path):
                continue

            stack.pop()
            matched_control_scope_paths.update({start_context.scope_path, context.scope_path})
            body_contexts = [
                candidate for candidate in sorted_items[start_index + 1 : index] if candidate.control_kind is None
            ]
            if not body_contexts:
                _append_issue(
                    issues,
                    reported_signatures,
                    code="empty_repeat_block",
                    message=f"Repeat block '{context.control_block_label}' has no body paragraphs between markers.",
                    context=context,
                )


def _append_issue(
    issues: list[TemplateValidationIssue],
    reported_signatures: set[tuple[str, str, str | None]],
    *,
    code: str,
    message: str,
    context: _ValidationParagraphContext,
) -> None:
    signature = (code, context.scope_path, context.part_name)
    if signature in reported_signatures:
        return
    reported_signatures.add(signature)
    issues.append(
        TemplateValidationIssue(
            severity="error",
            code=code,
            message=message,
            part_name=context.part_name,
            scope_path=context.scope_path,
            section_index=context.section_index,
            paragraph_index=context.paragraph_index,
        )
    )


def _control_message(code: str, context: _ValidationParagraphContext) -> str:
    label = context.control_block_label or context.control_block_key or "block"
    if code == "unmatched_block_start":
        return f"Repeat block start marker '{{{{#{label}}}}}' is not closed."
    return f"Repeat block end marker '{{{{/{label}}}}}' does not have a matching start marker."


def _paragraph_text(paragraph: etree._Element) -> str:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    fragments = extract_package_module._collect_paragraph_text_fragments(paragraph)
    return "".join(fragment["text"] for fragment in fragments)


def _ns() -> dict[str, str]:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module.NS


def _parse_block_control_marker(full_text: str) -> tuple[str | None, str | None, str | None]:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._parse_block_control_marker(full_text)


def _parse_placeholder_body(body: str) -> tuple[str | None, str | None]:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._parse_placeholder_body(body)


def _section_sort_key(part_name: str) -> tuple[int, str]:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._section_sort_key(part_name)


def _body_scope_path(section_index: int, paragraph_index: int) -> str:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._body_scope_path(section_index, paragraph_index)


def _table_scope_path(
    section_index: int,
    table_context: TableCellContext,
    paragraph_index: int,
    *,
    parent_scope_path: str | None = None,
) -> str:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._table_scope_path(
        section_index,
        table_context,
        paragraph_index,
        parent_scope_path=parent_scope_path,
    )


def _table_row_scope_path(scope_path: str, table_context: TableCellContext) -> str:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._table_row_scope_path(scope_path, table_context)


def _parent_scope_path(scope_path: str) -> str:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._parent_scope_path(scope_path)


def _find_child(element: etree._Element | None, local_name: str) -> etree._Element | None:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._find_child(element, local_name)


def _int_attr(element: etree._Element | None, name: str, *, default: int = 0) -> int:
    from hwp_fit_mcp.templates import extract_package as extract_package_module

    return extract_package_module._int_attr(element, name, default=default)
