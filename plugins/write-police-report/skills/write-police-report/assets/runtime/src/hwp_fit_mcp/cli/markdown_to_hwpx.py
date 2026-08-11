"""Paste-first CLI for turning general-report markdown into HWPX."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import TextIO

from hwp_fit_mcp.__main__ import _ensure_template_catalog
from hwp_fit_mcp.cli._runtime import filter_user_visible_warnings
from hwp_fit_mcp.errors import DocumentReadError, OptionalDependencyError
from hwp_fit_mcp.template_engine import (
    DEFAULT_TEMPLATE_RENDER_CONFIG_PATH,
    TemplateRenderOptions,
    assemble_template,
    parse_general_report_markdown_payload,
)
from hwp_fit_mcp.template_engine.date_normalizer import format_general_report_date
from hwp_fit_mcp.runtime_paths import project_root, template_root

REPO_ROOT = project_root()
DEFAULT_TEMPLATE_DIR = template_root() / "일반보고"
DEFAULT_OUTPUT_DIR_NAME = "hwp-pretext-output"
INVALID_FILENAME_PATTERN = re.compile('[<>:"/\\\\|?*\x00-\x1f]')
WHITESPACE_PATTERN = re.compile(r"\s+")

try:
    import termios
except ModuleNotFoundError:  # pragma: no cover - Windows fallback for interactive tests
    termios = ModuleType("termios")
    termios.TCSADRAIN = 0  # type: ignore[attr-defined]
    termios.TCSAFLUSH = 0  # type: ignore[attr-defined]
    termios.tcgetattr = None  # type: ignore[attr-defined]
    termios.tcsetattr = None  # type: ignore[attr-defined]
    sys.modules.setdefault("termios", termios)

try:
    import tty
except ModuleNotFoundError:  # pragma: no cover - Windows fallback for interactive tests
    tty = ModuleType("tty")
    tty.setraw = None  # type: ignore[attr-defined]
    sys.modules.setdefault("tty", tty)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input-md",
        help="Path to a Markdown file to convert. When set, stdin paste/input is skipped.",
    )
    parser.add_argument(
        "--template-dir",
        default=str(DEFAULT_TEMPLATE_DIR),
        help="Template directory to assemble with (default: templates/일반보고).",
    )
    parser.add_argument(
        "--re-extract-template",
        action="store_true",
        help="Force re-extraction of the template catalog from template_raw.hwpx before assembly.",
    )
    parser.add_argument(
        "--output-dir",
        help="Directory to place the generated HWPX. Defaults to ~/Desktop/hwp-pretext-output.",
    )
    parser.add_argument(
        "--output-path",
        help="Full output HWPX path. When set, --output-dir and --filename are ignored.",
    )
    parser.add_argument(
        "--filename",
        help="Optional output filename stem without extension.",
    )
    parser.add_argument(
        "--department",
        default="치안인공지능서비스팀",
        help="Value for the 일반보고 '부서명' field (default: 치안인공지능서비스팀).",
    )
    parser.add_argument(
        "--date",
        default=_today_label(),
        help="Value for the 일반보고 '작성일자' field (default: today's local date).",
    )
    parser.add_argument(
        "--render-config",
        default=str(DEFAULT_TEMPLATE_RENDER_CONFIG_PATH),
        help=(
            "TOML render-config path. Defaults to "
            f"{DEFAULT_TEMPLATE_RENDER_CONFIG_PATH}."
        ),
    )
    parser.add_argument(
        "--disable-parenthetical-shrink",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Keep parenthetical spans at the base font size.",
    )
    parser.add_argument(
        "--leading-parenthetical-color",
        default=argparse.SUPPRESS,
        help=(
            "Hex RGB text color for leading parenthetical spans like '(내용)'. "
            "Use 'none' to keep the template's base text color."
        ),
    )
    parser.add_argument(
        "--disable-auto-hanging-indent",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip automatic hanging-indent derivation.",
    )
    parser.add_argument(
        "--disable-auto-spacing-line-reduction",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip automatic spacing-only one-line reduction attempts.",
    )
    parser.add_argument(
        "--max-negative-spacing",
        type=int,
        default=argparse.SUPPRESS,
        help="Lowest spacing value allowed during automatic line-count reduction.",
    )
    parser.add_argument(
        "--disable-header-table",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Remove template header tables from the assembled HWPX output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        _run(argv)
    except (
        DocumentReadError,
        FileNotFoundError,
        OptionalDependencyError,
        ValueError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _build_cli_render_options(args: argparse.Namespace) -> TemplateRenderOptions | None:
    option_kwargs: dict[str, object] = {}
    if getattr(args, "disable_parenthetical_shrink", False):
        option_kwargs["shrink_parenthetical_text"] = False
    if hasattr(args, "leading_parenthetical_color"):
        option_kwargs["leading_parenthetical_text_color"] = args.leading_parenthetical_color
    if getattr(args, "disable_auto_hanging_indent", False):
        option_kwargs["auto_hanging_indent"] = False
    if getattr(args, "disable_auto_spacing_line_reduction", False):
        option_kwargs["auto_spacing_line_reduction"] = False
    if hasattr(args, "max_negative_spacing"):
        option_kwargs["max_negative_spacing"] = args.max_negative_spacing
    if getattr(args, "disable_header_table", False):
        option_kwargs["include_header_table"] = False
    if not option_kwargs:
        return None
    return TemplateRenderOptions(**option_kwargs)


def _run(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    markdown = _read_markdown(args.input_md)

    payload, parser_warnings = parse_general_report_markdown_payload(
        markdown,
        scalar_overrides={
            "부서명": args.department.strip(),
            "작성일자": args.date.strip(),
        },
    )

    template_dir = Path(args.template_dir).expanduser().resolve()
    _ensure_template_catalog(template_dir, force_reextract=args.re_extract_template)

    output_path = _resolve_output_path(
        output_path=args.output_path,
        output_dir=args.output_dir,
        filename=args.filename,
        report_title=payload.get("보고서_제목"),
    )

    artifact = assemble_template(
        template_dir,
        payload,
        output_path=output_path,
        render_options=_build_cli_render_options(args),
        render_config=args.render_config,
    )

    print(f"Generated HWPX: {artifact.output_hwpx_path}")
    print("Intermediate JSON: not saved")
    combined_warnings = filter_user_visible_warnings(parser_warnings + artifact.warnings)
    if combined_warnings:
        print("Warnings:", *combined_warnings, sep="\n- ", file=sys.stderr)


def _read_markdown(input_md: str | None) -> str:
    if input_md:
        markdown = Path(input_md).expanduser().read_text(encoding="utf-8")
    else:
        markdown = _read_markdown_from_stdin()
    if not markdown.strip():
        raise ValueError("Markdown input is empty. Paste the report markdown into stdin.")
    return markdown


def _read_markdown_from_stdin() -> str:
    if sys.stdin.isatty():
        markdown = _read_markdown_interactively(sys.stdin, sys.stderr)
    else:
        markdown = sys.stdin.read()
    return markdown


def _read_markdown_interactively(input_stream: TextIO, output_stream: TextIO) -> str:
    import termios
    import tty

    print("Markdown 내용을 붙여넣고 Esc로 생성하세요.", file=output_stream)
    file_descriptor = input_stream.fileno()
    original_settings = termios.tcgetattr(file_descriptor)
    try:
        tty.setraw(file_descriptor)
        markdown = _read_until_escape(input_stream, output_stream)
    finally:
        termios.tcsetattr(file_descriptor, termios.TCSADRAIN, original_settings)
    print(file=output_stream)
    return markdown


def _read_until_escape(input_stream: TextIO, output_stream: TextIO) -> str:
    buffer: list[str] = []
    while True:
        char = input_stream.read(1)
        if char == "":
            break
        if char == "\x1b":
            break
        if char in ("\x08", "\x7f"):
            if buffer:
                buffer.pop()
                output_stream.write("\b \b")
                output_stream.flush()
            continue
        if char == "\r":
            buffer.append("\n")
            output_stream.write("\n")
            output_stream.flush()
            continue
        buffer.append(char)
        output_stream.write(char)
        output_stream.flush()
    return "".join(buffer)


def _resolve_output_path(
    *,
    output_path: str | None,
    output_dir: str | None,
    filename: str | None,
    report_title: object,
) -> Path:
    if output_path:
        resolved_output_path = Path(output_path).expanduser().resolve()
        resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
        return resolved_output_path

    if output_dir:
        resolved_output_dir = Path(output_dir).expanduser().resolve()
    else:
        resolved_output_dir = _default_output_dir()
    resolved_output_dir.mkdir(parents=True, exist_ok=True)

    stem = filename.strip() if filename else _default_output_stem(report_title)
    if stem.lower().endswith(".hwpx"):
        stem = stem[:-5]
    return resolved_output_dir / f"{stem}.hwpx"


def _default_output_dir() -> Path:
    return Path.home() / "Desktop" / DEFAULT_OUTPUT_DIR_NAME


def _default_output_stem(report_title: object) -> str:
    date_prefix = datetime.now().astimezone().strftime("%y%m%d")
    if not isinstance(report_title, str) or not report_title.strip():
        return f"{date_prefix} 일반보고"

    normalized_title = INVALID_FILENAME_PATTERN.sub(" ", report_title)
    normalized_title = WHITESPACE_PATTERN.sub(" ", normalized_title.strip())
    normalized_title = normalized_title.strip(" ._")
    if not normalized_title:
        return f"{date_prefix} 일반보고"
    return f"{date_prefix} {normalized_title[:60].rstrip()}"


def _today_label() -> str:
    return format_general_report_date(datetime.now().astimezone())


if __name__ == "__main__":
    raise SystemExit(main())
