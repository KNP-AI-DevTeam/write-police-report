"""Local-deploy smoke checks for speech-material RAG and live generation."""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hwp_fit_mcp.generation.llm_provider import LLMProvider
from hwp_fit_mcp.generation.speech_material import (
    generate_speech_material_payload,
    select_speech_material_references,
)
from hwp_fit_mcp.model_config import (
    MODEL_ENDPOINT_CONFIG_ENV,
    ModelEndpointConfig,
    ModelEndpointProfile,
    load_model_endpoint_config,
)
from hwp_fit_mcp.templates.identity import SPEECH_MATERIAL_TEMPLATE_ID

DEFAULT_OUTPUT_PATH = Path("output/speech_material_local_rag_smoke.json")
DEFAULT_QUERY = "지역 치안 협의회 시민 안전 협력 축사"
DEFAULT_SOURCE_TEXT = (
    "지역 치안 협의회에서 지자체, 관계기관, 주민 대표가 함께 시민 안전 협력 방안을 "
    "논의한다. 경찰은 현장 대응, 범죄 예방, 사회적 약자 보호를 중심으로 협업을 "
    "강화하려 한다."
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config-path", default="")
    parser.add_argument("--query", default=DEFAULT_QUERY)
    parser.add_argument("--source-text", default=DEFAULT_SOURCE_TEXT)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--reference-limit", type=int, default=3)
    parser.add_argument("--skip-embedding", action="store_true")
    parser.add_argument("--skip-llm", action="store_true")
    parser.add_argument("--strict", action="store_true")


def run_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "config_path", ""):
        os.environ[MODEL_ENDPOINT_CONFIG_ENV] = str(Path(args.config_path).expanduser())
    result = run_speech_material_local_rag_smoke(
        query=str(args.query or DEFAULT_QUERY),
        source_text=str(args.source_text or DEFAULT_SOURCE_TEXT),
        reference_limit=max(1, int(args.reference_limit)),
        skip_embedding=bool(args.skip_embedding),
        skip_llm=bool(args.skip_llm),
    )
    output_path = Path(args.output).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    result["output_path"] = str(output_path)
    return result


def run_speech_material_local_rag_smoke(
    *,
    query: str = DEFAULT_QUERY,
    source_text: str = DEFAULT_SOURCE_TEXT,
    reference_limit: int = 3,
    skip_embedding: bool = False,
    skip_llm: bool = False,
    provider_factory: Callable[[ModelEndpointProfile], LLMProvider] = LLMProvider,
) -> dict[str, Any]:
    started_at = datetime.now(UTC).isoformat()
    tests: list[dict[str, Any]] = []
    config = load_model_endpoint_config()
    references = select_speech_material_references(query_text=query, limit=reference_limit)
    tests.append(
        {
            "name": "reference.selection",
            "status": "passed" if references else "failed",
            "details": {
                "query": query,
                "reference_count": len(references),
                "source_names": sorted({item.source_name for item in references}),
                "titles": [item.title for item in references],
            },
        }
    )
    if config is None:
        tests.append(
            {
                "name": "config.load",
                "status": "failed",
                "details": {"reason": "model_endpoints.toml을 찾지 못했어요."},
            }
        )
    else:
        tests.append(_check_config(config))
        tests.append(
            _run_case(
                "embedding.retrieval_embedding",
                lambda: _check_embedding(config, query, references, provider_factory),
                skipped=skip_embedding,
            )
        )
        tests.append(
            _run_case(
                "llm.speech_material_generation",
                lambda: _check_llm_generation(config, query, source_text, provider_factory),
                skipped=skip_llm,
            )
        )

    return {
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(),
        "summary": _summarize(tests),
        "tests": tests,
    }


def _check_config(config: ModelEndpointConfig) -> dict[str, Any]:
    embedding_profile = config.role_profile("retrieval_embedding")
    writer_profile = _speech_material_writer_profile(config)
    return {
        "name": "config.roles",
        "status": (
            "passed" if embedding_profile is not None and writer_profile is not None else "failed"
        ),
        "details": {
            "config_path": str(config.path),
            "retrieval_embedding": _profile_summary(embedding_profile),
            "speech_material_writer": _profile_summary(writer_profile),
        },
    }


def _check_embedding(
    config: ModelEndpointConfig,
    query: str,
    references: list[Any],
    provider_factory: Callable[[ModelEndpointProfile], LLMProvider],
) -> dict[str, Any]:
    profile = config.role_profile("retrieval_embedding")
    if profile is None:
        return {"status": "failed", "reason": "retrieval_embedding role이 설정되지 않았어요."}
    reference_text = references[0].reference_excerpt if references else DEFAULT_SOURCE_TEXT
    provider = provider_factory(profile)
    vectors = provider.embed_texts([query, reference_text[:1000]], model=profile.model)
    if len(vectors) != 2 or not vectors[0]:
        return {"status": "failed", "reason": "embedding 응답이 비어 있어요."}
    return {
        "status": "passed",
        "profile": _profile_summary(profile),
        "embedding_dim": len(vectors[0]),
        "similarity": round(_dot(vectors[0], vectors[1]), 6),
    }


def _check_llm_generation(
    config: ModelEndpointConfig,
    query: str,
    source_text: str,
    provider_factory: Callable[[ModelEndpointProfile], LLMProvider],
) -> dict[str, Any]:
    profile = _speech_material_writer_profile(config)
    if profile is None:
        return {"status": "failed", "reason": "speech-material writer profile이 설정되지 않았어요."}
    provider = provider_factory(profile)
    result = generate_speech_material_payload(
        context={
            "event_name": "지역 치안 협의회",
            "event_type": "간담회",
            "event_datetime": "2026-06-20 14:00",
            "venue": "경찰청 회의실",
            "speaker_title": "경찰청장",
            "agency_name": "경찰청",
            "audience_notes": "지자체, 관계기관, 주민 대표",
            "core_request": "시민 안전 협력과 현장 대응 강화를 중심으로 말씀해 주세요.",
            "program_notes": "인사, 협의회 의미, 협력 과제, 당부, 마무리",
            "speech_duration_minutes": 3,
        },
        source_text=source_text,
        user_prompt=query,
        live_llm=True,
        provider=provider,
        reference_limit=3,
    )
    metadata = result.payload.get("_speech_material_generation", {})
    return {
        "status": "passed",
        "profile": _profile_summary(profile),
        "title": result.payload.get("제목", ""),
        "paragraph_count": len(result.payload.get("문단목록") or []),
        "fit_status": metadata.get("fit_status", ""),
        "actual_char_count": metadata.get("actual_char_count", 0),
        "reference_count": len(metadata.get("reference_items") or []),
        "reference_sources": sorted(
            {
                str(item.get("source_name") or "")
                for item in metadata.get("reference_items") or []
                if isinstance(item, dict)
            }
        ),
    }


def _speech_material_writer_profile(config: ModelEndpointConfig) -> ModelEndpointProfile | None:
    template_profiles = config.template_profiles or {}
    return (
        config.profile(template_profiles.get(SPEECH_MATERIAL_TEMPLATE_ID))
        or config.default_profile()
    )


def _run_case(
    name: str,
    fn: Callable[[], dict[str, Any]],
    *,
    skipped: bool = False,
) -> dict[str, Any]:
    if skipped:
        return {"name": name, "status": "skipped", "details": {"reason": "사용자가 건너뜀"}}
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


def _summarize(tests: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "passed": sum(1 for test in tests if test.get("status") == "passed"),
        "failed": sum(1 for test in tests if test.get("status") == "failed"),
        "skipped": sum(1 for test in tests if test.get("status") == "skipped"),
        "total": len(tests),
    }


def _profile_summary(profile: Any | None) -> dict[str, Any]:
    if profile is None:
        return {}
    return {
        "profile_id": str(getattr(profile, "profile_id", "") or ""),
        "label": str(getattr(profile, "label", "") or ""),
        "model": str(getattr(profile, "model", "") or ""),
        "base_url": str(getattr(profile, "base_url", "") or ""),
    }


def _dot(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    result = run_from_args(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.strict and result["summary"]["failed"] > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
