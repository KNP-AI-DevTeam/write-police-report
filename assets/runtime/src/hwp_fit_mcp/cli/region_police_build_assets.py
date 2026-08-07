"""Build sanitized regional-police one-page reference assets."""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hwp_fit_mcp.generation.region_police_references import (
    STRUCTURE_CATALOG_PATH,
    STRUCTURES_DIR,
    build_region_police_structure,
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--rawdata-dir",
        default="rawdata/지역경찰원페이지",
        help="Directory containing raw regional-police HWPX files.",
    )
    parser.add_argument(
        "--catalog-path",
        default=str(STRUCTURE_CATALOG_PATH),
        help="Output catalog JSON path.",
    )
    parser.add_argument(
        "--structures-dir",
        default=str(STRUCTURES_DIR),
        help="Output directory for per-sample sanitized structure JSON files.",
    )


def run_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return build_region_police_assets_from_directory(
        rawdata_dir=Path(args.rawdata_dir).expanduser(),
        catalog_path=Path(args.catalog_path).expanduser(),
        structures_dir=Path(args.structures_dir).expanduser(),
    )


def build_region_police_assets_from_directory(
    *,
    rawdata_dir: Path,
    catalog_path: Path,
    structures_dir: Path,
) -> dict[str, Any]:
    """Extract, mask, and index usable regional-police reference samples."""

    if not rawdata_dir.exists():
        raise FileNotFoundError(f"rawdata directory not found: {rawdata_dir}")
    structures_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for path in sorted(rawdata_dir.glob("*.hwpx")):
        if not path.is_file():
            continue
        try:
            structure = build_region_police_structure(path)
        except zipfile.BadZipFile:
            skipped.append({"reason": "not_zip_hwpx", "source_fingerprint": _file_hash(path)})
            continue
        except Exception as exc:
            skipped.append(
                {
                    "reason": type(exc).__name__,
                    "source_fingerprint": _file_hash(path),
                }
            )
            continue
        structure_path = structures_dir / f"{structure['sample_id']}.json"
        structure_path.write_text(
            json.dumps(structure, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        relative_structure_path = (
            str(structure_path.relative_to(catalog_path.parent))
            if structure_path.is_relative_to(catalog_path.parent)
            else str(structure_path)
        )
        items.append(
            {
                "sample_id": structure["sample_id"],
                "archetype": structure["archetype"],
                "title": structure["title"],
                "summary": structure["summary"],
                "incident_overview": structure["incident_overview"],
                "structure_flow": structure["structure_flow"],
                "timeline_style": structure["timeline_style"],
                "note_labels": structure["note_labels"],
                "note_boxes": structure["note_boxes"],
                "good_points": structure["good_points"],
                "keywords": structure["keywords"],
                "reference_excerpt": structure["reference_excerpt"],
                "review_status": structure["review_status"],
                "structure_path": relative_structure_path,
            }
        )
    catalog = {
        "schema_version": "region-police-reference-catalog/v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "item_count": len(items),
        "skipped_count": len(skipped),
        "source_filename_stored": False,
        "note_box_summary": _summarize_note_boxes(items),
        "items": items,
        "skipped": skipped,
    }
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "catalog_path": str(catalog_path),
        "structures_dir": str(structures_dir),
        "built_count": len(items),
        "skipped_count": len(skipped),
    }


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _summarize_note_boxes(items: list[dict[str, Any]]) -> dict[str, Any]:
    label_counts: dict[str, int] = {}
    examples_by_label: dict[str, list[str]] = {}
    for item in items:
        seen_in_item: set[tuple[str, str]] = set()
        for note in item.get("note_boxes") or []:
            if not isinstance(note, dict):
                continue
            label = str(note.get("label") or "").strip()
            text = str(note.get("text") or "").strip()
            if not label or not text:
                continue
            key = (label, text)
            if key in seen_in_item:
                continue
            seen_in_item.add(key)
            label_counts[label] = label_counts.get(label, 0) + 1
            examples = examples_by_label.setdefault(label, [])
            if len(examples) < 5 and text not in examples:
                examples.append(text)
    return {
        "label_counts": dict(sorted(label_counts.items(), key=lambda item: (-item[1], item[0]))),
        "examples_by_label": examples_by_label,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="region-police-build-assets")
    add_arguments(parser)
    args = parser.parse_args(argv)
    result = run_from_args(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
