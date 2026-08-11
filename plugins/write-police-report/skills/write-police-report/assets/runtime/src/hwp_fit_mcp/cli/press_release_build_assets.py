"""Build and index local press-release reference assets."""

from __future__ import annotations

import argparse
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lxml import etree

from hwp_fit_mcp.api.document_index import document_index_path, index_press_release_references
from hwp_fit_mcp.api.session_store import DEFAULT_SESSION_ROOT
from hwp_fit_mcp.generation.press_release import STRUCTURE_CATALOG_PATH

_HWPX_NS = {"hp": "http://www.hancom.co.kr/hwpml/2011/paragraph"}
_SPACE_RE = re.compile(r"\s+")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session-root", default=str(DEFAULT_SESSION_ROOT))
    parser.add_argument("--catalog-path", default=str(STRUCTURE_CATALOG_PATH))
    parser.add_argument("--manifest-path", default="")
    parser.add_argument("--structures-dir", default="")
    parser.add_argument("--skip-db-index", action="store_true")


def run_from_args(args: argparse.Namespace) -> dict[str, object]:
    db_path = document_index_path(Path(args.session_root).expanduser())
    catalog_path = Path(args.catalog_path).expanduser()
    built_count = 0
    if getattr(args, "manifest_path", ""):
        structures_dir = (
            Path(args.structures_dir).expanduser()
            if getattr(args, "structures_dir", "")
            else catalog_path.parent / "structures"
        )
        built_count = build_press_release_assets_from_manifest(
            manifest_path=Path(args.manifest_path).expanduser(),
            catalog_path=catalog_path,
            structures_dir=structures_dir,
        )
    indexed_count = 0 if getattr(args, "skip_db_index", False) else index_press_release_references(db_path, catalog_path)
    return {
        "db_path": str(db_path),
        "catalog_path": str(catalog_path),
        "built_count": built_count,
        "indexed_count": indexed_count,
    }


def build_press_release_assets_from_manifest(
    *,
    manifest_path: Path,
    catalog_path: Path,
    structures_dir: Path,
) -> int:
    records = _read_manifest(manifest_path)
    items: list[dict[str, Any]] = []
    structures_dir.mkdir(parents=True, exist_ok=True)
    for index, record in enumerate(records, start=1):
        raw_path = _resolve_raw_path(record, manifest_path)
        if raw_path is None or not raw_path.exists():
            continue
        paragraphs = _extract_hwpx_paragraphs(raw_path)
        if not paragraphs:
            continue
        sample_id = str(record.get("sample_id") or raw_path.stem or f"sample-{index:04d}")
        title = _infer_title(paragraphs, raw_path)
        category = _infer_category("\n".join(paragraphs))
        structure_flow = _infer_structure_flow(paragraphs)
        reference_excerpt = _clip_text("\n".join(paragraphs[:5]), limit=900)
        risk_flags = _risk_flags_for_text("\n".join(paragraphs))
        quality_score = _quality_score(risk_flags)
        keywords = _keywords_for_text("\n".join(paragraphs))
        sub_category = _infer_sub_category(paragraphs, category)
        structure_payload = {
            "schema_version": "press-release-structure-sample/v2",
            "sample_id": sample_id,
            "title": title,
            "category": category,
            "sub_category": sub_category,
            "detail_url": str(record.get("detail_url") or record.get("attachment_url") or ""),
            "original_text": "\n".join(paragraphs),
            "cleaned_text": "\n".join(paragraphs),
            "block_structure": [
                {
                    "label": _structure_block_label(text, pos),
                    "summary_role": _infer_paragraph_role(text, pos),
                    "text": text,
                    "char_count": len(text),
                }
                for pos, text in enumerate(paragraphs)
            ],
            "structure_flow": structure_flow,
            "style_rules": _style_rules_for_category(category),
            "keywords": keywords,
            "reference_excerpt": reference_excerpt,
            "risk_flags": risk_flags,
            "quality_score": quality_score,
            "review_status": "needs_review" if risk_flags else "auto_pass",
            "source": {
                "raw_path": str(raw_path),
                "detail_url": str(record.get("detail_url") or record.get("attachment_url") or ""),
            },
        }
        structure_path = structures_dir / f"{_safe_filename(sample_id)}.json"
        structure_path.write_text(json.dumps(structure_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        items.append(
            {
                "sample_id": sample_id,
                "title": title,
                "category": category,
                "sub_category": sub_category,
                "reference_excerpt": reference_excerpt,
                "structure_flow": structure_flow,
                "style_rules": _style_rules_for_category(category),
                "keywords": keywords,
                "risk_flags": risk_flags,
                "quality_score": quality_score,
                "review_status": "needs_review" if risk_flags else "auto_pass",
                "detail_url": str(record.get("detail_url") or record.get("attachment_url") or ""),
                "structure_path": str(structure_path.relative_to(catalog_path.parent))
                if structure_path.is_relative_to(catalog_path.parent)
                else str(structure_path),
            }
        )
    catalog = {
        "schema_version": "press-release-structure-catalog/v2",
        "item_count": len(items),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_manifest_path": str(manifest_path),
        "items": items,
    }
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(items)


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


def _resolve_raw_path(record: dict[str, Any], manifest_path: Path) -> Path | None:
    value = record.get("raw_path") or record.get("path") or record.get("file_path")
    if not value:
        return None
    path = Path(str(value)).expanduser()
    if path.is_absolute():
        return path
    return (manifest_path.parent / path).resolve()


def _extract_hwpx_paragraphs(raw_path: Path) -> list[str]:
    paragraphs: list[str] = []
    with zipfile.ZipFile(raw_path) as archive:
        section_names = sorted(name for name in archive.namelist() if name.startswith("Contents/section") and name.endswith(".xml"))
        for section_name in section_names:
            root = etree.fromstring(archive.read(section_name))
            for paragraph in root.xpath(".//hp:p", namespaces=_HWPX_NS):
                text = _normalize_space("".join(paragraph.xpath(".//hp:t/text()", namespaces=_HWPX_NS)))
                if text:
                    paragraphs.append(text)
    return paragraphs


def _normalize_space(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def _infer_title(paragraphs: list[str], raw_path: Path) -> str:
    for text in paragraphs:
        clean = text.strip("□■○-· ")
        if 8 <= len(clean) <= 90 and not re.search(r"보도\s*일시|담당|연락처", clean):
            return clean
    return raw_path.stem


def _infer_category(text: str) -> str:
    if re.search(r"검거|수사|송치|압수|단속|피의자|피해자", text):
        return "수사"
    if re.search(r"협약|회의|세미나|캠페인|행사|간담회|주의보", text):
        return "행사"
    if re.search(r"성과|출범|운영 실적|홍보|수상", text):
        return "홍보"
    return "정책"


def _infer_sub_category(paragraphs: list[str], category: str) -> str:
    title_text = "\n".join(paragraphs[:3])
    if category == "수사" and re.search(r"사기|피싱|마약|음주|교통", title_text):
        return "사건 수사"
    if category == "행사" and re.search(r"캠페인|간담회|협약", title_text):
        return "현장 행사"
    if category == "홍보":
        return "성과 홍보"
    return "정책 안내"


def _infer_structure_flow(paragraphs: list[str]) -> list[str]:
    roles: list[str] = []
    for index, paragraph in enumerate(paragraphs[:10]):
        role = _infer_paragraph_role(paragraph, index)
        if role not in roles:
            roles.append(role)
    return roles or ["도입", "주요 내용", "향후 계획"]


def _infer_paragraph_role(text: str, index: int) -> str:
    if index == 0:
        return "제목"
    if index <= 2:
        return "도입"
    if re.search(r"앞으로|향후|계획|예정|추진", text):
        return "향후 계획"
    if re.search(r"당부|밝혔다|강조했다|입장", text):
        return "기관 입장"
    if re.search(r"담당|연락처|책임자", text):
        return "배포 정보"
    return "주요 내용"


def _structure_block_label(text: str, index: int) -> str:
    role = _infer_paragraph_role(text, index)
    if role == "제목":
        return "subtitle_or_hook"
    if role == "도입":
        return "lead_block"
    if role in {"향후 계획", "기관 입장", "배포 정보"}:
        return "closing_block"
    return "body_block"


def _style_rules_for_category(category: str) -> list[str]:
    common = [
        "원문에 있는 날짜, 장소, 기관명, 수치를 임의로 바꾸지 않는다.",
        "추정 표현보다 확인된 사실을 먼저 배치한다.",
        "문단은 도입, 주요 내용, 향후 계획 또는 기관 입장 순서로 정리한다.",
    ]
    category_rules = {
        "수사": "피의 사실 공표 위험이 있는 표현은 단정적으로 쓰지 않는다.",
        "행사": "행사 목적과 시민에게 필요한 참여 정보를 앞쪽에 둔다.",
        "정책": "정책 변화와 현장 영향, 시행 일정을 분리해 설명한다.",
        "홍보": "성과 수치와 공공적 의미를 함께 제시한다.",
    }
    return [*common, category_rules.get(category, category_rules["정책"])]


def _keywords_for_text(text: str, *, limit: int = 12) -> list[str]:
    stopwords = {"경찰청", "보도자료", "관련", "추진", "계획", "운영", "발표"}
    counts: dict[str, int] = {}
    for token in re.findall(r"[가-힣A-Za-z0-9]{2,}", text):
        if token in stopwords:
            continue
        counts[token] = counts.get(token, 0) + 1
    return [token for token, _count in sorted(counts.items(), key=lambda pair: (pair[1], pair[0]), reverse=True)[:limit]]


def _risk_flags_for_text(text: str) -> list[str]:
    flags: list[str] = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(text) < 350:
        flags.append("too_short")
    if lines:
        bullet_lines = [line for line in lines if re.match(r"^(?:[□◦▪■※*\\-]|[0-9]+\\.)", line)]
        if len(bullet_lines) / len(lines) >= 0.45:
            flags.append("bullet_heavy")
    if any(marker in text for marker in ("담당 부서", "담당부서", "붙임:", "책임자", "담당자")):
        flags.append("attachment_noise")
    return sorted(set(flags))


def _quality_score(risk_flags: list[str]) -> int:
    penalties = {
        "too_short": 12,
        "bullet_heavy": 8,
        "attachment_noise": 10,
        "weak_closing": 6,
        "category_uncertain": 8,
        "parse_incomplete": 20,
    }
    score = 95
    for flag in risk_flags:
        score -= penalties.get(flag, 0)
    return max(0, min(100, score))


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
