"""CLI helpers for dynamic HWPX table generation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from hwp_fit_mcp.editor import (
    MarkdownTableRequest,
    TableSpec,
    generate_dynamic_table_width_demo,
    materialize_table_from_spec,
    parse_markdown_table,
)


def add_generate_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for dynamic table generation."""

    parser.add_argument(
        "--source",
        help=(
            "Optional prototype HWPX source path. "
            "When omitted, the packaged default table style is used."
        ),
    )
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument(
        "--table-spec-file",
        help="JSON file containing a TableSpec-compatible payload.",
    )
    input_group.add_argument(
        "--markdown-file",
        help="UTF-8 markdown pipe table file to convert into a dynamic HWPX table.",
    )
    input_group.add_argument(
        "--markdown-json-file",
        help="JSON file containing {table_id, markdown, ...} for markdown-to-table conversion.",
    )
    parser.add_argument(
        "--output-path",
        help="Optional output HWPX path. Defaults to <source>/output/<source>_<table_id>.hwpx.",
    )
    parser.add_argument(
        "--table-id",
        help="Required when --markdown-file is used. Ignored for JSON-based inputs.",
    )
    parser.add_argument(
        "--header-row-count",
        type=int,
        default=1,
        help="Header row count for markdown input (default: 1).",
    )
    parser.add_argument(
        "--width-policy",
        choices=("measured_text_width", "equal_split"),
        default="measured_text_width",
        help="Column width policy for markdown input (default: measured_text_width).",
    )
    parser.add_argument(
        "--treat-as-char",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether the generated table should be treated as a character (default: true).",
    )


def run_generate_from_args(args: argparse.Namespace) -> Path:
    """Materialize a dynamic table from CLI arguments."""

    if args.table_spec_file:
        payload = json.loads(Path(args.table_spec_file).read_text(encoding="utf-8"))
        table_spec = TableSpec.model_validate(payload)
    elif args.markdown_json_file:
        payload = json.loads(Path(args.markdown_json_file).read_text(encoding="utf-8"))
        markdown_request = MarkdownTableRequest.model_validate(payload)
        table_spec = parse_markdown_table(
            markdown_request.markdown,
            table_id=markdown_request.table_id,
            header_row_count=markdown_request.header_row_count,
            width_policy=markdown_request.width_policy,
            treat_as_char=markdown_request.treat_as_char,
        )
    else:
        if not args.table_id:
            raise ValueError("--table-id is required when --markdown-file is used.")
        markdown = Path(args.markdown_file).read_text(encoding="utf-8")
        table_spec = parse_markdown_table(
            markdown,
            table_id=args.table_id,
            header_row_count=args.header_row_count,
            width_policy=args.width_policy,
            treat_as_char=args.treat_as_char,
        )

    return materialize_table_from_spec(
        args.source,
        table_spec,
        output_path=args.output_path,
    )


def add_width_demo_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for the width comparison demo."""

    parser.add_argument(
        "--source",
        help=(
            "Optional prototype HWPX source path. "
            "When omitted, the packaged default table style is used."
        ),
    )
    parser.add_argument(
        "--output-path",
        help="Optional output HWPX path. Defaults to output/dynamic_table_width_demo.hwpx.",
    )


def run_width_demo_from_args(args: argparse.Namespace) -> Path:
    """Create the reproducible width comparison demo artifact."""

    return generate_dynamic_table_width_demo(
        args.source,
        output_path=args.output_path,
    )
