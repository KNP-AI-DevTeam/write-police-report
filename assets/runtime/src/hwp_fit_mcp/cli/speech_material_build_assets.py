"""Build and index local speech-material reference assets."""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.document_index import (
    document_index_path,
    index_speech_material_references,
)
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT
from hwp_fit_mcp.runtime_paths import package_asset_path, project_root
from hwp_fit_mcp.text.korean_keywords import extract_korean_noun_keywords

REPO_ROOT = project_root()
DEFAULT_ASSET_ROOT = package_asset_path("speech_material")
DEFAULT_CATALOG_PATH = DEFAULT_ASSET_ROOT / "speech_material_structure_catalog.v1.json"
_SPACE_RE = re.compile(r"\s+")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session-root", default=str(DEFAULT_SESSION_ROOT))
    parser.add_argument("--catalog-path", default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--manifest-path", action="append", default=[])
    parser.add_argument("--structures-dir", default="")
    parser.add_argument("--skip-db-index", action="store_true")


def run_from_args(args: argparse.Namespace) -> dict[str, object]:
    db_path = document_index_path(Path(args.session_root).expanduser())
    catalog_path = Path(args.catalog_path).expanduser()
    built_count = 0
    if getattr(args, "manifest_path", ""):
        manifest_paths = _manifest_paths_from_arg(getattr(args, "manifest_path", ""))
        structures_dir = (
            Path(args.structures_dir).expanduser()
            if getattr(args, "structures_dir", "")
            else catalog_path.parent / "structures"
        )
        built_count = build_speech_material_assets_from_manifests(
            manifest_paths=manifest_paths,
            catalog_path=catalog_path,
            structures_dir=structures_dir,
        )
    indexed_count = (
        0
        if getattr(args, "skip_db_index", False)
        else index_speech_material_references(db_path, catalog_path)
    )
    return {
        "db_path": str(db_path),
        "catalog_path": str(catalog_path),
        "built_count": built_count,
        "indexed_count": indexed_count,
    }


def build_speech_material_assets_from_manifest(
    *,
    manifest_path: Path,
    catalog_path: Path,
    structures_dir: Path,
) -> int:
    return build_speech_material_assets_from_manifests(
        manifest_paths=[manifest_path],
        catalog_path=catalog_path,
        structures_dir=structures_dir,
    )


def build_speech_material_assets_from_manifests(
    *,
    manifest_paths: list[Path],
    catalog_path: Path,
    structures_dir: Path,
) -> int:
    resolved_manifest_paths = [path.expanduser() for path in manifest_paths]
    items: list[dict[str, Any]] = []
    seen_sample_ids: set[str] = set()
    structures_dir.mkdir(parents=True, exist_ok=True)
    for manifest_index, manifest_path in enumerate(resolved_manifest_paths, start=1):
        records = _read_manifest(manifest_path)
        for record_index, record in enumerate(records, start=1):
            structure_item = _structure_item_from_record(
                record,
                manifest_path=manifest_path,
                fallback_index=(manifest_index * 100_000) + record_index,
                catalog_path=catalog_path,
                structures_dir=structures_dir,
            )
            if structure_item is None:
                continue
            sample_id = str(structure_item.get("sample_id") or "")
            if not sample_id or sample_id in seen_sample_ids:
                continue
            seen_sample_ids.add(sample_id)
            items.append(structure_item)
    catalog = {
        "schema_version": "speech-material-structure-catalog/v1",
        "item_count": len(items),
        "generated_at": datetime.now(UTC).isoformat(),
        "source_manifest_path": _portable_path(resolved_manifest_paths[0])
        if resolved_manifest_paths
        else "",
        "source_manifest_paths": [_portable_path(path) for path in resolved_manifest_paths],
        "items": items,
    }
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(items)


def _structure_item_from_record(
    record: dict[str, Any],
    *,
    manifest_path: Path,
    fallback_index: int,
    catalog_path: Path,
    structures_dir: Path,
) -> dict[str, Any] | None:
    structured_path = _resolve_structured_path(record, manifest_path)
    if structured_path is None or not structured_path.exists():
        return None
    source_payload = json.loads(structured_path.read_text(encoding="utf-8"))
    cleaned_text = _normalize_space(str(source_payload.get("cleaned_text") or ""))
    if not cleaned_text:
        return None
    sample_id = str(
        source_payload.get("sample_id")
        or record.get("sample_id")
        or f"speech-{fallback_index:04d}"
    )
    title = str(source_payload.get("title") or record.get("title") or sample_id)
    speaker_title = str(
        source_payload.get("speaker_title") or _infer_speaker_title(title, cleaned_text)
    )
    event_type = str(source_payload.get("event_type") or _infer_event_type(title, cleaned_text))
    audience_type = str(source_payload.get("audience_type") or _infer_audience_type(cleaned_text))
    risk_flags = sorted(set(source_payload.get("risk_flags") or _risk_flags_for_text(cleaned_text)))
    quality_score = _quality_score(risk_flags)
    source_keywords = " ".join(str(item) for item in source_payload.get("keywords") or [])
    keywords = _keywords_for_text(f"{title}\n{source_keywords}\n{cleaned_text}")
    detail_url = str(source_payload.get("detail_url") or record.get("detail_url") or "")
    structure_payload = {
        "schema_version": "speech-material-structure-sample/v1",
        "sample_id": sample_id,
        "source_name": str(source_payload.get("source_name") or ""),
        "title": title,
        "speaker_title": speaker_title,
        "event_type": event_type,
        "audience_type": audience_type,
        "detail_url": detail_url,
        "published_at": str(source_payload.get("published_at") or record.get("published_at") or ""),
        "cleaned_text": cleaned_text,
        "block_structure": _block_structure(cleaned_text),
        "structure_flow": list(
            source_payload.get("structure_flow") or _infer_structure_flow(cleaned_text)
        ),
        "style_rules": _style_rules_for_speech_material(event_type),
        "keywords": keywords,
        "reference_excerpt": _clip_text(cleaned_text, limit=1000),
        "risk_flags": risk_flags,
        "quality_score": quality_score,
        "review_status": "needs_review" if risk_flags else "auto_pass",
        "source": {
            "structured_path": _portable_path(structured_path),
            "detail_url": detail_url,
        },
    }
    structure_path = structures_dir / f"{_safe_filename(sample_id)}.json"
    structure_path.write_text(
        json.dumps(structure_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "sample_id": sample_id,
        "source_name": structure_payload["source_name"],
        "title": title,
        "speaker_title": speaker_title,
        "event_type": event_type,
        "audience_type": audience_type,
        "reference_excerpt": structure_payload["reference_excerpt"],
        "structure_flow": structure_payload["structure_flow"],
        "style_rules": structure_payload["style_rules"],
        "keywords": keywords,
        "risk_flags": risk_flags,
        "quality_score": quality_score,
        "review_status": structure_payload["review_status"],
        "detail_url": structure_payload["detail_url"],
        "structure_path": str(structure_path.relative_to(catalog_path.parent))
        if structure_path.is_relative_to(catalog_path.parent)
        else str(structure_path),
    }


def _read_manifest(manifest_path: Path) -> list[dict[str, Any]]:
    text = manifest_path.read_text(encoding="utf-8")
    if not text.strip():
        return []
    if manifest_path.suffix.lower() == ".json":
        payload = json.loads(text)
        if isinstance(payload, dict):
            return list(payload.get("items") or payload.get("samples") or [])
        if isinstance(payload, list):
            return payload
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _manifest_paths_from_arg(value: object) -> list[Path]:
    if isinstance(value, (str, Path)):
        raw_values = [str(value)] if str(value).strip() else []
    else:
        raw_values = [str(item) for item in value or [] if str(item).strip()]
    return [Path(item).expanduser() for item in raw_values]


def _portable_path(path: Path) -> str:
    expanded = path.expanduser()
    try:
        resolved = expanded.resolve()
    except OSError:
        return str(expanded)
    try:
        return str(resolved.relative_to(REPO_ROOT))
    except ValueError:
        return str(expanded)


def _resolve_structured_path(record: dict[str, Any], manifest_path: Path) -> Path | None:
    value = record.get("structured_path") or record.get("path") or record.get("file_path")
    if not value:
        return None
    path = Path(str(value)).expanduser()
    if path.is_absolute():
        return path
    if path.exists():
        return path.resolve()
    return (manifest_path.parent / path).resolve()


def _block_structure(text: str) -> list[dict[str, Any]]:
    paragraphs = [item.strip() for item in re.split(r"\n{2,}", text) if item.strip()]
    if not paragraphs:
        paragraphs = [text]
    return [
        {
            "label": _block_label(paragraph, index, len(paragraphs)),
            "summary_role": _paragraph_role(paragraph, index, len(paragraphs)),
            "text": paragraph,
            "char_count": len(paragraph),
        }
        for index, paragraph in enumerate(paragraphs)
    ]


def _block_label(text: str, index: int, total: int) -> str:
    role = _paragraph_role(text, index, total)
    return {
        "인사": "opening",
        "행사 의미": "event_significance",
        "정책·현안 연결": "policy_connection",
        "당부": "call_to_action",
        "마무리": "closing",
    }.get(role, "body")


def _paragraph_role(text: str, index: int, total: int) -> str:
    if index == 0 or re.search(r"반갑|감사|여러분", text):
        return "인사"
    if index >= total - 1 or re.search(r"기원|축하|감사드립니다", text):
        return "마무리"
    if re.search(r"오늘|이번|기념|뜻깊|의미", text):
        return "행사 의미"
    if re.search(r"정책|추진|지원|안전|치안", text):
        return "정책·현안 연결"
    if re.search(r"당부|부탁|함께|노력", text):
        return "당부"
    return "본문"


def _infer_structure_flow(text: str) -> list[str]:
    roles: list[str] = []
    for block in _block_structure(text):
        role = str(block.get("summary_role") or "")
        if role and role not in roles:
            roles.append(role)
    return roles or ["인사", "행사 의미", "정책·현안 연결", "당부", "마무리"]


def _style_rules_for_speech_material(event_type: str) -> list[str]:
    return [
        "참고 자료에 없는 기관명, 수치, 정책명은 새로 만들지 않는다.",
        "행사장에서 읽는 발화문이므로 문어체 보고서 표현보다 자연스러운 구어체 존댓말을 우선한다.",
        "인사, 행사 의미, 정책·현안 연결, 당부, 마무리 흐름을 기본으로 삼는다.",
        (
            f"행사 유형이 '{event_type or '말씀자료'}'로 분류된 경우 "
            "해당 유형의 격식과 호명 수준을 유지한다."
        ),
    ]


def _infer_speaker_title(title: str, text: str) -> str:
    combined = f"{title}\n{text[:500]}"
    for candidate in ("대통령", "서울시장", "경찰청장", "시도경찰청장", "국장", "기관장"):
        if candidate in combined:
            return candidate
    return ""


def _infer_event_type(title: str, text: str) -> str:
    combined = f"{title}\n{text[:800]}"
    if re.search(r"기념식|기념사|추념식", combined):
        return "기념식"
    if re.search(r"축사|개막|개회|출범|발대식", combined):
        return "행사"
    if re.search(r"보고회|간담회|회의", combined):
        return "보고회"
    return "말씀자료"


def _infer_audience_type(text: str) -> str:
    if re.search(r"시민|국민|주민", text):
        return "국민·시민"
    if re.search(r"경찰|직원|공직자", text):
        return "내부 구성원"
    if re.search(r"유가족|피해자|참석자", text):
        return "행사 참석자"
    return ""


def _keywords_for_text(text: str, *, limit: int = 12) -> list[str]:
    return extract_korean_noun_keywords(text, limit=limit)


def _risk_flags_for_text(text: str) -> list[str]:
    flags: list[str] = []
    if len(text) < 500:
        flags.append("too_short")
    if len(text) > 10000:
        flags.append("too_long")
    if "목록" in text[:300] or "검색" in text[:300]:
        flags.append("list_page_noise")
    if not re.search(r"감사|축하|당부|기원|여러분", text):
        flags.append("weak_speech_flow")
    return sorted(set(flags))


def _quality_score(risk_flags: list[str]) -> int:
    penalties = {
        "too_short": 10,
        "too_long": 6,
        "list_page_noise": 20,
        "weak_speech_flow": 10,
        "source_uncertain": 8,
    }
    score = 95
    for flag in risk_flags:
        score -= penalties.get(flag, 0)
    return max(0, min(100, score))


def _normalize_space(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def _clip_text(value: str, *, limit: int) -> str:
    value = _normalize_space(value)
    if len(value) <= limit:
        return value
    return f"{value[: limit - 1].rstrip()}…"


def _safe_filename(value: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", value).strip("._")
    return safe or "sample"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    print(json.dumps(run_from_args(parser.parse_args()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
