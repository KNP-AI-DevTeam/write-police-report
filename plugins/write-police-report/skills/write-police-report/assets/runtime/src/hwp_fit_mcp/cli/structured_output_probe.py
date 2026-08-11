"""Probe vLLM structured-output loops without storing raw model content."""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.generation.llm_provider import (
    LLMProvider,
    _openai_strict_json_schema,
    structured_output_diagnostics,
)
from hwp_fit_mcp.model_config import ModelEndpointProfile, load_model_endpoint_config

DEFAULT_OUTPUT_PATH = Path("/data/report_artifacts/structured_output_probe.json")


class DebugFlatResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed"]
    summary: str


class DebugFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "needs_review"]
    summary: str


class DebugArrayResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed"]
    summary: str
    findings: list[DebugFinding] = Field(default_factory=list)


class DebugLimitedArrayResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed"]
    summary: str
    findings: list[DebugFinding] = Field(default_factory=list, max_length=1)


@dataclass(frozen=True)
class ProbeCase:
    case_id: str
    response_mode: Literal["json_schema", "json_object", "plain"]
    schema_kind: Literal["flat", "array", "limited_array"]
    prompt_kind: Literal["original", "anti_markdown", "minified"]
    max_tokens: int
    temperature: float = 0.0
    top_p: float | None = None
    note: str = ""


def main() -> None:
    args = _parse_args()
    cases = _select_cases(_default_cases(), args)
    if args.dry_run:
        result = {
            "cases": [case.__dict__ for case in cases],
            "summary": {"total": len(cases), "dry_run": True},
        }
    else:
        result = run_probe(args, cases)
    output_path = Path(args.output).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"result_path={output_path}")
    if args.strict and result["summary"].get("errors", 0) > 0:
        raise SystemExit(1)


def run_probe(args: argparse.Namespace, cases: list[ProbeCase]) -> dict[str, Any]:
    profile = _resolve_profile(args)
    provider = LLMProvider(profile)
    output_path = Path(args.output).expanduser()
    results = [_run_case(case, provider=provider) for case in cases]
    return {
        "started_at": datetime.now(UTC).isoformat(),
        "profile": _profile_summary(profile),
        "options": {
            "output": str(output_path),
            "case_ids": args.case_id or [],
            "quick": args.quick,
            "top_p": args.top_p,
            "strict": args.strict,
        },
        "summary": _summary(results),
        "cases": results,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Probe Gemma/vLLM JSON-schema guided decoding loops by comparing "
            "plain/json_object/json_schema and flat/array schemas."
        )
    )
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--case-id", action="append", default=None)
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run only the shortest high-signal cases.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="VLLM_API_KEY")
    parser.add_argument("--timeout-seconds", type=float, default=240.0)
    parser.add_argument("--top-p", type=float, default=None)
    parser.add_argument("--strict", action="store_true")
    return parser.parse_args()


def _resolve_profile(args: argparse.Namespace) -> ModelEndpointProfile | Any:
    if args.model or args.base_url:
        return SimpleNamespace(
            profile_id="cli_override",
            label="CLI override",
            provider="openai-compatible",
            model=args.model or "gemma-4-31b",
            base_url=args.base_url,
            timeout_seconds=args.timeout_seconds,
            api_key_env=args.api_key_env,
        )
    config = load_model_endpoint_config()
    if config is None:
        raise RuntimeError("model_endpoints.toml을 찾지 못했어요.")
    profile = (
        config.role_profile("chat_intent_routing")
        or config.role_profile("chat_tool_selection")
        or config.default_profile()
    )
    if profile is None:
        raise RuntimeError("structured-output probe에 사용할 model profile을 찾지 못했어요.")
    return profile


def _select_cases(cases: list[ProbeCase], args: argparse.Namespace) -> list[ProbeCase]:
    if args.top_p is not None:
        cases = [
            ProbeCase(
                **{
                    **case.__dict__,
                    "top_p": args.top_p,
                    "case_id": f"{case.case_id}_top_p_{args.top_p:g}",
                }
            )
            for case in cases
        ]
    if args.quick:
        quick_ids = {
            "plain_array_512",
            "json_object_array_1500",
            "json_schema_flat_512",
            "json_schema_array_original_1500",
            "json_schema_array_anti_markdown_1500",
            "json_schema_limited_array_1500",
        }
        cases = [case for case in cases if case.case_id in quick_ids]
    if args.case_id:
        allow = set(args.case_id)
        cases = [case for case in cases if case.case_id in allow]
    return cases


def _run_case(case: ProbeCase, *, provider: LLMProvider) -> dict[str, Any]:
    started = time.perf_counter()
    request_kwargs = _request_kwargs(case, provider=provider)
    try:
        response = provider.client.chat.completions.create(**request_kwargs)
        elapsed_seconds = round(time.perf_counter() - started, 3)
        choice = response.choices[0]
        content = choice.message.content or ""
        finish_reason = str(getattr(choice, "finish_reason", "") or "")
        diagnostics = structured_output_diagnostics(
            content,
            schema_name=_schema_model(case.schema_kind).__name__,
            model=str(getattr(provider.profile, "model", "") or ""),
            profile_id=str(getattr(provider.profile, "profile_id", "") or ""),
            finish_reason=finish_reason,
            max_tokens=case.max_tokens,
            usage=getattr(response, "usage", None),
            elapsed_seconds=elapsed_seconds,
        )
        parsed_ok, parse_error = _parse_status(content, case)
        status = "passed"
        if finish_reason == "length":
            status = "length"
        elif not parsed_ok and case.response_mode != "plain":
            status = "invalid_json"
        return {
            "case_id": case.case_id,
            "status": status,
            "elapsed_seconds": elapsed_seconds,
            "finish_reason": finish_reason,
            "response_mode": case.response_mode,
            "schema_kind": case.schema_kind,
            "prompt_kind": case.prompt_kind,
            "max_tokens": case.max_tokens,
            "temperature": case.temperature,
            "top_p": case.top_p,
            "usage": _usage_dict(getattr(response, "usage", None)),
            "parsed_ok": parsed_ok,
            "parse_error": parse_error,
            "diagnostics": diagnostics,
            "note": case.note,
        }
    except Exception as exc:
        return {
            "case_id": case.case_id,
            "status": "error",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "response_mode": case.response_mode,
            "schema_kind": case.schema_kind,
            "prompt_kind": case.prompt_kind,
            "max_tokens": case.max_tokens,
            "temperature": case.temperature,
            "top_p": case.top_p,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "note": case.note,
        }


def _request_kwargs(case: ProbeCase, *, provider: LLMProvider) -> dict[str, Any]:
    messages = _messages(case.prompt_kind, case.schema_kind)
    kwargs: dict[str, Any] = {
        "model": provider.profile.model,
        "messages": messages,
        "temperature": case.temperature,
        "max_tokens": case.max_tokens,
    }
    if case.top_p is not None:
        kwargs["top_p"] = case.top_p
    if case.response_mode == "json_schema":
        schema_model = _schema_model(case.schema_kind)
        kwargs["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_model.__name__,
                "schema": _openai_strict_json_schema(schema_model.model_json_schema()),
                "strict": True,
            },
        }
    elif case.response_mode == "json_object":
        kwargs["response_format"] = {"type": "json_object"}
    return kwargs


def _messages(
    prompt_kind: Literal["original", "anti_markdown", "minified"],
    schema_kind: Literal["flat", "array", "limited_array"],
) -> list[dict[str, str]]:
    if prompt_kind == "original":
        return [
            {"role": "system", "content": "JSON schema에 맞춰 짧고 결정적으로 답하세요."},
            {
                "role": "user",
                "content": (
                    "status는 completed, summary는 'max_tokens smoke ok', "
                    "findings는 status ok인 항목 하나로 작성하세요."
                    if schema_kind != "flat"
                    else "status는 completed, summary는 'max_tokens smoke ok'로 작성하세요."
                ),
            },
        ]
    if prompt_kind == "anti_markdown":
        return [
            {
                "role": "system",
                "content": (
                    "Return ONLY a valid JSON object. Do NOT wrap JSON in markdown blocks. "
                    "Do NOT write ```json. Do NOT write <think>, reasoning, preamble, "
                    "or explanation. Do NOT repeat keys or array items. "
                    "Start with { and stop immediately after the final }."
                ),
            },
            {
                "role": "user",
                "content": (
                    '{"status":"completed","summary":"max_tokens smoke ok",'
                    '"findings":[{"status":"ok","summary":"done"}]}'
                    if schema_kind != "flat"
                    else '{"status":"completed","summary":"max_tokens smoke ok"}'
                ),
            },
        ]
    return [
        {
            "role": "system",
            "content": (
                "Output one minified JSON object only. No markdown. No whitespace padding. "
                "No repeated fields. End after }."
            ),
        },
        {
            "role": "user",
            "content": (
                '{"status":"completed","summary":"ok","findings":[{"status":"ok","summary":"done"}]}'
                if schema_kind != "flat"
                else '{"status":"completed","summary":"ok"}'
            ),
        },
    ]


def _schema_model(
    schema_kind: Literal["flat", "array", "limited_array"],
) -> type[BaseModel]:
    if schema_kind == "flat":
        return DebugFlatResult
    if schema_kind == "limited_array":
        return DebugLimitedArrayResult
    return DebugArrayResult


def _parse_status(content: str, case: ProbeCase) -> tuple[bool, str]:
    if not content.strip():
        return False, "empty content"
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if case.response_mode == "plain":
        return True, ""
    try:
        _schema_model(case.schema_kind).model_validate(payload)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def _usage_dict(usage: Any) -> dict[str, Any]:
    if usage is None:
        return {}
    return {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
    }


def _default_cases() -> list[ProbeCase]:
    return [
        ProbeCase(
            case_id="plain_array_512",
            response_mode="plain",
            schema_kind="array",
            prompt_kind="anti_markdown",
            max_tokens=512,
            note="No response_format: checks whether the model itself can stop.",
        ),
        ProbeCase(
            case_id="json_object_array_1500",
            response_mode="json_object",
            schema_kind="array",
            prompt_kind="anti_markdown",
            max_tokens=1500,
            note="JSON object mode without strict schema; separates schema-guided decoding issues.",
        ),
        ProbeCase(
            case_id="json_schema_flat_512",
            response_mode="json_schema",
            schema_kind="flat",
            prompt_kind="anti_markdown",
            max_tokens=512,
            note="Flat strict schema: should finish quickly if strict JSON itself is healthy.",
        ),
        ProbeCase(
            case_id="json_schema_flat_1500",
            response_mode="json_schema",
            schema_kind="flat",
            prompt_kind="anti_markdown",
            max_tokens=1500,
            note="Flat schema with larger budget: catches whitespace/end-token loops.",
        ),
        ProbeCase(
            case_id="json_schema_array_original_1500",
            response_mode="json_schema",
            schema_kind="array",
            prompt_kind="original",
            max_tokens=1500,
            note="Original structured smoke shape.",
        ),
        ProbeCase(
            case_id="json_schema_array_anti_markdown_1500",
            response_mode="json_schema",
            schema_kind="array",
            prompt_kind="anti_markdown",
            max_tokens=1500,
            note="Same array schema with explicit no-markdown/no-thinking stop instructions.",
        ),
        ProbeCase(
            case_id="json_schema_array_anti_markdown_3000",
            response_mode="json_schema",
            schema_kind="array",
            prompt_kind="anti_markdown",
            max_tokens=3000,
            note="Confirms whether larger budget only delays the loop.",
        ),
        ProbeCase(
            case_id="json_schema_limited_array_1500",
            response_mode="json_schema",
            schema_kind="limited_array",
            prompt_kind="anti_markdown",
            max_tokens=1500,
            note="Adds maxItems=1 equivalent via Pydantic max_length.",
        ),
        ProbeCase(
            case_id="json_schema_limited_array_minified_1500",
            response_mode="json_schema",
            schema_kind="limited_array",
            prompt_kind="minified",
            max_tokens=1500,
            note="maxItems plus minified output instruction.",
        ),
    ]


def _summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    statuses: dict[str, int] = {}
    suspicious = 0
    for result in results:
        status = str(result.get("status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        diagnostics = result.get("diagnostics") or {}
        tail_repeat = diagnostics.get("tail_repeat") or {}
        if int(tail_repeat.get("repeat_count") or 0) >= 5:
            suspicious += 1
    return {
        "total": len(results),
        "passed": statuses.get("passed", 0),
        "length": statuses.get("length", 0),
        "invalid_json": statuses.get("invalid_json", 0),
        "errors": statuses.get("error", 0),
        "suspicious_loop_patterns": suspicious,
        "statuses": statuses,
    }


def _profile_summary(profile: Any | None) -> dict[str, Any]:
    if profile is None:
        return {}
    return {
        "profile_id": getattr(profile, "profile_id", ""),
        "label": getattr(profile, "label", ""),
        "provider": getattr(profile, "provider", ""),
        "model": getattr(profile, "model", ""),
        "base_url": getattr(profile, "base_url", ""),
        "timeout_seconds": getattr(profile, "timeout_seconds", None),
        "api_key_env": getattr(profile, "api_key_env", ""),
    }


if __name__ == "__main__":
    main()
