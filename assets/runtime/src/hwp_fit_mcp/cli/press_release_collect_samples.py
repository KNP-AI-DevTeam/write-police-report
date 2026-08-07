"""Offline collectors for press-release reference samples."""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

DEFAULT_PRESS_RELEASE_BOARD_URL = (
    "https://www.police.go.kr/user/bbs/BD_selectBbsList.do?"
    "q_bbsCode=1002&q_bbscttSn=20260318100632277&q_currPage=1"
)
DEFAULT_OUTPUT_ROOT = Path("~/.cache/hwp-pretext/press_release_samples").expanduser()
DEFAULT_DATASET_NAME = "police_go_kr_v1"
DEFAULT_SMPA_BOARD_URL = "https://www.smpa.go.kr/user/nd42986.do"
DEFAULT_SMPA_OUTPUT_ROOT = Path("corpora/press_release_sources")
DEFAULT_SMPA_DATASET_NAME = "smpa_go_kr_arrest_v1"
DEFAULT_SMPA_SEARCH_KEYWORD = "검거"
_HWPX_RE = re.compile(r"\.hwpx(?:$|[?#])", re.IGNORECASE)
_SMPA_BOARD_VIEW_RE = re.compile(
    r"goBoardView\('(?P<path>[^']+)'\s*,\s*'View'\s*,\s*'(?P<board_no>\d+)'\)"
)
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINE_RE = re.compile(r"\n{3,}")


class PressReleaseSampleFetcher(Protocol):
    def fetch_text(self, url: str) -> str: ...

    def download_file(self, url: str, destination: Path) -> None: ...


@dataclass(frozen=True)
class RequestsPressReleaseFetcher:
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
            return _urllib_fetch_text(url, data=data, timeout_seconds=self.timeout_seconds)
        response = requests.post(url, data=data, timeout=self.timeout_seconds)
        response.raise_for_status()
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding or "utf-8"
        return response.text

    def download_file(self, url: str, destination: Path) -> None:
        try:
            import requests
        except ImportError:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(_urllib_fetch_bytes(url, timeout_seconds=self.timeout_seconds))
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        response = requests.get(url, timeout=self.timeout_seconds)
        response.raise_for_status()
        destination.write_bytes(response.content)


def collect_press_release_samples(
    *,
    board_url: str = DEFAULT_PRESS_RELEASE_BOARD_URL,
    max_hwpx: int = 100,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    fetcher: PressReleaseSampleFetcher | None = None,
) -> dict[str, object]:
    fetcher = fetcher or RequestsPressReleaseFetcher()
    dataset_root = output_root / DEFAULT_DATASET_NAME
    raw_root = dataset_root / "raw"
    runs_root = dataset_root / "runs"
    manifest_path = dataset_root / "manifest.jsonl"
    raw_root.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    html = fetcher.fetch_text(board_url)
    links = _extract_hwpx_links(html, board_url)
    records = _load_manifest(manifest_path)
    downloaded = 0
    skipped = 0
    for index, url in enumerate(links[:max_hwpx], start=1):
        sample_id = _sample_id_from_url(url) or f"sample-{index:04d}"
        if sample_id in records:
            skipped += 1
            continue
        destination = raw_root / sample_id / Path(urlparse(url).path).name
        fetcher.download_file(url, destination)
        record = {
            "sample_id": sample_id,
            "attachment_url": url,
            "raw_path": str(destination),
            "collected_at": _utc_now(),
        }
        _append_manifest_record(manifest_path, record)
        records[sample_id] = record
        downloaded += 1
    snapshot = {
        "dataset_root": str(dataset_root),
        "manifest_path": str(manifest_path),
        "discovered_hwpx_count": len(links),
        "downloaded_count": downloaded,
        "skipped_existing_count": skipped,
    }
    snapshot_path = runs_root / f"collection_{datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    snapshot["snapshot_path"] = str(snapshot_path)
    return snapshot


def collect_smpa_arrest_press_release_samples(
    *,
    board_url: str = DEFAULT_SMPA_BOARD_URL,
    search_keyword: str = DEFAULT_SMPA_SEARCH_KEYWORD,
    max_items: int = 20,
    output_root: Path = DEFAULT_SMPA_OUTPUT_ROOT,
    fetcher: PressReleaseSampleFetcher | None = None,
) -> dict[str, object]:
    fetcher = fetcher or RequestsPressReleaseFetcher()
    dataset_root = output_root / DEFAULT_SMPA_DATASET_NAME
    raw_html_root = dataset_root / "raw_html"
    structured_root = dataset_root / "structured"
    runs_root = dataset_root / "runs"
    manifest_path = dataset_root / "manifest.jsonl"
    raw_html_root.mkdir(parents=True, exist_ok=True)
    structured_root.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    candidates: list[dict[str, str]] = []
    page = 1
    while len(candidates) < max_items:
        list_html = _fetch_smpa_search_page(
            fetcher=fetcher,
            board_url=board_url,
            search_keyword=search_keyword,
            page=page,
        )
        page_items = _extract_smpa_board_items(list_html, board_url)
        if not page_items:
            break
        for item in page_items:
            if search_keyword in item["title"]:
                candidates.append(item)
            if len(candidates) >= max_items:
                break
        page += 1

    records = _load_manifest(manifest_path)
    saved = 0
    skipped = 0
    refreshed = 0
    for item in candidates:
        sample_id = item["board_no"]
        already_recorded = sample_id in records
        if already_recorded and _smpa_record_has_cleaned_text(records[sample_id]):
            skipped += 1
            continue
        if already_recorded:
            refreshed += 1
        detail_url = _smpa_detail_url(
            board_url=board_url,
            board_no=sample_id,
            search_keyword=search_keyword,
            page=item.get("page", "1"),
        )
        detail_html = fetcher.fetch_text(detail_url)
        raw_html_path = raw_html_root / f"{sample_id}.html"
        structured_path = structured_root / f"{sample_id}.json"
        raw_html_path.write_text(detail_html, encoding="utf-8")

        detail = _extract_smpa_detail(detail_html)
        title = detail.get("title") or item["title"]
        body_text = str(detail.get("body_text") or "")
        structured = {
            "schema_version": "press-release-source-sample/v1",
            "source_name": DEFAULT_SMPA_DATASET_NAME,
            "sample_id": sample_id,
            "board_no": sample_id,
            "title": title,
            "category": "수사",
            "sub_category": _infer_smpa_sub_category(title, body_text),
            "published_at": detail.get("published_at") or item.get("published_at") or "",
            "detail_url": detail_url,
            "cleaned_text": body_text,
            "structure_flow": _infer_smpa_structure_flow(body_text),
            "keywords": _smpa_keywords_for_text(f"{title}\n{body_text}"),
            "risk_flags": _smpa_risk_flags_for_text(body_text),
            "attachments": detail.get("attachments") or [],
            "source": {
                "board_url": board_url,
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
            "board_no": sample_id,
            "title": title,
            "published_at": structured["published_at"],
            "detail_url": detail_url,
            "raw_html_path": str(raw_html_path),
            "structured_path": str(structured_path),
            "attachments": structured["attachments"],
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
        "discovered_item_count": len(candidates),
        "saved_count": saved,
        "skipped_existing_count": skipped,
        "refreshed_existing_count": refreshed,
        "search_keyword": search_keyword,
        "max_items": max_items,
    }
    snapshot_path = runs_root / f"collection_{datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    snapshot["snapshot_path"] = str(snapshot_path)
    return snapshot


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--source",
        choices=["police-go-kr", "smpa-arrest"],
        default="police-go-kr",
        help="Collection source. Use smpa-arrest for Seoul police arrest press releases.",
    )
    parser.add_argument("--board-url", default=DEFAULT_PRESS_RELEASE_BOARD_URL)
    parser.add_argument("--max-hwpx", type=int, default=100)
    parser.add_argument("--max-items", type=int, default=20)
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT))
    parser.add_argument("--search-keyword", default=DEFAULT_SMPA_SEARCH_KEYWORD)


def run_from_args(args: argparse.Namespace) -> dict[str, object]:
    if args.source == "smpa-arrest":
        board_url = (
            args.board_url
            if args.board_url != DEFAULT_PRESS_RELEASE_BOARD_URL
            else DEFAULT_SMPA_BOARD_URL
        )
        output_root = (
            Path(args.output_root).expanduser()
            if args.output_root != str(DEFAULT_OUTPUT_ROOT)
            else DEFAULT_SMPA_OUTPUT_ROOT
        )
        return collect_smpa_arrest_press_release_samples(
            board_url=board_url,
            search_keyword=args.search_keyword,
            max_items=args.max_items,
            output_root=output_root,
        )
    return collect_press_release_samples(
        board_url=args.board_url,
        max_hwpx=args.max_hwpx,
        output_root=Path(args.output_root).expanduser(),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    result = run_from_args(parser.parse_args())
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _extract_hwpx_links(html: str, base_url: str) -> list[str]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        hrefs = re.findall(r"""href=["']([^"']+)["']""", html, flags=re.IGNORECASE)
        return list(
            dict.fromkeys(
                urljoin(base_url, href)
                for href in hrefs
                if _HWPX_RE.search(urljoin(base_url, href))
            )
        )
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []
    for anchor in soup.find_all("a"):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        absolute = urljoin(base_url, href)
        if _HWPX_RE.search(absolute):
            links.append(absolute)
    return list(dict.fromkeys(links))


def _urllib_fetch_text(
    url: str,
    *,
    data: dict[str, str] | None = None,
    timeout_seconds: float,
) -> str:
    body = _urllib_fetch_bytes(url, data=data, timeout_seconds=timeout_seconds)
    return body.decode("utf-8", errors="replace")


def _urllib_fetch_bytes(
    url: str,
    *,
    data: dict[str, str] | None = None,
    timeout_seconds: float,
) -> bytes:
    encoded_data = urlencode(data).encode("utf-8") if data else None
    request = Request(
        url,
        data=encoded_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": "hwp-pretext-press-release-collector/1.0",
        },
        method="POST" if data else "GET",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            return response.read()
    except HTTPError as exc:
        raise RuntimeError(f"보도자료 수집 요청에 실패했어요: HTTP {exc.code} {url}") from exc


def _fetch_smpa_search_page(
    *,
    fetcher: PressReleaseSampleFetcher,
    board_url: str,
    search_keyword: str,
    page: int,
) -> str:
    data = {
        "pageST": "SUBJECT",
        "pageSV": search_keyword,
        "imsi": "imsi",
        "page": str(page),
        "pageSC": "SORT_ORDER",
        "pageSO": "DESC",
        "dmlType": "SELECT",
    }
    fetch_form_text = getattr(fetcher, "fetch_form_text", None)
    if fetch_form_text is not None:
        return fetch_form_text(board_url, data)
    return fetcher.fetch_text(f"{board_url}?{urlencode(data)}")


def _extract_smpa_board_items(html: str, base_url: str) -> list[dict[str, str]]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return _extract_smpa_board_items_without_bs4(html, base_url)
    soup = BeautifulSoup(html, "html.parser")
    items: list[dict[str, str]] = []
    for anchor in soup.find_all("a"):
        href = str(anchor.get("href") or "")
        match = _SMPA_BOARD_VIEW_RE.search(href)
        if not match:
            continue
        row = anchor.find_parent("tr")
        cells = row.find_all("td") if row else []
        published_at = _clean_text(cells[3].get_text("\n")) if len(cells) >= 4 else ""
        title = _clean_text(anchor.get_text("\n"))
        board_no = match.group("board_no")
        items.append(
            {
                "board_no": board_no,
                "title": title,
                "published_at": published_at,
                "detail_path": match.group("path"),
                "detail_url": urljoin(base_url, match.group("path")),
                "page": _extract_input_value(soup, "page") or "1",
            }
        )
    return _dedupe_smpa_items(items)


def _extract_smpa_board_items_without_bs4(html: str, base_url: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for row_match in re.finditer(r"<tr\b.*?</tr>", html, flags=re.IGNORECASE | re.DOTALL):
        row_html = row_match.group(0)
        view_match = _SMPA_BOARD_VIEW_RE.search(row_html)
        if not view_match:
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.IGNORECASE | re.DOTALL)
        title = _clean_text(cells[1] if len(cells) > 1 else "")
        published_at = _clean_text(cells[3] if len(cells) > 3 else "")
        items.append(
            {
                "board_no": view_match.group("board_no"),
                "title": title,
                "published_at": published_at,
                "detail_path": view_match.group("path"),
                "detail_url": urljoin(base_url, view_match.group("path")),
                "page": "1",
            }
        )
    return _dedupe_smpa_items(items)


def _extract_smpa_detail(html: str) -> dict[str, Any]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return _extract_smpa_detail_without_bs4(html)
    soup = BeautifulSoup(html, "html.parser")
    values: dict[str, str] = {}
    for row in soup.select("table.data-view tr"):
        cells = row.find_all(["th", "td"])
        for index, cell in enumerate(cells):
            if cell.name != "th" or index + 1 >= len(cells):
                continue
            label = _clean_text(cell.get_text("\n"))
            values[label] = _clean_text(cells[index + 1].get_text("\n"))
    body = soup.select_one(".reply-content")
    attachments = []
    for anchor in soup.find_all("a"):
        onclick = str(anchor.get("onclick") or "")
        if "attachfileDownload" not in onclick:
            continue
        attach_no_match = re.search(r"attachfileDownload\('([^']+)'\s*,\s*'([^']+)'\)", onclick)
        download_url = ""
        attach_no = ""
        if attach_no_match:
            download_url = urljoin(DEFAULT_SMPA_BOARD_URL, attach_no_match.group(1))
            attach_no = attach_no_match.group(2)
        attachments.append(
            {
                "attach_no": attach_no,
                "file_name": _clean_text(anchor.get_text("\n")),
                "download_url": download_url,
            }
        )
    return {
        "title": values.get("제목", ""),
        "published_at": values.get("작성일", ""),
        "body_text": _clean_text(body.get_text("\n") if body else ""),
        "attachments": attachments,
    }


def _extract_smpa_detail_without_bs4(html: str) -> dict[str, Any]:
    title = _first_clean_match(r"<th[^>]*>\s*제목\s*</th>\s*<td[^>]*>(.*?)</td>", html)
    published_at = _first_clean_match(r"<th[^>]*>\s*작성일\s*</th>\s*<td[^>]*>(.*?)</td>", html)
    body_html = _extract_smpa_reply_content_html(html)
    attachments = []
    for match in re.finditer(
        r"attachfileDownload\('([^']+)'\s*,\s*'([^']+)'\).*?>(.*?)</a>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        attachments.append(
            {
                "attach_no": match.group(2),
                "file_name": _clean_text(match.group(3)),
                "download_url": urljoin(DEFAULT_SMPA_BOARD_URL, match.group(1)),
            }
        )
    return {
        "title": title,
        "published_at": published_at,
        "body_text": _clean_text(body_html),
        "attachments": attachments,
    }


def _smpa_detail_url(*, board_url: str, board_no: str, search_keyword: str, page: str) -> str:
    query = {
        "pageST": "SUBJECT",
        "pageSV": search_keyword,
        "imsi": "imsi",
        "page": page or "1",
        "pageSC": "SORT_ORDER",
        "pageSO": "DESC",
        "dmlType": "",
        "boardNo": board_no,
    }
    return f"{board_url}?View&{urlencode(query)}"


def _infer_smpa_sub_category(title: str, body_text: str) -> str:
    text = f"{title}\n{body_text}"
    if re.search(r"마약|필로폰|대마|에토미데이트", text):
        return "마약 수사"
    if re.search(r"사기|피싱|스미싱|전세|보험", text):
        return "사기 수사"
    if re.search(r"개인정보|해킹|악성프로그램|매크로", text):
        return "사이버 수사"
    if re.search(r"위조|불법하도급|리베이트", text):
        return "경제·지능 수사"
    return "검거 사례"


def _infer_smpa_structure_flow(body_text: str) -> list[str]:
    headings = re.findall(
        r"^\s*(?:\[[^\]]+\]|□\s*[^\n]+|○\s*\([^)]+\))",
        body_text,
        flags=re.MULTILINE,
    )
    cleaned = [_clean_text(heading) for heading in headings if _clean_text(heading)]
    if cleaned:
        return cleaned[:8]
    return ["제목 및 부제", "검거 결과 요약", "사건 개요", "수사 경과", "향후 계획 또는 당부"]


def _smpa_keywords_for_text(text: str) -> list[str]:
    candidates = [
        "검거",
        "구속",
        "송치",
        "피의자",
        "피해자",
        "수사",
        "전세사기",
        "마약",
        "피싱",
        "스미싱",
        "개인정보",
        "보험사기",
        "위조",
        "리베이트",
        "서울경찰청",
        "광역수사단",
    ]
    return [keyword for keyword in candidates if keyword in text]


def _smpa_risk_flags_for_text(text: str) -> list[str]:
    flags: list[str] = []
    if re.search(r"피의자\s+[A-Z가-힣]\b|[A-Z]\s*씨", text):
        flags.append("suspect_identifier_review")
    if re.search(r"혐의.*확정|범인", text):
        flags.append("presumption_of_innocence_review")
    if re.search(r"\d{2,4}-\d{3,4}-\d{4}", text):
        flags.append("phone_number_present")
    return flags


def _extract_input_value(soup: Any, name: str) -> str:
    element = soup.find("input", attrs={"name": name})
    return str(element.get("value") or "") if element else ""


def _dedupe_smpa_items(items: list[dict[str, str]]) -> list[dict[str, str]]:
    deduped: dict[str, dict[str, str]] = {}
    for item in items:
        deduped.setdefault(item["board_no"], item)
    return list(deduped.values())


def _extract_smpa_reply_content_html(html: str) -> str:
    start = re.search(
        r"<div[^>]*class=[\"'][^\"']*\breply-content\b[^\"']*[\"'][^>]*>",
        html,
        flags=re.IGNORECASE,
    )
    if not start:
        return ""
    rest = html[start.end() :]
    end = re.search(r"<ul[^>]*class=[\"'][^\"']*\bprev_next\b", rest, flags=re.IGNORECASE)
    if end:
        return rest[: end.start()]
    return rest


def _smpa_record_has_cleaned_text(record: dict[str, object]) -> bool:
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
    with path.open("a", encoding="utf-8") as manifest_file:
        manifest_file.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_manifest_records(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
    path.write_text(f"{text}\n" if text else "", encoding="utf-8")


def _sample_id_from_url(url: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for key in ("q_bbscttSn", "bbscttSn", "atchFileId", "fileSn"):
        value = (qs.get(key) or [""])[0].strip()
        if value:
            return value
    return Path(parsed.path).stem


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


if __name__ == "__main__":
    main()
