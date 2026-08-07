"""Run multi-case chat intent routing experiments against the configured model."""

from __future__ import annotations

import argparse
import csv
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from hwp_fit_mcp.generation.chat_tool_selection import (
    ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL,
    ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,
    ADJUST_SELECTED_TEXT_SPACING_TOOL,
    APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
    CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,
    DELETE_SELECTED_PARAGRAPH_TOOL,
    EDIT_TABLE_PAYLOAD_TOOL,
    FIT_DOCUMENT_TO_PAGE_TOOL,
    INSPECT_DOCUMENT_CONTEXT_TOOL,
    MEASURE_RENDERED_HWPX_TOOL,
    REDUCE_SELECTED_TEXT_ONE_LINE_TOOL,
    REWRITE_DOCUMENT_PAYLOAD_TOOL,
    REWRITE_SELECTED_TEXT_TOOL,
    TRANSPOSE_SELECTED_TABLE_TOOL,
    UNSUPPORTED_CHAT_REQUEST_TOOL,
    ChatIntentRequest,
    ChatIntentSelection,
    OpenAIChatIntentRouter,
    candidate_chat_intent_tools,
    chat_intent_tool_specs,
    validate_chat_intent_selection,
)
from hwp_fit_mcp.generation.chat_tool_selection import (
    _intent_system_prompt,
    _intent_user_prompt,
)
from hwp_fit_mcp.generation.llm_provider import LLMProvider
from hwp_fit_mcp.model_config import ModelEndpointProfile, load_model_endpoint_config

RouteMode = Literal["responses", "chat-completions", "local-guard"]
ContextKind = Literal["selected_text", "selected_table", "whole_document"]

DEFAULT_OUTPUT_PATH = Path("/data/report_artifacts/chat_routing_matrix.json")


@dataclass(frozen=True)
class RoutingCase:
    case_id: str
    instruction: str
    context_kind: ContextKind
    template_id: str
    expected_tools: tuple[str, ...]
    attached_target_kind: str = ""
    attached_target_json_path: str = ""
    selected_text_excerpt: str = ""
    current_page_count: int | None = None
    reference_snippet_count: int = 0
    simulated_raw_tool: str = ""
    note: str = ""

    def to_request(self) -> ChatIntentRequest:
        return ChatIntentRequest(
            instruction=self.instruction,
            template_id=self.template_id,
            context_kind=self.context_kind,
            attached_target_kind=self.attached_target_kind or None,
            attached_target_json_path=self.attached_target_json_path or None,
            selected_text_excerpt=self.selected_text_excerpt or None,
            current_page_count=self.current_page_count,
            reference_snippet_count=self.reference_snippet_count,
            candidate_tools=candidate_chat_intent_tools(self.context_kind),
        )


def main() -> None:
    args = _parse_args()
    result = run_matrix(args)
    output_path = Path(args.output).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.csv_output:
        _write_csv(Path(args.csv_output).expanduser(), result)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"result_path={output_path}")
    if args.csv_output:
        print(f"csv_path={Path(args.csv_output).expanduser()}")
    if args.strict and result["summary"]["failed"] > 0:
        raise SystemExit(1)


def run_matrix(args: argparse.Namespace) -> dict[str, Any]:
    cases = _load_cases(Path(args.cases).expanduser()) if args.cases else _builtin_cases()
    if args.case_id:
        allow = set(args.case_id)
        cases = [case for case in cases if case.case_id in allow]
    if args.context:
        contexts = set(args.context)
        cases = [case for case in cases if case.context_kind in contexts]
    if args.limit:
        cases = cases[: args.limit]

    profile = _resolve_profile(args)
    provider = None if args.mode == "local-guard" else _build_provider(profile)
    rows = [
        _run_case(
            case,
            mode=args.mode,
            provider=provider,
            timeout_seconds=args.timeout_seconds,
        )
        for case in cases
    ]
    return {
        "started_at": datetime.now(UTC).isoformat(),
        "profile": _profile_summary(profile),
        "options": {
            "mode": args.mode,
            "case_count": len(cases),
            "limit": args.limit,
            "contexts": args.context or [],
            "case_ids": args.case_id or [],
            "timeout_seconds": args.timeout_seconds,
        },
        "summary": _summary(rows),
        "cases": rows,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run chat routing matrix cases and compare selected tools with expectations."
    )
    parser.add_argument(
        "--mode",
        choices=["responses", "chat-completions", "local-guard"],
        default="responses",
        help="responses uses the product router path. chat-completions probes vLLM tool_calls. local-guard tests validation only.",
    )
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--csv-output", default="")
    parser.add_argument("--cases", default="", help="Optional JSON file with custom cases.")
    parser.add_argument("--case-id", action="append", default=None)
    parser.add_argument(
        "--context",
        action="append",
        choices=["selected_text", "selected_table", "whole_document"],
        default=None,
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="VLLM_API_KEY")
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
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
        raise RuntimeError("chat routing에 사용할 model profile을 찾지 못했어요.")
    return profile


def _build_provider(profile: Any) -> LLMProvider:
    return LLMProvider(profile)


def _run_case(
    case: RoutingCase,
    *,
    mode: RouteMode,
    provider: LLMProvider | None,
    timeout_seconds: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        request = case.to_request()
        if mode == "responses":
            raw_selection = _route_responses(request, provider, timeout_seconds)
        elif mode == "chat-completions":
            raw_selection = _route_chat_completions(request, provider)
        else:
            raw_selection = _route_local_guard(case, request)
        selection = validate_chat_intent_selection(request, raw_selection)
        passed = selection.name in set(case.expected_tools)
        return {
            "case_id": case.case_id,
            "status": "passed" if passed else "failed",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "instruction": case.instruction,
            "context_kind": case.context_kind,
            "template_id": case.template_id,
            "expected_tools": list(case.expected_tools),
            "raw_tool": raw_selection.name,
            "selected_tool": selection.name,
            "arguments": selection.arguments,
            "confidence": selection.confidence,
            "reason": selection.reason,
            "unsupported_reason": selection.unsupported_reason,
            "response_id": selection.response_id,
            "note": case.note,
        }
    except Exception as exc:
        return {
            "case_id": case.case_id,
            "status": "error",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "instruction": case.instruction,
            "context_kind": case.context_kind,
            "template_id": case.template_id,
            "expected_tools": list(case.expected_tools),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "note": case.note,
        }


def _route_responses(
    request: ChatIntentRequest,
    provider: LLMProvider | None,
    timeout_seconds: float,
) -> ChatIntentSelection:
    if provider is None:
        raise RuntimeError("provider 없음")
    router = OpenAIChatIntentRouter(
        model=provider.profile.model,
        client=provider.client,
        timeout_seconds=timeout_seconds,
    )
    return router.route(request)


def _route_chat_completions(
    request: ChatIntentRequest,
    provider: LLMProvider | None,
) -> ChatIntentSelection:
    if provider is None:
        raise RuntimeError("provider 없음")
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
        return ChatIntentSelection(
            name=UNSUPPORTED_CHAT_REQUEST_TOOL,
            arguments={},
            confidence=0.0,
            reason=f"no_tool_call_finish_reason={getattr(choice, 'finish_reason', '')}",
            unsupported_reason=(getattr(message, "content", "") or "")[:300],
            response_id=str(getattr(response, "id", "") or ""),
        )
    tool_call = tool_calls[0]
    raw_arguments = getattr(tool_call.function, "arguments", "") or "{}"
    arguments = json.loads(raw_arguments)
    return ChatIntentSelection(
        name=str(getattr(tool_call.function, "name", "")),
        arguments=arguments if isinstance(arguments, dict) else {},
        confidence=1.0,
        reason="chat.completions tool_calls",
        response_id=str(getattr(response, "id", "") or ""),
    )


def _route_local_guard(case: RoutingCase, request: ChatIntentRequest) -> ChatIntentSelection:
    raw_tool = case.simulated_raw_tool or case.expected_tools[0]
    return ChatIntentSelection(
        name=raw_tool,
        arguments={"instruction": case.instruction},
        confidence=1.0,
        reason="local_guard_simulation",
    )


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


def _load_cases(path: Path) -> list[RoutingCase]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("cases JSON은 list 또는 {'cases': [...]} 형식이어야 합니다.")
    return [_case_from_mapping(item) for item in items]


def _case_from_mapping(item: Any) -> RoutingCase:
    if not isinstance(item, dict):
        raise ValueError("case item은 JSON object여야 합니다.")
    expected = item.get("expected_tools") or item.get("expected_tool") or []
    if isinstance(expected, str):
        expected_tools = (expected,)
    else:
        expected_tools = tuple(str(value) for value in expected)
    if not expected_tools:
        raise ValueError("expected_tools를 최소 하나 입력해 주세요.")
    return RoutingCase(
        case_id=str(item.get("case_id") or item.get("id") or "").strip(),
        instruction=str(item.get("instruction") or ""),
        context_kind=str(item.get("context_kind") or "whole_document"),  # type: ignore[arg-type]
        template_id=str(item.get("template_id") or "general-report"),
        expected_tools=expected_tools,
        attached_target_kind=str(item.get("attached_target_kind") or ""),
        attached_target_json_path=str(item.get("attached_target_json_path") or ""),
        selected_text_excerpt=str(item.get("selected_text_excerpt") or ""),
        current_page_count=item.get("current_page_count"),
        reference_snippet_count=int(item.get("reference_snippet_count") or 0),
        simulated_raw_tool=str(item.get("simulated_raw_tool") or ""),
        note=str(item.get("note") or ""),
    )


def _builtin_cases() -> list[RoutingCase]:
    return [
        RoutingCase(
            case_id="selected_text_add_content_press_release",
            instruction="선택한 문단에 피해자 지원 절차 내용을 추가해줘",
            context_kind="selected_text",
            template_id="press-release",
            expected_tools=(REWRITE_SELECTED_TEXT_TOOL,),
            attached_target_kind="text",
            attached_target_json_path="문단목록[1].내용",
            selected_text_excerpt="경찰은 사고 경위를 조사하고 관계기관과 협조하고 있다.",
            simulated_raw_tool=APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,
            note="append로 잘못 골라도 validator가 selected text rewrite로 보정해야 함",
        ),
        RoutingCase(
            case_id="selected_text_rewrite_tone",
            instruction="선택 문장을 보도자료 문체로 자연스럽게 다듬어줘",
            context_kind="selected_text",
            template_id="press-release",
            expected_tools=(REWRITE_SELECTED_TEXT_TOOL,),
            attached_target_kind="text",
            attached_target_json_path="문단목록[2].내용",
            selected_text_excerpt="향후 적극적으로 단속할 예정임.",
        ),
        RoutingCase(
            case_id="selected_text_one_line_reduction",
            instruction="선택한 문장이 한 줄 덜 차지하게 줄여줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(REDUCE_SELECTED_TEXT_ONE_LINE_TOOL, REWRITE_SELECTED_TEXT_TOOL),
            attached_target_kind="text",
            attached_target_json_path="본문[0].헤드라인목록[0].상위항목목록[0].본문줄목록[0].text",
            selected_text_excerpt="정상 상태를 유지하고 있으나 점검 항목이 많아 문장이 길어짐",
        ),
        RoutingCase(
            case_id="selected_text_to_table",
            instruction="선택한 내용을 표로 정리해줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(CONVERT_SELECTED_TEXT_TO_TABLE_TOOL,),
            attached_target_kind="text",
            attached_target_json_path="본문[0].헤드라인목록[0].상위항목목록[0].본문줄목록[1].text",
            selected_text_excerpt="예산, 일정, 담당부서, 위험요인을 한 문단에 적어둔 내용",
        ),
        RoutingCase(
            case_id="selected_text_spacing",
            instruction="선택한 문단 자간을 조금 줄여줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(ADJUST_SELECTED_TEXT_SPACING_TOOL,),
            attached_target_kind="text",
            selected_text_excerpt="줄 끝에서 한 글자가 넘어가는 문장",
        ),
        RoutingCase(
            case_id="selected_text_delete",
            instruction="선택한 문단은 삭제해줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(DELETE_SELECTED_PARAGRAPH_TOOL,),
            attached_target_kind="text",
            selected_text_excerpt="삭제 대상 문단",
        ),
        RoutingCase(
            case_id="selected_text_add_explanation",
            instruction="선택한 항목 아래에 설명을 덧붙여줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(ADD_EXPLANATION_TO_SELECTED_TEXT_TOOL, REWRITE_SELECTED_TEXT_TOOL),
            attached_target_kind="text",
            selected_text_excerpt="AI 검색 고도화 추진",
            note="일반보고 항목 설명 추가와 단순 선택문 rewrite 사이 경계 케이스",
        ),
        RoutingCase(
            case_id="selected_text_save_unsupported",
            instruction="선택한 문단을 저장해줘",
            context_kind="selected_text",
            template_id="general-report",
            expected_tools=(UNSUPPORTED_CHAT_REQUEST_TOOL,),
            attached_target_kind="text",
            selected_text_excerpt="저장 요청은 편집 intent가 아님",
        ),
        RoutingCase(
            case_id="selected_table_edit_cell",
            instruction="이 표의 두 번째 열 제목을 추진 일정으로 바꿔줘",
            context_kind="selected_table",
            template_id="general-report",
            expected_tools=(EDIT_TABLE_PAYLOAD_TOOL,),
            attached_target_kind="table",
            attached_target_json_path="본문[0].헤드라인목록[0].상위항목목록[0].tables[0]",
        ),
        RoutingCase(
            case_id="selected_table_transpose",
            instruction="이 표는 행과 열을 바꿔줘",
            context_kind="selected_table",
            template_id="general-report",
            expected_tools=(TRANSPOSE_SELECTED_TABLE_TOOL,),
            attached_target_kind="table",
            attached_target_json_path="본문[0].헤드라인목록[0].상위항목목록[0].tables[0]",
        ),
        RoutingCase(
            case_id="selected_table_unsupported_save",
            instruction="이 표를 엑셀로 다운로드해줘",
            context_kind="selected_table",
            template_id="general-report",
            expected_tools=(UNSUPPORTED_CHAT_REQUEST_TOOL,),
            attached_target_kind="table",
        ),
        RoutingCase(
            case_id="whole_document_rewrite",
            instruction="문서 전체를 더 간결하고 보고서 문체로 다시 써줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(REWRITE_DOCUMENT_PAYLOAD_TOOL,),
        ),
        RoutingCase(
            case_id="whole_press_release_append_paragraph",
            instruction="보도자료 본문에 피해자 지원 안내 문단을 하나 추가해줘",
            context_kind="whole_document",
            template_id="press-release",
            expected_tools=(APPEND_PRESS_RELEASE_PARAGRAPH_TOOL,),
        ),
        RoutingCase(
            case_id="whole_document_fit_one_page",
            instruction="현재 문서를 한 페이지에 맞춰줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(FIT_DOCUMENT_TO_PAGE_TOOL, ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL),
            current_page_count=2,
        ),
        RoutingCase(
            case_id="whole_document_target_two_pages",
            instruction="2페이지 분량으로 맞춰줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(ADJUST_PAYLOAD_TO_TARGET_PAGES_TOOL,),
            current_page_count=1,
        ),
        RoutingCase(
            case_id="whole_document_measure_pages",
            instruction="현재 문서가 몇 페이지인지 확인해줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(MEASURE_RENDERED_HWPX_TOOL, INSPECT_DOCUMENT_CONTEXT_TOOL),
            current_page_count=2,
        ),
        RoutingCase(
            case_id="whole_document_inspect",
            instruction="수정하지 말고 현재 문서 상태만 확인해줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(INSPECT_DOCUMENT_CONTEXT_TOOL,),
        ),
        RoutingCase(
            case_id="whole_document_download_unsupported",
            instruction="이 문서를 다운로드해줘",
            context_kind="whole_document",
            template_id="general-report",
            expected_tools=(UNSUPPORTED_CHAT_REQUEST_TOOL,),
        ),
    ]


def _write_csv(path: Path, result: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "case_id",
                "status",
                "elapsed_seconds",
                "context_kind",
                "template_id",
                "instruction",
                "expected_tools",
                "raw_tool",
                "selected_tool",
                "unsupported_reason",
                "error_type",
                "error",
            ],
        )
        writer.writeheader()
        for row in result.get("cases") or []:
            writer.writerow(
                {
                    "case_id": row.get("case_id", ""),
                    "status": row.get("status", ""),
                    "elapsed_seconds": row.get("elapsed_seconds", ""),
                    "context_kind": row.get("context_kind", ""),
                    "template_id": row.get("template_id", ""),
                    "instruction": row.get("instruction", ""),
                    "expected_tools": "|".join(row.get("expected_tools") or []),
                    "raw_tool": row.get("raw_tool", ""),
                    "selected_tool": row.get("selected_tool", ""),
                    "unsupported_reason": row.get("unsupported_reason", ""),
                    "error_type": row.get("error_type", ""),
                    "error": row.get("error", ""),
                }
            )


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    passed = len([row for row in rows if row.get("status") == "passed"])
    failed = len([row for row in rows if row.get("status") == "failed"])
    errors = len([row for row in rows if row.get("status") == "error"])
    return {
        "total": len(rows),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "pass_rate": round(passed / len(rows), 4) if rows else 0.0,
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
