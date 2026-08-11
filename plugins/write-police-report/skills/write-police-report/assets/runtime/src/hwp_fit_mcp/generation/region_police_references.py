"""Sanitized reference samples for Busan regional-police one-page drafts."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

ASSET_ROOT = Path(__file__).resolve().parents[1] / "assets" / "region_police"
STRUCTURE_CATALOG_PATH = ASSET_ROOT / "region_police_reference_catalog.v1.json"
STRUCTURES_DIR = ASSET_ROOT / "structures" / "v1"

_SPACE_RE = re.compile(r"\s+")
_RRN_RE = re.compile(r"\b\d{6}\s*-\s*\d{7}\b")
_PHONE_RE = re.compile(r"\b01[016789]\s*[-.)]?\s*\d{3,4}\s*[-.]?\s*\d{4}\b")
_TEAM_RE = re.compile(r"\[[^\]]*(?:팀|지구대|파출소|경찰서)[^\]]*\]")
_RANK_NAME_RE = re.compile(r"\b(경정|경감|경위|경사|경장|순경)\s*[가-힣]{2,4}\b")
_ROLE_NAME_RE = re.compile(
    r"(대\s*상\s*자|신\s*고\s*자|관\s*련\s*자|피\s*혐\s*의\s*자|피\s*해\s*자|"
    r"피의자|피해자|신고자|대상자|관련자)\s*[:：]\s*[가-힣]\s*○\s*○"
)
_ROLE_PLAIN_NAME_RE = re.compile(
    r"(대\s*상\s*자|신\s*고\s*자|관\s*련\s*자|피\s*혐\s*의\s*자|피\s*해\s*자|"
    r"피의자|피해자|신고자|대상자|관련자)\s*[:：]\s*[가-힣]{2,4}"
)
_ADDRESS_RE = re.compile(
    r"((?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남|제주)"
    r"(?:특별시|광역시|특별자치시|특별자치도|도)?\s+"
    r"[가-힣0-9]+(?:시|군|구)\s+"
    r"[가-힣0-9]+(?:로|길|대로))(?:\s*,?\s*[0-9○가-힣\-(). ]*(?:호|층|동|빌라|아파트|주거지|건물|공장))?"
)
_DATE_PREFIX_RE = re.compile(r"^\s*[`'‘’]?\d{2,4}[.년]\s*\d{1,2}[.월]\s*\d{0,2}")
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*경?\b")
_SECTION_HEADING_RE = re.compile(r"^[□■]\s*(?P<label>[^:：]+?)(?:\s*[:：].*)?$")
_BULLET_RE = re.compile(r"^[◦○·•\-]\s*")
_STYLE_JUNK_RE = re.compile(
    r"(HY울릉도|HY헤드라인|중고딕|휴먼명조|문체부|글자\s*크기|글자체|변경금지|"
    r"장평|자간|줄\s*간격|간략히\s*\(|예시\)|\{\{[^}]+\}\})"
)
_DONG_ADDRESS_RE = re.compile(r"\b(부산\s*)?([가-힣0-9]+구)\s+[가-힣0-9]+동\b")
_NOTE_LABEL_ALIASES = {
    "현장상황": "현장상황",
    "현장사항": "현장상황",
    "진술내용": "진술내용",
    "잘한 점": "잘한 점",
    "잘한점": "잘한 점",
    "조치근거": "조치근거",
    "참고사항": "조치근거",
    "署상황실": "조치근거",
    "상황실": "조치근거",
    "기타": "기타",
}


@dataclass(frozen=True)
class RegionPoliceReferenceSample:
    """Prompt-ready sanitized reference sample."""

    sample_id: str
    archetype: str
    title: str
    summary: str
    incident_overview: str
    timeline_style: list[str]
    note_labels: list[str]
    note_boxes: list[dict[str, str]]
    good_points: list[str]
    keywords: list[str]
    structure_path: str = ""


def extract_hwpx_paragraphs(path: Path) -> list[str]:
    """Extract visible paragraph text from a ZIP-based HWPX package."""

    paragraphs: list[str] = []
    with zipfile.ZipFile(path) as archive:
        section_names = sorted(
            name
            for name in archive.namelist()
            if name.startswith("Contents/section") and name.endswith(".xml")
        )
        for section_name in section_names:
            root = ElementTree.fromstring(archive.read(section_name))
            for paragraph in root.iter():
                if not _local_name(paragraph.tag) == "p":
                    continue
                texts = [
                    child.text or ""
                    for child in paragraph.iter()
                    if _local_name(child.tag) == "t" and child.text
                ]
                text = normalize_text("".join(texts))
                if text and not _STYLE_JUNK_RE.search(text):
                    paragraphs.append(text)
    return _dedupe_preserving_order(paragraphs)


def build_region_police_structure(path: Path) -> dict[str, Any]:
    """Build one sanitized structure payload from a raw regional-police HWPX."""

    raw_bytes = path.read_bytes()
    paragraphs = extract_hwpx_paragraphs(path)
    sanitized_paragraphs = [mask_region_police_reference_text(text) for text in paragraphs]
    sections = segment_region_police_sections(sanitized_paragraphs)
    full_text = "\n".join(sanitized_paragraphs)
    sample_id = "region-police-" + hashlib.sha256(raw_bytes).hexdigest()[:12]
    title = infer_title(sanitized_paragraphs)
    summary = infer_summary(sanitized_paragraphs, title)
    timeline = extract_timeline_items(sections.get("시간대별 조치사항", []))
    note_boxes = extract_note_boxes_from_sections(sections)
    note_labels = sorted(
        {
            note["label"]
            for item in timeline
            for note in item.get("notes", [])
        }
        | {note["label"] for note in note_boxes}
    )
    good_points = [note["text"] for note in note_boxes if note["label"] == "잘한 점"]
    incident_overview = first_nonempty(sections.get("사건 개요", []))
    if not incident_overview:
        incident_overview = first_nonempty(sections.get("추진 배경", []))
    archetype = infer_archetype(title + "\n" + summary + "\n" + incident_overview)
    keywords = infer_keywords(title + "\n" + summary + "\n" + full_text)
    structure_flow = [label for label, values in sections.items() if values]
    return {
        "schema_version": "region-police-reference-sample/v1",
        "sample_id": sample_id,
        "archetype": archetype,
        "title": title,
        "summary": summary,
        "incident_overview": clip_text(incident_overview, 360),
        "structure_flow": structure_flow,
        "sections": sections,
        "timeline_items": timeline,
        "timeline_style": [clip_text(item["action"], 180) for item in timeline[:4]],
        "note_labels": note_labels,
        "note_boxes": note_boxes,
        "good_points": good_points,
        "keywords": keywords,
        "reference_excerpt": clip_text("\n".join(sanitized_paragraphs[:12]), 900),
        "privacy": {
            "source_filename_stored": False,
            "source_fingerprint": hashlib.sha256(raw_bytes).hexdigest(),
            "masking_rules": [
                "resident_registration_number",
                "phone_number",
                "police_rank_name",
                "role_person_name",
                "team_bracket",
                "address_after_road_name",
            ],
        },
        "review_status": "auto_masked_needs_human_spotcheck",
    }


def segment_region_police_sections(paragraphs: list[str]) -> dict[str, list[str]]:
    """Split extracted paragraphs into report-shaped sections."""

    sections: dict[str, list[str]] = {}
    current = "머리말"
    for paragraph in paragraphs:
        heading = normalize_heading(paragraph)
        inline_value = ""
        if heading:
            current = heading
            inline_value = _inline_heading_value(paragraph)
            sections.setdefault(current, [])
            if inline_value:
                sections[current].append(inline_value)
            continue
        sections.setdefault(current, []).append(paragraph)
    return {label: _dedupe_preserving_order(values) for label, values in sections.items()}


def extract_timeline_items(paragraphs: list[str]) -> list[dict[str, Any]]:
    """Extract timeline bullets and note boxes from a timeline section."""

    items: list[dict[str, Any]] = []
    for paragraph in paragraphs:
        note = _extract_note_box(paragraph)
        if note and items:
            if note not in items[-1]["notes"]:
                items[-1]["notes"].append(note)
            continue
        if _looks_like_timeline_action(paragraph):
            time_text = _extract_time(paragraph)
            action = _BULLET_RE.sub("", paragraph).strip()
            items.append({"time": time_text, "action": action, "notes": []})
    return items


def extract_note_boxes_from_sections(sections: dict[str, list[str]]) -> list[dict[str, str]]:
    """Collect all boxed-note style paragraphs, including good-point boxes."""

    note_boxes: list[dict[str, str]] = []
    for paragraphs in sections.values():
        for paragraph in paragraphs:
            note = _extract_note_box(paragraph)
            if note and note not in note_boxes:
                note_boxes.append(note)
    return note_boxes


def load_region_police_reference_samples(
    query_text: str,
    *,
    max_samples: int = 3,
    catalog_path: Path = STRUCTURE_CATALOG_PATH,
) -> list[RegionPoliceReferenceSample]:
    """Load the most useful sanitized examples for a generation query."""

    if max_samples <= 0 or not catalog_path.exists():
        return []
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = catalog.get("items")
    if not isinstance(items, list):
        return []
    query_keywords = set(infer_keywords(query_text))
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for index, item in enumerate(items):
        keywords = set(str(keyword) for keyword in item.get("keywords") or [])
        score = len(query_keywords & keywords)
        if item.get("archetype") == infer_archetype(query_text):
            score += 3
        ranked.append((score, -index, item))
    ranked.sort(reverse=True)
    return [
        RegionPoliceReferenceSample(
            sample_id=str(item.get("sample_id") or ""),
            archetype=str(item.get("archetype") or "incident_response"),
            title=str(item.get("title") or ""),
            summary=str(item.get("summary") or ""),
            incident_overview=str(item.get("incident_overview") or ""),
            timeline_style=[str(value) for value in item.get("timeline_style") or []],
            note_labels=[str(value) for value in item.get("note_labels") or []],
            note_boxes=[
                {"label": str(note.get("label") or ""), "text": str(note.get("text") or "")}
                for note in item.get("note_boxes") or []
                if isinstance(note, dict)
            ],
            good_points=[str(value) for value in item.get("good_points") or []],
            keywords=[str(value) for value in item.get("keywords") or []],
            structure_path=str(item.get("structure_path") or ""),
        )
        for _, _, item in ranked[:max_samples]
    ]


def format_region_police_reference_samples(
    samples: list[RegionPoliceReferenceSample],
) -> str:
    """Format sanitized samples compactly for an LLM prompt."""

    if not samples:
        return "(사용 가능한 익명화 참고 사례 없음)"
    blocks: list[str] = []
    for sample in samples:
        timeline_lines = "\n".join(f"- {text}" for text in sample.timeline_style[:4]) or "- (없음)"
        note_labels = ", ".join(sample.note_labels) if sample.note_labels else "없음"
        note_box_lines = _format_note_box_lines(sample.note_boxes)
        good_point_lines = (
            "\n".join(f"- {text}" for text in sample.good_points[:2])
            if sample.good_points
            else "- (없음)"
        )
        blocks.append(
            "\n".join(
                [
                    f"sample_id: {sample.sample_id}",
                    f"유형: {sample.archetype}",
                    f"제목 문체: {sample.title}",
                    f"요약 문체: {sample.summary}",
                    f"사건개요 문체: {sample.incident_overview or '(없음)'}",
                    "시간대별 조치사항 문체:",
                    timeline_lines,
                    f"사용된 박스 라벨: {note_labels}",
                    "박스 문체 예시:",
                    note_box_lines,
                    "잘한 점 박스 예시:",
                    good_point_lines,
                ]
            )
        )
    return "\n\n".join(blocks)


def region_police_box_policy_text(*, include_good_point: bool) -> str:
    """Policy text that controls when and where note boxes should be used."""

    good_point_rule = (
        "잘한 점: 사용자가 명시적으로 요청한 경우에만 마지막 주요 조치 아래 최대 1개 사용한다."
        if include_good_point
        else "잘한 점: 사용자가 명시적으로 요청하지 않았으므로 생성하지 않는다."
    )
    return "\n".join(
        [
            "박스는 시간대별 조치사항 bullet을 길게 만들면 흐름이 깨지는 보충 정보를 담는 용도다.",
            "본문 bullet은 조치 행위 중심으로 짧게 쓰고, 박스에는 판단 근거·현장 상태·진술 확인 내용을 분리한다.",
            "지역경찰 원페이지에는 현장상황 또는 잘한 점 박스를 최소 1개 포함한다.",
            "현장상황: 현장에서 확인한 객관 상황, 위험성, 피해자 상태, 주변 정황, 증거 상태를 쓸 때 사용한다.",
            "진술내용: 분리 진술, 신고자·피해자·피혐의자 진술, 시인/부인, 추가 범행 여부 확인을 쓸 때 사용한다.",
            "조치근거: 재신고, 이전 신고 이력, 임시조치, 위험성 판단, 코드 지령, 체포·인계 판단 근거를 쓸 때 사용한다.",
            good_point_rule,
            "잘한 점을 생성하지 않는 경우에는 가장 핵심적인 현장상황 박스 1개로 최소 박스 요건을 만족한다.",
            "신고 접수 bullet 아래에는 조치근거 또는 신고 당시 현장상황만 붙인다.",
            "현장 도착·분리 bullet 아래에는 현장상황을 우선 붙인다.",
            "진술 청취 bullet 아래에는 진술내용을 붙인다.",
            "체포·임의동행·응급입원·귀가·인계 bullet 아래에는 조치근거를 붙일 수 있고, 잘한 점은 opt-in일 때만 붙인다.",
            "박스는 관련된 bullet 바로 아래에 붙이고, 각 bullet 아래에는 가장 적절한 박스 1개만 사용한다.",
            "각 박스 안에는 하나의 라벨과 가장 핵심적인 보충 문장 1개만 넣는다.",
            "하나의 bullet에 현장상황·진술내용·조치근거 후보가 동시에 있으면 그 bullet의 핵심 목적에 가장 가까운 라벨 1개만 고른다.",
            "박스 전체는 원페이지 기준 1~3개를 권장하며, 입력 또는 메모에 근거가 있을 때만 만든다.",
        ]
    )


def mask_region_police_reference_text(text: str) -> str:
    """Mask personal data before saving or prompting with reference text."""

    masked = normalize_text(text)
    masked = _RRN_RE.sub("○○○○○○-○○○○○○○", masked)
    masked = _PHONE_RE.sub("010-○○○○-○○○○", masked)
    masked = _TEAM_RE.sub("[○○팀]", masked)
    masked = _RANK_NAME_RE.sub(lambda match: f"{match.group(1)} ○○○", masked)
    masked = _ADDRESS_RE.sub(lambda match: match.group(1), masked)
    masked = _DONG_ADDRESS_RE.sub(lambda match: f"{match.group(1) or ''}{match.group(2)} ○○동", masked)
    masked = _ROLE_NAME_RE.sub(
        lambda match: f"{match.group(1).replace(' ', '')} : ○○○",
        masked,
    )
    masked = _ROLE_PLAIN_NAME_RE.sub(
        lambda match: f"{match.group(1).replace(' ', '')} : ○○○",
        masked,
    )
    masked = re.sub(r"\b[가-힣]\s*○\s*○\b", "○○○", masked)
    masked = re.sub(r"(담당자\s*[:：].*)", _mask_officer_line, masked)
    return normalize_text(masked)


def normalize_text(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def normalize_heading(paragraph: str) -> str:
    match = _SECTION_HEADING_RE.match(paragraph.strip())
    if not match:
        return ""
    label = normalize_text(match.group("label")).strip(" :：")
    label = re.sub(r"\s+", " ", label)
    if "관련자" in label:
        return "관련자 인적사항"
    if "시간대별" in label:
        return "시간대별 조치사항"
    if "사건" in label and "개요" in label:
        return "사건 개요"
    if "일시" in label or "장소" in label:
        return "일시 장소"
    if "추진" in label and "배경" in label:
        return "추진 배경"
    if "조치" in label and "내용" in label:
        return "조치 내용"
    if "현장" in label and "사진" in label:
        return "현장 사진"
    if "담당자" in label:
        return "담당자"
    return label


def infer_title(paragraphs: list[str]) -> str:
    for paragraph in paragraphs:
        candidate = paragraph.strip("□■○◦- ")
        if "{{" in candidate or "}}" in candidate:
            continue
        if re.match(r"^(제목|발생\s*일시|일시|관련자|대상자|피\s*의\s*자|피\s*해\s*자)\b", candidate):
            continue
        if _DATE_PREFIX_RE.match(candidate):
            continue
        if any(
            token in candidate
            for token in ["범죄예방대응과", "범죄예방계", "지구대", "파출소", "경찰서"]
        ):
            continue
        if 8 <= len(candidate) <= 90:
            return clip_text(candidate, 90)
    return "지역경찰 원페이지 참고 사례"


def infer_summary(paragraphs: list[str], title: str) -> str:
    found_title = False
    for paragraph in paragraphs:
        if paragraph == title:
            found_title = True
            continue
        if found_title and _is_summary_candidate(paragraph, title):
            return clip_text(paragraph, 180)
    for paragraph in paragraphs:
        if _is_summary_candidate(paragraph, title):
            return clip_text(paragraph, 180)
    return ""


def infer_archetype(text: str) -> str:
    if re.search(r"가정폭력|감금|임시조치|재발우려|가피\s*분리|피해자\s*분리", text):
        return "domestic_violence_response"
    if re.search(r"응급입원|정신|자해|타해|병원\s*(?:인계|후송)|병원에\s*인계", text):
        return "mental_health_response"
    if re.search(r"실종|자폐|구조|보호자\s*인계|신속\s*발견", text):
        return "rescue_protection"
    if re.search(r"화재|대피|소방", text):
        return "fire_safety_response"
    if re.search(r"음주|운행정지|차량|교통", text):
        return "traffic_enforcement"
    if re.search(r"검거|체포|피혐의자|피의자|현행범|절도|폭행|협박|사기", text):
        return "criminal_apprehension"
    if re.search(r"순찰|예방|시설|점검|비행|통제|안전조치", text):
        return "prevention_activity"
    return "incident_response"


def infer_keywords(text: str, *, limit: int = 12) -> list[str]:
    candidates = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
    stopwords = {
        "지역경찰",
        "원페이지",
        "시간대별",
        "조치사항",
        "현장상황",
        "관련자",
        "대상자",
        "피해자",
        "피혐의자",
        "신고자",
        "○○○",
    }
    keywords: list[str] = []
    for candidate in candidates:
        if candidate in stopwords or candidate.isdigit():
            continue
        if candidate not in keywords:
            keywords.append(candidate)
        if len(keywords) >= limit:
            break
    return keywords


def first_nonempty(values: list[str]) -> str:
    for value in values:
        if value.strip():
            return value.strip()
    return ""


def clip_text(value: str, limit: int) -> str:
    text = normalize_text(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _dedupe_preserving_order(values: list[str]) -> list[str]:
    deduped: list[str] = []
    previous = ""
    for value in values:
        normalized = normalize_text(value)
        if not normalized or normalized == previous:
            continue
        deduped.append(normalized)
        previous = normalized
    return deduped


def _inline_heading_value(paragraph: str) -> str:
    if ":" in paragraph:
        return paragraph.split(":", 1)[1].strip()
    if "：" in paragraph:
        return paragraph.split("：", 1)[1].strip()
    return ""


def _extract_note_box(paragraph: str) -> dict[str, str] | None:
    labels = "|".join(re.escape(label) for label in sorted(_NOTE_LABEL_ALIASES, key=len, reverse=True))
    matches = list(re.finditer(rf"\(({labels})\)\s*(.+)$", paragraph))
    if matches:
        match = matches[-1]
        label = _NOTE_LABEL_ALIASES.get(match.group(1), match.group(1))
        text = _clean_note_text(match.group(2))
        if text:
            return {"label": label, "text": text}
        return None
    compact_match = re.search(r"(잘한\s*점)\s*(?P<text>.+)$", paragraph)
    if compact_match:
        text = _clean_note_text(compact_match.group("text"))
        if text:
            return {"label": "잘한 점", "text": text}
        return None
    return None


def _format_note_box_lines(note_boxes: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for note in note_boxes:
        label = note.get("label", "").strip()
        text = note.get("text", "").strip()
        if not label or not text:
            continue
        if label == "잘한 점":
            continue
        lines.append(f"- ({label}) {text}")
        if len(lines) >= 4:
            break
    return "\n".join(lines) if lines else "- (없음)"


def _looks_like_timeline_action(paragraph: str) -> bool:
    return bool(_BULLET_RE.match(paragraph) and _TIME_RE.search(paragraph))


def _extract_time(paragraph: str) -> str:
    match = _TIME_RE.search(paragraph)
    if not match:
        return ""
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def _clean_note_text(text: str) -> str:
    cleaned = re.sub(r"^(상세\s*기재|부각|내용)\s*", "", text.strip())
    cleaned = re.sub(
        r"^(맑은\s*고딕|맑은고딕|HY울릉도|HY헤드라인)\s*\d*p?(?:,\s*진하게X)?",
        "",
        cleaned,
    )
    cleaned = re.sub(r"^\d+p[, ]*", "", cleaned)
    cleaned = re.sub(r"^[,.\s]+", "", cleaned)
    cleaned = re.sub(r"^(상세\s*기재|부각|내용)\s*", "", cleaned)
    cleaned = normalize_text(cleaned)
    if cleaned in {"맑은고딕", "맑은 고딕", "은 맑은고딕"}:
        return ""
    return cleaned


def _is_summary_candidate(paragraph: str, title: str) -> bool:
    if paragraph == title or paragraph.startswith("□"):
        return False
    if _BULLET_RE.match(paragraph):
        return False
    if re.match(r"^(제목|발생\s*일시|일시|관련자|대상자|피\s*의\s*자|피\s*해\s*자)\b", paragraph):
        return False
    if "{{" in paragraph or "}}" in paragraph:
        return False
    if any(token in paragraph for token in ["범죄예방대응과", "범죄예방계", "담당자"]):
        return False
    return 12 <= len(paragraph) <= 180


def _mask_officer_line(match: re.Match[str]) -> str:
    return "담당자 : ○○지구대 ○팀(경위 ○○○ 등)"
