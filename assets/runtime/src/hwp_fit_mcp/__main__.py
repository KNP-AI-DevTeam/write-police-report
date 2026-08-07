"""Console entrypoint for the hwp-pretext MCP server and utilities."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hwp_fit_mcp.cli._runtime import filter_user_visible_warnings
from hwp_fit_mcp.cli.dynamic_table import (
    add_generate_arguments as add_dynamic_table_generate_arguments,
)
from hwp_fit_mcp.cli.dynamic_table import (
    add_width_demo_arguments as add_dynamic_table_width_demo_arguments,
)
from hwp_fit_mcp.cli.dynamic_table import (
    run_generate_from_args as run_dynamic_table_generate_from_args,
)
from hwp_fit_mcp.cli.dynamic_table import (
    run_width_demo_from_args as run_dynamic_table_width_demo_from_args,
)
from hwp_fit_mcp.cli.speech_material_build_assets import (
    add_arguments as add_speech_material_build_assets_arguments,
)
from hwp_fit_mcp.cli.speech_material_build_assets import (
    run_from_args as run_speech_material_build_assets_from_args,
)
from hwp_fit_mcp.cli.speech_material_collect_samples import (
    add_arguments as add_speech_material_collect_samples_arguments,
)
from hwp_fit_mcp.cli.speech_material_collect_samples import (
    add_policy_briefing_arguments as add_policy_briefing_speech_material_arguments,
)
from hwp_fit_mcp.cli.speech_material_collect_samples import (
    run_from_args as run_speech_material_collect_samples_from_args,
)
from hwp_fit_mcp.cli.speech_material_collect_samples import (
    run_policy_briefing_from_args as run_policy_briefing_speech_material_from_args,
)
from hwp_fit_mcp.cli.speech_material_local_rag_smoke import (
    add_arguments as add_speech_material_local_rag_smoke_arguments,
)
from hwp_fit_mcp.cli.speech_material_local_rag_smoke import (
    run_from_args as run_speech_material_local_rag_smoke_from_args,
)
from hwp_fit_mcp.errors import DocumentReadError, OptionalDependencyError
from hwp_fit_mcp.layout.height_estimator import estimate_document_height
from hwp_fit_mcp.layout.line_spacing_fit import (
    materialize_line_spacing_fit_to_hwpx,
    propose_line_spacing_fit,
)
from hwp_fit_mcp.layout.render_measurement import measure_rendered_hwpx
from hwp_fit_mcp.mcp.server import run
from hwp_fit_mcp.template_engine import (
    DEFAULT_TEMPLATE_RENDER_CONFIG_PATH,
    TemplateRenderOptions,
    assemble_template,
    parse_general_report_markdown_payload,
)
from hwp_fit_mcp.templates import (
    extract_template_package_from_hwpx,
    format_template_validation_report,
    validate_hwpx_template_integrity,
)
from hwp_fit_mcp.workflows import (
    DEFAULT_REGION_POLICE_TEMPLATE_DIR,
    GENERAL_REPORT_SMOKE_CASES,
    generate_target_page_general_report,
    load_region_police_draft_from_file,
    run_general_report_smoke_case,
    run_region_police_report_workflow,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser."""

    parser = argparse.ArgumentParser(prog="python -m hwp_fit_mcp")
    subparsers = parser.add_subparsers(dest="command")

    template_parser = subparsers.add_parser("template", help="Template package workflows")
    template_subparsers = template_parser.add_subparsers(dest="template_command")

    extract_parser = template_subparsers.add_parser(
        "extract",
        help="Extract a reusable JSON template package from an HWPX file",
    )
    extract_parser.add_argument("--source", required=True, help="Source HWPX path")
    extract_parser.add_argument(
        "--template-dir",
        required=True,
        help="Target template package directory, e.g. templates/보도자료",
    )
    extract_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing non-empty template directory",
    )

    assemble_parser = template_subparsers.add_parser(
        "assemble",
        help="Assemble a structured payload into a new HWPX from an extracted template",
    )
    assemble_parser.add_argument(
        "--template-dir",
        required=True,
        help="Extracted template catalog directory, e.g. templates/보도자료",
    )
    payload_group = assemble_parser.add_mutually_exclusive_group(required=True)
    payload_group.add_argument(
        "--payload-file",
        help="Structured JSON payload file produced by the LLM pipeline",
    )
    payload_group.add_argument(
        "--markdown-file",
        help="Bullet-oriented markdown file for the general report template flow.",
    )
    assemble_parser.add_argument(
        "--output-path",
        help=(
            "Optional output HWPX path. Defaults to "
            "templates/<name>/output/<template>_assembled_<timestamp>.hwpx"
        ),
    )
    assemble_parser.add_argument(
        "--field",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Optional scalar override applied to markdown-derived payloads.",
    )
    assemble_parser.add_argument(
        "--render-config",
        default=str(DEFAULT_TEMPLATE_RENDER_CONFIG_PATH),
        help=(
            "TOML render-config path. Defaults to "
            f"{DEFAULT_TEMPLATE_RENDER_CONFIG_PATH}."
        ),
    )
    assemble_parser.add_argument(
        "--disable-parenthetical-shrink",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Keep parenthetical spans like '(내용)' at the base font size during assembly.",
    )
    assemble_parser.add_argument(
        "--leading-parenthetical-color",
        default=argparse.SUPPRESS,
        help=(
            "Hex RGB text color for leading parenthetical spans like '(내용)'. "
            "Use 'none' to keep the template's base text color (default: #4962A0)."
        ),
    )
    assemble_parser.add_argument(
        "--disable-auto-hanging-indent",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip template-context hanging-indent derivation for assembled paragraphs.",
    )
    assemble_parser.add_argument(
        "--disable-auto-spacing-line-reduction",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip spacing-only one-line reduction attempts after assembly.",
    )
    assemble_parser.add_argument(
        "--max-negative-spacing",
        type=int,
        default=argparse.SUPPRESS,
        help="Lowest spacing value allowed for automatic line-count reduction (default: -10).",
    )
    assemble_parser.add_argument(
        "--disable-header-table",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Remove template header tables from the assembled HWPX output.",
    )

    table_generate_parser = template_subparsers.add_parser(
        "table-generate",
        help="Generate a styled HWPX table from JSON TableSpec or markdown input.",
    )
    add_dynamic_table_generate_arguments(table_generate_parser)

    table_width_demo_parser = template_subparsers.add_parser(
        "table-width-demo",
        help="Create a demo HWPX comparing measured-width and equal-split dynamic tables.",
    )
    add_dynamic_table_width_demo_arguments(table_width_demo_parser)

    report_parser = subparsers.add_parser("report", help="Report generation workflows")
    report_subparsers = report_parser.add_subparsers(dest="report_command")
    report_smoke_parser = report_subparsers.add_parser(
        "smoke",
        help="Generate JSON/HWPX artifacts for general-report JSON-first smoke cases.",
    )
    report_smoke_parser.add_argument(
        "--case",
        default="all",
        choices=["all", *GENERAL_REPORT_SMOKE_CASES],
        help="Smoke case to run. Defaults to all offline cases.",
    )
    report_smoke_parser.add_argument(
        "--output-dir",
        default="output/report_logic_smoke",
        help="Directory where smoke artifacts will be written.",
    )
    report_smoke_parser.add_argument(
        "--live-openai",
        action="store_true",
        help="Run the OpenAI-backed smoke case. Otherwise it is skipped.",
    )
    report_smoke_parser.add_argument(
        "--model",
        help="Optional OpenAI model override for --live-openai.",
    )
    report_smoke_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=60.0,
        help="OpenAI request timeout for --live-openai.",
    )
    report_smoke_parser.add_argument(
        "--template-dir",
        default="templates/일반보고",
        help="General report template directory.",
    )
    report_smoke_parser.add_argument(
        "--disable-header-table",
        action="store_true",
        help="Remove template header tables from generated smoke HWPX artifacts.",
    )
    report_height_parser = report_subparsers.add_parser(
        "estimate-height",
        help="Estimate one-page fit for an assembled HWPX artifact.",
    )
    report_height_parser.add_argument("--source", required=True, help="Assembled HWPX path")
    report_height_parser.add_argument(
        "--output-json",
        help="Optional path for the height estimate JSON report.",
    )
    report_measure_parser = report_subparsers.add_parser(
        "measure-rendered",
        help="Measure assembled HWPX pages with the rhwp render layer.",
    )
    report_measure_parser.add_argument("--source", required=True, help="Assembled HWPX path")
    report_measure_parser.add_argument(
        "--target-page-count",
        type=int,
        help="Exact target page count for target_met/page_delta diagnostics.",
    )
    report_measure_parser.add_argument(
        "--output-json",
        required=True,
        help="Path for the rendered measurement JSON report.",
    )
    report_target_parser = report_subparsers.add_parser(
        "target-pages",
        help="Generate a general report and iterate toward an exact target page count.",
    )
    report_target_parser.add_argument("--source-text", required=True, help="Source text to draft.")
    report_target_parser.add_argument(
        "--output-dir",
        required=True,
        help="Directory where target-page attempts will be written.",
    )
    report_target_parser.add_argument(
        "--target-page-count",
        type=int,
        default=1,
        help="Exact target page count. Supported range: 1-3.",
    )
    report_target_parser.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        help="Maximum generate/adjust attempts. Defaults to 3.",
    )
    report_target_parser.add_argument(
        "--live-openai",
        action="store_true",
        help="Use OpenAI for the first draft. Otherwise the built-in draft is used.",
    )
    report_target_parser.add_argument(
        "--live-adjustment",
        action="store_true",
        help="Use OpenAI structured output for target-page rewrite attempts.",
    )
    report_target_parser.add_argument("--model", help="Optional OpenAI model override.")
    report_target_parser.add_argument(
        "--adjustment-model",
        help="Optional OpenAI model override for --live-adjustment.",
    )
    report_target_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=60.0,
        help="OpenAI request timeout for --live-openai.",
    )
    report_target_parser.add_argument(
        "--reference-snippet",
        action="append",
        default=[],
        help="Optional reference snippet for target-page expansion.",
    )
    report_target_parser.add_argument(
        "--disable-header-table",
        action="store_true",
        help="Remove template header tables from generated HWPX artifacts.",
    )
    report_propose_line_spacing_parser = report_subparsers.add_parser(
        "propose-line-spacing-fit",
        help="Write a preview-only line-spacing fit proposal JSON.",
    )
    report_propose_line_spacing_parser.add_argument(
        "--source",
        required=True,
        help="Assembled HWPX path.",
    )
    report_propose_line_spacing_parser.add_argument(
        "--output-json",
        required=True,
        help="Path for the line-spacing fit proposal JSON report.",
    )
    report_propose_line_spacing_parser.add_argument(
        "--min-percent",
        type=int,
        default=135,
        help="Minimum body line spacing percent to propose. Defaults to 135.",
    )
    report_propose_line_spacing_parser.add_argument(
        "--preferred-min-percent",
        type=int,
        default=150,
        help="Policy threshold for safe proposals. Defaults to 150.",
    )
    report_propose_line_spacing_parser.add_argument(
        "--step",
        type=int,
        default=5,
        help="Line spacing search step. Defaults to 5.",
    )
    report_line_spacing_parser = report_subparsers.add_parser(
        "fit-line-spacing",
        help="Materialize a new HWPX artifact by reducing body line spacing.",
    )
    report_line_spacing_parser.add_argument("--source", required=True, help="Assembled HWPX path")
    report_line_spacing_parser.add_argument("--output-path", required=True, help="Output HWPX path")
    report_line_spacing_parser.add_argument(
        "--output-json",
        help="Optional path for the line-spacing fit JSON report.",
    )
    report_line_spacing_parser.add_argument(
        "--min-line-spacing-percent",
        type=int,
        default=135,
        help="Minimum body line spacing percent to try. Defaults to 135.",
    )
    report_line_spacing_parser.add_argument(
        "--step",
        type=int,
        default=5,
        help="Line spacing search step. Defaults to 5.",
    )
    region_police_parser = report_subparsers.add_parser(
        "region-police",
        help="Generate a Busan regional-police one-page performance report.",
    )
    region_police_parser.add_argument(
        "--payload-file",
        required=True,
        help="Regional-police draft JSON file. Plain text is accepted as a minimal fallback.",
    )
    region_police_parser.add_argument(
        "--output-dir",
        default="output/region_police_report",
        help="Directory where regional-police artifacts will be written.",
    )
    region_police_parser.add_argument(
        "--template-dir",
        default=str(DEFAULT_REGION_POLICE_TEMPLATE_DIR),
        help="Regional-police template directory.",
    )
    region_police_parser.add_argument(
        "--re-extract-template",
        action="store_true",
        help=(
            "Regenerate manifest/content_schema/style_profile from template_raw.hwpx "
            "before assembly."
        ),
    )

    speech_collect_parser = subparsers.add_parser(
        "speech-material-collect-samples",
        help="Collect public speech-material reference samples into corpora.",
    )
    add_speech_material_collect_samples_arguments(speech_collect_parser)
    speech_policy_briefing_parser = subparsers.add_parser(
        "speech-material-collect-policy-briefing",
        help="Collect speech-material samples from the Policy Briefing speech API.",
    )
    add_policy_briefing_speech_material_arguments(speech_policy_briefing_parser)
    speech_build_parser = subparsers.add_parser(
        "speech-material-build-assets",
        help="Build and index speech-material reference assets.",
    )
    add_speech_material_build_assets_arguments(speech_build_parser)
    speech_local_rag_smoke_parser = subparsers.add_parser(
        "speech-material-local-rag-smoke",
        help="Run local-deploy smoke checks for speech-material RAG and generation.",
    )
    add_speech_material_local_rag_smoke_arguments(speech_local_rag_smoke_parser)
    return parser


def _ensure_template_catalog(template_dir: Path, *, force_reextract: bool = False) -> None:
    manifest_path = template_dir / "manifest.json"
    if manifest_path.exists() and not force_reextract:
        return

    template_raw_path = template_dir / "template_raw.hwpx"
    if not template_raw_path.exists():
        raise FileNotFoundError(
            "Template catalog is missing manifest.json and no "
            f"template_raw.hwpx was found in {template_dir}."
        )

    validation_report = validate_hwpx_template_integrity(template_raw_path)
    print(*format_template_validation_report(validation_report), sep="\n", file=sys.stderr)
    if not validation_report.is_valid:
        raise DocumentReadError(f"Template validation failed for {template_raw_path}.")
    extract_template_package_from_hwpx(
        template_raw_path,
        template_dir,
        overwrite=True,
        validation_report=validation_report,
    )


def _parse_scalar_overrides(raw_fields: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for raw_field in raw_fields:
        if "=" not in raw_field:
            raise ValueError(f"Invalid --field value '{raw_field}'. Expected KEY=VALUE.")
        key, value = raw_field.split("=", 1)
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError(f"Invalid --field value '{raw_field}'. Key cannot be empty.")
        overrides[normalized_key] = value.strip()
    return overrides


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


def main(argv: list[str] | None = None) -> int:
    """Run either the MCP server or an auxiliary CLI command."""

    args = build_parser().parse_args(argv)

    if args.command == "template" and args.template_command == "extract":
        try:
            validation_report = validate_hwpx_template_integrity(args.source)
            print(*format_template_validation_report(validation_report), sep="\n", file=sys.stderr)
            if not validation_report.is_valid:
                return 1
            template = extract_template_package_from_hwpx(
                args.source,
                args.template_dir,
                overwrite=args.overwrite,
                validation_report=validation_report,
            )
        except (DocumentReadError, OptionalDependencyError, FileExistsError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            f"Extracted template package to {args.template_dir} "
            f"with {template.manifest.field_count} field(s), "
            f"{template.manifest.occurrence_count} occurrence(s), "
            "and files: template_raw.hwpx, manifest.json, content_schema.json, style_profile.json."
        )
        return 0

    if args.command == "template" and args.template_command == "assemble":
        try:
            _ensure_template_catalog(Path(args.template_dir))
            if args.payload_file:
                payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
                parser_warnings: list[str] = []
            else:
                payload, parser_warnings = parse_general_report_markdown_payload(
                    Path(args.markdown_file).read_text(encoding="utf-8-sig"),
                    scalar_overrides=_parse_scalar_overrides(args.field),
                )
            artifact = assemble_template(
                args.template_dir,
                payload,
                output_path=args.output_path,
                render_options=_build_cli_render_options(args),
                render_config=args.render_config,
            )
        except (
            DocumentReadError,
            OptionalDependencyError,
            FileNotFoundError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            f"Assembled HWPX to {artifact.output_hwpx_path} "
            f"with {artifact.assembled_field_count} filled field(s) "
            f"and repeat counts {artifact.rendered_repeat_counts}."
        )
        combined_warnings = filter_user_visible_warnings(parser_warnings + artifact.warnings)
        if combined_warnings:
            print("Warnings:", *combined_warnings, sep="\n- ", file=sys.stderr)
        return 0

    if args.command == "template" and args.template_command == "table-generate":
        try:
            output_path = run_dynamic_table_generate_from_args(args)
        except (
            DocumentReadError,
            FileNotFoundError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(f"Generated dynamic table HWPX to {output_path}.")
        return 0

    if args.command == "template" and args.template_command == "table-width-demo":
        try:
            output_path = run_dynamic_table_width_demo_from_args(args)
        except (
            DocumentReadError,
            FileNotFoundError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(f"Generated dynamic table width demo HWPX to {output_path}.")
        return 0

    if args.command == "report" and args.report_command == "smoke":
        if args.case != "all":
            case_ids = [args.case]
        elif args.live_openai:
            case_ids = list(GENERAL_REPORT_SMOKE_CASES)
        else:
            case_ids = [case for case in GENERAL_REPORT_SMOKE_CASES if case != "openai_live_smoke"]
        exit_code = 0
        for case_id in case_ids:
            result = run_general_report_smoke_case(
                case_id,
                output_root=args.output_dir,
                live_openai=args.live_openai,
                model=args.model,
                timeout_seconds=args.timeout_seconds,
                template_dir=args.template_dir,
                include_header_table=not args.disable_header_table,
            )
            print(
                f"{case_id}: {result.status} "
                f"manifest={result.manifest_path} "
                f"hwpx={result.assembled_hwpx_path}"
            )
            if result.status == "failed":
                exit_code = 1
        return exit_code

    if args.command == "report" and args.report_command == "estimate-height":
        try:
            estimate = estimate_document_height(args.source)
            if args.output_json:
                output_path = Path(args.output_json)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(
                    json.dumps(estimate.model_dump(mode="json"), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except (DocumentReadError, FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "height-estimate: "
            f"pages={estimate.estimated_page_count} "
            f"overflow={estimate.overflows_one_page} "
            f"content={estimate.estimated_content_height_hwpunit}hwpunit "
            f"usable={estimate.usable_page_height_hwpunit}hwpunit"
        )
        if args.output_json:
            print(f"report={args.output_json}")
        return 0

    if args.command == "report" and args.report_command == "measure-rendered":
        try:
            measurement = measure_rendered_hwpx(
                args.source,
                target_page_count=args.target_page_count,
            )
            output_path = Path(args.output_json)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                json.dumps(measurement.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except (DocumentReadError, FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "render-measurement: "
            f"pages={measurement.page_count} "
            f"target={measurement.target_page_count} "
            f"target_met={measurement.target_met} "
            f"report={args.output_json}"
        )
        return 0

    if args.command == "report" and args.report_command == "target-pages":
        try:
            result = generate_target_page_general_report(
                args.source_text,
                output_dir=args.output_dir,
                target_page_count=args.target_page_count,
                max_attempts=args.max_attempts,
                live_openai=args.live_openai,
                live_adjustment=args.live_adjustment,
                model=args.model,
                adjustment_model=args.adjustment_model,
                timeout_seconds=args.timeout_seconds,
                reference_snippets=args.reference_snippet,
                include_header_table=not args.disable_header_table,
            )
        except (DocumentReadError, FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "target-page-report: "
            f"status={result.status} "
            f"target={result.target_page_count} "
            f"final_pages={result.final_page_count} "
            f"target_met={result.target_met} "
            f"attempts={len(result.attempts)} "
            f"manifest={result.manifest_path}"
        )
        return 0 if result.status == "ok" else 1

    if args.command == "report" and args.report_command == "propose-line-spacing-fit":
        try:
            proposal = propose_line_spacing_fit(
                args.source,
                min_percent=args.min_percent,
                preferred_min_percent=args.preferred_min_percent,
                step=args.step,
            )
            output_json_path = Path(args.output_json)
            output_json_path.parent.mkdir(parents=True, exist_ok=True)
            output_json_path.write_text(
                json.dumps(proposal.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except (DocumentReadError, FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "line-spacing-proposal: "
            f"status={proposal.status} "
            f"policy={proposal.policy} "
            f"line_spacing={proposal.proposed_line_spacing_percent} "
            f"after_pages={proposal.after_estimated_page_count} "
            f"after_overflow={proposal.after_overflow_hwpunit}hwpunit"
        )
        print(f"report={args.output_json}")
        return 0

    if args.command == "report" and args.report_command == "fit-line-spacing":
        try:
            result = materialize_line_spacing_fit_to_hwpx(
                args.source,
                output_path=args.output_path,
                min_line_spacing_percent=args.min_line_spacing_percent,
                step=args.step,
            )
            if args.output_json:
                output_json_path = Path(args.output_json)
                output_json_path.parent.mkdir(parents=True, exist_ok=True)
                output_json_path.write_text(
                    json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except (DocumentReadError, FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "line-spacing-fit: "
            f"before_pages={result.before_estimated_page_count} "
            f"after_pages={result.after_estimated_page_count} "
            f"line_spacing={result.applied_line_spacing_percent} "
            f"after_overflow={result.after_overflow_hwpunit}hwpunit "
            f"output={result.output_path}"
        )
        if args.output_json:
            print(f"report={args.output_json}")
        return 0

    if args.command == "report" and args.report_command == "region-police":
        try:
            draft = load_region_police_draft_from_file(args.payload_file)
            result = run_region_police_report_workflow(
                draft,
                output_dir=args.output_dir,
                template_dir=args.template_dir,
                source_path=args.payload_file,
                force_reextract_template=args.re_extract_template,
            )
        except (DocumentReadError, FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        print(
            "region-police-report: "
            f"status={result.status} "
            f"pages={result.estimated_page_count} "
            f"manual_review={result.manual_review_required} "
            f"hwpx={result.assembled_hwpx_path} "
            f"manifest={result.manifest_path}"
        )
        if result.warnings:
            print("Warnings:", *result.warnings, sep="\n- ", file=sys.stderr)
        return 1 if result.status == "failed" else 0

    if args.command == "speech-material-collect-samples":
        try:
            result = run_speech_material_collect_samples_from_args(args)
        except (RuntimeError, FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "speech-material-collect-policy-briefing":
        try:
            result = run_policy_briefing_speech_material_from_args(args)
        except (RuntimeError, FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "speech-material-build-assets":
        try:
            result = run_speech_material_build_assets_from_args(args)
        except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "speech-material-local-rag-smoke":
        try:
            result = run_speech_material_local_rag_smoke_from_args(args)
        except (RuntimeError, FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if args.strict and result["summary"]["failed"] > 0 else 0

    try:
        run()
    except OptionalDependencyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
