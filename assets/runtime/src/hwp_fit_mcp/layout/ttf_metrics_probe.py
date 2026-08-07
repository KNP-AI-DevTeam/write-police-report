"""Experimental TTF/OTF metrics probe powered by fontTools."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from hwp_fit_mcp.domain import TtfFontProbeReport, TtfGlyphProbe, TtfPairAdjustment
from hwp_fit_mcp.errors import OptionalDependencyError


def probe_ttf_metrics(
    *,
    font_path: str | Path,
    text: str,
    ttfont_loader: Callable[[str], Any] | None = None,
) -> TtfFontProbeReport:
    """Read basic metrics, cmap mappings, and pair adjustments from a font file."""

    if not text:
        raise ValueError("probe_ttf_metrics requires non-empty text.")

    resolved_path = Path(font_path)
    loader = ttfont_loader or _load_ttfont
    font = loader(str(resolved_path))
    try:
        return _build_probe_report(font=font, font_path=resolved_path, text=text)
    finally:
        close = getattr(font, "close", None)
        if callable(close):
            close()


def _load_ttfont(font_path: str) -> Any:
    try:
        from fontTools.ttLib import TTFont
    except ImportError as exc:
        raise OptionalDependencyError(
            "fontTools is not installed. Install an extra such as `font-inspect` to use the TTF probe."
        ) from exc
    return TTFont(font_path)


def _build_probe_report(*, font: Any, font_path: Path, text: str) -> TtfFontProbeReport:
    units_per_em = int(_read_nested_attr(font, "head", "unitsPerEm", default=0))
    glyph_count = int(
        _read_nested_attr(font, "maxp", "numGlyphs", default=len(_safe_get_glyph_order(font)))
    )
    best_cmap = _safe_get_best_cmap(font)
    hmtx_metrics = dict(_read_nested_attr(font, "hmtx", "metrics", default={}))

    glyphs: list[TtfGlyphProbe] = []
    notes: list[str] = []
    missing_codepoints: set[int] = set()

    for char_index, char in enumerate(text, start=1):
        codepoint = ord(char)
        glyph_name = best_cmap.get(codepoint, ".notdef")
        if codepoint not in best_cmap and codepoint not in missing_codepoints:
            missing_codepoints.add(codepoint)
            notes.append(f"Missing cmap entry for U+{codepoint:04X}; using .notdef metrics.")
        advance_width, left_side_bearing = hmtx_metrics.get(glyph_name, hmtx_metrics.get(".notdef", (0, 0)))
        glyphs.append(
            TtfGlyphProbe(
                char_index=char_index,
                char=char,
                codepoint=codepoint,
                glyph_name=str(glyph_name),
                advance_width=int(advance_width),
                left_side_bearing=int(left_side_bearing),
                advance_em=(
                    round(float(advance_width) / units_per_em, 6) if units_per_em > 0 else 0.0
                ),
            )
        )

    pair_adjustments: list[TtfPairAdjustment] = []
    kern_map = _extract_kern_pairs(font)
    has_kern = bool(kern_map)
    has_gpos = "GPOS" in font

    for pair_index, (left_probe, right_probe) in enumerate(
        zip(glyphs, glyphs[1:], strict=False),
        start=1,
    ):
        pair_adjustments.extend(
            _build_pair_adjustments_for_pair(
                font=font,
                pair_index=pair_index,
                left_probe=left_probe,
                right_probe=right_probe,
                kern_map=kern_map,
            )
        )

    if has_gpos:
        notes.append(
            "GPOS pair adjustments are reported as candidates without script/language/feature resolution."
        )
    if has_kern:
        notes.append("Legacy kern table adjustments are included when present.")

    total_hmtx_advance = sum(probe.advance_width for probe in glyphs)
    total_candidate_pair_advance_adjustment = sum(
        adjustment.advance_adjustment for adjustment in pair_adjustments
    )

    return TtfFontProbeReport(
        font_path=str(font_path),
        text=text,
        units_per_em=units_per_em,
        glyph_count=glyph_count,
        has_gpos=has_gpos,
        has_kern=has_kern,
        glyphs=glyphs,
        pair_adjustments=pair_adjustments,
        total_hmtx_advance=total_hmtx_advance,
        total_candidate_pair_advance_adjustment=total_candidate_pair_advance_adjustment,
        total_candidate_adjusted_advance=(
            total_hmtx_advance + total_candidate_pair_advance_adjustment
        ),
        notes=notes,
    )


def _build_pair_adjustments_for_pair(
    *,
    font: Any,
    pair_index: int,
    left_probe: TtfGlyphProbe,
    right_probe: TtfGlyphProbe,
    kern_map: dict[tuple[str, str], int],
) -> list[TtfPairAdjustment]:
    adjustments: list[TtfPairAdjustment] = []
    pair_key = (left_probe.glyph_name, right_probe.glyph_name)

    if pair_key in kern_map:
        adjustments.append(
            TtfPairAdjustment(
                pair_index=pair_index,
                source="kern",
                left_char=left_probe.char,
                right_char=right_probe.char,
                left_glyph=left_probe.glyph_name,
                right_glyph=right_probe.glyph_name,
                advance_adjustment=int(kern_map[pair_key]),
            )
        )

    adjustments.extend(
        _extract_gpos_pair_adjustments_for_pair(
            font=font,
            pair_index=pair_index,
            left_probe=left_probe,
            right_probe=right_probe,
        )
    )
    return adjustments


def _extract_kern_pairs(font: Any) -> dict[tuple[str, str], int]:
    if "kern" not in font:
        return {}

    glyph_order = _safe_get_glyph_order(font)
    pairs: dict[tuple[str, str], int] = {}
    kern_table = font["kern"]
    kern_subtables = getattr(kern_table, "kernTables", []) or []
    for subtable in kern_subtables:
        kern_pairs = getattr(subtable, "kernTable", {}) or {}
        for raw_key, value in kern_pairs.items():
            pair_key = _normalize_kern_pair_key(raw_key, glyph_order)
            if pair_key is None:
                continue
            pairs[pair_key] = pairs.get(pair_key, 0) + int(value)
    return pairs


def _extract_gpos_pair_adjustments_for_pair(
    *,
    font: Any,
    pair_index: int,
    left_probe: TtfGlyphProbe,
    right_probe: TtfGlyphProbe,
) -> list[TtfPairAdjustment]:
    if "GPOS" not in font:
        return []

    adjustments: list[TtfPairAdjustment] = []
    gpos_table = _read_nested_attr(font, "GPOS", "table", default=None)
    lookup_list = getattr(gpos_table, "LookupList", None)
    lookups = getattr(lookup_list, "Lookup", []) or []
    for lookup_index, lookup in enumerate(lookups):
        if getattr(lookup, "LookupType", None) != 2:
            continue
        for subtable_index, subtable in enumerate(getattr(lookup, "SubTable", []) or []):
            adjustments.extend(
                _extract_pair_adjustments_from_subtable(
                    subtable=subtable,
                    pair_index=pair_index,
                    lookup_index=lookup_index,
                    subtable_index=subtable_index,
                    left_probe=left_probe,
                    right_probe=right_probe,
                )
            )
    return adjustments


def _extract_pair_adjustments_from_subtable(
    *,
    subtable: Any,
    pair_index: int,
    lookup_index: int,
    subtable_index: int,
    left_probe: TtfGlyphProbe,
    right_probe: TtfGlyphProbe,
) -> list[TtfPairAdjustment]:
    format_value = getattr(subtable, "Format", None)
    coverage_glyphs = _coverage_glyphs(getattr(subtable, "Coverage", None))
    if left_probe.glyph_name not in coverage_glyphs:
        return []

    if format_value == 1:
        return _extract_format1_pair_adjustments(
            subtable=subtable,
            pair_index=pair_index,
            lookup_index=lookup_index,
            subtable_index=subtable_index,
            left_probe=left_probe,
            right_probe=right_probe,
            coverage_glyphs=coverage_glyphs,
        )
    if format_value == 2:
        adjustment = _extract_format2_pair_adjustment(
            subtable=subtable,
            pair_index=pair_index,
            lookup_index=lookup_index,
            subtable_index=subtable_index,
            left_probe=left_probe,
            right_probe=right_probe,
        )
        return [adjustment] if adjustment is not None else []
    return []


def _extract_format1_pair_adjustments(
    *,
    subtable: Any,
    pair_index: int,
    lookup_index: int,
    subtable_index: int,
    left_probe: TtfGlyphProbe,
    right_probe: TtfGlyphProbe,
    coverage_glyphs: list[str],
) -> list[TtfPairAdjustment]:
    adjustments: list[TtfPairAdjustment] = []
    pair_sets = getattr(subtable, "PairSet", []) or []
    for first_glyph, pair_set in zip(coverage_glyphs, pair_sets, strict=False):
        if first_glyph != left_probe.glyph_name:
            continue
        for pair_value_record in getattr(pair_set, "PairValueRecord", []) or []:
            if getattr(pair_value_record, "SecondGlyph", None) != right_probe.glyph_name:
                continue
            advance_adjustment, placement_adjustment = _pair_value_adjustments(
                getattr(pair_value_record, "Value1", None),
                getattr(pair_value_record, "Value2", None),
            )
            adjustments.append(
                TtfPairAdjustment(
                    pair_index=pair_index,
                    source="gpos_pair",
                    left_char=left_probe.char,
                    right_char=right_probe.char,
                    left_glyph=left_probe.glyph_name,
                    right_glyph=right_probe.glyph_name,
                    advance_adjustment=advance_adjustment,
                    placement_adjustment=placement_adjustment,
                    lookup_index=lookup_index,
                    subtable_index=subtable_index,
                )
            )
        break
    return [item for item in adjustments if item.advance_adjustment or item.placement_adjustment]


def _extract_format2_pair_adjustment(
    *,
    subtable: Any,
    pair_index: int,
    lookup_index: int,
    subtable_index: int,
    left_probe: TtfGlyphProbe,
    right_probe: TtfGlyphProbe,
) -> TtfPairAdjustment | None:
    class1 = _class_index_for_glyph(getattr(subtable, "ClassDef1", None), left_probe.glyph_name)
    class2 = _class_index_for_glyph(getattr(subtable, "ClassDef2", None), right_probe.glyph_name)
    class1_records = getattr(subtable, "Class1Record", []) or []
    if class1 >= len(class1_records):
        return None
    class2_records = getattr(class1_records[class1], "Class2Record", []) or []
    if class2 >= len(class2_records):
        return None
    value_record = class2_records[class2]
    advance_adjustment, placement_adjustment = _pair_value_adjustments(
        getattr(value_record, "Value1", None),
        getattr(value_record, "Value2", None),
    )
    if not advance_adjustment and not placement_adjustment:
        return None
    return TtfPairAdjustment(
        pair_index=pair_index,
        source="gpos_class_pair",
        left_char=left_probe.char,
        right_char=right_probe.char,
        left_glyph=left_probe.glyph_name,
        right_glyph=right_probe.glyph_name,
        advance_adjustment=advance_adjustment,
        placement_adjustment=placement_adjustment,
        lookup_index=lookup_index,
        subtable_index=subtable_index,
    )


def _pair_value_adjustments(value1: Any, value2: Any) -> tuple[int, int]:
    advance_adjustment = 0
    placement_adjustment = 0
    for value in (value1, value2):
        if value is None:
            continue
        advance_adjustment += int(getattr(value, "XAdvance", 0) or 0)
        placement_adjustment += int(getattr(value, "XPlacement", 0) or 0)
    return advance_adjustment, placement_adjustment


def _coverage_glyphs(coverage: Any) -> list[str]:
    if coverage is None:
        return []
    glyphs = getattr(coverage, "glyphs", None)
    if glyphs is not None:
        return list(glyphs)
    return list(getattr(coverage, "GlyphArray", []) or [])


def _class_index_for_glyph(class_def: Any, glyph_name: str) -> int:
    if class_def is None:
        return 0
    class_defs = getattr(class_def, "classDefs", None)
    if isinstance(class_defs, dict):
        return int(class_defs.get(glyph_name, 0))
    get_class = getattr(class_def, "getClass", None)
    if callable(get_class):
        return int(get_class(glyph_name))
    return 0


def _normalize_kern_pair_key(
    raw_key: Any,
    glyph_order: list[str],
) -> tuple[str, str] | None:
    if isinstance(raw_key, tuple) and len(raw_key) == 2:
        left, right = raw_key
        if isinstance(left, str) and isinstance(right, str):
            return left, right
        if isinstance(left, int) and isinstance(right, int):
            try:
                return glyph_order[left], glyph_order[right]
            except IndexError:
                return None
    return None


def _safe_get_best_cmap(font: Any) -> dict[int, str]:
    get_best_cmap = getattr(font, "getBestCmap", None)
    if callable(get_best_cmap):
        cmap = get_best_cmap()
        if isinstance(cmap, dict):
            return cmap
    return {}


def _safe_get_glyph_order(font: Any) -> list[str]:
    get_glyph_order = getattr(font, "getGlyphOrder", None)
    if callable(get_glyph_order):
        return list(get_glyph_order())
    return []


def _read_nested_attr(font: Any, table_name: str, attr_name: str, *, default: Any) -> Any:
    if table_name not in font:
        return default
    table = font[table_name]
    if hasattr(table, attr_name):
        return getattr(table, attr_name)
    nested_table = getattr(table, "table", None)
    if nested_table is not None and hasattr(nested_table, attr_name):
        return getattr(nested_table, attr_name)
    return default
