"""FastMCP server registration for hwp-pretext tools."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from hwp_fit_mcp.analysis import analyze_hwpx as analyze_hwpx_job
from hwp_fit_mcp.analysis import list_overflow as list_overflow_job
from hwp_fit_mcp.errors import OptionalDependencyError
from hwp_fit_mcp.generation import (
    apply_patch as apply_patch_job,
)
from hwp_fit_mcp.generation import (
    generate_general_report_draft as generate_general_report_draft_job,
)
from hwp_fit_mcp.generation import (
    preview_patch as preview_patch_job,
)
from hwp_fit_mcp.generation import (
    propose_llm_rewrite_fix as propose_llm_rewrite_fix_job,
)
from hwp_fit_mcp.generation import (
    propose_rewrite_fix as propose_rewrite_fix_job,
)
from hwp_fit_mcp.generation import (
    propose_spacing_fix as propose_spacing_fix_job,
)
from hwp_fit_mcp.generation import (
    replace_paragraph_text as replace_paragraph_text_job,
)
from hwp_fit_mcp.generation import (
    replace_sentence_text as replace_sentence_text_job,
)
from hwp_fit_mcp.generation import (
    transpose_general_report_tables as transpose_general_report_tables_job,
)
from hwp_fit_mcp.generation.report_prompt_safety import (
    REPORT_PROMPT_SAFETY_BLOCKED_CODE,
    REPORT_PROMPT_SAFETY_UNAVAILABLE_CODE,
    ReportPromptSafetyError,
    ReportPromptSafetyUnavailableError,
    validate_report_generation_input,
    validate_report_generation_output,
    verify_report_generation_output_receipt,
)
from hwp_fit_mcp.layout.height_estimator import (
    estimate_document_height as estimate_document_height_job,
)
from hwp_fit_mcp.layout.line_spacing_fit import (
    propose_line_spacing_fit as propose_line_spacing_fit_job,
)
from hwp_fit_mcp.layout.line_spacing_fit import (
    propose_overflow_preview as propose_overflow_preview_job,
)
from hwp_fit_mcp.layout.render_measurement import (
    measure_rendered_hwpx as measure_rendered_hwpx_job,
)
from hwp_fit_mcp.template_engine import (
    general_report_draft_to_payload as general_report_draft_to_payload_job,
)
from hwp_fit_mcp.template_engine import (
    validate_general_report_draft as validate_general_report_draft_job,
)
from hwp_fit_mcp.templates.identity import PRESS_RELEASE_TEMPLATE_ID
from hwp_fit_mcp.workflows import (
    generate_target_page_general_report as generate_target_page_general_report_job,
)
from hwp_fit_mcp.workflows import run_general_report_workflow as run_general_report_workflow_job


@dataclass(frozen=True)
class ToolSpec:
    """Immutable record of the public MCP tool surface."""

    name: str
    description: str


TOOL_SPECS = (
    ToolSpec("generate_general_report_draft", "Generate a JSON-first general report draft."),
    ToolSpec("generate_press_release", "Generate a Report-owned press release editor session."),
    ToolSpec("validate_general_report_draft", "Validate a JSON-first general report draft."),
    ToolSpec(
        "convert_general_report_draft_to_payload",
        "Convert a validated general report draft to the template assembly payload.",
    ),
    ToolSpec(
        "run_general_report_workflow",
        "Run the JSON-first general report workflow and return structured summaries.",
    ),
    ToolSpec(
        "transpose_general_report_tables",
        "Transpose selected general-report table payloads without touching HWPX files.",
    ),
    ToolSpec("measure_rendered_hwpx", "Measure assembled HWPX pages with the rhwp render layer."),
    ToolSpec(
        "generate_target_page_general_report",
        "Generate a general report and iterate toward an exact target page count.",
    ),
    ToolSpec(
        "estimate_document_height",
        "Deprecated heuristic-compatible height estimate; prefer measure_rendered_hwpx.",
    ),
    ToolSpec(
        "propose_line_spacing_fit",
        "Deprecated heuristic line-spacing preview; prefer rhwp target-page generation.",
    ),
    ToolSpec(
        "propose_overflow_preview",
        "Deprecated heuristic overflow preview; prefer measure_rendered_hwpx.",
    ),
    ToolSpec("analyze_hwpx", "Load a source and return a structured analysis result."),
    ToolSpec("list_overflow", "Deprecated heuristic paragraph overflow predictor."),
    ToolSpec("propose_spacing_fix", "Deprecated heuristic spacing proposal for one paragraph."),
    ToolSpec("propose_rewrite_fix", "Deprecated heuristic rewrite candidates for one paragraph."),
    ToolSpec("replace_paragraph_text", "Preview replacing one paragraph without writing files."),
    ToolSpec("replace_sentence_text", "Preview replacing one sentence without writing files."),
    ToolSpec("propose_llm_rewrite_fix", "Reserved LLM rewrite preview interface."),
    ToolSpec("preview_patch", "Preview a patch result without touching the source file."),
    ToolSpec(
        "apply_patch",
        "Deprecated auto-proposal patch path; explicit patch application only.",
    ),
)

_REPORT_JOB_PENDING_STATUSES = {"queued", "running"}
_REPORT_JOB_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "expired"}
def _report_prompt_safety_failure(
    error: ReportPromptSafetyError,
) -> dict[str, Any]:
    return {
        "status": error.status,
        "error": {
            "code": error.code,
            "message": error.user_message,
        },
    }


def _validate_report_tool_inputs(*values: Any) -> None:
    text_parts: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            normalized = value.strip()
        else:
            normalized = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if normalized:
            text_parts.append(normalized)
    validate_report_generation_input("\n\n".join(text_parts))


def _is_report_prompt_safety_error_payload(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("code") == REPORT_PROMPT_SAFETY_BLOCKED_CODE:
        return True
    if value.get("error_code") == REPORT_PROMPT_SAFETY_BLOCKED_CODE:
        return True
    if value.get("code") == REPORT_PROMPT_SAFETY_UNAVAILABLE_CODE:
        return True
    if value.get("error_code") == REPORT_PROMPT_SAFETY_UNAVAILABLE_CODE:
        return True
    return any(
        _is_report_prompt_safety_error_payload(value.get(key))
        for key in ("detail", "error", "result")
    )


def _raise_if_report_prompt_safety_error(value: Any) -> None:
    if _is_report_prompt_safety_error_payload(value):
        if _is_report_prompt_safety_unavailable_payload(value):
            raise ReportPromptSafetyUnavailableError(category="downstream_unavailable")
        raise ReportPromptSafetyError(category="downstream_block")


def _is_report_prompt_safety_unavailable_payload(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("code") == REPORT_PROMPT_SAFETY_UNAVAILABLE_CODE:
        return True
    if value.get("error_code") == REPORT_PROMPT_SAFETY_UNAVAILABLE_CODE:
        return True
    return any(
        _is_report_prompt_safety_unavailable_payload(value.get(key))
        for key in ("detail", "error", "result")
    )


def _report_api_base_url() -> str:
    return (
        os.environ.get("REPORT_API_BASE_URL", "").strip()
        or os.environ.get("HWP_PRETEXT_REPORT_API_BASE_URL", "").strip()
        or "http://127.0.0.1/report"
    ).rstrip("/")


def _report_api_timeout_seconds() -> float:
    raw_value = (
        os.environ.get("REPORT_MCP_HTTP_TIMEOUT_SECONDS", "").strip()
        or os.environ.get("HWP_PRETEXT_REPORT_API_TIMEOUT_SECONDS", "").strip()
    )
    if not raw_value:
        return 240.0
    try:
        return max(float(raw_value), 1.0)
    except ValueError:
        return 240.0


def _report_api_job_poll_interval_seconds() -> float:
    raw_value = (
        os.environ.get("REPORT_MCP_JOB_POLL_INTERVAL_SECONDS", "").strip()
        or os.environ.get("HWP_PRETEXT_REPORT_MCP_JOB_POLL_INTERVAL_SECONDS", "").strip()
    )
    if not raw_value:
        return 1.0
    try:
        return max(float(raw_value), 0.0)
    except ValueError:
        return 1.0


def _forwarded_authorization_header() -> str:
    return (
        os.environ.get("REPORT_MCP_FORWARD_AUTHORIZATION", "").strip()
        or os.environ.get("HWP_PRETEXT_REPORT_MCP_FORWARD_AUTHORIZATION", "").strip()
    )


def _report_api_url(path: str) -> str:
    normalized_path = str(path or "").strip()
    if normalized_path.startswith(("http://", "https://")):
        base_url = _report_api_base_url()
        if normalized_path == base_url or normalized_path.startswith(f"{base_url}/"):
            return normalized_path
        raise RuntimeError("Report API returned a job URL outside the configured base URL.")
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"
    return f"{_report_api_base_url()}{normalized_path}"


def _request_report_api_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else None
    )
    headers = {
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    authorization = _forwarded_authorization_header()
    if authorization:
        headers["Authorization"] = authorization
    request = urllib_request.Request(
        _report_api_url(path),
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib_request.urlopen(  # noqa: S310 - base URL is operator-configured.
            request,
            timeout=_report_api_timeout_seconds(),
        ) as response:
            response_body = response.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        try:
            _raise_if_report_prompt_safety_error(json.loads(error_body))
        except json.JSONDecodeError:
            pass
        raise RuntimeError(
            f"Report API {path} failed with HTTP {exc.code}: {error_body}"
        ) from exc
    except urllib_error.URLError as exc:
        raise RuntimeError(f"Report API {path} is unreachable: {exc}") from exc
    if not response_body.strip():
        raise RuntimeError(f"Report API {path} returned an empty response.")
    decoded = json.loads(response_body)
    if not isinstance(decoded, dict):
        raise RuntimeError(f"Report API {path} returned a non-object JSON response.")
    return decoded


def _post_report_api_json(
    path: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return _request_report_api_json("POST", path, payload)


def _get_report_api_json(path: str) -> dict[str, Any]:
    return _request_report_api_json("GET", path)


def _session_id_from_report_generation_response(response: dict[str, Any]) -> str:
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    return str(response.get("session_id") or result.get("session_id") or "").strip()


def _report_generation_job_status_url(response: dict[str, Any], job_id: str) -> str:
    controls = response.get("controls") if isinstance(response.get("controls"), dict) else {}
    return str(
        response.get("status_url")
        or controls.get("status_url")
        or f"/api/jobs/{job_id}"
    )


def _wait_for_report_generation_job(response: dict[str, Any]) -> dict[str, Any]:
    job_id = str(response.get("job_id") or "").strip()
    if not job_id:
        raise RuntimeError("Report API /api/document/generate did not return session_id.")
    status_url = _report_generation_job_status_url(response, job_id)
    deadline = time.monotonic() + _report_api_timeout_seconds()
    poll_interval = _report_api_job_poll_interval_seconds()
    latest = response

    while True:
        status = str(latest.get("status") or "").strip()
        if status == "succeeded":
            session_id = _session_id_from_report_generation_response(latest)
            if not session_id:
                raise RuntimeError(
                    f"Report API job {job_id} succeeded without session_id."
                )
            return latest
        if status in _REPORT_JOB_TERMINAL_STATUSES:
            error = latest.get("error") if isinstance(latest.get("error"), dict) else {}
            _raise_if_report_prompt_safety_error(error)
            message = str(error.get("message") or latest.get("message") or status)
            raise RuntimeError(f"Report API job {job_id} ended with {status}: {message}")
        if status and status not in _REPORT_JOB_PENDING_STATUSES:
            raise RuntimeError(f"Report API job {job_id} returned unknown status: {status}")

        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise RuntimeError(f"Report API job {job_id} timed out.")
        if poll_interval > 0:
            time.sleep(min(poll_interval, remaining_seconds))
        latest = _get_report_api_json(status_url)


def _normalize_report_generation_response(response: dict[str, Any]) -> dict[str, Any]:
    if _session_id_from_report_generation_response(response):
        return response
    if str(response.get("job_id") or "").strip():
        return _wait_for_report_generation_job(response)
    raise RuntimeError("Report API /api/document/generate did not return session_id.")


def _format_press_release_response(response: dict[str, Any]) -> dict[str, Any]:
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    session_id = _session_id_from_report_generation_response(response)
    if not session_id:
        raise RuntimeError("Report API /api/document/generate did not return session_id.")
    revision = result.get("revision") if "revision" in result else response.get("revision")
    template_id = str(
        result.get("template_id") or response.get("template_id") or PRESS_RELEASE_TEMPLATE_ID
    )
    warnings = result.get("warnings") if "warnings" in result else response.get("warnings")
    job_id = str(response.get("job_id") or "").strip()
    output_ref = {
        "session_id": session_id,
        "revision": revision,
        "template_id": template_id,
    }
    if job_id:
        output_ref["job_id"] = job_id
    formatted = {
        "session_id": session_id,
        "template_id": template_id,
        "revision": revision,
        "preview": response.get("preview") if isinstance(response.get("preview"), dict) else None,
        "markdown_view": (
            response.get("markdown_view")
            if isinstance(response.get("markdown_view"), dict)
            else None
        ),
        "warnings": [str(item) for item in warnings] if isinstance(warnings, list) else [],
        "generation_metadata": (
            response.get("generation_metadata")
            if isinstance(response.get("generation_metadata"), dict)
            else {}
        ),
        "output_ref": output_ref,
    }
    if job_id:
        formatted["job_id"] = job_id
        formatted["result_url"] = response.get("result_url")
    return formatted


def _verify_press_release_output_receipt(response: dict[str, Any]) -> None:
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    session_id = _session_id_from_report_generation_response(response)
    template_id = str(
        result.get("template_id") or response.get("template_id") or PRESS_RELEASE_TEMPLATE_ID
    )
    revision = result.get("revision") if "revision" in result else response.get("revision")
    receipt = (
        result.get("output_safety_receipt")
        if isinstance(result.get("output_safety_receipt"), dict)
        else response.get("output_safety_receipt")
    )
    verify_report_generation_output_receipt(
        {
            "session_id": session_id,
            "template_id": template_id,
            "revision": revision,
        },
        receipt if isinstance(receipt, dict) else None,
    )


def _generate_press_release_via_report_api(
    *,
    source_text: str,
    source_title: str = "",
    user_prompt: str = "",
    attachment_ids: list[str] | None = None,
    reference_date: str | None = None,
    reference_limit: int | None = None,
    generation_mode: str = "dynamic",
    agency_name: str = "",
    user_department: str = "",
) -> dict[str, Any]:
    resolved_generation_mode = (
        generation_mode if generation_mode in {"baseline", "dynamic"} else "dynamic"
    )
    body: dict[str, Any] = {
        "template_id": PRESS_RELEASE_TEMPLATE_ID,
        "source_title": source_title,
        "source_text": source_text,
        "user_prompt": user_prompt,
        "attachment_ids": list(attachment_ids or []),
        "live_llm": True,
        "generation_mode": resolved_generation_mode,
    }
    if reference_date:
        body["reference_date"] = reference_date
    if isinstance(reference_limit, int):
        body["reference_limit"] = reference_limit
    if agency_name:
        body["agency_name"] = agency_name
    if user_department:
        body["user_department"] = user_department

    try:
        response = _post_report_api_json("/api/document/generate", body)
        response = _normalize_report_generation_response(response)
        _verify_press_release_output_receipt(response)
        formatted = _format_press_release_response(response)
    except ReportPromptSafetyError as exc:
        return _report_prompt_safety_failure(exc)
    return formatted


def has_mcp_sdk() -> bool:
    """Return whether the official MCP SDK is importable."""

    try:
        from mcp.server.fastmcp import FastMCP  # noqa: F401
    except ImportError:
        return False
    return True


def build_server():
    """Build the FastMCP server instance."""

    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise OptionalDependencyError(
            "The MCP SDK is not installed yet. Run `uv sync` before starting the server."
        ) from exc

    mcp = FastMCP(
        "hwp-pretext",
        instructions=(
            "Analyze HWPX sources, measure layout through the rhwp sidecar, and preview "
            "reversible spacing patches."
        ),
        json_response=True,
    )

    @mcp.tool()
    def generate_general_report_draft(
        source_text: str,
        model: str | None = None,
        primary_goal: str = "",
    ) -> dict:
        """Generate a JSON-first general report draft from source text."""

        try:
            _validate_report_tool_inputs(primary_goal, source_text)
            result = generate_general_report_draft_job(
                source_text,
                model=model,
                primary_goal=primary_goal,
            ).model_dump(mode="json")
            validate_report_generation_output(result)
        except ReportPromptSafetyError as exc:
            return _report_prompt_safety_failure(exc)
        return result

    @mcp.tool()
    def generate_press_release(
        source_text: str,
        source_title: str = "",
        user_prompt: str = "",
        attachment_ids: list[str] | None = None,
        reference_date: str | None = None,
        reference_limit: int | None = None,
        generation_mode: str = "dynamic",
        agency_name: str = "",
        user_department: str = "",
    ) -> dict:
        """Generate a Report-owned press release editor session."""

        return _generate_press_release_via_report_api(
            source_text=source_text,
            source_title=source_title,
            user_prompt=user_prompt,
            attachment_ids=attachment_ids,
            reference_date=reference_date,
            reference_limit=reference_limit,
            generation_mode=generation_mode,
            agency_name=agency_name,
            user_department=user_department,
        )

    @mcp.tool()
    def validate_general_report_draft(payload: dict) -> dict:
        """Validate a JSON-first general report draft."""

        return validate_general_report_draft_job(payload).model_dump(mode="json")

    @mcp.tool()
    def convert_general_report_draft_to_payload(payload: dict) -> dict:
        """Convert a JSON-first draft to the general report assembly payload."""

        draft = validate_general_report_draft_job(payload)
        return general_report_draft_to_payload_job(draft)

    @mcp.tool()
    def run_general_report_workflow(
        source_text: str,
        draft: dict | None = None,
        live_openai: bool = False,
        model: str | None = None,
        timeout_seconds: float | None = None,
        include_header_table: bool = True,
        include_patch_preview: bool = False,
    ) -> dict:
        """Run the workflow without preserving artifact files."""

        try:
            _validate_report_tool_inputs(source_text)
            if draft is not None:
                validate_report_generation_output(draft)
        except ReportPromptSafetyError as exc:
            return _report_prompt_safety_failure(exc)
        with TemporaryDirectory() as output_dir:
            result = run_general_report_workflow_job(
                source_text,
                output_dir=output_dir,
                case_id="mcp_workflow",
                draft=draft,
                live_openai=live_openai,
                model=model,
                timeout_seconds=timeout_seconds,
                include_header_table=include_header_table,
                include_patch_preview=include_patch_preview,
            )
        response = {
            "case_id": result.case_id,
            "status": result.status,
            "warnings": list(result.warnings),
            "validation_summary": result.validation_summary or {},
            "layout_summary": result.layout_summary or {},
        }
        try:
            validate_report_generation_output(response)
        except ReportPromptSafetyError as exc:
            return _report_prompt_safety_failure(exc)
        return response

    @mcp.tool()
    def transpose_general_report_tables(
        payload: dict,
        table_ids: list[str] | None = None,
        mode: str = "horizontal_to_vertical",
        preserve_style: bool = True,
    ) -> dict:
        """Transpose selected general-report table payloads preview-first."""

        result = transpose_general_report_tables_job(
            payload,
            table_ids=table_ids,
            mode=mode,
            preserve_style=preserve_style,
        )
        return {
            "replacement_payload": result.replacement_payload,
            "change_summary": result.change_summary,
            "warnings": result.warnings,
        }

    @mcp.tool()
    def measure_rendered_hwpx(source: str, target_page_count: int | None = None) -> dict:
        """Measure assembled HWPX pages with rhwp."""

        return measure_rendered_hwpx_job(
            source,
            target_page_count=target_page_count,
        ).model_dump(mode="json")

    @mcp.tool()
    def generate_target_page_general_report(
        source_text: str,
        target_page_count: int = 1,
        max_attempts: int = 3,
        draft: dict | None = None,
        live_openai: bool = False,
        live_adjustment: bool = False,
        model: str | None = None,
        adjustment_model: str | None = None,
        timeout_seconds: float | None = None,
        output_dir: str | None = None,
        reference_snippets: list[str] | None = None,
        include_header_table: bool = True,
    ) -> dict:
        """Generate a general report and iterate toward exact target pages."""

        try:
            _validate_report_tool_inputs(source_text, reference_snippets or [])
            if draft is not None:
                validate_report_generation_output(draft)
        except ReportPromptSafetyError as exc:
            return _report_prompt_safety_failure(exc)
        result = generate_target_page_general_report_job(
            source_text,
            output_dir=output_dir or "output/target_page_general_report/mcp_run",
            target_page_count=target_page_count,
            max_attempts=max_attempts,
            draft=draft,
            live_openai=live_openai,
            live_adjustment=live_adjustment,
            model=model,
            adjustment_model=adjustment_model,
            timeout_seconds=timeout_seconds,
            reference_snippets=reference_snippets or [],
            include_header_table=include_header_table,
        )
        response = result.model_dump()
        try:
            validate_report_generation_output(response)
        except ReportPromptSafetyError as exc:
            return _report_prompt_safety_failure(exc)
        return response

    @mcp.tool()
    def estimate_document_height(source: str) -> dict:
        """Estimate whether an assembled HWPX exceeds one page."""

        return estimate_document_height_job(source).model_dump(mode="json")

    @mcp.tool()
    def propose_line_spacing_fit(
        source: str,
        min_percent: int = 135,
        preferred_min_percent: int = 150,
        step: int = 5,
    ) -> dict:
        """Return a preview-only line-spacing fit proposal."""

        return propose_line_spacing_fit_job(
            source,
            min_percent=min_percent,
            preferred_min_percent=preferred_min_percent,
            step=step,
        ).model_dump(mode="json")

    @mcp.tool()
    def propose_overflow_preview(source: str) -> dict:
        """Return the Phase 2 one-page fit preview."""

        return propose_overflow_preview_job(source).model_dump(mode="json")

    @mcp.tool()
    def analyze_hwpx(source: str) -> dict:
        """Analyze an HWPX or fixture JSON source."""

        return analyze_hwpx_job(source).model_dump(mode="json", by_alias=True)

    @mcp.tool()
    def list_overflow(source: str) -> list[dict]:
        """Return only overflowing paragraphs."""

        return [item.model_dump(mode="json", by_alias=True) for item in list_overflow_job(source)]

    @mcp.tool()
    def propose_spacing_fix(source: str, paragraph_id: str) -> dict:
        """Suggest a spacing fix for one paragraph."""

        return propose_spacing_fix_job(source, paragraph_id).model_dump(mode="json", by_alias=True)

    @mcp.tool()
    def propose_rewrite_fix(
        source: str,
        paragraph_id: str,
        allow_ratio: bool = False,
        min_ratio: int = 90,
    ) -> list[dict]:
        """Suggest conservative rewrites for one paragraph."""

        return [
            item.model_dump(mode="json", by_alias=True)
            for item in propose_rewrite_fix_job(
                source,
                paragraph_id,
                allow_ratio=allow_ratio,
                min_ratio=min_ratio,
            )
        ]

    @mcp.tool()
    def replace_paragraph_text(source: str, paragraph_id: str, replacement_text: str) -> dict:
        """Preview replacing a full paragraph."""

        return replace_paragraph_text_job(source, paragraph_id, replacement_text)

    @mcp.tool()
    def replace_sentence_text(
        source: str,
        paragraph_id: str,
        sentence_text: str,
        replacement_text: str,
        occurrence_index: int = 0,
    ) -> dict:
        """Preview replacing an exact sentence occurrence."""

        return replace_sentence_text_job(
            source,
            paragraph_id,
            sentence_text,
            replacement_text,
            occurrence_index=occurrence_index,
        )

    @mcp.tool()
    def propose_llm_rewrite_fix(
        source: str,
        paragraph_id: str,
        enabled: bool = False,
    ) -> list[dict]:
        """Return LLM rewrite previews when explicitly enabled."""

        return [
            item.model_dump(mode="json", by_alias=True)
            for item in propose_llm_rewrite_fix_job(
                source,
                paragraph_id,
                enabled=enabled,
            )
        ]

    @mcp.tool()
    def preview_patch(
        source: str,
        paragraph_id: str,
        suggested_spacing: int | None = None,
        suggested_ratio: int | None = None,
        replacement_text: str | None = None,
        allow_ratio: bool = False,
        min_ratio: int = 90,
    ) -> dict:
        """Preview a prospective patch."""

        return preview_patch_job(
            source,
            paragraph_id,
            suggested_spacing=suggested_spacing,
            suggested_ratio=suggested_ratio,
            replacement_text=replacement_text,
            allow_ratio=allow_ratio,
            min_ratio=min_ratio,
        ).model_dump(mode="json", by_alias=True)

    @mcp.tool()
    def apply_patch(
        source: str,
        paragraph_id: str,
        suggested_spacing: int | None = None,
        suggested_ratio: int | None = None,
        replacement_text: str | None = None,
        allow_ratio: bool = False,
        min_ratio: int = 90,
        output_path: str | None = None,
    ) -> dict:
        """Apply a patch and materialize a patched HWPX artifact when supported."""

        return apply_patch_job(
            source,
            paragraph_id,
            suggested_spacing=suggested_spacing,
            suggested_ratio=suggested_ratio,
            replacement_text=replacement_text,
            allow_ratio=allow_ratio,
            min_ratio=min_ratio,
            output_path=output_path,
        ).model_dump(mode="json", by_alias=True)

    return mcp


def run() -> None:
    """Run the FastMCP server using the default transport."""

    build_server().run()
