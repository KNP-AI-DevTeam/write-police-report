"""Offline collectors for public speech-material reference samples."""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from hwp_fit_mcp.text.korean_keywords import extract_korean_noun_keywords

DEFAULT_OUTPUT_ROOT = Path("corpora/speech_material_sources")
DEFAULT_DATASET_NAME = "public_official_speeches_v1"
DEFAULT_SOURCE_NAME = "public_official"
DEFAULT_LIST_URL = "https://www.president.go.kr/speeches"
DEFAULT_POLICY_BRIEFING_DATASET_NAME = "policy_briefing_speeches_v1"
DEFAULT_POLICY_BRIEFING_SOURCE_NAME = "policy_briefing_speech_api"
DEFAULT_POLICY_BRIEFING_ENDPOINT = "https://apis.data.go.kr/1371000/speechService/speechList"
DEFAULT_POLICY_BRIEFING_SERVICE_KEY_ENV = "HWP_PRETEXT_POLICY_BRIEFING_SERVICE_KEY"
_SPEECH_LINK_RE = re.compile(r"말씀|연설|축사|기념사|환영사|speeches?", re.IGNORECASE)
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINE_RE = re.compile(r"\n{3,}")


class SpeechMaterialSampleFetcher(Protocol):
    def fetch_text(self, url: str) -> str: ...

    def fetch_form_text(self, url: str, data: dict[str, str]) -> str: ...


@dataclass(frozen=True)
class RequestsSpeechMaterialFetcher:
    timeout_seconds: float = 20.0

    def fetch_text(self, url: str) -> str:
        try:
            import requests
        except ImportError:
            return _urllib_fetch_text(url, timeout_seconds=self.timeout_seconds)
        response = requests.get(url, timeout=self.timeout_seconds)
        response.raise_for_status()
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding or "utf-8"
        return response.text

    def fetch_form_text(self, url: str, data: dict[str, str]) -> str:
        try:
            import requests
        except ImportError:
            return _urllib_fetch_form_text(url, data=data, timeout_seconds=self.timeout_seconds)
        response = requests.post(
            url,
            data=data,
            timeout=self.timeout_seconds,
            headers={
                "User-Agent": "hwp-pretext-speech-material-collector/1.0",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": url,
            },
        )
        response.raise_for_status()
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding or "utf-8"
        return response.text


def collect_speech_material_samples(
    *,
    list_url: str = DEFAULT_LIST_URL,
    source_name: str = DEFAULT_SOURCE_NAME,
    dataset_name: str = DEFAULT_DATASET_NAME,
    max_items: int = 30,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    fetcher: SpeechMaterialSampleFetcher | None = None,
) -> dict[str, object]:
    fetcher = fetcher or RequestsSpeechMaterialFetcher()
    dataset_root = output_root / dataset_name
    raw_html_root = dataset_root / "raw_html"
    structured_root = dataset_root / "structured"
    runs_root = dataset_root / "runs"
    manifest_path = dataset_root / "manifest.jsonl"
    raw_html_root.mkdir(parents=True, exist_ok=True)
    structured_root.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    list_html = fetcher.fetch_text(list_url)
    ajax_items = _collect_ajax_board_items(
        list_html=list_html,
        list_url=list_url,
        max_items=max_items,
        fetcher=fetcher,
    )
    links = [] if ajax_items else _extract_speech_links(list_html, list_url)[:max_items]
    records = _load_manifest(manifest_path)
    saved = 0
    skipped = 0
    refreshed = 0
    source_items = ajax_items or [{"detail_url": detail_url} for detail_url in links]
    for index, source_item in enumerate(source_items, start=1):
        detail_url = str(source_item["detail_url"])
        sample_id = _sample_id(detail_url, prefix=source_name, fallback_index=index)
        already_recorded = sample_id in records
        if already_recorded and _record_has_cleaned_text(records[sample_id]):
            skipped += 1
            continue
        if already_recorded:
            refreshed += 1
        detail_html = str(source_item.get("detail_html") or "")
        if not detail_html:
            detail_html = fetcher.fetch_text(detail_url)
        raw_html_path = raw_html_root / f"{sample_id}.html"
        structured_path = structured_root / f"{sample_id}.json"
        raw_html_path.write_text(detail_html, encoding="utf-8")
        detail = (
            {
                "title": str(source_item.get("title") or ""),
                "published_at": str(source_item.get("published_at") or ""),
                "cleaned_text": str(source_item.get("cleaned_text") or ""),
            }
            if source_item.get("cleaned_text")
            else _extract_speech_detail(detail_html)
        )
        title = detail["title"] or _title_from_url(detail_url)
        cleaned_text = detail["cleaned_text"]
        structured = {
            "schema_version": "speech-material-source-sample/v1",
            "source_name": source_name,
            "sample_id": sample_id,
            "title": title,
            "speaker_title": _infer_speaker_title(title, cleaned_text),
            "event_type": _infer_event_type(title, cleaned_text),
            "audience_type": _infer_audience_type(title, cleaned_text),
            "published_at": detail["published_at"],
            "detail_url": detail_url,
            "cleaned_text": cleaned_text,
            "structure_flow": _infer_structure_flow(cleaned_text),
            "keywords": _keywords_for_text(f"{title}\n{cleaned_text}"),
            "risk_flags": _risk_flags_for_text(cleaned_text),
            "source": {
                "list_url": list_url,
                "raw_html_path": str(raw_html_path),
            },
            "collected_at": _utc_now(),
        }
        structured_path.write_text(
            json.dumps(structured, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        record = {
            "sample_id": sample_id,
            "title": title,
            "published_at": structured["published_at"],
            "detail_url": detail_url,
            "raw_html_path": str(raw_html_path),
            "structured_path": str(structured_path),
            "collected_at": structured["collected_at"],
        }
        records[sample_id] = record
        if not already_recorded:
            _append_manifest_record(manifest_path, record)
        saved += 1
    if refreshed:
        _write_manifest_records(manifest_path, list(records.values()))

    snapshot = {
        "dataset_root": str(dataset_root),
        "manifest_path": str(manifest_path),
        "discovered_item_count": len(source_items),
        "saved_count": saved,
        "skipped_existing_count": skipped,
        "refreshed_existing_count": refreshed,
        "source_name": source_name,
        "list_url": list_url,
        "max_items": max_items,
    }
    snapshot_path = runs_root / f"collection_{datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    snapshot["snapshot_path"] = str(snapshot_path)
    return snapshot


def collect_policy_briefing_speech_material_samples(
    *,
    start_date: str,
    end_date: str,
    service_key: str,
    source_name: str = DEFAULT_POLICY_BRIEFING_SOURCE_NAME,
    dataset_name: str = DEFAULT_POLICY_BRIEFING_DATASET_NAME,
    max_items: int = 100,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    endpoint: str = DEFAULT_POLICY_BRIEFING_ENDPOINT,
    fetcher: SpeechMaterialSampleFetcher | None = None,
) -> dict[str, object]:
    resolved_service_key = service_key.strip()
    if not resolved_service_key:
        raise ValueError("정책브리핑 연설문 API 인증키가 필요해요.")
    start = _parse_compact_date(start_date, field_name="start_date")
    end = _parse_compact_date(end_date, field_name="end_date")
    if start > end:
        raise ValueError("정책브리핑 연설문 API 조회 시작일이 종료일보다 늦어요.")

    fetcher = fetcher or RequestsSpeechMaterialFetcher()
    dataset_root = output_root / dataset_name
    raw_xml_root = dataset_root / "raw_xml"
    structured_root = dataset_root / "structured"
    runs_root = dataset_root / "runs"
    manifest_path = dataset_root / "manifest.jsonl"
    raw_xml_root.mkdir(parents=True, exist_ok=True)
    structured_root.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    records = _load_manifest(manifest_path)
    saved = 0
    skipped = 0
    discovered = 0
    window_summaries: list[dict[str, object]] = []
    max_item_limit = max(0, int(max_items))
    stop_collecting = False
    for window_start, window_end in _date_windows(start, end, days_per_window=3):
        if stop_collecting:
            break
        window_start_text = _compact_date(window_start)
        window_end_text = _compact_date(window_end)
        url = _policy_briefing_url(
            endpoint=endpoint,
            service_key=resolved_service_key,
            start_date=window_start_text,
            end_date=window_end_text,
        )
        xml_text = fetcher.fetch_text(url)
        root = _parse_policy_briefing_xml(xml_text, window=f"{window_start_text}-{window_end_text}")
        result_code = _xml_text(root, ".//resultCode")
        result_msg = _xml_text(root, ".//resultMsg")
        if result_code != "0":
            raise RuntimeError(
                "정책브리핑 연설문 API 호출에 실패했어요: "
                f"{window_start_text}-{window_end_text} {result_code} {result_msg}"
            )
        raw_xml_path = raw_xml_root / f"{dataset_name}-{window_start_text}-{window_end_text}.xml"
        raw_xml_path.write_text(xml_text, encoding="utf-8")

        items = root.findall(".//NewsItem")
        discovered += len(items)
        window_summaries.append(
            {
                "start_date": window_start_text,
                "end_date": window_end_text,
                "result_code": result_code,
                "result_msg": result_msg,
                "item_count": len(items),
                "raw_xml_path": str(raw_xml_path),
            }
        )
        for item in items:
            if max_item_limit and saved >= max_item_limit:
                stop_collecting = True
                break
            structured, record = _policy_briefing_item_payload(
                item,
                source_name=source_name,
                dataset_name=dataset_name,
                endpoint=endpoint,
                raw_xml_path=raw_xml_path,
            )
            sample_id = str(structured["sample_id"])
            already_recorded = sample_id in records
            if already_recorded and _record_has_cleaned_text(records[sample_id]):
                skipped += 1
                continue
            structured_path = structured_root / f"{sample_id}.json"
            structured_path.write_text(
                json.dumps(structured, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            record["structured_path"] = str(structured_path)
            records[sample_id] = record
            if not already_recorded:
                _append_manifest_record(manifest_path, record)
            saved += 1
    if records:
        _write_manifest_records(manifest_path, list(records.values()))

    snapshot = {
        "dataset_root": str(dataset_root),
        "manifest_path": str(manifest_path),
        "source_name": source_name,
        "endpoint": endpoint,
        "start_date": _compact_date(start),
        "end_date": _compact_date(end),
        "window_count": len(window_summaries),
        "windows": window_summaries,
        "discovered_item_count": discovered,
        "saved_count": saved,
        "skipped_existing_count": skipped,
        "max_items": max_item_limit,
    }
    snapshot_path = runs_root / f"collection_{datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    snapshot["snapshot_path"] = str(snapshot_path)
    return snapshot


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--list-url", default=DEFAULT_LIST_URL)
    parser.add_argument("--source-name", default=DEFAULT_SOURCE_NAME)
    parser.add_argument("--dataset-name", default=DEFAULT_DATASET_NAME)
    parser.add_argument("--max-items", type=int, default=30)
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT))


def add_policy_briefing_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--start-date",
        required=True,
        help="조회 시작일. YYYYMMDD 또는 YYYY-MM-DD.",
    )
    parser.add_argument(
        "--end-date",
        required=True,
        help="조회 종료일. YYYYMMDD 또는 YYYY-MM-DD.",
    )
    parser.add_argument("--service-key-env", default=DEFAULT_POLICY_BRIEFING_SERVICE_KEY_ENV)
    parser.add_argument("--source-name", default=DEFAULT_POLICY_BRIEFING_SOURCE_NAME)
    parser.add_argument("--dataset-name", default=DEFAULT_POLICY_BRIEFING_DATASET_NAME)
    parser.add_argument("--max-items", type=int, default=100)
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT))
    parser.add_argument("--endpoint", default=DEFAULT_POLICY_BRIEFING_ENDPOINT)


def run_from_args(args: argparse.Namespace) -> dict[str, object]:
    return collect_speech_material_samples(
        list_url=args.list_url,
        source_name=args.source_name,
        dataset_name=args.dataset_name,
        max_items=args.max_items,
        output_root=Path(args.output_root).expanduser(),
    )


def run_policy_briefing_from_args(args: argparse.Namespace) -> dict[str, object]:
    service_key = _env_value(str(args.service_key_env or ""))
    return collect_policy_briefing_speech_material_samples(
        start_date=args.start_date,
        end_date=args.end_date,
        service_key=service_key,
        source_name=args.source_name,
        dataset_name=args.dataset_name,
        max_items=args.max_items,
        output_root=Path(args.output_root).expanduser(),
        endpoint=args.endpoint,
    )


def _extract_speech_links(html: str, base_url: str) -> list[str]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        hrefs = re.findall(r"""href=["']([^"']+)["']""", html, flags=re.IGNORECASE)
        return list(
            dict.fromkeys(
                urljoin(base_url, href)
                for href in hrefs
                if _SPEECH_LINK_RE.search(href)
            )
        )
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []
    for anchor in soup.find_all("a"):
        href = str(anchor.get("href") or "").strip()
        label = _clean_text(anchor.get_text("\n"))
        if not href:
            continue
        absolute = urljoin(base_url, href)
        if _SPEECH_LINK_RE.search(f"{label}\n{absolute}"):
            links.append(absolute)
    return list(dict.fromkeys(links))


def _collect_ajax_board_items(
    *,
    list_html: str,
    list_url: str,
    max_items: int,
    fetcher: SpeechMaterialSampleFetcher,
) -> list[dict[str, str]]:
    if "bbsViewGalleryList.do" not in list_html or "sendForm" not in list_html:
        return []
    form_values = _extract_hidden_form_values(list_html)
    if not form_values:
        return []
    short_url = form_values.get("SHORT_URL") or list_url.rstrip("/").rsplit("/", 1)[-1]
    post_url = urljoin(list_url, "/ajaxf/frBoard/bbsViewGalleryList.do")
    per_page = str(form_values.get("recordCountPerPage") or form_values.get("pagePerCnt") or "10")
    items: list[dict[str, str]] = []
    page_no = 1
    while len(items) < max_items:
        form_data = dict(form_values)
        form_data.update(
            {
                "pageNo": str(page_no),
                "recordCountPerPage": per_page,
                "BBS_CD": "",
            }
        )
        text = _fetch_form_text(fetcher, post_url, form_data)
        payload = json.loads(text)
        board_items = payload.get("data", {}).get("list") or payload.get("list") or []
        if not board_items:
            break
        for board_item in board_items:
            title = _clean_text(str(board_item.get("SUBJECT") or ""))
            contents_html = str(board_item.get("CONTENTS") or "")
            cleaned_text = _clean_text(contents_html)
            if not title and not cleaned_text:
                continue
            bbs_cd = str(board_item.get("BBS_CD") or board_item.get("BBS_SEQ") or "").strip()
            detail_url = urljoin(list_url, f"/{short_url}/{bbs_cd}") if bbs_cd else list_url
            items.append(
                {
                    "detail_url": detail_url,
                    "detail_html": f"<article><h1>{title}</h1>{contents_html}</article>",
                    "title": title,
                    "published_at": str(board_item.get("WRITE_DATE") or ""),
                    "cleaned_text": cleaned_text,
                }
            )
            if len(items) >= max_items:
                break
        total_count = int(
            payload.get("data", {}).get("totalRecordCount")
            or payload.get("totalRecordCount")
            or 0
        )
        if total_count and len(items) >= min(max_items, total_count):
            break
        page_no += 1
    return items


def _extract_hidden_form_values(html: str) -> dict[str, str]:
    form_match = re.search(
        r"""<form[^>]+id=["']sendForm["'][^>]*>(.*?)</form>""",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    form_html = form_match.group(1) if form_match else html
    values: dict[str, str] = {}
    for input_match in re.finditer(r"""<input\b[^>]*>""", form_html, flags=re.IGNORECASE):
        tag = input_match.group(0)
        name = _html_attr(tag, "name")
        if not name:
            continue
        values[name] = _html_attr(tag, "value")
    return values


def _html_attr(tag: str, name: str) -> str:
    match = re.search(rf"""\b{name}=["']([^"']*)["']""", tag, flags=re.IGNORECASE)
    return html_lib.unescape(match.group(1)) if match else ""


def _fetch_form_text(fetcher: SpeechMaterialSampleFetcher, url: str, data: dict[str, str]) -> str:
    fetch_form = getattr(fetcher, "fetch_form_text", None)
    if callable(fetch_form):
        return str(fetch_form(url, data))
    return _urllib_fetch_form_text(url, data=data, timeout_seconds=20.0)


def _extract_speech_detail(html: str) -> dict[str, str]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return _extract_speech_detail_without_bs4(html)
    soup = BeautifulSoup(html, "html.parser")
    title_node = soup.find(["h1", "h2"]) or soup.find("meta", property="og:title")
    title = ""
    if title_node:
        title = str(
            title_node.get("content") if title_node.name == "meta" else title_node.get_text("\n")
        )
    body_node = (
        soup.select_one("article")
        or soup.select_one(".view-content")
        or soup.select_one(".contents")
        or soup.select_one(".content")
        or soup.select_one("main")
        or soup.body
    )
    published_at = _first_clean_match(r"(20\d{2}[.\-/]\s*\d{1,2}[.\-/]\s*\d{1,2})", html)
    return {
        "title": _clean_text(title),
        "published_at": published_at,
        "cleaned_text": _clean_text(body_node.get_text("\n") if body_node else ""),
    }


def _extract_speech_detail_without_bs4(html: str) -> dict[str, str]:
    title = _first_clean_match(r"<h1[^>]*>(.*?)</h1>", html) or _first_clean_match(
        r"<h2[^>]*>(.*?)</h2>",
        html,
    )
    body = _first_clean_match(r"<article[^>]*>(.*?)</article>", html) or html
    return {
        "title": title,
        "published_at": _first_clean_match(r"(20\d{2}[.\-/]\s*\d{1,2}[.\-/]\s*\d{1,2})", html),
        "cleaned_text": _clean_text(body),
    }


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


def _infer_audience_type(title: str, text: str) -> str:
    combined = f"{title}\n{text[:1000]}"
    if re.search(r"시민|국민|주민", combined):
        return "국민·시민"
    if re.search(r"경찰|직원|공직자", combined):
        return "내부 구성원"
    if re.search(r"유가족|피해자|참석자", combined):
        return "행사 참석자"
    return ""


def _infer_structure_flow(text: str) -> list[str]:
    roles = ["인사", "행사 의미", "정책·현안 연결", "당부", "마무리"]
    if not text.strip():
        return []
    present: list[str] = []
    if re.search(r"반갑|감사|여러분", text):
        present.append("인사")
    if re.search(r"오늘|이번|기념|의미|뜻깊", text):
        present.append("행사 의미")
    if re.search(r"정책|추진|지원|안전|치안", text):
        present.append("정책·현안 연결")
    if re.search(r"당부|부탁|함께|노력", text):
        present.append("당부")
    if re.search(r"감사|축하|기원", text[-800:]):
        present.append("마무리")
    return present or roles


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


def _sample_id(url: str, *, prefix: str, fallback_index: int) -> str:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    safe_prefix = re.sub(r"[^0-9A-Za-z가-힣_-]+", "_", prefix).strip("_") or "speech"
    return f"{safe_prefix}-{digest or fallback_index:>04}"


def _title_from_url(url: str) -> str:
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return tail.split("?", 1)[0] or "말씀자료"


def _record_has_cleaned_text(record: dict[str, object]) -> bool:
    structured_path = record.get("structured_path")
    if not structured_path:
        return False
    path = Path(str(structured_path))
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return bool(str(payload.get("cleaned_text") or "").strip())


def _load_manifest(path: Path) -> dict[str, dict[str, object]]:
    if not path.exists():
        return {}
    records: dict[str, dict[str, object]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        records[str(record.get("sample_id") or "")] = record
    return records


def _append_manifest_record(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_manifest_records(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )


def _urllib_fetch_text(url: str, *, timeout_seconds: float) -> str:
    request = Request(
        url,
        headers={"User-Agent": "hwp-pretext-speech-material-collector/1.0"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise RuntimeError(f"말씀자료 수집 요청에 실패했어요: HTTP {exc.code} {url}") from exc


def _urllib_fetch_form_text(url: str, *, data: dict[str, str], timeout_seconds: float) -> str:
    request = Request(
        url,
        data=urlencode(data).encode("utf-8"),
        headers={
            "User-Agent": "hwp-pretext-speech-material-collector/1.0",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise RuntimeError(f"말씀자료 목록 수집 요청에 실패했어요: HTTP {exc.code} {url}") from exc


def _policy_briefing_url(
    *,
    endpoint: str,
    service_key: str,
    start_date: str,
    end_date: str,
) -> str:
    params = {"serviceKey": service_key, "startDate": start_date, "endDate": end_date}
    return f"{endpoint}?{urlencode(params)}"


def _parse_policy_briefing_xml(xml_text: str, *, window: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise RuntimeError(f"정책브리핑 연설문 API XML을 읽을 수 없어요: {window}") from exc


def _policy_briefing_item_payload(
    item: ElementTree.Element,
    *,
    source_name: str,
    dataset_name: str,
    endpoint: str,
    raw_xml_path: Path,
) -> tuple[dict[str, object], dict[str, object]]:
    news_item_id = _xml_text(item, "NewsItemId")
    title = _clean_text(_xml_text(item, "Title"))
    minister_code = _clean_text(_xml_text(item, "MinisterCode"))
    original_url = _xml_text(item, "OriginalUrl")
    data_contents = _xml_text(item, "DataContents")
    cleaned_text = _clean_text(data_contents)
    sample_id = _policy_briefing_sample_id(
        news_item_id=news_item_id,
        original_url=original_url,
        source_name=source_name,
    )
    published_at = _xml_text(item, "ApproveDate")
    detail_url = original_url or f"{endpoint}#{news_item_id}"
    speaker_title = minister_code or _infer_speaker_title(title, cleaned_text)
    structured = {
        "schema_version": "speech-material-source-sample/v1",
        "source_name": source_name,
        "sample_id": sample_id,
        "title": title or _title_from_url(detail_url),
        "speaker_title": speaker_title,
        "event_type": _infer_event_type(title, cleaned_text),
        "audience_type": _infer_audience_type(title, cleaned_text),
        "published_at": published_at,
        "detail_url": detail_url,
        "cleaned_text": cleaned_text,
        "structure_flow": _infer_structure_flow(cleaned_text),
        "keywords": _keywords_for_text(f"{title}\n{minister_code}\n{cleaned_text}"),
        "risk_flags": _risk_flags_for_text(cleaned_text),
        "source": {
            "api_endpoint": endpoint,
            "news_item_id": news_item_id,
            "department": minister_code,
            "grouping_code": _xml_text(item, "GroupingCode"),
            "contents_type": _xml_text(item, "ContentsType"),
            "raw_xml_path": str(raw_xml_path),
        },
        "collected_at": _utc_now(),
    }
    record = {
        "sample_id": sample_id,
        "title": structured["title"],
        "published_at": published_at,
        "detail_url": detail_url,
        "raw_xml_path": str(raw_xml_path),
        "structured_path": "",
        "collected_at": structured["collected_at"],
    }
    return structured, record


def _policy_briefing_sample_id(
    *,
    news_item_id: str,
    original_url: str,
    source_name: str,
) -> str:
    safe_prefix = re.sub(r"[^0-9A-Za-z가-힣_-]+", "_", source_name).strip("_") or "policy_briefing"
    stable_id = re.sub(r"[^0-9A-Za-z_-]+", "_", news_item_id).strip("_")
    if not stable_id:
        stable_id = hashlib.sha1(original_url.encode("utf-8")).hexdigest()[:12]
    return f"{safe_prefix}-{stable_id}"


def _xml_text(root: ElementTree.Element, path: str) -> str:
    element = root.find(path)
    return (element.text or "").strip() if element is not None and element.text else ""


def _parse_compact_date(value: str, *, field_name: str) -> date:
    text = str(value or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"{field_name}은 YYYYMMDD 또는 YYYY-MM-DD 형식이어야 해요.")


def _date_windows(start: date, end: date, *, days_per_window: int) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cursor = start
    step = timedelta(days=max(1, days_per_window) - 1)
    while cursor <= end:
        window_end = min(end, cursor + step)
        windows.append((cursor, window_end))
        cursor = window_end + timedelta(days=1)
    return windows


def _compact_date(value: date) -> str:
    return value.strftime("%Y%m%d")


def _env_value(name: str) -> str:
    if not name:
        return ""
    import os

    return os.environ.get(name, "").strip()


def _first_clean_match(pattern: str, text: str) -> str:
    match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
    return _clean_text(match.group(1)) if match else ""


def _clean_text(value: str) -> str:
    without_tags = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    without_tags = re.sub(r"</p\s*>", "\n", without_tags, flags=re.IGNORECASE)
    without_tags = re.sub(r"<[^>]+>", "", without_tags)
    unescaped = html_lib.unescape(without_tags).replace("\xa0", " ")
    lines = [_SPACE_RE.sub(" ", line).strip() for line in unescaped.splitlines()]
    text = "\n".join(line for line in lines if line)
    return _BLANK_LINE_RE.sub("\n\n", text).strip()


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    print(json.dumps(run_from_args(parser.parse_args()), ensure_ascii=False, indent=2))


def main_policy_briefing() -> None:
    parser = argparse.ArgumentParser(description="Collect Policy Briefing speech samples.")
    add_policy_briefing_arguments(parser)
    print(
        json.dumps(
            run_policy_briefing_from_args(parser.parse_args()),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
