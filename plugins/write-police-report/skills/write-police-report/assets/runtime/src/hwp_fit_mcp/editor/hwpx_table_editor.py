"""Materialize dynamic N*M tables from a prototype HWPX sample."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any, Literal
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.domain import StyleProfile
from hwp_fit_mcp.editor.default_table_style import default_table_style_path
from hwp_fit_mcp.editor.table_models import TableSpec
from hwp_fit_mcp.editor.xml_utils import (
    NS,
    PARA_NS,
    build_preview_text,
    find_child,
    int_attr,
    refresh_table_dimensions,
    section_sort_key,
    strip_ancestor_table_host_linesegarrays_for_node,
    strip_linesegarray,
    sync_ref_list_item_count,
    update_content_hpf_modified_date,
)
from hwp_fit_mcp.errors import DocumentReadError
from hwp_fit_mcp.layout.base_calculator import calculate_text_width

HEAD_NS = "http://www.hancom.co.kr/hwpml/2011/head"
_DEFAULT_TABLE_STYLE_PROFILE = StyleProfile(font="맑은 고딕", size_pt=11.0, spacing=0, ratio=100)
_BOLD_DELIMITER_PATTERN = re.compile(r"\*\*")
_MIN_CONTENT_WIDTH_TOKENS = ("가가가가", "WWWW")
_HWPUNIT_PER_PT = 100
_MEASURED_TEXT_WIDTH_SAFETY_RATIO = 0.02
_MEASURED_TEXT_WIDTH_MIN_SAFETY_HWPUNIT = 240


@dataclass(frozen=True)
class _CellMeasurementProfile:
    style_profile: StyleProfile
    horizontal_margin_hwpunit: int


@dataclass(frozen=True)
class _RowPrototype:
    row_element: etree._Element
    left_cell: etree._Element
    middle_cell: etree._Element
    right_cell: etree._Element
    height_hwpunit: int


@dataclass(frozen=True)
class _DynamicTablePrototype:
    table_width_hwpunit: int
    table_height_hwpunit: int
    sample_row_height_sum_hwpunit: int
    sample_row_count: int
    sample_col_count: int
    sample_cells: tuple[tuple[etree._Element, ...], ...]
    sample_cell_measurements: tuple[tuple[_CellMeasurementProfile, ...], ...]
    row_prototypes: tuple[_RowPrototype, ...]
    header_row: _RowPrototype
    first_body_row: _RowPrototype
    middle_body_row: _RowPrototype
    last_body_row: _RowPrototype


def materialize_table_from_spec(
    source: str | Path | None,
    table_spec: TableSpec,
    *,
    output_path: str | Path | None = None,
    table_width_hwpunit: int | None = None,
    table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = None,
) -> Path:
    """Generate a new HWPX artifact by resizing the first prototype table."""

    with _resolved_table_style_source_path(source) as (source_path, uses_default_source):
        resolved_output_path = _resolve_output_path(
            source_path=source_path,
            table_id=table_spec.table_id,
            output_path=output_path,
            uses_default_source=uses_default_source,
        )

        try:
            with ZipFile(source_path) as archive:
                archive_entries = {
                    info.filename: archive.read(info.filename) for info in archive.infolist()
                }
                header_root = etree.fromstring(archive_entries["Contents/header.xml"])
                section_names = sorted(
                    (
                        name
                        for name in archive_entries
                        if name.startswith("Contents/section") and name.endswith(".xml")
                    ),
                    key=section_sort_key,
                )
                if not section_names:
                    raise DocumentReadError(f"No section XML parts found in {source_path}")
                section_roots = [etree.fromstring(archive_entries[name]) for name in section_names]
        except DocumentReadError:
            raise
        except Exception as exc:
            raise DocumentReadError(
                f"Failed to open HWPX source for table generation: {source_path}"
            ) from exc

        table_element = _find_first_top_level_table(section_roots)
        if table_element is None:
            raise DocumentReadError(f"No top-level table was found in `{source_path.name}`.")

        prototype = _extract_dynamic_table_prototype(
            header_root=header_root,
            table_element=table_element,
        )
        border_fill_parent = _find_border_fill_parent(header_root)
        if border_fill_parent is None:
            raise DocumentReadError("HWPX header does not contain a borderFill parent list.")

        _rewrite_table_from_spec(
            header_root=header_root,
            section_roots=section_roots,
            table_element=table_element,
            table_spec=table_spec,
            prototype=prototype,
            table_width_hwpunit=table_width_hwpunit,
            table_horz_align=table_horz_align,
        )

        preview_text = build_preview_text(section_roots)
        updated_content_hpf = update_content_hpf_modified_date(
            archive_entries.get("Contents/content.hpf")
        )

        resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(source_path) as archive, ZipFile(resolved_output_path, "w") as output_archive:
            for info in archive.infolist():
                if info.filename == "Contents/header.xml":
                    output_archive.writestr(
                        info,
                        etree.tostring(
                            header_root, encoding="UTF-8", xml_declaration=True, standalone=True
                        ),
                    )
                    continue
                if info.filename in section_names:
                    section_index = section_names.index(info.filename)
                    output_archive.writestr(
                        info,
                        etree.tostring(
                            section_roots[section_index],
                            encoding="UTF-8",
                            xml_declaration=True,
                            standalone=True,
                        ),
                    )
                    continue
                if info.filename == "Preview/PrvText.txt":
                    output_archive.writestr(info, preview_text.encode("utf-8"))
                    continue
                if info.filename == "Contents/content.hpf" and updated_content_hpf is not None:
                    output_archive.writestr(info, updated_content_hpf)
                    continue
                output_archive.writestr(info, archive.read(info.filename))

        return resolved_output_path


def render_table_host_paragraph_from_spec(
    source: str | Path | None,
    table_spec: TableSpec,
    *,
    table_width_hwpunit: int | None = None,
    table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = None,
) -> tuple[etree._Element, etree._Element]:
    """Render a dynamic table in-memory and return ``(header_root, host_paragraph)``."""

    with _resolved_table_style_source_path(source) as (source_path, _):
        try:
            with ZipFile(source_path) as archive:
                header_root = etree.fromstring(archive.read("Contents/header.xml"))
                section_names = sorted(
                    (
                        info.filename
                        for info in archive.infolist()
                        if info.filename.startswith("Contents/section")
                        and info.filename.endswith(".xml")
                    ),
                    key=section_sort_key,
                )
                if not section_names:
                    raise DocumentReadError(f"No section XML parts found in {source_path}")
                section_roots = [etree.fromstring(archive.read(name)) for name in section_names]
        except DocumentReadError:
            raise
        except Exception as exc:
            raise DocumentReadError(
                f"Failed to open HWPX source for table rendering: {source_path}"
            ) from exc

        table_element = _find_first_top_level_table(section_roots)
        if table_element is None:
            raise DocumentReadError(f"No top-level table was found in `{source_path.name}`.")

        prototype = _extract_dynamic_table_prototype(
            header_root=header_root,
            table_element=table_element,
        )
        _rewrite_table_from_spec(
            header_root=header_root,
            section_roots=section_roots,
            table_element=table_element,
            table_spec=table_spec,
            prototype=prototype,
            table_width_hwpunit=table_width_hwpunit,
            table_horz_align=table_horz_align,
        )

        host_paragraph = _find_host_paragraph(table_element)
        if host_paragraph is None:
            raise DocumentReadError("Failed to resolve a host paragraph for the rendered table.")

        return header_root, deepcopy(host_paragraph)


def estimate_table_content_width_hwpunit(
    source: str | Path | None,
    table_spec: TableSpec,
    *,
    max_width_hwpunit: int | None = None,
) -> int:
    """Estimate natural table width from cell text and cap it to the available body width."""

    with _resolved_table_style_source_path(source) as (source_path, _):
        try:
            with ZipFile(source_path) as archive:
                header_root = etree.fromstring(archive.read("Contents/header.xml"))
                section_names = sorted(
                    (
                        info.filename
                        for info in archive.infolist()
                        if info.filename.startswith("Contents/section")
                        and info.filename.endswith(".xml")
                    ),
                    key=section_sort_key,
                )
                if not section_names:
                    raise DocumentReadError(f"No section XML parts found in {source_path}")
                section_roots = [etree.fromstring(archive.read(name)) for name in section_names]
        except DocumentReadError:
            raise
        except Exception as exc:
            raise DocumentReadError(
                f"Failed to open HWPX source for table width estimation: {source_path}"
            ) from exc

        table_element = _find_first_top_level_table(section_roots)
        if table_element is None:
            raise DocumentReadError(f"No top-level table was found in `{source_path.name}`.")

        prototype = _extract_dynamic_table_prototype(
            header_root=header_root,
            table_element=table_element,
        )
        estimated_width_hwpunit = _estimate_measured_content_width_hwpunit(
            prototype=prototype,
            rows=table_spec.rows,
            header_row_count=table_spec.header_row_count,
        )
        if max_width_hwpunit is not None and max_width_hwpunit > 0:
            estimated_width_hwpunit = min(estimated_width_hwpunit, int(max_width_hwpunit))
        return max(estimated_width_hwpunit, 1)


def _resolve_output_path(
    *,
    source_path: Path,
    table_id: str,
    output_path: str | Path | None,
    uses_default_source: bool,
) -> Path:
    if output_path is not None:
        return Path(output_path)
    if uses_default_source:
        return Path.cwd() / "output" / f"{source_path.stem}_{table_id}.hwpx"
    return source_path.parent / "output" / f"{source_path.stem}_{table_id}.hwpx"


@contextmanager
def _resolved_table_style_source_path(source: str | Path | None):
    if source is None:
        with default_table_style_path() as source_path:
            yield source_path, True
        return

    source_path = Path(source)
    if not source_path.exists():
        raise DocumentReadError(f"HWPX source does not exist: {source_path}")
    if source_path.suffix.lower() != ".hwpx":
        raise DocumentReadError(
            f"Dynamic table generation requires an HWPX source: {source_path}"
        )
    yield source_path, False


def _find_first_top_level_table(section_roots: list[etree._Element]) -> etree._Element | None:
    for section_root in section_roots:
        tables = section_root.xpath(".//hp:tbl[not(ancestor::hp:tbl)]", namespaces=NS)
        if tables:
            return tables[0]
    return None


def _extract_dynamic_table_prototype(
    *, header_root: etree._Element, table_element: etree._Element
) -> _DynamicTablePrototype:
    rows = table_element.xpath("./hp:tr", namespaces=NS)
    if len(rows) < 3:
        raise DocumentReadError("Prototype table must contain at least three rows.")
    first_row_cells = rows[0].xpath("./hp:tc", namespaces=NS)
    if len(first_row_cells) < 3:
        raise DocumentReadError("Prototype table must contain at least three columns.")

    row_prototypes = [_row_prototype_from_element(row) for row in rows]
    sample_cells = tuple(tuple(row.xpath("./hp:tc", namespaces=NS)) for row in rows)
    sample_cell_measurements = _build_sample_cell_measurements(
        header_root=header_root,
        sample_cells=sample_cells,
    )
    table_size = find_child(table_element, "sz")
    if table_size is None:
        raise DocumentReadError("Prototype table is missing hp:sz.")
    table_width_hwpunit = int_attr(table_size, "width")
    table_height_hwpunit = int_attr(table_size, "height")
    sample_row_height_sum_hwpunit = sum(row.height_hwpunit for row in row_prototypes)

    first_body_row, middle_body_row, last_body_row = _resolve_body_row_prototypes(row_prototypes)

    return _DynamicTablePrototype(
        table_width_hwpunit=table_width_hwpunit,
        table_height_hwpunit=table_height_hwpunit,
        sample_row_height_sum_hwpunit=sample_row_height_sum_hwpunit,
        sample_row_count=len(rows),
        sample_col_count=len(sample_cells[0]),
        sample_cells=sample_cells,
        sample_cell_measurements=sample_cell_measurements,
        row_prototypes=tuple(row_prototypes),
        header_row=row_prototypes[0],
        first_body_row=first_body_row,
        middle_body_row=middle_body_row,
        last_body_row=last_body_row,
    )


def _resolve_body_row_prototypes(
    row_prototypes: list[_RowPrototype],
) -> tuple[_RowPrototype, _RowPrototype, _RowPrototype]:
    body_rows = row_prototypes[1:]
    if not body_rows:
        raise DocumentReadError("Prototype table must contain at least one body row.")
    first_body_row = body_rows[0]
    middle_body_row = body_rows[1] if len(body_rows) >= 3 else body_rows[0]
    last_body_row = body_rows[-1]
    return first_body_row, middle_body_row, last_body_row


def _row_prototype_from_element(row_element: etree._Element) -> _RowPrototype:
    cells = row_element.xpath("./hp:tc", namespaces=NS)
    middle_index = 1 if len(cells) > 2 else len(cells) // 2
    return _RowPrototype(
        row_element=row_element,
        left_cell=cells[0],
        middle_cell=cells[middle_index],
        right_cell=cells[-1],
        height_hwpunit=int_attr(find_child(cells[0], "cellSz"), "height"),
    )


def _rewrite_table_from_spec(
    *,
    header_root: etree._Element,
    section_roots: list[etree._Element],
    table_element: etree._Element,
    table_spec: TableSpec,
    prototype: _DynamicTablePrototype,
    table_width_hwpunit: int | None = None,
    table_horz_align: Literal["LEFT", "CENTER", "RIGHT"] | None = None,
) -> None:
    style_catalog = _build_style_catalog(header_root)
    row_count = len(table_spec.rows)
    col_count = len(table_spec.rows[0])
    row_templates = [
        _select_row_prototype(
            prototype,
            row_index=row_index,
            row_count=row_count,
            header_row_count=table_spec.header_row_count,
        )
        for row_index in range(row_count)
    ]
    resolved_table_width_hwpunit = prototype.table_width_hwpunit
    if table_width_hwpunit is not None:
        resolved_table_width_hwpunit = max(int(table_width_hwpunit), 1)
    column_widths_hwpunit = _resolve_column_widths_hwpunit(
        prototype=prototype,
        table_spec=table_spec,
        total_width_hwpunit=resolved_table_width_hwpunit,
    )
    row_heights_hwpunit = _resolve_row_heights_hwpunit(
        prototype=prototype,
        table_spec=table_spec,
        row_templates=row_templates,
        column_widths_hwpunit=column_widths_hwpunit,
    )

    border_fill_cache: dict[tuple[str, str, str | None, str | None, str | None, str | None], str] = {}

    for row in list(table_element.xpath("./hp:tr", namespaces=NS)):
        table_element.remove(row)

    for row_index, (row_values, row_template) in enumerate(
        zip(table_spec.rows, row_templates, strict=True)
    ):
        row_clone = deepcopy(row_template.row_element)
        for cell in list(row_clone.xpath("./hp:tc", namespaces=NS)):
            row_clone.remove(cell)

        for col_index, cell_value in enumerate(row_values):
            cell_align = (
                table_spec.cell_aligns[row_index][col_index]
                if table_spec.cell_aligns is not None
                else None
            )
            cell_clone = _build_cell_clone(
                header_root=header_root,
                style_catalog=style_catalog,
                border_fill_cache=border_fill_cache,
                prototype=prototype,
                row_template=row_template,
                row_index=row_index,
                row_count=row_count,
                col_index=col_index,
                col_count=col_count,
                value=cell_value,
                width_hwpunit=column_widths_hwpunit[col_index],
                height_hwpunit=row_heights_hwpunit[row_index],
                header_row_count=table_spec.header_row_count,
                header_col_count=table_spec.header_col_count,
                style_transform=table_spec.style_transform,
                align=cell_align,
            )
            row_clone.append(cell_clone)
        table_element.append(row_clone)

    table_size = find_child(table_element, "sz")
    if table_size is not None:
        table_size.set("width", str(resolved_table_width_hwpunit))
        generated_height_hwpunit = sum(row_heights_hwpunit)
        if generated_height_hwpunit > 0:
            table_size.set("height", str(generated_height_hwpunit))

    table_pos = find_child(table_element, "pos")
    if table_pos is not None:
        table_pos.set("treatAsChar", "1" if table_spec.treat_as_char else "0")
        if table_horz_align is not None:
            table_pos.set("horzAlign", table_horz_align)

    refresh_table_dimensions(section_roots)

    for paragraph in table_element.xpath(".//hp:p", namespaces=NS):
        strip_linesegarray(paragraph)
    host_paragraph = _find_host_paragraph(table_element)
    if host_paragraph is not None:
        strip_linesegarray(host_paragraph)
        strip_ancestor_table_host_linesegarrays_for_node(host_paragraph)


def _select_row_prototype(
    prototype: _DynamicTablePrototype,
    *,
    row_index: int,
    row_count: int,
    header_row_count: int,
) -> _RowPrototype:
    if row_count <= prototype.sample_row_count:
        return prototype.row_prototypes[row_index]

    if row_index < header_row_count:
        return prototype.header_row

    body_count = row_count - header_row_count
    body_index = row_index - header_row_count
    if body_count <= 1:
        return prototype.first_body_row
    if body_index == 0:
        return prototype.first_body_row
    if body_index == body_count - 1:
        return prototype.last_body_row
    return prototype.middle_body_row


def _source_row_index(
    *,
    prototype: _DynamicTablePrototype,
    row_index: int,
    row_count: int,
    header_row_count: int,
) -> int:
    if row_count <= prototype.sample_row_count:
        return row_index

    if row_index < header_row_count:
        return 0

    body_count = row_count - header_row_count
    body_index = row_index - header_row_count
    if body_count <= 1:
        return 1
    if body_index == 0:
        return 1
    if body_index == body_count - 1:
        return prototype.sample_row_count - 1
    middle_source_row_index = 2 if prototype.sample_row_count >= 4 else 1
    return min(middle_source_row_index, prototype.sample_row_count - 1)


def _source_col_index(
    *,
    prototype: _DynamicTablePrototype,
    col_index: int,
    col_count: int,
) -> int:
    if col_count <= prototype.sample_col_count:
        return col_index
    if col_index == 0:
        return 0
    if col_index == col_count - 1:
        return prototype.sample_col_count - 1
    return min(1, prototype.sample_col_count - 1)


def _build_cell_clone(
    *,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    border_fill_cache: dict[tuple[str, str, str | None, str | None, str | None, str | None], str],
    prototype: _DynamicTablePrototype,
    row_template: _RowPrototype,
    row_index: int,
    row_count: int,
    col_index: int,
    col_count: int,
    value: str,
    width_hwpunit: int,
    height_hwpunit: int,
    header_row_count: int,
    header_col_count: int,
    style_transform: str,
    align: str | None,
) -> etree._Element:
    if style_transform == "transpose":
        source_row_index = _source_row_index(
            prototype=prototype,
            row_index=col_index,
            row_count=col_count,
            header_row_count=header_col_count,
        )
        source_col_index = _source_col_index(
            prototype=prototype,
            col_index=row_index,
            col_count=row_count,
        )
    else:
        source_row_index = _source_row_index(
            prototype=prototype,
            row_index=row_index,
            row_count=row_count,
            header_row_count=header_row_count,
        )
        source_col_index = _source_col_index(
            prototype=prototype,
            col_index=col_index,
            col_count=col_count,
        )
    base_cell = prototype.sample_cells[source_row_index][source_col_index]
    cell_clone = deepcopy(base_cell)

    top_edge_cell: etree._Element | None = None
    left_edge_cell: etree._Element | None = None
    right_edge_cell: etree._Element | None = None
    bottom_edge_cell: etree._Element | None = None

    if style_transform == "transpose":
        if row_index == 0:
            top_edge_cell = prototype.sample_cells[source_row_index][0]
        if row_index == row_count - 1:
            bottom_edge_cell = prototype.sample_cells[source_row_index][-1]
        if col_index == 0:
            left_edge_cell = prototype.sample_cells[0][source_col_index]
        if col_index == col_count - 1:
            right_edge_cell = prototype.sample_cells[-1][source_col_index]
    else:
        if row_index == 0:
            top_edge_cell = prototype.sample_cells[0][source_col_index]
        if row_index == row_count - 1:
            bottom_edge_cell = prototype.sample_cells[-1][source_col_index]
        if col_index == 0:
            left_edge_cell = prototype.sample_cells[source_row_index][0]
        if col_index == col_count - 1:
            right_edge_cell = prototype.sample_cells[source_row_index][-1]

    cell_border_fill_id = _resolve_cell_border_fill_id(
        header_root=header_root,
        cache=border_fill_cache,
        base_cell=base_cell,
        top_edge_cell=top_edge_cell,
        left_edge_cell=left_edge_cell,
        right_edge_cell=right_edge_cell,
        bottom_edge_cell=bottom_edge_cell,
        edge_transform=style_transform,
    )
    if cell_border_fill_id is not None:
        cell_clone.set("borderFillIDRef", cell_border_fill_id)

    cell_addr = find_child(cell_clone, "cellAddr")
    if cell_addr is not None:
        cell_addr.set("rowAddr", str(row_index))
        cell_addr.set("colAddr", str(col_index))
    cell_span = find_child(cell_clone, "cellSpan")
    if cell_span is not None:
        cell_span.set("rowSpan", "1")
        cell_span.set("colSpan", "1")
    cell_size = find_child(cell_clone, "cellSz")
    if cell_size is not None:
        cell_size.set("width", str(width_hwpunit))
        cell_size.set("height", str(height_hwpunit))

    _rewrite_cell_text(
        cell_clone,
        str(value),
        header_root=header_root,
        style_catalog=style_catalog,
        align=align,
    )
    return cell_clone


def _column_role(*, col_index: int, col_count: int) -> str:
    if col_count == 1:
        return "single"
    if col_index == 0:
        return "left"
    if col_index == col_count - 1:
        return "right"
    return "middle"


def _cell_for_role(row_template: _RowPrototype, role: str) -> etree._Element:
    if role in {"single", "left"}:
        return row_template.left_cell
    if role == "right":
        return row_template.right_cell
    return row_template.middle_cell


def _rewrite_cell_text(
    cell: etree._Element,
    value: str,
    *,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
    align: str | None = None,
) -> None:
    sub_list = find_child(cell, "subList")
    if sub_list is None:
        sub_list = etree.Element(f"{{{PARA_NS}}}subList")
        cell.insert(0, sub_list)

    paragraphs = sub_list.xpath("./hp:p", namespaces=NS)
    if paragraphs:
        paragraph = paragraphs[0]
        for extra_paragraph in paragraphs[1:]:
            sub_list.remove(extra_paragraph)
    else:
        paragraph = etree.Element(f"{{{PARA_NS}}}p")
        sub_list.append(paragraph)

    if align is not None:
        aligned_para_pr_id = _resolve_aligned_para_pr_id(
            base_para_pr_id_ref=paragraph.get("paraPrIDRef"),
            align=align,
            header_root=header_root,
            style_catalog=style_catalog,
        )
        if aligned_para_pr_id is not None:
            paragraph.set("paraPrIDRef", aligned_para_pr_id)

    runs = paragraph.xpath("./hp:run", namespaces=NS)
    if runs:
        run = runs[0]
        for extra_run in runs[1:]:
            paragraph.remove(extra_run)
    else:
        run = etree.Element(f"{{{PARA_NS}}}run")
        paragraph.append(run)

    base_char_pr_id_ref = run.get("charPrIDRef")
    for child in list(run):
        run.remove(child)

    fragments = _parse_markdown_bold_fragments(value)
    inserted_runs: list[etree._Element] = []
    for fragment_index, (fragment_text, bold) in enumerate(fragments):
        if not fragment_text:
            continue
        run_element = run if fragment_index == 0 else deepcopy(run)
        char_pr_id_ref = _resolve_bold_char_pr_id(
            base_char_pr_id_ref=base_char_pr_id_ref,
            bold=bold,
            header_root=header_root,
            style_catalog=style_catalog,
        )
        if char_pr_id_ref is None:
            run_element.attrib.pop("charPrIDRef", None)
        else:
            run_element.set("charPrIDRef", char_pr_id_ref)
        text_node = etree.Element(f"{{{PARA_NS}}}t")
        _set_text_node_content(text_node, fragment_text)
        run_element.append(text_node)
        inserted_runs.append(run_element)

    if not inserted_runs:
        text_node = etree.Element(f"{{{PARA_NS}}}t")
        _set_text_node_content(text_node, "")
        run.append(text_node)
        inserted_runs.append(run)

    for run_index, run_element in enumerate(inserted_runs):
        if run_element.getparent() is paragraph:
            continue
        paragraph.insert(run_index, run_element)
    strip_linesegarray(paragraph)


def _set_text_node_content(text_node: etree._Element, value: str) -> None:
    parts = str(value).split("\n")
    text_node.text = parts[0] if parts else ""
    for part in parts[1:]:
        line_break = etree.Element(f"{{{PARA_NS}}}lineBreak")
        line_break.tail = part
        text_node.append(line_break)


def _parse_markdown_bold_fragments(value: str) -> list[tuple[str, bool]]:
    delimiter_positions = [match.start() for match in _BOLD_DELIMITER_PATTERN.finditer(value)]
    active_delimiters = {
        delimiter_positions[index]
        for index in range((len(delimiter_positions) // 2) * 2)
    }

    fragments: list[tuple[str, bool]] = []
    current: list[str] = []
    bold = False
    cursor = 0
    while cursor < len(value):
        if value.startswith("**", cursor) and cursor in active_delimiters:
            if current:
                fragments.append(("".join(current), bold))
                current = []
            bold = not bold
            cursor += 2
            continue
        current.append(value[cursor])
        cursor += 1
    if current:
        fragments.append(("".join(current), bold))
    return fragments or [(value, False)]


def _resolve_bold_char_pr_id(
    *,
    base_char_pr_id_ref: str | None,
    bold: bool,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> str | None:
    if not bold or not base_char_pr_id_ref:
        return base_char_pr_id_ref

    cache_key = ("bold", base_char_pr_id_ref)
    cached = style_catalog.setdefault("derived_char_pr_cache", {}).get(cache_key)
    if cached is not None:
        return cached

    base_char_pr = style_catalog["char_pr_by_id"].get(base_char_pr_id_ref)
    if base_char_pr is None:
        return base_char_pr_id_ref
    if find_child(base_char_pr, "bold") is not None:
        return base_char_pr_id_ref

    derived_char_pr = deepcopy(base_char_pr)
    derived_char_pr_id = str(style_catalog["next_char_pr_id"])
    style_catalog["next_char_pr_id"] += 1
    derived_char_pr.set("id", derived_char_pr_id)
    _insert_char_pr_child_in_order(
        derived_char_pr,
        etree.Element(f"{{{HEAD_NS}}}bold"),
    )

    parent = base_char_pr.getparent()
    if parent is None:
        return base_char_pr_id_ref
    parent.append(derived_char_pr)
    sync_ref_list_item_count(parent)
    style_catalog["char_pr_by_id"][derived_char_pr_id] = derived_char_pr
    style_catalog["derived_char_pr_cache"][cache_key] = derived_char_pr_id
    return derived_char_pr_id


def _resolve_aligned_para_pr_id(
    *,
    base_para_pr_id_ref: str | None,
    align: str,
    header_root: etree._Element,
    style_catalog: dict[str, Any],
) -> str | None:
    if not base_para_pr_id_ref:
        return None
    horizontal = {"left": "LEFT", "center": "CENTER", "right": "RIGHT"}[align]
    cache_key = ("align", base_para_pr_id_ref, horizontal)
    cached = style_catalog.setdefault("derived_para_pr_cache", {}).get(cache_key)
    if cached is not None:
        return cached

    base_para_pr = style_catalog["para_pr_by_id"].get(base_para_pr_id_ref)
    if base_para_pr is None:
        return base_para_pr_id_ref
    base_align = find_child(base_para_pr, "align")
    if base_align is not None and base_align.get("horizontal") == horizontal:
        return base_para_pr_id_ref

    derived_para_pr = deepcopy(base_para_pr)
    derived_para_pr_id = str(style_catalog["next_para_pr_id"])
    style_catalog["next_para_pr_id"] += 1
    derived_para_pr.set("id", derived_para_pr_id)

    derived_align = find_child(derived_para_pr, "align")
    if derived_align is None:
        derived_align = etree.Element(f"{{{HEAD_NS}}}align")
        derived_para_pr.insert(0, derived_align)
    derived_align.set("horizontal", horizontal)

    parent = _find_para_pr_parent(header_root)
    if parent is None:
        return base_para_pr_id_ref
    parent.append(derived_para_pr)
    sync_ref_list_item_count(parent)
    style_catalog["para_pr_by_id"][derived_para_pr_id] = derived_para_pr
    style_catalog["derived_para_pr_cache"][cache_key] = derived_para_pr_id
    return derived_para_pr_id


def _insert_char_pr_child_in_order(parent: etree._Element, child: etree._Element) -> None:
    ordered_tags = [
        "fontRef",
        "ratio",
        "spacing",
        "relSz",
        "offset",
        "italic",
        "bold",
        "underline",
        "strikeout",
        "outline",
        "shadow",
        "emboss",
        "engrave",
        "supscript",
        "subscript",
        "symMark",
        "borderFill",
    ]
    child_name = etree.QName(child).localname
    child_order = ordered_tags.index(child_name) if child_name in ordered_tags else len(ordered_tags)
    for index, existing in enumerate(parent):
        existing_name = etree.QName(existing).localname
        existing_order = ordered_tags.index(existing_name) if existing_name in ordered_tags else len(ordered_tags)
        if existing_order > child_order:
            parent.insert(index, child)
            return
    parent.append(child)


def _distribute_equal_widths(*, total_width_hwpunit: int, column_count: int) -> list[int]:
    base_width = total_width_hwpunit // column_count
    widths = [base_width for _ in range(column_count)]
    widths[-1] += total_width_hwpunit - sum(widths)
    return widths


def _resolve_column_widths_hwpunit(
    *,
    prototype: _DynamicTablePrototype,
    table_spec: TableSpec,
    total_width_hwpunit: int,
) -> list[int]:
    column_count = len(table_spec.rows[0])
    if table_spec.width_policy == "equal_split":
        return _distribute_equal_widths(
            total_width_hwpunit=total_width_hwpunit,
            column_count=column_count,
        )
    return _distribute_measured_text_widths(
        prototype=prototype,
        rows=table_spec.rows,
        header_row_count=table_spec.header_row_count,
        total_width_hwpunit=total_width_hwpunit,
    )


def _distribute_measured_text_widths(
    *,
    prototype: _DynamicTablePrototype,
    rows: list[list[str]],
    header_row_count: int,
    total_width_hwpunit: int,
) -> list[int]:
    row_count = len(rows)
    col_count = len(rows[0])
    column_scores_hwpunit = [0 for _ in range(col_count)]
    column_floor_widths_hwpunit = [0 for _ in range(col_count)]

    for row_index, row_values in enumerate(rows):
        source_row_index = _source_row_index(
            prototype=prototype,
            row_index=row_index,
            row_count=row_count,
            header_row_count=header_row_count,
        )
        for col_index, value in enumerate(row_values):
            source_col_index = _source_col_index(
                prototype=prototype,
                col_index=col_index,
                col_count=col_count,
            )
            measurement = prototype.sample_cell_measurements[source_row_index][source_col_index]
            column_scores_hwpunit[col_index] = max(
                column_scores_hwpunit[col_index],
                _measure_cell_value_hwpunit(value=value, measurement=measurement),
            )
            column_floor_widths_hwpunit[col_index] = max(
                column_floor_widths_hwpunit[col_index],
                _minimum_measured_column_width_hwpunit(measurement=measurement),
            )

    if sum(column_scores_hwpunit) <= 0:
        return _distribute_equal_widths(
            total_width_hwpunit=total_width_hwpunit,
            column_count=col_count,
        )
    return _distribute_balanced_widths(
        total_width_hwpunit=total_width_hwpunit,
        scores_hwpunit=column_scores_hwpunit,
        floor_widths_hwpunit=column_floor_widths_hwpunit,
    )


def _estimate_measured_content_width_hwpunit(
    *,
    prototype: _DynamicTablePrototype,
    rows: list[list[str]],
    header_row_count: int,
) -> int:
    row_count = len(rows)
    col_count = len(rows[0])
    column_widths_hwpunit = [0 for _ in range(col_count)]

    for row_index, row_values in enumerate(rows):
        source_row_index = _source_row_index(
            prototype=prototype,
            row_index=row_index,
            row_count=row_count,
            header_row_count=header_row_count,
        )
        for col_index, value in enumerate(row_values):
            source_col_index = _source_col_index(
                prototype=prototype,
                col_index=col_index,
                col_count=col_count,
            )
            measurement = prototype.sample_cell_measurements[source_row_index][source_col_index]
            column_widths_hwpunit[col_index] = max(
                column_widths_hwpunit[col_index],
                _measure_cell_value_hwpunit(value=value, measurement=measurement),
                _minimum_measured_column_width_hwpunit(measurement=measurement),
            )

    return sum(column_widths_hwpunit)


def _measure_cell_value_hwpunit(*, value: str, measurement: _CellMeasurementProfile) -> int:
    line_width_hwpunit = max(
        (
            calculate_text_width(
                line,
                measurement.style_profile.font,
                measurement.style_profile.size_pt,
                measurement.style_profile.spacing,
                ratio=measurement.style_profile.ratio,
            )
            for line in str(value).split("\n")
        ),
        default=0,
    )
    return (
        _measured_text_width_with_safety_hwpunit(line_width_hwpunit)
        + measurement.horizontal_margin_hwpunit
    )


def _measured_text_width_with_safety_hwpunit(width_hwpunit: int) -> int:
    if width_hwpunit <= 0:
        return 0
    return width_hwpunit + max(
        int(round(width_hwpunit * _MEASURED_TEXT_WIDTH_SAFETY_RATIO)),
        _MEASURED_TEXT_WIDTH_MIN_SAFETY_HWPUNIT,
    )


def _resolve_row_heights_hwpunit(
    *,
    prototype: _DynamicTablePrototype,
    table_spec: TableSpec,
    row_templates: list[_RowPrototype],
    column_widths_hwpunit: list[int],
) -> list[int]:
    row_count = len(table_spec.rows)
    col_count = len(table_spec.rows[0])
    row_heights: list[int] = []
    for row_index, (row_values, row_template) in enumerate(
        zip(table_spec.rows, row_templates, strict=True)
    ):
        max_line_count = 1
        for col_index, value in enumerate(row_values):
            source_row_index = _source_row_index(
                prototype=prototype,
                row_index=row_index,
                row_count=row_count,
                header_row_count=table_spec.header_row_count,
            )
            source_col_index = _source_col_index(
                prototype=prototype,
                col_index=col_index,
                col_count=col_count,
            )
            measurement = prototype.sample_cell_measurements[source_row_index][source_col_index]
            usable_width_hwpunit = max(
                column_widths_hwpunit[col_index] - measurement.horizontal_margin_hwpunit,
                1,
            )
            max_line_count = max(
                max_line_count,
                _estimate_cell_line_count(
                    value=str(value),
                    measurement=measurement,
                    usable_width_hwpunit=usable_width_hwpunit,
                ),
            )
        row_heights.append(
            _expanded_row_height_hwpunit(
                base_height_hwpunit=row_template.height_hwpunit,
                line_count=max_line_count,
                row_values=row_values,
                prototype=prototype,
                row_index=row_index,
                row_count=row_count,
                header_row_count=table_spec.header_row_count,
            )
        )
    return row_heights


def _estimate_cell_line_count(
    *,
    value: str,
    measurement: _CellMeasurementProfile,
    usable_width_hwpunit: int,
) -> int:
    wrapped_value = _wrap_cell_value_for_width(
        value=value,
        measurement=measurement,
        usable_width_hwpunit=usable_width_hwpunit,
    )
    return max(1, len(str(wrapped_value).split("\n")))


def _wrap_cell_value_for_width(
    *,
    value: str,
    measurement: _CellMeasurementProfile,
    usable_width_hwpunit: int,
) -> str:
    wrapped_lines: list[str] = []
    for line in str(value).split("\n"):
        wrapped_lines.extend(
            _wrap_cell_line_for_width(
                text=line,
                measurement=measurement,
                usable_width_hwpunit=usable_width_hwpunit,
            )
        )
    return "\n".join(wrapped_lines)


def _wrap_cell_line_for_width(
    *,
    text: str,
    measurement: _CellMeasurementProfile,
    usable_width_hwpunit: int,
) -> list[str]:
    if not text.strip():
        return [""]
    lines: list[str] = []
    current = ""
    cursor = 0
    while cursor < len(text):
        if text.startswith("**", cursor):
            current += "**"
            cursor += 2
            continue
        char = text[cursor]
        candidate = f"{current}{char}"
        candidate_width = calculate_text_width(
            _strip_markdown_bold(candidate),
            measurement.style_profile.font,
            measurement.style_profile.size_pt,
            measurement.style_profile.spacing,
            ratio=measurement.style_profile.ratio,
        )
        if _strip_markdown_bold(current).strip() and candidate_width > usable_width_hwpunit:
            wrapped_line, carry = _split_line_at_last_space(current)
            if wrapped_line:
                lines.append(wrapped_line)
                current = f"{carry}{char}".lstrip() if carry else ("" if char.isspace() else char)
            else:
                lines.append(current.rstrip())
                current = "" if char.isspace() else char
        else:
            current = candidate
        cursor += 1
    lines.append(current.rstrip())
    return lines


def _split_line_at_last_space(text: str) -> tuple[str | None, str]:
    stripped_text = _strip_markdown_bold(text)
    if not stripped_text.strip():
        return None, ""
    last_space_index = max((match.start() for match in re.finditer(r"\s+", text)), default=-1)
    if last_space_index <= 0:
        return None, text
    head = text[:last_space_index].rstrip()
    tail = text[last_space_index:].lstrip()
    if not _strip_markdown_bold(head).strip() or not _strip_markdown_bold(tail).strip():
        return None, text
    return head, tail


def _expanded_row_height_hwpunit(
    *,
    base_height_hwpunit: int,
    line_count: int,
    row_values: list[str],
    prototype: _DynamicTablePrototype,
    row_index: int,
    row_count: int,
    header_row_count: int,
) -> int:
    line_height_hwpunit = _row_line_height_hwpunit(
        prototype=prototype,
        row_index=row_index,
        row_count=row_count,
        header_row_count=header_row_count,
    )
    resolved_line_count = max(1, line_count)
    content_height_hwpunit = line_height_hwpunit * resolved_line_count
    vertical_padding_hwpunit = (
        max(base_height_hwpunit - line_height_hwpunit, 0)
        if resolved_line_count == 1
        else max(base_height_hwpunit - line_height_hwpunit, 300)
    )
    return max(
        base_height_hwpunit,
        content_height_hwpunit + vertical_padding_hwpunit,
    )


def _row_line_height_hwpunit(
    *,
    prototype: _DynamicTablePrototype,
    row_index: int,
    row_count: int,
    header_row_count: int,
) -> int:
    source_row_index = _source_row_index(
        prototype=prototype,
        row_index=row_index,
        row_count=row_count,
        header_row_count=header_row_count,
    )
    measurements = prototype.sample_cell_measurements[source_row_index]
    size_pt = max(
        (measurement.style_profile.size_pt for measurement in measurements),
        default=_DEFAULT_TABLE_STYLE_PROFILE.size_pt,
    )
    return max(int(round(size_pt * _HWPUNIT_PER_PT * 1.35)), 1)


def _strip_markdown_bold(value: str) -> str:
    return _BOLD_DELIMITER_PATTERN.sub("", value)


def _minimum_measured_column_width_hwpunit(*, measurement: _CellMeasurementProfile) -> int:
    return max(
        _measure_cell_value_hwpunit(value=token, measurement=measurement)
        for token in _MIN_CONTENT_WIDTH_TOKENS
    )


def _normalize_floor_widths_hwpunit(
    *,
    total_width_hwpunit: int,
    floor_widths_hwpunit: list[int],
) -> list[int]:
    total_floor_width_hwpunit = sum(floor_widths_hwpunit)
    if total_floor_width_hwpunit <= total_width_hwpunit:
        return floor_widths_hwpunit

    scaled_widths: list[int] = []
    allocated_width_hwpunit = 0
    cumulative_floor_width_hwpunit = 0
    for floor_width_hwpunit in floor_widths_hwpunit[:-1]:
        cumulative_floor_width_hwpunit += floor_width_hwpunit
        next_boundary_hwpunit = int(
            round(total_width_hwpunit * cumulative_floor_width_hwpunit / total_floor_width_hwpunit)
        )
        scaled_width_hwpunit = max(next_boundary_hwpunit - allocated_width_hwpunit, 0)
        scaled_widths.append(scaled_width_hwpunit)
        allocated_width_hwpunit += scaled_width_hwpunit
    scaled_widths.append(total_width_hwpunit - allocated_width_hwpunit)
    return scaled_widths


def _distribute_balanced_widths(
    *,
    total_width_hwpunit: int,
    scores_hwpunit: list[int],
    floor_widths_hwpunit: list[int],
) -> list[int]:
    normalized_floor_widths_hwpunit = _normalize_floor_widths_hwpunit(
        total_width_hwpunit=total_width_hwpunit,
        floor_widths_hwpunit=floor_widths_hwpunit,
    )
    remaining_width_hwpunit = total_width_hwpunit - sum(normalized_floor_widths_hwpunit)
    if remaining_width_hwpunit <= 0:
        return normalized_floor_widths_hwpunit

    preferred_widths_hwpunit = [
        max(int(round(score_hwpunit)), floor_width_hwpunit)
        for score_hwpunit, floor_width_hwpunit in zip(
            scores_hwpunit,
            normalized_floor_widths_hwpunit,
            strict=True,
        )
    ]
    preferred_width_sum_hwpunit = sum(preferred_widths_hwpunit)
    if preferred_width_sum_hwpunit <= total_width_hwpunit:
        extra_width_hwpunit = total_width_hwpunit - preferred_width_sum_hwpunit
        if extra_width_hwpunit <= 0:
            return preferred_widths_hwpunit
        residual_scores = [
            math.sqrt(max(width_hwpunit, 0)) for width_hwpunit in preferred_widths_hwpunit
        ]
        residual_widths_hwpunit = _distribute_proportional_widths(
            total_width_hwpunit=extra_width_hwpunit,
            scores_hwpunit=residual_scores,
        )
        return [
            preferred_width_hwpunit + residual_width_hwpunit
            for preferred_width_hwpunit, residual_width_hwpunit in zip(
                preferred_widths_hwpunit,
                residual_widths_hwpunit,
                strict=True,
            )
        ]

    extra_scores_hwpunit = [
        max(score_hwpunit - floor_width_hwpunit, 0)
        for score_hwpunit, floor_width_hwpunit in zip(
            scores_hwpunit,
            normalized_floor_widths_hwpunit,
            strict=True,
        )
    ]
    if sum(extra_scores_hwpunit) <= 0:
        residual_widths_hwpunit = _distribute_equal_widths(
            total_width_hwpunit=remaining_width_hwpunit,
            column_count=len(scores_hwpunit),
        )
        return [
            floor_width_hwpunit + residual_width_hwpunit
            for floor_width_hwpunit, residual_width_hwpunit in zip(
                normalized_floor_widths_hwpunit,
                residual_widths_hwpunit,
                strict=True,
            )
        ]

    compressed_scores = [
        math.sqrt(score_hwpunit)
        for score_hwpunit in extra_scores_hwpunit
    ]
    residual_widths_hwpunit = _distribute_proportional_widths(
        total_width_hwpunit=remaining_width_hwpunit,
        scores_hwpunit=compressed_scores,
    )
    return [
        floor_width_hwpunit + residual_width_hwpunit
        for floor_width_hwpunit, residual_width_hwpunit in zip(
            normalized_floor_widths_hwpunit,
            residual_widths_hwpunit,
            strict=True,
        )
    ]


def _distribute_proportional_widths(
    *,
    total_width_hwpunit: int,
    scores_hwpunit: list[float],
) -> list[int]:
    total_score_hwpunit = sum(scores_hwpunit)
    if total_score_hwpunit <= 0:
        return _distribute_equal_widths(
            total_width_hwpunit=total_width_hwpunit,
            column_count=len(scores_hwpunit),
        )

    widths: list[int] = []
    allocated_width_hwpunit = 0
    cumulative_score_hwpunit = 0
    for score_hwpunit in scores_hwpunit[:-1]:
        cumulative_score_hwpunit += score_hwpunit
        next_boundary_hwpunit = int(
            round(total_width_hwpunit * cumulative_score_hwpunit / total_score_hwpunit)
        )
        width_hwpunit = max(next_boundary_hwpunit - allocated_width_hwpunit, 0)
        widths.append(width_hwpunit)
        allocated_width_hwpunit += width_hwpunit
    widths.append(total_width_hwpunit - allocated_width_hwpunit)
    return widths


def _resolve_cell_border_fill_id(
    *,
    header_root: etree._Element,
    cache: dict[tuple[str, str, str | None, str | None, str | None, str | None], str],
    base_cell: etree._Element,
    top_edge_cell: etree._Element | None = None,
    left_edge_cell: etree._Element | None = None,
    right_edge_cell: etree._Element | None = None,
    bottom_edge_cell: etree._Element | None = None,
    edge_transform: str = "none",
) -> str | None:
    base_id = base_cell.get("borderFillIDRef")
    if base_id is None:
        return None
    top_id = top_edge_cell.get("borderFillIDRef") if top_edge_cell is not None else None
    left_id = left_edge_cell.get("borderFillIDRef") if left_edge_cell is not None else None
    right_id = right_edge_cell.get("borderFillIDRef") if right_edge_cell is not None else None
    bottom_id = bottom_edge_cell.get("borderFillIDRef") if bottom_edge_cell is not None else None
    cache_key = (edge_transform, base_id, left_id, right_id, top_id, bottom_id)
    if cache_key in cache:
        return cache[cache_key]
    if edge_transform == "none" and all(candidate in (None, base_id) for candidate in (left_id, right_id, top_id, bottom_id)):
        return base_id

    base_border_fill = _find_border_fill_element(header_root, base_id)
    if base_border_fill is None:
        return base_id
    derived_border_fill = deepcopy(base_border_fill)
    derived_border_fill.set("id", _next_border_fill_id(header_root))

    if edge_transform == "transpose":
        for target_edge_name in ("topBorder", "bottomBorder", "leftBorder", "rightBorder"):
            _copy_border_edge(
                target_border_fill=derived_border_fill,
                source_border_fill=base_border_fill,
                target_edge_name=target_edge_name,
                source_edge_name=_source_edge_name_for_transform(
                    target_edge_name=target_edge_name,
                    edge_transform=edge_transform,
                ),
            )

    if top_id is not None:
        _copy_border_edge(
            target_border_fill=derived_border_fill,
            source_border_fill=_find_border_fill_element(header_root, top_id),
            target_edge_name="topBorder",
            source_edge_name=_source_edge_name_for_transform(
                target_edge_name="topBorder",
                edge_transform=edge_transform,
            ),
        )
    if left_id is not None:
        _copy_border_edge(
            target_border_fill=derived_border_fill,
            source_border_fill=_find_border_fill_element(header_root, left_id),
            target_edge_name="leftBorder",
            source_edge_name=_source_edge_name_for_transform(
                target_edge_name="leftBorder",
                edge_transform=edge_transform,
            ),
        )
    if right_id is not None:
        _copy_border_edge(
            target_border_fill=derived_border_fill,
            source_border_fill=_find_border_fill_element(header_root, right_id),
            target_edge_name="rightBorder",
            source_edge_name=_source_edge_name_for_transform(
                target_edge_name="rightBorder",
                edge_transform=edge_transform,
            ),
        )
    if bottom_id is not None:
        _copy_border_edge(
            target_border_fill=derived_border_fill,
            source_border_fill=_find_border_fill_element(header_root, bottom_id),
            target_edge_name="bottomBorder",
            source_edge_name=_source_edge_name_for_transform(
                target_edge_name="bottomBorder",
                edge_transform=edge_transform,
            ),
        )

    border_fill_parent = _find_border_fill_parent(header_root)
    if border_fill_parent is None:
        return base_id
    border_fill_parent.append(derived_border_fill)
    sync_ref_list_item_count(border_fill_parent)
    derived_id = derived_border_fill.get("id", base_id)
    cache[cache_key] = derived_id
    return derived_id


def _copy_border_edge(
    *,
    target_border_fill: etree._Element,
    source_border_fill: etree._Element | None,
    target_edge_name: str,
    source_edge_name: str,
) -> None:
    if source_border_fill is None:
        return
    source_edge = find_child(source_border_fill, source_edge_name)
    if source_edge is None:
        return
    target_edge = find_child(target_border_fill, target_edge_name)
    if target_edge is None:
        replacement = deepcopy(source_edge)
        replacement.tag = f"{{{HEAD_NS}}}{target_edge_name}"
        target_border_fill.append(replacement)
        return
    replacement = deepcopy(source_edge)
    replacement.tag = target_edge.tag
    target_border_fill.replace(target_edge, replacement)


def _source_edge_name_for_transform(*, target_edge_name: str, edge_transform: str) -> str:
    if edge_transform != "transpose":
        return target_edge_name
    return {
        "topBorder": "leftBorder",
        "bottomBorder": "rightBorder",
        "leftBorder": "topBorder",
        "rightBorder": "bottomBorder",
    }[target_edge_name]


def _find_border_fill_parent(header_root: etree._Element) -> etree._Element | None:
    border_fill = next(
        (
            element
            for element in header_root.iter()
            if etree.QName(element).localname == "borderFill"
        ),
        None,
    )
    return border_fill.getparent() if border_fill is not None else None


def _find_border_fill_element(
    header_root: etree._Element, border_fill_id_ref: str
) -> etree._Element | None:
    for element in header_root.iter():
        if etree.QName(element).localname != "borderFill":
            continue
        if element.get("id") == border_fill_id_ref:
            return element
    return None


def _next_border_fill_id(header_root: etree._Element) -> str:
    max_border_fill_id = -1
    for element in header_root.iter():
        if etree.QName(element).localname != "borderFill":
            continue
        try:
            max_border_fill_id = max(max_border_fill_id, int(element.get("id", "-1")))
        except ValueError:
            continue
    return str(max_border_fill_id + 1)


def _find_host_paragraph(node: etree._Element) -> etree._Element | None:
    current = node.getparent()
    while current is not None:
        if etree.QName(current).localname == "p":
            return current
        current = current.getparent()
    return None


def _build_sample_cell_measurements(
    *,
    header_root: etree._Element,
    sample_cells: tuple[tuple[etree._Element, ...], ...],
) -> tuple[tuple[_CellMeasurementProfile, ...], ...]:
    style_catalog = _build_style_catalog(header_root)
    return tuple(
        tuple(
            _measurement_profile_for_cell(
                cell=cell,
                style_catalog=style_catalog,
                fallback_style_profile=_DEFAULT_TABLE_STYLE_PROFILE,
            )
            for cell in row
        )
        for row in sample_cells
    )


def _measurement_profile_for_cell(
    *,
    cell: etree._Element,
    style_catalog: dict[str, Any],
    fallback_style_profile: StyleProfile,
) -> _CellMeasurementProfile:
    return _CellMeasurementProfile(
        style_profile=_style_profile_from_char_pr_id(
            style_catalog=style_catalog,
            char_pr_id_ref=_first_cell_char_pr_id(cell),
            fallback_style_profile=fallback_style_profile,
        ),
        horizontal_margin_hwpunit=_cell_horizontal_margin_hwpunit(cell),
    )


def _first_cell_char_pr_id(cell: etree._Element) -> str | None:
    runs = cell.xpath("./hp:subList/hp:p[1]/hp:run[1]", namespaces=NS)
    if not runs:
        return None
    return runs[0].get("charPrIDRef")


def _cell_horizontal_margin_hwpunit(cell: etree._Element) -> int:
    cell_margin = find_child(cell, "cellMargin")
    if cell_margin is None:
        return 0
    left_margin_hwpunit = int_attr(cell_margin, "left", default=0)
    right_margin_hwpunit = int_attr(cell_margin, "right", default=0)
    return left_margin_hwpunit + right_margin_hwpunit


def _build_style_catalog(header_root: etree._Element) -> dict[str, Any]:
    char_pr_by_id: dict[str, etree._Element] = {}
    para_pr_by_id: dict[str, etree._Element] = {}
    font_faces_by_lang: dict[str, dict[str, str]] = {}
    max_char_pr_id = 0
    max_para_pr_id = 0

    for element in header_root.iter():
        local_name = etree.QName(element).localname
        if local_name == "fontface":
            font_faces_by_lang[element.get("lang", "").lower()] = {
                child.get("id", ""): child.get("face", "")
                for child in element
                if etree.QName(child).localname == "font" and child.get("id")
            }
            continue
        if local_name == "charPr" and element.get("id"):
            element_id = element.get("id", "")
            char_pr_by_id[element_id] = element
            try:
                max_char_pr_id = max(max_char_pr_id, int(element_id))
            except ValueError:
                pass
            continue
        if local_name == "paraPr" and element.get("id"):
            element_id = element.get("id", "")
            para_pr_by_id[element_id] = element
            try:
                max_para_pr_id = max(max_para_pr_id, int(element_id))
            except ValueError:
                pass

    return {
        "char_pr_by_id": char_pr_by_id,
        "para_pr_by_id": para_pr_by_id,
        "font_faces_by_lang": font_faces_by_lang,
        "next_char_pr_id": max_char_pr_id + 1,
        "next_para_pr_id": max_para_pr_id + 1,
        "derived_char_pr_cache": {},
        "derived_para_pr_cache": {},
    }


def _find_para_pr_parent(header_root: etree._Element) -> etree._Element | None:
    para_pr = next(
        (
            element
            for element in header_root.iter()
            if etree.QName(element).localname == "paraPr"
        ),
        None,
    )
    return para_pr.getparent() if para_pr is not None else None


def _style_profile_from_char_pr_id(
    *,
    style_catalog: dict[str, Any],
    char_pr_id_ref: str | None,
    fallback_style_profile: StyleProfile,
) -> StyleProfile:
    if not char_pr_id_ref:
        return fallback_style_profile
    char_pr = style_catalog["char_pr_by_id"].get(char_pr_id_ref)
    if char_pr is None:
        return fallback_style_profile

    font_face = _resolve_font_face(
        font_ref=find_child(char_pr, "fontRef"),
        font_faces_by_lang=style_catalog["font_faces_by_lang"],
    )
    return StyleProfile(
        font=font_face or fallback_style_profile.font,
        size_pt=_height_to_pt(char_pr.get("height")) or fallback_style_profile.size_pt,
        spacing=_style_map_value(
            find_child(char_pr, "spacing"),
            default=fallback_style_profile.spacing,
        ),
        ratio=_style_map_value(find_child(char_pr, "ratio"), default=fallback_style_profile.ratio),
    )


def _resolve_font_face(
    *,
    font_ref: etree._Element | None,
    font_faces_by_lang: dict[str, dict[str, str]],
) -> str | None:
    if font_ref is None:
        return None
    for role in ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user"):
        font_id = font_ref.get(role)
        if not font_id:
            continue
        face = font_faces_by_lang.get(role, {}).get(font_id)
        if face:
            return face
    return None


def _style_map_value(node: etree._Element | None, *, default: int) -> int:
    if node is None:
        return default
    for role in ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user"):
        raw_value = node.get(role)
        if raw_value in (None, ""):
            continue
        try:
            return int(raw_value)
        except (TypeError, ValueError):
            continue
    return default


def _height_to_pt(raw_height: str | None) -> float | None:
    if raw_height in (None, ""):
        return None
    try:
        return round(int(raw_height) / 100.0, 2)
    except (TypeError, ValueError):
        return None
