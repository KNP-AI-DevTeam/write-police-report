"""Internal-network smoke checks for routing, structured output, and audit token limits."""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.api.document_index import (
    document_index_path,
    get_main_chat_tools_enabled,
)
from hwp_fit_mcp.generation.chat_tool_selection import (
    APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
    REWRITE_SELECTED_TEXT_TOOL,
    ChatIntentRequest,
    ChatIntentSelection,
    OpenAIChatIntentRouter,
    _intent_system_prompt,
    _intent_user_prompt,
    candidate_chat_intent_tools,
    chat_intent_tool_specs,
    validate_chat_intent_selection,
)
from hwp_fit_mcp.generation.llm_provider import (
    LLMProvider,
    StructuredOutputLengthError,
    structured_output_diagnostics,
    structured_output_mode,
)
from hwp_fit_mcp.generation.press_release import (
    evaluate_press_release_publication_rules,
    evaluate_press_release_section_evidence,
    load_press_release_structure_requirements,
)
from hwp_fit_mcp.model_config import ModelEndpointProfile, load_model_endpoint_config

DEFAULT_OUTPUT_PATH = Path("/data/report_artifacts/internal_network_smoke_result.json")
DEFAULT_SESSION_ROOT = Path(os.environ.get("HWP_PRETEXT_SESSION_ROOT") or "/data/report_artifacts")
EVIDENCE_AUDIT_MAX_TOKENS_ENV = "HWP_PRETEXT_PRESS_RELEASE_EVIDENCE_AUDIT_MAX_TOKENS"
PUBLICATION_AUDIT_MAX_TOKENS_ENV = "HWP_PRETEXT_PRESS_RELEASE_PUBLICATION_AUDIT_MAX_TOKENS"


class SmokeFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "needs_review"]
    summary: str


class SmokeStructuredResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed"]
    summary: str
    findings: list[SmokeFinding] = Field(default_factory=list, max_length=1)


class SmokeNaturalLanguageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed"]
    summary: str
    reason: str


def main() -> None:
    args = _parse_args()
    result = run_smoke(args)
    output_path = Path(args.output).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"result_path={output_path}")
    if args.strict and result["summary"]["failed"] > 0:
        raise SystemExit(1)


def run_smoke(args: argparse.Namespace) -> dict[str, Any]:
    started_at = datetime.now(UTC).isoformat()
    profile = _resolve_profile(args)
    provider = _build_provider(profile) if profile is not None else None
    tests: list[dict[str, Any]] = []

    def add_case(
        name: str,
        fn: Callable[[], dict[str, Any]],
        *,
        live: bool = False,
    ) -> None:
        if live and provider is None:
            tests.append(
                {
                    "name": name,
                    "status": "skipped",
                    "elapsed_seconds": 0.0,
                    "details": {"reason": "model profile을 찾지 못했어요."},
                }
            )
            return
        tests.append(_run_case(name, fn))

    suites = set(args.suite)
    run_all = "all" in suites
    run_config = run_all or "config" in suites
    run_routing = run_all or "routing" in suites
    run_structured = run_all or "structured" in suites
    run_max_tokens = run_all or "max-tokens" in suites
    run_audit = run_all or "audit" in suites

    if run_config:
        add_case("config.roles", lambda: _check_config_roles(profile))
        add_case("router.default_setting", lambda: _check_router_default(Path(args.session_root)))
    if run_routing:
        add_case("routing.local_selected_text_append_guard", _check_local_selected_text_guard)
        if not args.skip_responses_routing:
            add_case(
                "routing.responses_api_selected_text",
                lambda: _check_responses_routing(provider, args.timeout_seconds),
                live=True,
            )
        if not args.skip_chat_completions_routing:
            add_case(
                "routing.chat_completions_tool_call_selected_text",
                lambda: _check_chat_completions_tool_routing(provider),
                live=True,
            )
    if run_structured:
        add_case(
            "structured.local_diagnostics_redaction",
            _check_structured_local_diagnostics_redaction,
        )
        add_case(
            "structured.natural_language_spacing",
            lambda: _check_structured_natural_language_spacing(provider, args.audit_max_tokens),
            live=True,
        )
    if run_max_tokens:
        add_case(
            "max_tokens.structured_1500",
            lambda: _check_structured_max_tokens(provider, args.audit_max_tokens),
            live=True,
        )
        add_case(
            "max_tokens.structured_length_limit",
            lambda: _check_structured_length_limit(provider, args.length_max_tokens),
            live=True,
        )
    if run_audit:
        os.environ[EVIDENCE_AUDIT_MAX_TOKENS_ENV] = str(args.audit_max_tokens)
        os.environ[PUBLICATION_AUDIT_MAX_TOKENS_ENV] = str(args.audit_max_tokens)
        add_case(
            "audit.evidence_section_compact",
            lambda: _check_evidence_section_audit(provider),
            live=True,
        )
        add_case(
            "audit.publication_compact",
            lambda: _check_publication_audit(provider),
            live=True,
        )

    return {
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(),
        "profile": _profile_summary(profile),
        "options": {
            "suite": args.suite,
            "audit_max_tokens": args.audit_max_tokens,
            "length_max_tokens": args.length_max_tokens,
            "session_root": str(args.session_root),
            "strict": args.strict,
        },
        "summary": _summarize(tests),
        "tests": tests,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run internal-network report-service routing and max_tokens smoke checks."
    )
    parser.add_argument(
        "--suite",
        action="append",
        choices=["all", "config", "routing", "structured", "max-tokens", "audit"],
        default=None,
        help="Suite to run. Repeatable. Default: all.",
    )
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--session-root", default=str(DEFAULT_SESSION_ROOT))
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="VLLM_API_KEY")
    parser.add_argument("--timeout-seconds", type=float, default=180.0)
    parser.add_argument("--audit-max-tokens", type=int, default=1500)
    parser.add_argument("--length-max-tokens", type=int, default=8)
    parser.add_argument("--skip-responses-routing", action="store_true")
    parser.add_argument("--skip-chat-completions-routing", action="store_true")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    args.suite = args.suite or ["all"]
    args.session_root = Path(args.session_root).expanduser()
    return args


def _resolve_profile(args: argparse.Namespace) -> ModelEndpointProfile | Any | None:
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
        return None
    return (
        config.role_profile("chat_intent_routing")
        or config.role_profile("chat_tool_selection")
        or config.default_profile()
    )


def _build_provider(profile: Any) -> LLMProvider:
    return LLMProvider(profile)


def _run_case(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        details = fn()
    except Exception as exc:
        return {
            "name": name,
            "status": "failed",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    status = str(details.pop("status", "passed"))
    return {
        "name": name,
        "status": status,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "details": details,
    }


def _check_config_roles(profile: Any | None) -> dict[str, Any]:
    config = load_model_endpoint_config()
    if config is None:
        return {"status": "failed", "reason": "model_endpoints.toml을 찾지 못했어요."}
    return {
        "status": "passed" if profile is not None else "failed",
        "config_path": str(config.path),
        "default_profile": config.default_profile_id,
        "chat_tool_selection": (config.role_profiles or {}).get("chat_tool_selection", ""),
        "chat_intent_routing": (config.role_profiles or {}).get("chat_intent_routing", ""),
        "resolved_profile": _profile_summary(profile),
    }


def _check_router_default(session_root: Path) -> dict[str, Any]:
    enabled = get_main_chat_tools_enabled(document_index_path(session_root))
    return {
        "status": "passed" if enabled else "failed",
        "main_chat_tools_enabled": enabled,
        "expectation": (
            "기본값은 true입니다. 기존 DB에 false가 저장되어 있으면 "
            "관리자 설정에서 다시 켜야 합니다."
        ),
    }


def _check_local_selected_text_guard() -> dict[str, Any]:
    request = _selected_text_addition_request()
    selection = validate_chat_intent_selection(
        request,
        ChatIntentSelection(
            name=APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
            arguments={"instruction": "선택 문단에 피해자 지원 절차를 추가"},
            confidence=0.8,
            reason="simulated append misroute",
        ),
    )
    return {
        "status": "passed" if selection.name == REWRITE_SELECTED_TEXT_TOOL else "failed",
        "selected_tool": selection.name,
        "arguments": selection.arguments,
    }


def _check_responses_routing(
    provider: LLMProvider | None,
    timeout_seconds: float,
) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    request = _selected_text_addition_request()
    router = OpenAIChatIntentRouter(
        model=provider.profile.model,
        client=provider.client,
        timeout_seconds=timeout_seconds,
    )
    selection = router.route(request)
    return _routing_result(selection)


def _check_chat_completions_tool_routing(provider: LLMProvider | None) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    request = _selected_text_addition_request()
    candidate_tools = request.candidate_tools or candidate_chat_intent_tools(request.context_kind)
    response = provider.client.chat.completions.create(
        model=provider.profile.model,
        messages=[
            {"role": "system", "content": _intent_system_prompt()},
            {"role": "user", "content": _intent_user_prompt(request, candidate_tools)},
        ],
        tools=_as_chat_completion_tools(chat_intent_tool_specs(candidate_tools)),
        tool_choice="auto",
        temperature=0.0,
        max_tokens=256,
    )
    choice = response.choices[0]
    message = choice.message
    tool_calls = getattr(message, "tool_calls", None) or []
    if not tool_calls:
        content = getattr(message, "content", "") or ""
        return {
            "status": "failed",
            "finish_reason": getattr(choice, "finish_reason", ""),
            "content_present": bool(content),
            "content_chars": len(content),
        }
    tool_call = tool_calls[0]
    raw_arguments = getattr(tool_call.function, "arguments", "") or "{}"
    selection = validate_chat_intent_selection(
        request,
        ChatIntentSelection(
            name=str(getattr(tool_call.function, "name", "")),
            arguments=json.loads(raw_arguments),
            confidence=0.0,
            reason="chat.completions tool-call probe",
            response_id=str(getattr(response, "id", "") or ""),
        ),
    )
    result = _routing_result(selection)
    result["raw_tool_name"] = str(getattr(tool_call.function, "name", ""))
    result["finish_reason"] = getattr(choice, "finish_reason", "")
    return result


def _check_structured_max_tokens(provider: LLMProvider | None, max_tokens: int) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    result = provider.generate_structured(
        [
            {
                "role": "system",
                "content": "JSON schema에 맞춰 짧고 결정적으로 답하세요.",
            },
            {
                "role": "user",
                "content": (
                    "status는 completed, summary는 'max_tokens smoke ok', "
                    "findings는 status ok인 항목 정확히 하나만 작성하세요."
                ),
            },
        ],
        response_schema=SmokeStructuredResult,
        temperature=0.0,
        max_tokens=max_tokens,
    )
    return {
        "status": "passed",
        "max_tokens": max_tokens,
        "result_status": result.status,
        "summary_chars": len(result.summary),
        "finding_count": len(result.findings),
    }


def _check_structured_natural_language_spacing(
    provider: LLMProvider | None, max_tokens: int
) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    expected_summary = "현장 대응 시간을 15% 줄였습니다"
    expected_reason = "첨부 자료의 수치와 문장 사이 공백을 유지합니다"
    result = provider.generate_structured(
        [
            {
                "role": "system",
                "content": (
                    "JSON schema에 맞춰 답하되 문자열 값 안의 한국어 띄어쓰기를 "
                    "반드시 유지하세요."
                ),
            },
            {
                "role": "user",
                "content": (
                    "status는 completed로 두세요. "
                    f"summary는 정확히 '{expected_summary}'로 작성하세요. "
                    f"reason은 정확히 '{expected_reason}'로 작성하세요."
                ),
            },
        ],
        response_schema=SmokeNaturalLanguageResult,
        temperature=0.0,
        max_tokens=max_tokens,
    )
    summary_matches = result.summary == expected_summary
    reason_matches = result.reason == expected_reason
    return {
        "status": "passed" if summary_matches and reason_matches else "failed",
        "max_tokens": max_tokens,
        "summary_matches_expected": summary_matches,
        "reason_matches_expected": reason_matches,
        "summary_has_space": " " in result.summary,
        "reason_has_space": " " in result.reason,
        "summary_chars": len(result.summary),
        "reason_chars": len(result.reason),
        "expectation": (
            "vLLM disable_any_whitespace는 JSON 구조 공백 제거 옵션이므로 "
            "문자열 값 내부의 자연어 띄어쓰기는 유지되어야 합니다."
        ),
    }


def _check_structured_length_limit(provider: LLMProvider | None, max_tokens: int) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    try:
        provider.generate_structured(
            [
                {
                    "role": "system",
                    "content": "JSON schema를 반드시 지키되 summary를 길게 작성하세요.",
                },
                {
                    "role": "user",
                    "content": (
                        "status는 completed로 두고, summary에는 내부망 smoke 테스트 설명을 "
                        "한국어로 가능한 길게 작성하세요. findings도 두 개 이상 작성하세요."
                    ),
                },
            ],
            response_schema=SmokeStructuredResult,
            temperature=0.0,
            max_tokens=max_tokens,
        )
    except StructuredOutputLengthError as exc:
        diagnostics = exc.diagnostics
        has_raw_keys = _contains_forbidden_raw_keys(diagnostics)
        return {
            "status": "failed" if has_raw_keys else "passed",
            "max_tokens": max_tokens,
            "observed": type(exc).__name__,
            "message": str(exc),
            "diagnostics": diagnostics,
            "diagnostics_has_raw_keys": has_raw_keys,
        }
    return {
        "status": "warning",
        "max_tokens": max_tokens,
        "message": (
            "길이 제한 재현이 되지 않았어요. length-max-tokens를 더 낮춰 "
            "다시 실행해 보세요."
        ),
    }


def _check_structured_local_diagnostics_redaction() -> dict[str, Any]:
    diagnostics = structured_output_diagnostics(
        '{"status":"completed","summary":"ok"}' + ("\n" * 600),
        schema_name="SmokeStructuredResult",
        model="local-test",
        profile_id="local-test",
        finish_reason="length",
        max_tokens=8,
        usage=None,
        elapsed_seconds=0.01,
    )
    has_raw_keys = _contains_forbidden_raw_keys(diagnostics)
    return {
        "status": "failed" if has_raw_keys else "passed",
        "diagnostics_has_raw_keys": has_raw_keys,
        "tail_repeat": diagnostics.get("tail_repeat"),
        "char_count": diagnostics.get("char_count"),
        "thinking_markers": diagnostics.get("thinking_markers"),
    }


def _contains_forbidden_raw_keys(value: Any) -> bool:
    forbidden = {"content", "raw_content", "raw_response", "head", "tail", "tail_repr", "text"}
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key) in forbidden:
                return True
            if _contains_forbidden_raw_keys(child):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_forbidden_raw_keys(item) for item in value)
    return False


def _check_evidence_section_audit(provider: LLMProvider | None) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    requirements = load_press_release_structure_requirements("정책")
    if not requirements:
        return {"status": "skipped", "reason": "정책 보도자료 structure requirement 없음"}
    section_label = requirements[0].section_label
    audit = evaluate_press_release_section_evidence(
        provider=provider,
        source_title="실종아동 발견 지원 AI 시범운영",
        source_text=(
            "경찰청은 2026년 6월부터 실종아동 발견 지원 AI 시스템을 시범운영한다. "
            "시범운영은 서울과 부산 2개 지역에서 진행하며, 신고 접수 뒤 공개수색 대상 여부를 "
            "담당자가 검토하는 절차를 유지한다. 개인정보는 비식별 처리하고 접근 권한을 제한한다."
        ),
        category_major="정책",
        section_label=section_label,
        section_text=(
            "경찰청은 2026년 6월부터 실종아동 발견 지원 AI 시스템을 서울과 부산에서 "
            "시범운영하고, 담당자 검토와 개인정보 보호 절차를 함께 적용한다."
        ),
    )
    return {
        "status": "passed" if audit.status in {"completed", "skipped"} else "failed",
        "audit_status": audit.status,
        "summary": audit.summary,
        "error_message": audit.error_message,
        "finding_count": len(audit.findings),
    }


def _check_publication_audit(provider: LLMProvider | None) -> dict[str, Any]:
    if provider is None:
        return {"status": "skipped", "reason": "provider 없음"}
    audit = evaluate_press_release_publication_rules(
        provider=provider,
        category_major="정책",
        source_title="실종아동 발견 지원 AI 시범운영",
        source_text="실종아동 발견 지원 AI 시스템 시범운영 계획과 개인정보 보호 조치.",
        payload={
            "제목": "경찰청, 실종아동 발견 지원 AI 시범운영",
            "문단목록": [
                {
                    "제목": "개요",
                    "내용": (
                        "경찰청은 2026년 6월부터 서울과 부산에서 실종아동 발견 지원 AI 시스템을 "
                        "시범운영한다."
                    ),
                },
                {
                    "제목": "운영 방식",
                    "내용": (
                        "신고 접수 이후 담당자가 공개수색 대상 여부를 검토하며, 개인정보는 "
                        "비식별 처리하고 접근 권한을 제한한다."
                    ),
                },
            ],
        },
    )
    return {
        "status": "passed" if audit.status in {"completed", "skipped"} else "failed",
        "audit_status": audit.status,
        "summary": audit.summary,
        "error_message": audit.error_message,
        "finding_count": len(audit.findings),
    }


def _selected_text_addition_request() -> ChatIntentRequest:
    return ChatIntentRequest(
        instruction="선택한 문단에 피해자 지원 절차 내용을 추가해줘",
        template_id="press-release",
        context_kind="selected_text",
        attached_target_kind="text",
        attached_target_json_path="문단목록[1].내용",
        selected_text_excerpt="경찰은 사고 경위를 조사하고 관계기관과 협조하고 있다.",
        candidate_tools=candidate_chat_intent_tools("selected_text"),
    )


def _routing_result(selection: ChatIntentSelection) -> dict[str, Any]:
    return {
        "status": "passed" if selection.name == REWRITE_SELECTED_TEXT_TOOL else "failed",
        "selected_tool": selection.name,
        "arguments": selection.arguments,
        "confidence": selection.confidence,
        "reason": selection.reason,
        "unsupported_reason": selection.unsupported_reason,
        "response_id": selection.response_id,
    }


def _as_chat_completion_tools(response_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": str(tool.get("name") or ""),
                "description": str(tool.get("description") or ""),
                "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for tool in response_tools
    ]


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
        "structured_output_mode": structured_output_mode(profile),
    }


def _summarize(tests: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"passed": 0, "failed": 0, "skipped": 0, "warning": 0}
    for item in tests:
        status = str(item.get("status") or "failed")
        counts[status] = counts.get(status, 0) + 1
    return {
        "total": len(tests),
        "passed": counts.get("passed", 0),
        "failed": counts.get("failed", 0),
        "skipped": counts.get("skipped", 0),
        "warning": counts.get("warning", 0),
    }


if __name__ == "__main__":
    main()
