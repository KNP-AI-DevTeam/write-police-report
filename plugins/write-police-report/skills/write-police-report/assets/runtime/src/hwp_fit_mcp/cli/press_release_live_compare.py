"""Compare live press-release generation grounding modes."""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from hwp_fit_mcp.api.local_env import load_local_env
from hwp_fit_mcp.generation.llm_provider import LLMProvider
from hwp_fit_mcp.generation.press_release import (
    evaluate_investigation_press_release_quality,
    generate_press_release_payload,
)
from hwp_fit_mcp.generation.press_release_models import PressReleaseGroundingMode
from hwp_fit_mcp.model_config import load_model_endpoint_config

DEFAULT_OUTPUT_PATH = Path("/data/report_artifacts/press_release_live_compare.json")


def main() -> None:
    args = _parse_args()
    result = compare_press_release_generation(args)
    output_path = Path(args.output).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"result_path={output_path}")
    if args.strict and result["summary"]["failed"] > 0:
        raise SystemExit(1)


def compare_press_release_generation(args: argparse.Namespace) -> dict[str, Any]:
    loaded_env_path = load_local_env()
    source_text = _source_text(args)
    profile = _resolve_profile(args)
    _validate_openai_credentials(profile)
    provider = LLMProvider(profile)
    modes: list[PressReleaseGroundingMode] = [
        "legacy_full_reference",
        "grounded_block_context",
    ]
    cases = [
        _run_case(
            mode=mode,
            args=args,
            source_text=source_text,
            provider=provider,
        )
        for mode in modes
    ]
    return {
        "started_at": datetime.now(UTC).isoformat(),
        "loaded_env_file": str(loaded_env_path) if loaded_env_path is not None else "",
        "profile": _profile_summary(profile),
        "input": {
            "source_file": str(Path(args.source_file).expanduser()) if args.source_file else "",
            "source_title": args.source_title,
            "user_prompt": args.user_prompt,
            "agency_name": args.agency_name,
            "reference_date": args.reference_date,
            "source_text_chars": len(source_text),
        },
        "summary": _summary(cases),
        "cases": cases,
    }


def _run_case(
    *,
    mode: PressReleaseGroundingMode,
    args: argparse.Namespace,
    source_text: str,
    provider: LLMProvider,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        result = generate_press_release_payload(
            source_text=source_text,
            source_title=args.source_title,
            user_prompt=args.user_prompt,
            agency_name=args.agency_name,
            live_llm=True,
            provider=provider,
            generation_mode="dynamic",
            grounding_mode=mode,
            reference_limit=args.reference_limit,
            evidence_audit_during_generation=args.evidence_audit,
            reference_date=args.reference_date,
        )
    except Exception as exc:
        return {
            "mode": mode,
            "ok": False,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "error_type": type(exc).__name__,
            "error_message": str(exc),
        }
    elapsed_seconds = round(time.perf_counter() - started, 3)
    payload = result.payload
    generation = payload.get("_press_release_generation") or {}
    body = str(payload.get("본문") or "")
    audit = generation.get("evidence_audit") or {}
    quality_signals = _quality_signals(
        title=str(payload.get("제목") or ""),
        body=body,
        category_major=str((generation.get("classification") or {}).get("category_major") or ""),
        evidence_audit=audit,
    )
    return {
        "mode": mode,
        "ok": True,
        "elapsed_seconds": elapsed_seconds,
        "title": payload.get("제목") or "",
        "body_chars": len(body),
        "paragraph_count": len(payload.get("문단목록") or []),
        "reference_count": len(generation.get("reference_items") or []),
        "table_count": generation.get("table_count", 0),
        "grounding": generation.get("grounding") or {},
        "evidence_audit": audit,
        "quality_signals": quality_signals,
        "body_preview": body[:500],
    }


def _quality_signals(
    *,
    title: str,
    body: str,
    category_major: str,
    evidence_audit: dict[str, Any],
) -> dict[str, Any]:
    findings = evidence_audit.get("findings") or []
    finding_status_counts: dict[str, int] = {}
    for finding in findings:
        status = str(finding.get("status") or "")
        if not status:
            continue
        finding_status_counts[status] = finding_status_counts.get(status, 0) + 1
    signals: dict[str, Any] = {
        "evidence_audit_status": evidence_audit.get("status") or "",
        "finding_status_counts": finding_status_counts,
        "weak_or_missing_count": sum(
            finding_status_counts.get(status, 0) for status in ("weak", "missing")
        ),
    }
    if category_major == "수사":
        signals["investigation_quality"] = evaluate_investigation_press_release_quality(
            title=title,
            body=body,
        )
    return signals


def _summary(cases: list[dict[str, Any]]) -> dict[str, Any]:
    ok_cases = [case for case in cases if case.get("ok")]
    elapsed = {
        str(case["mode"]): case["elapsed_seconds"]
        for case in ok_cases
        if "elapsed_seconds" in case
    }
    return {
        "total": len(cases),
        "ok": len(ok_cases),
        "failed": len(cases) - len(ok_cases),
        "elapsed_seconds": elapsed,
        "faster_mode": min(elapsed, key=elapsed.get) if elapsed else "",
    }


def _source_text(args: argparse.Namespace) -> str:
    if args.source_file:
        return Path(args.source_file).expanduser().read_text(encoding="utf-8").strip()
    text = str(args.source_text or "").strip()
    if not text:
        raise ValueError("--source-file 또는 --source-text 중 하나를 입력해 주세요.")
    return text


def _resolve_profile(args: argparse.Namespace) -> Any:
    if args.model:
        return SimpleNamespace(
            profile_id=args.profile_id or "cli-openai",
            label=args.profile_label or "CLI OpenAI-compatible model",
            provider="openai-compatible",
            model=args.model,
            base_url=args.base_url,
            timeout_seconds=args.timeout_seconds,
            api_key_env=args.api_key_env,
            embedding_model=args.embedding_model or "text-embedding-3-small",
            embedding_base_url=args.embedding_base_url,
            embedding_api_key_env=args.embedding_api_key_env or args.api_key_env,
        )
    config = load_model_endpoint_config()
    if config is None:
        raise FileNotFoundError(
            "config/model_endpoints.toml 또는 HWP_PRETEXT_MODEL_ENDPOINT_CONFIG가 필요해요."
        )
    profile = config.profile(args.profile_id) if args.profile_id else None
    if profile is None:
        profile = config.role_profile("press_release_draft")
    if profile is None:
        profile = config.default_profile()
    if profile is None:
        raise ValueError("사용할 모델 profile을 찾지 못했어요.")
    return profile


def _profile_summary(profile: Any) -> dict[str, Any]:
    return {
        "profile_id": profile.profile_id,
        "label": profile.label,
        "provider": profile.provider,
        "model": profile.model,
        "base_url": profile.base_url,
        "api_key_env": profile.api_key_env,
        "embedding_model": str(getattr(profile, "embedding_model", "") or ""),
        "embedding_base_url": str(getattr(profile, "embedding_base_url", "") or ""),
        "embedding_api_key_env": str(getattr(profile, "embedding_api_key_env", "") or ""),
    }


def _validate_openai_credentials(profile: Any) -> None:
    api_key_env = str(getattr(profile, "api_key_env", "") or "OPENAI_API_KEY")
    base_url = str(getattr(profile, "base_url", "") or "")
    if _is_default_openai_endpoint(base_url) and not os.environ.get(api_key_env):
        raise ValueError(f"{api_key_env} 환경변수를 설정해 주세요.")

    embedding_model = str(getattr(profile, "embedding_model", "") or "")
    embedding_base_url = str(getattr(profile, "embedding_base_url", "") or "")
    if not embedding_model and not embedding_base_url:
        return
    embedding_api_key_env = (
        str(getattr(profile, "embedding_api_key_env", "") or "").strip() or api_key_env
    )
    if _is_default_openai_endpoint(embedding_base_url) and not os.environ.get(
        embedding_api_key_env
    ):
        raise ValueError(f"{embedding_api_key_env} 환경변수를 설정해 주세요.")


def _is_default_openai_endpoint(base_url: str) -> bool:
    normalized = str(base_url or "").strip().rstrip("/")
    if not normalized:
        return True
    return (urlparse(normalized).hostname or "").lower() == "api.openai.com"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run live OpenAI-compatible press-release generation in legacy and "
            "grounded modes."
        )
    )
    parser.add_argument("--source-file", default="")
    parser.add_argument("--source-text", default="")
    parser.add_argument("--source-title", default="")
    parser.add_argument("--user-prompt", default="")
    parser.add_argument("--agency-name", default="경찰청")
    parser.add_argument("--reference-date", default="")
    parser.add_argument("--reference-limit", type=int, default=2)
    parser.add_argument("--profile-id", default="")
    parser.add_argument("--profile-label", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    parser.add_argument("--embedding-model", default="")
    parser.add_argument("--embedding-base-url", default="")
    parser.add_argument("--embedding-api-key-env", default="")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument(
        "--evidence-audit",
        action="store_true",
        help="Also run the existing source-evidence audit during each generation.",
    )
    parser.add_argument("--strict", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    main()
