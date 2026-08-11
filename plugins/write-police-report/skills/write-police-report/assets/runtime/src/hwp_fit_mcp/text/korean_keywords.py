"""Korean noun keyword extraction for local reference assets."""

from __future__ import annotations

import re
from typing import Any

_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9+_.·-]*")
_HANGUL_RE = re.compile(r"[가-힣]")
_LETTER_RE = re.compile(r"[A-Za-z]")
_TRIM_RE = re.compile(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$")

_KIWI: Any | None = None
_KIWI_NOUN_TAGS = {"NNG", "NNP", "NNB", "NR", "NP", "SL", "SN"}
_KIWI_IGNORED_SUFFIX_TAGS = {"XSN"}

_STOPWORDS = {
    "감사",
    "그리고",
    "다시",
    "대한",
    "때문",
    "말씀",
    "모두",
    "오늘",
    "우리",
    "위해",
    "위한",
    "이번",
    "자료",
    "정도",
    "정말",
    "지금",
    "결코",
    "더욱",
    "또한",
    "특히",
    "지난",
    "모든",
    "주신",
    "함께",
    "해당",
    "통해",
    "향해",
    "있도록",
    "나갈",
    "나가기",
    "여러분",
}

_PARTICLE_STRIP_EXCEPTIONS = {
    "개의",
    "민주주의",
    "법치주의",
    "사회주의",
    "자본주의",
    "자유주의",
    "정의",
    "주의",
    "회의",
}

_KOREAN_PARTICLE_SUFFIXES = tuple(
    sorted(
        {
            "으로부터",
            "으로서는",
            "으로써는",
            "에게서는",
            "까지도",
            "께서는",
            "들께서는",
            "들에게서",
            "들로부터",
            "들까지",
            "들에게",
            "들께서",
            "들께",
            "들도",
            "들은",
            "들을",
            "들이",
            "들의",
            "로부터",
            "에게서",
            "에서는",
            "에서도",
            "에게는",
            "으로는",
            "으로서",
            "으로써",
            "만으로",
            "에서",
            "에게",
            "께서",
            "까지",
            "부터",
            "처럼",
            "보다",
            "만큼",
            "밖에",
            "조차",
            "마저",
            "라도",
            "이나",
            "거나",
            "이며",
            "이고",
            "으로",
            "로서",
            "로써",
            "와",
            "과",
            "을",
            "를",
            "은",
            "는",
            "이",
            "가",
            "에",
            "의",
            "로",
        },
        key=len,
        reverse=True,
    )
)

_ONE_SYLLABLE_STEM_PARTICLES = {"을", "를", "은", "는", "에", "와", "과", "로"}
_HONORIFIC_NOUN_SUFFIXES = ("님",)

_KOREAN_PREDICATE_ENDINGS = tuple(
    sorted(
        {
            "하겠습니다",
            "했습니다",
            "합니다",
            "하였습니다",
            "하였다",
            "하고",
            "하는",
            "하며",
            "하여",
            "해야",
            "했다",
            "한다",
            "하게",
            "하던",
            "하신",
            "하실",
            "하길",
            "하면",
            "하고자",
            "되었습니다",
            "됩니다",
            "되겠습니다",
            "되었다",
            "되고",
            "되는",
            "되며",
            "되어",
            "됐다",
            "된다",
            "된",
            "될",
            "입니다",
            "이었다",
            "였다",
            "이며",
            "이고",
            "했다는",
            "한다는",
            "위한",
            "통한",
            "따른",
            "같은",
            "없는",
            "있는",
            "새로운",
            "많은",
            "높은",
            "낮은",
            "좋은",
            "작은",
            "큰",
            "있도록",
            "없도록",
            "나아갈",
            "나갈",
            "나가기",
            "향해",
            "통해",
        },
        key=len,
        reverse=True,
    )
)


def extract_korean_noun_keywords(text: str, *, limit: int = 12) -> list[str]:
    """Extract Kiwi noun keywords without Korean particles or predicate endings."""

    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    for index, token in enumerate(_kiwi_noun_phrase_candidates(text)):
        keyword = normalize_korean_noun_keyword(token)
        if not keyword:
            continue
        counts[keyword] = counts.get(keyword, 0) + 1
        first_seen.setdefault(keyword, index)
    return [
        keyword
        for keyword, _count in sorted(
            counts.items(),
            key=lambda pair: (-pair[1], first_seen[pair[0]], pair[0]),
        )[:limit]
    ]


def _kiwi_noun_phrase_candidates(text: str) -> list[str]:
    kiwi = _get_kiwi()
    if not text.strip():
        return []
    tokens = kiwi.analyze(text, top_n=1)[0][0]
    candidates: list[str] = []
    current_parts: list[str] = []
    previous_end: int | None = None

    def flush_current() -> None:
        if current_parts:
            candidates.append("".join(current_parts))
            current_parts.clear()

    for token in tokens:
        form = str(token.form)
        tag = str(token.tag)
        start = int(token.start)
        end = start + int(token.len)
        has_gap = previous_end is not None and start != previous_end
        if tag in _KIWI_NOUN_TAGS:
            if has_gap:
                flush_current()
            current_parts.append(form)
            previous_end = end
            continue
        if tag in _KIWI_IGNORED_SUFFIX_TAGS and current_parts and not has_gap:
            previous_end = end
            continue
        flush_current()
        previous_end = end
    flush_current()
    return candidates


def _get_kiwi() -> Any:
    global _KIWI
    if _KIWI is None:
        try:
            from kiwipiepy import Kiwi
        except ImportError as exc:  # pragma: no cover - dependency is locked in pyproject.
            raise RuntimeError(
                "말씀자료 키워드 추출에는 korean-nlp extra가 필요해요. "
                "`uv run --extra korean-nlp ...`로 실행해 주세요."
            ) from exc
        _KIWI = Kiwi()
    return _KIWI


def normalize_korean_noun_keyword(value: str) -> str:
    token = _TRIM_RE.sub("", value.strip())
    if not token:
        return ""
    if _HANGUL_RE.search(token):
        return _normalize_hangul_keyword(token)
    return _normalize_non_hangul_keyword(token)


def _normalize_hangul_keyword(token: str) -> str:
    candidate = _strip_predicate_suffixes(token)
    if not candidate:
        return ""
    candidate = _strip_particle_suffixes(candidate)
    candidate = _strip_honorific_noun_suffixes(candidate)
    candidate = _strip_predicate_suffixes(candidate)
    if not candidate:
        return ""
    candidate = _strip_particle_suffixes(candidate)
    candidate = _strip_honorific_noun_suffixes(candidate)
    candidate = _TRIM_RE.sub("", candidate)
    if not _is_valid_hangul_keyword(candidate):
        return ""
    return candidate


def _strip_particle_suffixes(token: str) -> str:
    candidate = token
    changed = True
    while changed:
        changed = False
        for suffix in _KOREAN_PARTICLE_SUFFIXES:
            if not candidate.endswith(suffix):
                continue
            if suffix == "의" and candidate in _PARTICLE_STRIP_EXCEPTIONS:
                continue
            stem = candidate[: -len(suffix)]
            if len(stem) < 2 and suffix in _ONE_SYLLABLE_STEM_PARTICLES:
                return ""
            if len(stem) < 2 or not _HANGUL_RE.search(stem):
                continue
            candidate = stem
            changed = True
            break
    return candidate


def _strip_honorific_noun_suffixes(token: str) -> str:
    for suffix in _HONORIFIC_NOUN_SUFFIXES:
        if not token.endswith(suffix):
            continue
        stem = token[: -len(suffix)]
        if len(stem) >= 2 and _HANGUL_RE.search(stem):
            return stem
    return token


def _strip_predicate_suffixes(token: str) -> str:
    for ending in _KOREAN_PREDICATE_ENDINGS:
        if not token.endswith(ending):
            continue
        stem = token[: -len(ending)]
        if stem.endswith("하") or stem.endswith("되"):
            stem = stem[:-1]
        if len(stem) >= 2 and _HANGUL_RE.search(stem):
            return stem
        return ""
    return token


def _is_valid_hangul_keyword(candidate: str) -> bool:
    if len(candidate) < 2:
        return False
    if candidate in _STOPWORDS:
        return False
    if candidate.endswith("하"):
        return False
    if candidate.endswith(("습니다", "니다", "어요", "세요", "으며", "면서")):
        return False
    return bool(_HANGUL_RE.search(candidate))


def _normalize_non_hangul_keyword(token: str) -> str:
    candidate = token.strip("._-·")
    if not candidate or candidate.lower() in _STOPWORDS:
        return ""
    if candidate.isdigit():
        return ""
    if not _LETTER_RE.search(candidate):
        return ""
    return candidate
