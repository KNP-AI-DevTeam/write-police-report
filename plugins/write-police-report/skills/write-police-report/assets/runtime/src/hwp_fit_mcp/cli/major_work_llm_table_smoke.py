"""Live LLM to table-asset HWPX smoke check for major-work generation."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zipfile import ZipFile

from lxml import etree

from hwp_fit_mcp.api.major_work import build_major_work_draft
from hwp_fit_mcp.cli.major_work_table_asset_demo import (
    DEFAULT_ASSET_ROOT,
    DEFAULT_TEMPLATE_PATH,
    HH_NS,
    HP_NS,
    assemble_major_work_payload_with_table_assets,
)
from hwp_fit_mcp.generation.llm_provider import DEFAULT_EMBEDDING_MODEL, LLMProvider

NS = {"hp": HP_NS, "hh": HH_NS}
DEFAULT_SESSION_ROOT = Path("/private/tmp/hwp-pretext-major-work-llm-smoke/sessions")
DEFAULT_OUTPUT_PATH = Path("output/major_work_llm_table_asset_smoke.hwpx")
DEFAULT_PAYLOAD_PATH = Path("output/major_work_llm_table_asset_smoke_payload.json")
DEFAULT_MEMO = (
    "다음 주 현장체감형 내부 AI 서비스 PoC 개발 후속 추진. "
    "치안 지식 AI 검색시스템은 HWP/PDF 문서 처리와 검색 품질을 점검하고, "
    "국회 대응 AI 어시스턴트는 요구자료 초안 작성 흐름과 내부망 배포 환경을 확인하고, "
    "치안 이슈 대응 에이전트는 AI 뉴스 모니터링과 보도자료 생성 결과를 비교. "
    "세부 과제별로 2개 항목씩 표로 정리해줘."
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--memo", default=DEFAULT_MEMO)
    parser.add_argument("--session-root", default=str(DEFAULT_SESSION_ROOT))
    parser.add_argument("--template-path", default=str(DEFAULT_TEMPLATE_PATH))
    parser.add_argument("--asset-root", default=str(DEFAULT_ASSET_ROOT))
    parser.add_argument("--output-path", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--payload-path", default=str(DEFAULT_PAYLOAD_PATH))
    parser.add_argument("--chat-model", default=os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini")
    parser.add_argument("--chat-base-url", default=os.environ.get("OPENAI_BASE_URL") or "")
    parser.add_argument("--embedding-base-url", default="http://127.0.0.1:1234/v1")
    parser.add_argument("--chat-timeout-seconds", type=int, default=120)
    parser.add_argument("--embedding-timeout-seconds", type=int, default=300)


def run_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return run_major_work_llm_table_smoke(
        memo=str(args.memo),
        session_root=Path(args.session_root).expanduser(),
        template_path=Path(args.template_path).expanduser(),
        asset_root=Path(args.asset_root).expanduser(),
        output_path=Path(args.output_path).expanduser(),
        payload_path=Path(args.payload_path).expanduser(),
        chat_model=str(args.chat_model),
        chat_base_url=str(args.chat_base_url),
        embedding_base_url=str(args.embedding_base_url),
        chat_timeout_seconds=int(args.chat_timeout_seconds),
        embedding_timeout_seconds=int(args.embedding_timeout_seconds),
    )


def run_major_work_llm_table_smoke(
    *,
    memo: str,
    session_root: Path,
    template_path: Path,
    asset_root: Path,
    output_path: Path,
    payload_path: Path,
    chat_model: str,
    chat_base_url: str,
    embedding_base_url: str,
    chat_timeout_seconds: int = 120,
    embedding_timeout_seconds: int = 300,
) -> dict[str, Any]:
    _seed_reference_session(session_root)
    llm_provider = LLMProvider(
        SimpleNamespace(
            model=chat_model,
            base_url=chat_base_url or "",
            api_key_env="OPENAI_API_KEY",
            timeout_seconds=chat_timeout_seconds,
        )
    )
    embedding_provider = LLMProvider(
        SimpleNamespace(
            model=DEFAULT_EMBEDDING_MODEL,
            base_url=embedding_base_url,
            api_key_env="OPENAI_API_KEY",
            timeout_seconds=embedding_timeout_seconds,
        )
    )
    draft = build_major_work_draft(
        {"memo": memo, "live_llm": True},
        session_root=session_root,
        llm_provider=llm_provider,
        embedding_provider=embedding_provider,
        user_id="local_user",
        department="미래치안정책",
        team="AI정책계",
    )
    payload_path.parent.mkdir(parents=True, exist_ok=True)
    payload_path.write_text(json.dumps(draft["payload"], ensure_ascii=False, indent=2), encoding="utf-8")
    assembly = assemble_major_work_payload_with_table_assets(
        payload=draft["payload"],
        template_path=template_path,
        asset_root=asset_root,
        output_path=output_path,
    )
    validation = _validate_output(output_path)
    return {
        "status": "ok",
        "memo": memo,
        "chat_model": chat_model,
        "embedding_model": draft["embedding_model"],
        "payload_path": str(payload_path),
        "output_path": str(output_path),
        "classified_tasks": draft["classified_tasks"],
        "reference_blocks": [
            {
                "title": block.get("title"),
                "score": block.get("score"),
                "primary_layout": (block.get("structure") or {}).get("primary_layout")
                if isinstance(block.get("structure"), dict)
                else "",
            }
            for block in draft.get("reference_blocks") or []
        ],
        "assembly_items": assembly["items"],
        "validation": validation,
        "preview_text": assembly["preview_text"],
    }


def _seed_reference_session(session_root: Path) -> None:
    session_dir = session_root / "seed-poc-history"
    session_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "MM": "4",
        "weeknum": "둘째주",
        "duration": "04.13. ~ 04.17.",
        "기준일자": "’26. 4. 13.",
        "과목록": [
            {
                "과명": "미래치안정책",
                "계목록": [
                    {
                        "계명칭": "AI정책계",
                        "업무목록": [
                            {
                                "업무명": "현장체감형 내부 AI 서비스 PoC 개발",
                                "일자": "주중",
                                "업무유형": "시스템/보안",
                                "본문구조": {
                                    "schema_version": "major_work_block_structure.v2",
                                    "body_structure_version": 2,
                                    "primary_layout": "grouped_items",
                                    "traits": ["grouped", "table_like"],
                                    "groups": [
                                        {"heading": "치안 지식 AI 검색시스템", "item_count": 2},
                                        {"heading": "국회 대응 AI 어시스턴트", "item_count": 2},
                                        {"heading": "치안 이슈 대응 에이전트", "item_count": 2},
                                    ],
                                },
                                "본문줄목록": [
                                    {"bullet": "", "text": "치안 지식 AI 검색시스템", "style_hint": "subhead"},
                                    {"bullet": "▵", "text": "질의·검색·가드레일·답변 생성 과정 점검", "style_hint": "detail"},
                                    {"bullet": "▵", "text": "HWP 문서 지원 범위 확장 방향 검토", "style_hint": "detail"},
                                    {"bullet": "", "text": "국회 대응 AI 어시스턴트", "style_hint": "subhead"},
                                    {"bullet": "▵", "text": "내부망 서버 제품 구동 환경 구축 테스트", "style_hint": "detail"},
                                    {"bullet": "▵", "text": "오픈소스 언어모델 API 서버 성능 비교", "style_hint": "detail"},
                                    {"bullet": "", "text": "치안 이슈 대응 에이전트", "style_hint": "subhead"},
                                    {"bullet": "▵", "text": "AI 뉴스 모니터링 기능 구현 결과 점검", "style_hint": "detail"},
                                    {"bullet": "▵", "text": "보도자료 자동 작성·배포 결과 분석", "style_hint": "detail"},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }
    (session_dir / "master_payload.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (session_dir / "manifest.json").write_text(
        json.dumps(
            {
                "template_id": "주요업무",
                "session_id": "seed-poc-history",
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": "2026-04-17T09:00:00+09:00",
                "payload_path": str(session_dir / "master_payload.json"),
                "user_id": "local_user",
                "user_department": "미래치안정책",
                "user_team": "AI정책계",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _validate_output(output_path: Path) -> dict[str, Any]:
    with ZipFile(output_path) as archive:
        section_root = etree.fromstring(archive.read("Contents/section0.xml"))
        header_root = etree.fromstring(archive.read("Contents/header.xml"))
    tables = section_root.xpath(".//hp:tbl[not(ancestor::hp:tbl)]", namespaces=NS)
    return {
        "top_level_table_count": len(tables),
        "row_col_shapes": [
            [len(row.xpath("./hp:tc", namespaces=NS)) for row in table.xpath("./hp:tr", namespaces=NS)]
            for table in tables
        ],
        "missing_style_ref_count": _missing_style_ref_count(section_root, header_root),
        "table_para_border_count": _table_para_border_count(section_root, header_root),
    }


def _missing_style_ref_count(section_root: etree._Element, header_root: etree._Element) -> int:
    missing = 0
    for attr, local_name in (
        ("paraPrIDRef", "paraPr"),
        ("charPrIDRef", "charPr"),
        ("borderFillIDRef", "borderFill"),
        ("styleIDRef", "style"),
    ):
        ids = {
            element.get("id")
            for element in header_root.iter()
            if etree.QName(element).localname == local_name
        }
        missing += sum(1 for value in section_root.xpath(f".//@{attr}", namespaces=NS) if value not in ids)
    return missing


def _table_para_border_count(section_root: etree._Element, header_root: etree._Element) -> int:
    para_ids = set(section_root.xpath(".//hp:tbl//hp:p/@paraPrIDRef", namespaces=NS))
    return sum(
        len(header_root.xpath(f'.//hh:paraPr[@id="{para_id}"]//hh:border', namespaces=NS))
        for para_id in para_ids
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="major-work-llm-table-smoke")
    add_arguments(parser)
    args = parser.parse_args(argv)
    result = run_from_args(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
