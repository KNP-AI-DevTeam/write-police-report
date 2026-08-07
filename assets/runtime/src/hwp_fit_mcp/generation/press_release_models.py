"""Structured contracts for press-release draft generation."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PressReleaseCategoryMajor = Literal["행사", "수사", "정책", "홍보"]
PressReleaseGenerationMode = Literal["baseline", "dynamic"]
PressReleaseGroundingMode = Literal["legacy_full_reference", "grounded_block_context"]
PressReleaseRequirementSeverity = Literal["required", "recommended"]
PressReleaseEvidenceStatus = Literal["satisfied", "missing", "weak"]
PressReleaseEvidenceAuditStatus = Literal["completed", "failed", "skipped"]
PressReleasePublicationAuditStatus = Literal["completed", "failed", "skipped"]
PressReleasePublicationRiskLevel = Literal["high", "medium", "low"]
PressReleasePublicationFindingStatus = Literal["risk", "needs_review", "clear"]


class PressReleaseSourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = ""
    text: str = ""
    is_primary: bool = False
    source_kind: Literal["manual", "file_hwpx", "file_pdf"] = "manual"
    file_name: str | None = None


class PressReleaseDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_title: str = ""
    source_text: str = ""
    sources: list[PressReleaseSourceInput] = Field(default_factory=list)
    user_prompt: str = ""
    agency_name: str = "경찰청"
    category_major_hint: PressReleaseCategoryMajor | None = None
    generation_mode: PressReleaseGenerationMode = "dynamic"
    reference_limit: int = Field(default=2, ge=1, le=4)
    style_flow_prompt: str = ""
    reference_date: str = ""


class PressReleaseClassification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_major: PressReleaseCategoryMajor


class PressReleaseClassificationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: PressReleaseClassification
    warnings: list[str] = Field(default_factory=list)


class PressReleaseReferenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = ""
    title: str = ""
    category: PressReleaseCategoryMajor | None = None
    sub_category: str = ""
    reference_excerpt: str = ""
    structure_flow: list[str] = Field(default_factory=list)
    style_rules: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    risk_flags: list[str] = Field(default_factory=list)
    quality_score: int = 0
    review_status: str = ""
    structure_path: str = ""
    detail_url: str = ""
    posted_at: str = ""
    original_available: bool = False


class PressReleaseStructureBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = ""
    summary_role: str = ""
    text: str = ""
    char_count: int = 0


class PressReleaseStructureSample(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sample_id: str = ""
    category: PressReleaseCategoryMajor | None = None
    sub_category: str = ""
    title: str = ""
    detail_url: str = ""
    cleaned_text: str = ""
    block_structure: list[PressReleaseStructureBlock] = Field(default_factory=list)
    structure_flow: list[str] = Field(default_factory=list)
    style_rules: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    reference_excerpt: str = ""
    risk_flags: list[str] = Field(default_factory=list)
    quality_score: int = 0
    review_status: str = ""
    posted_at: str = ""


class PressReleaseDynamicTableSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table_id: str
    rows: list[list[str]] = Field(default_factory=list)
    header_row_count: int = 1
    header_col_count: int = 0
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    treat_as_char: bool = True

    @model_validator(mode="after")
    def _validate_rows(self) -> PressReleaseDynamicTableSpec:
        if not self.table_id.strip():
            raise ValueError("table_id must not be empty.")
        if not self.rows:
            raise ValueError("rows must contain at least one row.")
        first_row_width = len(self.rows[0])
        if first_row_width <= 0:
            raise ValueError("rows must contain at least one column.")
        for row_index, row in enumerate(self.rows):
            if len(row) != first_row_width:
                raise ValueError(
                    "rows must be rectangular; "
                    f"row 0 has {first_row_width} column(s) but row {row_index} has {len(row)}."
                )
        if self.header_row_count < 0 or self.header_row_count > len(self.rows):
            raise ValueError("header_row_count must be within the row count.")
        if self.header_col_count < 0 or self.header_col_count > first_row_width:
            raise ValueError("header_col_count must be within the column count.")
        return self


class PressReleaseGroundingCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_index: int = Field(ge=1)
    used_for: str = ""

    @model_validator(mode="after")
    def _validate_citation(self) -> PressReleaseGroundingCitation:
        self.used_for = self.used_for.strip()
        if not self.used_for:
            raise ValueError("used_for must not be empty.")
        return self


class PressReleaseDynamicBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["hook", "lead", "body", "plan", "statement", "closing"]
    text: str
    tables: list[PressReleaseDynamicTableSpec] = Field(default_factory=list)
    citations: list[PressReleaseGroundingCitation] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)


class PressReleaseDynamicDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    subtitle: str = ""
    blocks: list[PressReleaseDynamicBlock]


class PressReleaseStructureRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_major: PressReleaseCategoryMajor
    section_label: str
    requirement_id: str
    severity: PressReleaseRequirementSeverity
    description: str


class PressReleasePublicationRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    category_major: PressReleaseCategoryMajor | Literal["all"] = "all"
    domain: str
    severity: PressReleasePublicationRiskLevel
    description: str
    review_guidance: str = ""
    risk_indicators: list[str] = Field(default_factory=list)
    source_reference: str = ""


class PressReleaseEvidenceFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    section_label: str
    requirement_id: str
    severity: PressReleaseRequirementSeverity
    status: PressReleaseEvidenceStatus
    requirement: str
    evidence_summary: str = ""
    user_prompt: str = ""


class PressReleaseEvidenceCompactFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_id: str
    status: PressReleaseEvidenceStatus
    evidence_summary: str = ""
    user_prompt: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize_missing_status(cls, value):
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        evidence_summary = str(normalized.get("evidence_summary") or "").strip()
        for key in ("section_label", "severity", "requirement"):
            normalized.pop(key, None)
        for key in ("finding", "evidence", "evidence_excerpt", "summary"):
            alias_value = normalized.pop(key, None)
            if not evidence_summary and str(alias_value or "").strip():
                evidence_summary = str(alias_value).strip()
        if evidence_summary:
            normalized["evidence_summary"] = evidence_summary
        if "status" not in normalized and "finding_status" in normalized:
            normalized["status"] = normalized.pop("finding_status")
        if str(normalized.get("status") or "").strip():
            return normalized
        return {**normalized, "status": "weak"}


class PressReleasePublicationFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    domain: str
    risk_level: PressReleasePublicationRiskLevel
    status: PressReleasePublicationFindingStatus
    summary: str
    evidence_excerpt: str = ""
    recommendation: str = ""
    json_path: str = ""


class PressReleasePublicationCompactFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    status: PressReleasePublicationFindingStatus
    summary: str
    evidence_excerpt: str = ""
    recommendation: str = ""

    @model_validator(mode="before")
    @classmethod
    def default_missing_status_to_review(cls, value):
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        if not str(normalized.get("status") or "").strip():
            normalized["status"] = "needs_review"
        return normalized


class PressReleaseEvidenceAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PressReleaseEvidenceAuditStatus
    findings: list[PressReleaseEvidenceFinding] = Field(default_factory=list)
    summary: str = ""
    error_message: str = ""


class PressReleaseEvidenceCompactAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PressReleaseEvidenceAuditStatus
    findings: list[PressReleaseEvidenceCompactFinding] = Field(default_factory=list, max_length=4)
    summary: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize_review_result_wrapper(cls, value):
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        summary_aliases = [
            normalized.pop("evidence_summary", None),
            normalized.pop("error_message", None),
        ]
        if not str(normalized.get("summary") or "").strip():
            for alias_value in summary_aliases:
                if str(alias_value or "").strip():
                    normalized["summary"] = str(alias_value).strip()
                    break
        if "findings" not in normalized:
            for key in ("review_result", "result", "items", "compact_findings"):
                wrapped_findings = normalized.pop(key, None)
                if isinstance(wrapped_findings, list):
                    normalized = {
                        "status": normalized.get("status") or "completed",
                        "findings": wrapped_findings,
                        "summary": str(normalized.get("summary") or ""),
                    }
                    break
        else:
            for key in ("review_result", "result", "items", "compact_findings"):
                normalized.pop(key, None)
        findings = normalized.get("findings")
        if not isinstance(findings, list):
            return value
        if findings or normalized.get("status") not in {"completed", "failed", "skipped"}:
            normalized["status"] = "completed"
        return normalized


class PressReleasePublicationAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PressReleasePublicationAuditStatus
    findings: list[PressReleasePublicationFinding] = Field(default_factory=list)
    summary: str = ""
    error_message: str = ""


class PressReleasePublicationCompactAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PressReleasePublicationAuditStatus
    findings: list[PressReleasePublicationCompactFinding] = Field(default_factory=list, max_length=6)
    summary: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize_review_result_wrapper(cls, value):
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        if "findings" not in normalized:
            for key in ("review_result", "compact_finding", "compact_findings"):
                wrapped_findings = normalized.get(key)
                if isinstance(wrapped_findings, list):
                    normalized = {
                        "status": normalized.get("status") or "completed",
                        "findings": wrapped_findings,
                        "summary": str(normalized.get("summary") or ""),
                    }
                    break
        findings = normalized.get("findings")
        if not isinstance(findings, list):
            return value
        if findings or normalized.get("status") not in {"completed", "failed", "skipped"}:
            normalized["status"] = "completed"
        return normalized


class PressReleaseTitleCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    rationale: str = ""


class PressReleaseTitleRecommendation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[PressReleaseTitleCandidate] = Field(default_factory=list)
    summary: str = ""


class OfficialQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker_label: str = ""
    quote: str = ""


class PressReleaseDocumentBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = ""
    subtitle: str = ""
    lead: str = ""
    institutional_statement: str = ""
    official_quote: OfficialQuote | None = None
    caution_notes: list[str] = Field(default_factory=list)


class EventPressReleaseDocument(PressReleaseDocumentBase):
    category_major: Literal["행사"] = "행사"
    background_or_significance_paragraph: str = ""
    key_points_paragraph: str = ""
    follow_up_plan_paragraph: str = ""


class InvestigationPressReleaseDocument(PressReleaseDocumentBase):
    category_major: Literal["수사"] = "수사"
    case_overview: str = ""
    major_points_paragraph: str = ""
    follow_up_actions_paragraph: str = ""


class PolicyPressReleaseDocument(PressReleaseDocumentBase):
    category_major: Literal["정책"] = "정책"
    policy_overview: str = ""
    key_changes_paragraph: str = ""
    citizen_or_field_impact: str = ""
    implementation_plan_paragraph: str = ""


class PromotionPressReleaseDocument(PressReleaseDocumentBase):
    category_major: Literal["홍보"] = "홍보"
    performance_overview: str = ""
    highlights_paragraph: str = ""
    public_value: str = ""
    next_steps_paragraph: str = ""


PressReleaseDocument = Annotated[
    EventPressReleaseDocument
    | InvestigationPressReleaseDocument
    | PolicyPressReleaseDocument
    | PromotionPressReleaseDocument,
    Field(discriminator="category_major"),
]


class GeneratedPressReleaseDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    classification: PressReleaseClassification
    document: PressReleaseDocument
    generation_mode: PressReleaseGenerationMode = "baseline"
    table_generation_requested: bool = False
    reference_items: list[PressReleaseReferenceItem] = Field(default_factory=list)
    dynamic_document: PressReleaseDynamicDraft | None = None
    warnings: list[str] = Field(default_factory=list)
    category_scores: dict[str, float] = Field(default_factory=dict)
    category_counts: dict[str, int] = Field(default_factory=dict)
    ranker_model: str = ""
    ranker_algorithm: str = ""
    category_prior: PressReleaseCategoryMajor | None = None
    category_conflict: bool = False
    grounding_mode: PressReleaseGroundingMode = "legacy_full_reference"
    grounding_metadata: dict[str, object] = Field(default_factory=dict)
    evidence_audit: PressReleaseEvidenceAudit = Field(
        default_factory=lambda: PressReleaseEvidenceAudit(
            status="skipped",
            summary="AI 검증은 실행되지 않았어요.",
        )
    )
