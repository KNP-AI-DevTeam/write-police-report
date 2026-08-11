"""Inspect TTF/OTF metrics and pair-adjustment clues using fontTools."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from hwp_fit_mcp.layout import probe_ttf_metrics


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("font_path")
    parser.add_argument("--text", required=True)
    parser.add_argument("--as-json", action="store_true")
    parser.add_argument("--out-path", default=None)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    report = probe_ttf_metrics(font_path=args.font_path, text=args.text)
    payload = report.model_dump(mode="json")

    if args.out_path is not None:
        out_path = Path(args.out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    print(f"font_path: {report.font_path}")
    print(f"text: {report.text!r}")
    print(f"units_per_em: {report.units_per_em}")
    print(f"glyph_count: {report.glyph_count}")
    print(f"has_kern: {report.has_kern}")
    print(f"has_gpos: {report.has_gpos}")
    print(f"total_hmtx_advance: {report.total_hmtx_advance}")
    print(f"total_candidate_pair_advance_adjustment: {report.total_candidate_pair_advance_adjustment}")
    print(f"total_candidate_adjusted_advance: {report.total_candidate_adjusted_advance}")
    if report.glyphs:
        print("glyphs:")
        for glyph in report.glyphs:
            print(
                f"  {glyph.char_index}: {glyph.char!r} U+{glyph.codepoint:04X} "
                f"glyph={glyph.glyph_name} advance={glyph.advance_width} lsb={glyph.left_side_bearing}"
            )
    if report.pair_adjustments:
        print("pair_adjustments:")
        for adjustment in report.pair_adjustments:
            print(
                f"  {adjustment.left_char!r}{adjustment.right_char!r} "
                f"{adjustment.left_glyph}/{adjustment.right_glyph} "
                f"source={adjustment.source} advance={adjustment.advance_adjustment} "
                f"placement={adjustment.placement_adjustment}"
            )
    if report.notes:
        print("notes:")
        for note in report.notes:
            print(f"  - {note}")
    if args.out_path is not None:
        print(f"report_path: {Path(args.out_path)}")


if __name__ == "__main__":
    main()

