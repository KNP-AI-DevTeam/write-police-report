#!/usr/bin/env python3
"""Run the bundled hwp-pretext assembly API inside a dependency-ready Python."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hwp_fit_mcp.cli._runtime import filter_user_visible_warnings
from hwp_fit_mcp.template_engine import (
    assemble_template,
    parse_general_report_markdown_payload,
)


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--template-dir", type=Path, required=True)
    parser.add_argument("--markdown-file", type=Path, required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--department", required=True)
    parser.add_argument("--written-date", required=True)
    parser.add_argument("--output-path", type=Path, required=True)
    parser.add_argument("--render-config", type=Path, required=True)
    return parser


def main() -> int:
    configure_utf8_stdio()
    args = build_parser().parse_args()
    payload, parser_warnings = parse_general_report_markdown_payload(
        args.markdown_file.read_text(encoding="utf-8-sig"),
        scalar_overrides={
            "보고서_제목": args.title,
            "부서명": args.department,
            "작성일자": args.written_date,
        },
    )
    artifact = assemble_template(
        args.template_dir,
        payload,
        output_path=args.output_path,
        render_config=args.render_config,
    )
    warnings = filter_user_visible_warnings(parser_warnings + artifact.warnings)
    print(
        json.dumps(
            {
                "output_hwpx_path": str(artifact.output_hwpx_path),
                "assembled_field_count": artifact.assembled_field_count,
                "rendered_repeat_counts": artifact.rendered_repeat_counts,
                "warnings": warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
