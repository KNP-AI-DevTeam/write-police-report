"""Structured draft contract for Busan regional-police one-page reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hwp_fit_mcp.templates.identity import REGIONAL_POLICE_BUSAN_TEMPLATE_ID


class RegionPoliceValidationError(ValueError):
    """Raised when a regional-police draft cannot be converted safely."""


class _RegionPoliceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegionPolicePerson(_RegionPoliceModel):
    """One related person line for the report."""

    role: str = "대상자"
    name: str = ""
    details: str = ""

    @model_validator(mode="after")
    def _normalize(self) -> RegionPolicePerson:
        self.role = self.role.strip() or "대상자"
        self.name = self.name.strip()
        self.details = self.details.strip()
        if not (self.name or self.details):
            raise ValueError("person must include name or details.")
        return self

    def display_text(self) -> str:
        body = self.name
        if self.details:
            body = f"{body} ({self.details})" if body else self.details
        return f"{self.role} : {body}".strip()


class RegionPoliceNoteBox(_RegionPoliceModel):
    """Small boxed note under a timeline item."""

    label: Literal["현장상황", "진술내용", "잘한 점", "조치근거", "기타"] = "현장상황"
    text: str

    @field_validator("text")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("note text must not be empty.")
        return normalized


class RegionPoliceTimelineItem(_RegionPoliceModel):
    """One timeline action item."""

    time: str
    action: str
    notes: list[RegionPoliceNoteBox] = Field(default_factory=list)

    @field_validator("time", "action")
    @classmethod
    def _normalize_required_text(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("timeline time/action must not be empty.")
        return normalized


class RegionPolicePhoto(_RegionPoliceModel):
    """Optional local photo payload."""

    path: str
    caption: str = ""

    @model_validator(mode="after")
    def _validate_path(self) -> RegionPolicePhoto:
        resolved = Path(self.path).expanduser().resolve()
        if resolved.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            raise ValueError("photo path must point to a PNG or JPEG file.")
        if not resolved.exists():
            raise ValueError(f"photo path does not exist: {resolved}")
        self.path = str(resolved)
        self.caption = " ".join(self.caption.split())
        return self


class RegionPoliceReportDraft(_RegionPoliceModel):
    """JSON-first draft for the regional-police one-page report template."""

    template_id: Literal["regional-police-busan", "지역경찰_부산청", "지역경찰(부산청)"] = (
        REGIONAL_POLICE_BUSAN_TEMPLATE_ID
    )
    기준일자: str
    제목: str
    지파명: str
    팀번호: str = ""
    요약: str
    일시_장소: str
    사건개요: str
    지파명_full: str
    주공: str
    부공: str = ""
    대상자목록: list[RegionPolicePerson] = Field(default_factory=list)
    시간대별조치사항목록: list[RegionPoliceTimelineItem]
    현장사진: list[RegionPolicePhoto] = Field(default_factory=list, max_length=2)

    @field_validator(
        "기준일자",
        "제목",
        "지파명",
        "요약",
        "일시_장소",
        "사건개요",
        "지파명_full",
        "주공",
        "부공",
        "팀번호",
    )
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        return " ".join(value.split())

    @model_validator(mode="after")
    def _validate_shape(self) -> RegionPoliceReportDraft:
        required_keys = [
            "기준일자",
            "제목",
            "지파명",
            "요약",
            "일시_장소",
            "사건개요",
            "지파명_full",
            "주공",
        ]
        for key in required_keys:
            if not getattr(self, key):
                raise ValueError(f"{key} must not be empty.")
        if not self.시간대별조치사항목록:
            raise ValueError("시간대별조치사항목록 must contain at least one item.")
        return self


def region_police_draft_to_payload(
    draft: RegionPoliceReportDraft | dict[str, Any],
) -> dict[str, Any]:
    """Lower a regional-police draft into the current HWPX template payload shape."""

    resolved = (
        draft
        if isinstance(draft, RegionPoliceReportDraft)
        else RegionPoliceReportDraft.model_validate(draft)
    )
    team_number = resolved.팀번호
    payload: dict[str, Any] = {
        "기준일자": resolved.기준일자,
        "제목": resolved.제목,
        "지파명": resolved.지파명,
        "팀번호": team_number,
        # Current extracted catalog scopes the title-side team number because it is not @shared.
        "section_000_paragraph_0002_table_002_r00c00_paragraph_0000__팀번호": team_number,
        "요약": resolved.요약,
        "일시_장소": resolved.일시_장소,
        "일시 및 장소": resolved.일시_장소,
        "사건개요": resolved.사건개요,
        "지파명_full": resolved.지파명_full,
        "주공": resolved.주공,
        "부공": resolved.부공,
        "대상자목록": [
            {"대상자_정보": person.display_text()}
            for person in resolved.대상자목록
        ],
        "시간대별조치사항목록": [
            {
                "시간": item.time,
                "조치사항": item.action,
                "부가설명박스": [
                    {"항목명": note.label, "내용": note.text}
                    for note in item.notes
                ],
            }
            for item in resolved.시간대별조치사항목록
        ],
    }
    for index, photo in enumerate(resolved.현장사진[:2], start=1):
        payload[f"현장사진_{index}"] = {"path": photo.path}
        payload[f"현장사진_{index}_설명"] = photo.caption
    return payload
