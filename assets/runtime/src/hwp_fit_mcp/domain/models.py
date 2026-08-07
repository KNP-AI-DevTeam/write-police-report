"""Shared Pydantic models used across adapters, jobs, MCP tools, and workers."""

from __future__ import annotations

import sys
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ToolStatus = Literal["ok", "adapter_not_configured", "not_implemented"]
BenchmarkRecordStatus = Literal["ok", "unstable", "failed"]
BenchmarkRunStatus = Literal["running", "completed", "failed"]
BenchmarkCollectionProfile = Literal["full", "v1_compressed"]
ProbeKind = Literal["single", "repeat_series", "pair"]
DEFAULT_HWPUNIT_PER_MM = 7200.0 / 25.4
DEFAULT_CONTAINER_WIDTH_HWPUNIT = int(round(160.0 * DEFAULT_HWPUNIT_PER_MM))


def _mm_to_hwpunit(value_mm: float) -> int:
    return int(round(float(value_mm) * DEFAULT_HWPUNIT_PER_MM))


class StyleProfile(BaseModel):
    """Resolved style values required by the placeholder layout engine."""

    font: str = "맑은 고딕"
    size_pt: float = 11.0
    spacing: int = 0
    ratio: int = 100


class PageLayout(BaseModel):
    """Page-level width inputs normalized to HWP internal units."""

    paper_width_hwpunit: int
    paper_height_hwpunit: int
    landscape: bool = False
    left_margin_hwpunit: int = 0
    right_margin_hwpunit: int = 0
    top_margin_hwpunit: int = 0
    bottom_margin_hwpunit: int = 0
    header_length_hwpunit: int = 0
    footer_length_hwpunit: int = 0
    gutter_length_hwpunit: int = 0
    gutter_type: int = 0
    column_count: int = 1
    column_spacing_hwpunit: int = 0


class ParagraphLayout(BaseModel):
    """Paragraph-level offsets that reduce the usable line width."""

    left_margin_hwpunit: int = 0
    right_margin_hwpunit: int = 0
    indentation_hwpunit: int = 0


class LineWidthMetrics(BaseModel):
    """Computed width budget for page, column, and paragraph lines."""

    hwpunit_per_mm: float
    physical_page_width_hwpunit: float
    text_body_width_hwpunit: float
    total_column_spacing_hwpunit: float
    column_width_hwpunit: float
    line_width_hwpunit: float
    first_line_width_hwpunit: float
    hanging_line_width_hwpunit: float
    hanging_line_start_hwpunit: float
    first_line_start_hwpunit: float
    physical_page_width_mm: float
    text_body_width_mm: float
    total_column_spacing_mm: float
    column_width_mm: float
    line_width_mm: float
    first_line_width_mm: float
    hanging_line_width_mm: float


class TextRun(BaseModel):
    """A lightweight text run extracted from a paragraph."""

    text: str = ""
    style_ref: str | None = None
    char_pr_id_ref: str | None = None
    style_profile: StyleProfile | None = Field(default=None, exclude=True)


class ParagraphIR(BaseModel):
    """Document paragraph normalized into the internal representation."""

    paragraph_id: str
    text: str
    container_width_hwpunit: int = DEFAULT_CONTAINER_WIDTH_HWPUNIT
    style_profile: StyleProfile = Field(default_factory=StyleProfile)
    paragraph_layout: ParagraphLayout = Field(default_factory=ParagraphLayout, exclude=True)
    runs: list[TextRun] = Field(default_factory=list)
    source_index: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_container_width(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "container_width_hwpunit" in data:
            return data
        if "container_width_mm" in data:
            updated = dict(data)
            updated["container_width_hwpunit"] = _mm_to_hwpunit(updated["container_width_mm"])
            return updated
        return data


class DocumentIR(BaseModel):
    """Top-level internal representation of an input document."""

    document_id: str
    source_path: str | None = None
    paragraphs: list[ParagraphIR] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class WrapPrediction(BaseModel):
    """A lightweight wrap prediction result for a paragraph."""

    predicted_width_hwpunit: int
    fits_single_line: bool
    predicted_line_count: int


class TtfGlyphProbe(BaseModel):
    """Glyph-level metrics extracted from a TTF/OTF font for one character."""

    char_index: int
    char: str
    codepoint: int
    glyph_name: str
    advance_width: int
    left_side_bearing: int
    advance_em: float


class TtfPairAdjustment(BaseModel):
    """Candidate pair adjustment found in kern or GPOS data."""

    pair_index: int
    source: Literal["kern", "gpos_pair", "gpos_class_pair"]
    left_char: str
    right_char: str
    left_glyph: str
    right_glyph: str
    advance_adjustment: int = 0
    placement_adjustment: int = 0
    lookup_index: int | None = None
    subtable_index: int | None = None


class TtfFontProbeReport(BaseModel):
    """Experimental report for font-based width inference from TTF/OTF tables."""

    font_path: str
    text: str
    units_per_em: int
    glyph_count: int
    has_gpos: bool = False
    has_kern: bool = False
    glyphs: list[TtfGlyphProbe] = Field(default_factory=list)
    pair_adjustments: list[TtfPairAdjustment] = Field(default_factory=list)
    total_hmtx_advance: int
    total_candidate_pair_advance_adjustment: int = 0
    total_candidate_adjusted_advance: int
    notes: list[str] = Field(default_factory=list)


class OversetResult(BaseModel):
    """Structured output for overflow detection."""

    paragraph_id: str
    container_width_hwpunit: int
    predicted_width_hwpunit: int
    overflow_hwpunit: int
    fits_single_line: bool
    suggested_spacing: int | None = None
    fits_after_spacing: bool = False


class AnalysisResult(BaseModel):
    """Outcome of analyzing a document source."""

    status: ToolStatus = "ok"
    document: DocumentIR
    overflow_paragraph_ids: list[str] = Field(default_factory=list)
    overset_results: list[OversetResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SpacingProposal(BaseModel):
    """Suggested spacing fix for a paragraph."""

    paragraph_id: str
    current_spacing: int
    suggested_spacing: int | None = None
    fits_after_spacing: bool = False
    reason: str


class RatioProposal(BaseModel):
    """Suggested ratio fix for a paragraph."""

    paragraph_id: str
    current_ratio: int
    suggested_ratio: int | None = None
    fits_after_ratio: bool = False
    reason: str


class LineCountSpacingResult(BaseModel):
    """Spacing search result for meeting a target predicted line count."""

    current_spacing: int
    target_spacing: int | None = None
    spacing_delta: int | None = None
    current_predicted_width_hwpunit: int
    target_predicted_width_hwpunit: int | None = None
    container_width_hwpunit: int
    current_line_count: int
    target_line_count: int
    resulting_line_count: int
    fits_target_line_count: bool = False
    reason: str


class RewriteProposal(BaseModel):
    """Conservative rewrite candidate for a paragraph."""

    paragraph_id: str
    original_text: str
    proposed_text: str
    reason: str
    risk_level: Literal["low", "medium", "high"] = "medium"
    predicted_line_count_before: int | None = None
    predicted_line_count_after: int | None = None
    expected_width_delta_hwpunit: int | None = None
    applied_rules: list[str] = Field(default_factory=list)
    upstream_failure_reason: str | None = None


class PatchTarget(BaseModel):
    """Patch target location."""

    paragraph_id: str


class PatchOperation(BaseModel):
    """Single mutation inside a document patch."""

    model_config = ConfigDict(populate_by_name=True)

    op: Literal["set_spacing", "set_ratio", "replace_text"]
    field: str
    from_value: str | int | float | None = Field(default=None, alias="from")
    to_value: str | int | float | None = Field(default=None, alias="to")


class DocumentPatch(BaseModel):
    """Patch bundle returned by the planner layer."""

    patch_id: str
    target: PatchTarget
    operations: list[PatchOperation] = Field(default_factory=list)
    reason: str


class PatchPreview(BaseModel):
    """Human-readable preview of a patch result."""

    paragraph_id: str
    before_text: str
    after_text: str
    before_spacing: int
    after_spacing: int
    before_ratio: int
    after_ratio: int
    changed_fields: list[str] = Field(default_factory=list)


class ApplyResult(BaseModel):
    """Result returned when a patch is applied in-memory."""

    status: ToolStatus = "ok"
    dry_run: bool = True
    output_path: str | None = None
    patch: DocumentPatch
    reverse_patch: DocumentPatch | None = None
    preview: PatchPreview
    warnings: list[str] = Field(default_factory=list)


class CharMetricsBenchmark(BaseModel):
    """Schema for character-level width benchmark data."""

    font: str
    size_pt: float
    ratio: int = 100
    spacing: dict[str, dict[str, float]] = Field(default_factory=dict)


class WrapBenchmarkCase(BaseModel):
    """Schema for wrap benchmark data extracted from Windows/HWP."""

    font: str
    size_pt: float
    spacing: int = 0
    ratio: int = 100
    container_width_hwpunit: int
    text: str
    rendered_width_hwpunit: int
    line_break_indices: list[int] = Field(
        default_factory=list,
        description="Exclusive text offsets where the next rendered line begins.",
    )
    line_count: int
    fits_single_line: bool

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_width_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        if "container_width_hwpunit" not in updated and "container_width_mm" in updated:
            updated["container_width_hwpunit"] = _mm_to_hwpunit(updated["container_width_mm"])
        if "rendered_width_hwpunit" not in updated and "rendered_width_mm" in updated:
            updated["rendered_width_hwpunit"] = _mm_to_hwpunit(updated["rendered_width_mm"])
        return updated


class MeasurementEnvironment(BaseModel):
    """Captured Windows measurement environment metadata for one experiment run."""

    platform: str = Field(default_factory=lambda: sys.platform)
    windows_display_scale_pct: int | None = None
    measurement_zoom_percent: int | None = None
    measurement_window_layout: str | None = None
    measurement_cursor_x_correction_factor: float | None = None


class WrapBenchmarkDataset(BaseModel):
    """Collection of wrap benchmark cases extracted from Windows/HWP."""

    benchmark_kind: str = "wrap_benchmark_dataset"
    generated_at: str
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    fonts: list[str] = Field(default_factory=list)
    sizes_pt: list[float] = Field(default_factory=list)
    spacings: list[int] = Field(default_factory=list)
    ratios: list[int] = Field(default_factory=list)
    total_cases: int
    cases: list[WrapBenchmarkCase] = Field(default_factory=list)


class BenchmarkRunConfig(BaseModel):
    """Execution settings for a Windows benchmark run."""

    collection_profile: BenchmarkCollectionProfile = "full"
    fonts: list[str] = Field(default_factory=list)
    sizes_pt: list[float] = Field(default_factory=list)
    spacings: list[int] = Field(default_factory=list)
    ratios: list[int] = Field(default_factory=lambda: [100])
    repeat: int = 3
    extra_repeats: int = 2
    spread_threshold_hwpunit: int = 3
    restart_every: int = 500
    checkpoint_every: int = 1
    shard_size: int = 500
    batch_probe_size: int = 100
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    max_task_retries: int = 1
    chars_by_category: dict[str, list[str]] = Field(default_factory=dict)
    pair_probes: list[str] = Field(default_factory=list)


class BenchmarkRunManifest(BaseModel):
    """Top-level metadata stored alongside benchmark artifacts."""

    run_id: str
    benchmark_kind: str
    status: BenchmarkRunStatus = "running"
    started_at: str
    finished_at: str | None = None
    config: BenchmarkRunConfig
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    total_tasks: int
    completed_tasks: int = 0
    unstable_tasks: int = 0
    failed_tasks: int = 0
    checkpoint_path: str
    export_paths: dict[str, str] = Field(default_factory=dict)


class BenchmarkCheckpoint(BaseModel):
    """Durable resume state for an in-progress benchmark run."""

    run_id: str
    last_task_id: str | None = None
    completed_task_count: int = 0
    current_shard_index: int = 1
    updated_at: str


class CharMeasurementTask(BaseModel):
    """A single raw probe task used during benchmark extraction."""

    task_id: str
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    probe_text: str
    probe_category: str
    probe_kind: ProbeKind = "single"

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_probe_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        if "probe_text" not in updated and "char" in updated:
            updated["probe_text"] = updated["char"]
        if "probe_category" not in updated and "char_category" in updated:
            updated["probe_category"] = updated["char_category"]
        return updated

    @property
    def char(self) -> str:
        """Compatibility accessor for older single-character terminology."""

        return self.probe_text

    @property
    def char_category(self) -> str:
        """Compatibility accessor for older single-character terminology."""

        return self.probe_category


class CharMeasurementRecord(BaseModel):
    """Raw result for one measured probe task."""

    task_id: str
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    probe_text: str
    probe_category: str
    probe_kind: ProbeKind = "single"
    samples_hwpunit: list[int] = Field(default_factory=list)
    median_hwpunit: float | None = None
    median_mm: float | None = None
    spread_hwpunit: int | None = None
    attempt_count: int
    status: BenchmarkRecordStatus
    measured_at: str
    error_message: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_probe_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        if "probe_text" not in updated and "char" in updated:
            updated["probe_text"] = updated["char"]
        if "probe_category" not in updated and "char_category" in updated:
            updated["probe_category"] = updated["char_category"]
        return updated

    @property
    def char(self) -> str:
        """Compatibility accessor for older single-character terminology."""

        return self.probe_text

    @property
    def char_category(self) -> str:
        """Compatibility accessor for older single-character terminology."""

        return self.probe_category


class CharMeasurementExport(BaseModel):
    """Aggregated raw export kept for debugging and backward compatibility."""

    run_id: str
    benchmark_kind: str = "char_metrics"
    generated_at: str
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    total_records: int
    unstable_records: int = 0
    failed_records: int = 0
    metrics_hwpunit: dict[str, dict[str, dict[str, dict[str, dict[str, float]]]]] = Field(
        default_factory=dict
    )
    metrics_mm: dict[str, dict[str, dict[str, dict[str, dict[str, float]]]]] = Field(
        default_factory=dict
    )


class PredictorCharMetric(BaseModel):
    """Fast-path width metric for one character or fallback category."""

    first_hwpunit: float
    delta_hwpunit: float


class PredictorStyleMetrics(BaseModel):
    """Predictor-ready metrics bucket for one style tuple."""

    metrics: dict[str, PredictorCharMetric] = Field(default_factory=dict)
    fallback: dict[str, PredictorCharMetric] = Field(default_factory=dict)
    pair_residuals_hwpunit: dict[str, dict[str, float]] = Field(default_factory=dict)


class PredictorMetricsDataset(BaseModel):
    """Canonical hot-path dataset consumed by the predictor."""

    schema_version: str = "predictor_metrics.v1"
    generated_at: str
    source_run_ids: list[str] = Field(default_factory=list)
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    styles: dict[str, dict[str, dict[str, dict[str, PredictorStyleMetrics]]]] = Field(
        default_factory=dict
    )


class CharMetricsBundleMeta(BaseModel):
    """Metadata that identifies one char-metrics bundle on disk."""

    schema_version: str = "char_metrics.bundle.v1"
    benchmark_kind: str = "char_metrics_bundle"
    generated_at: str
    dataset_id: str | None = None
    run_id: str | None = None
    promoted_at: str | None = None
    source_run_ids: list[str] = Field(default_factory=list)
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    source_manifest_path: str | None = None
    failed_tasks: int = 0
    unstable_tasks: int = 0
    coverage_notes: list[str] = Field(default_factory=list)


class CharMetricsBundle(BaseModel):
    """Canonical single-file bundle for one char-metrics dataset."""

    meta: CharMetricsBundleMeta
    predictor: PredictorMetricsDataset
    raw: CharMeasurementExport


class CursorProbeSample(BaseModel):
    """One raw cursor probe observation."""

    attempt_index: int
    text: str
    before_x_hwpunit: int
    after_x_hwpunit: int
    delta_hwpunit: int
    before_x_mm: float
    after_x_mm: float
    delta_mm: float


class CursorProbeSeriesResult(BaseModel):
    """Summary for one text inside a cursor probe series."""

    text: str
    samples_hwpunit: list[int] = Field(default_factory=list)
    samples_mm: list[float] = Field(default_factory=list)
    median_hwpunit: float | None = None
    median_mm: float | None = None
    spread_hwpunit: int | None = None
    status: BenchmarkRecordStatus
    debug_samples: list[CursorProbeSample] = Field(default_factory=list)


class CursorProbeReport(BaseModel):
    """Result produced by the cursor probe."""

    benchmark_kind: str = "probe"
    generated_at: str
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    text: str
    repeat: int
    extra_repeats: int
    spread_threshold_hwpunit: int
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    samples_hwpunit: list[int] = Field(default_factory=list)
    samples_mm: list[float] = Field(default_factory=list)
    before_samples_hwpunit: list[int] = Field(default_factory=list)
    after_samples_hwpunit: list[int] = Field(default_factory=list)
    median_hwpunit: float | None = None
    median_mm: float | None = None
    spread_hwpunit: int | None = None
    status: BenchmarkRecordStatus
    debug_samples: list[CursorProbeSample] = Field(default_factory=list)
    series_texts: list[str] = Field(default_factory=list)
    series_results: list[CursorProbeSeriesResult] = Field(default_factory=list)
    linearity_increments_hwpunit: list[float] = Field(default_factory=list)
    linearity_increment_spread_hwpunit: float | None = None


class ProbeExperimentTrial(BaseModel):
    """One timed probe execution captured during an experiment."""

    mode: str
    trial_index: int
    elapsed_seconds: float
    status: BenchmarkRecordStatus
    report_path: str
    median_hwpunit: float | None = None
    spread_hwpunit: int | None = None
    series_medians_hwpunit: list[float | None] = Field(default_factory=list)
    linearity_increment_spread_hwpunit: float | None = None
    error_message: str | None = None


class ProbeExperimentSummary(BaseModel):
    """Aggregate timing summary for one probe experiment mode."""

    trial_count: int
    avg_seconds: float
    min_seconds: float
    max_seconds: float


class BatchScanProbeExperimentReport(BaseModel):
    """Comparison report for batch-scan versus legacy probe measurement."""

    benchmark_kind: str = "batch_scan_probe_experiment"
    generated_at: str
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    text: str
    repeat: int
    extra_repeats: int
    spread_threshold_hwpunit: int
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    trials: int
    warmup: bool = True
    series_texts: list[str] = Field(default_factory=list)
    batch_trials: list[ProbeExperimentTrial] = Field(default_factory=list)
    legacy_trials: list[ProbeExperimentTrial] = Field(default_factory=list)
    batch_summary: ProbeExperimentSummary | None = None
    legacy_summary: ProbeExperimentSummary | None = None
    speedup_ratio: float | None = None
    time_saved_pct: float | None = None


class BatchScanProbeSweepEntry(BaseModel):
    """One experiment entry inside a batch-scan sweep report."""

    experiment_id: str
    series_label: str
    series_texts: list[str] = Field(default_factory=list)
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    experiment_report_path: str
    batch_avg_seconds: float | None = None
    legacy_avg_seconds: float | None = None
    speedup_ratio: float | None = None
    time_saved_pct: float | None = None
    batch_statuses: list[BenchmarkRecordStatus] = Field(default_factory=list)
    legacy_statuses: list[BenchmarkRecordStatus] = Field(default_factory=list)


class BatchScanProbeSweepReport(BaseModel):
    """Aggregate report for a full matrix of batch-scan experiments."""

    benchmark_kind: str = "batch_scan_probe_sweep"
    generated_at: str
    fonts: list[str] = Field(default_factory=list)
    sizes_pt: list[float] = Field(default_factory=list)
    spacings: list[int] = Field(default_factory=list)
    ratios: list[int] = Field(default_factory=list)
    series_labels: list[str] = Field(default_factory=list)
    trials: int
    warmup: bool = True
    repeat: int
    extra_repeats: int
    spread_threshold_hwpunit: int
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    total_experiments: int
    entries: list[BatchScanProbeSweepEntry] = Field(default_factory=list)


class LineWidthProbeStep(BaseModel):
    """One caret position collected while typing repeated probe characters."""

    char_index: int
    text: str
    cursor_x_hwpunit: int
    cursor_x_mm: float
    delta_from_line_start_hwpunit: int
    delta_from_line_start_mm: float
    delta_from_previous_hwpunit: int | None = None
    delta_from_previous_mm: float | None = None
    wrapped: bool = False


class LineWidthProbeReport(BaseModel):
    """Verification report for calculated line width versus actual wrapping."""

    benchmark_kind: str = "line_width_probe"
    generated_at: str
    font: str
    size_pt: float
    spacing: int
    ratio: int = 100
    probe_char: str
    max_chars: int
    measured_chars: int
    wrap_detected: bool
    hwpunit_per_mm: float = DEFAULT_HWPUNIT_PER_MM
    measurement_environment: MeasurementEnvironment = Field(
        default_factory=lambda: MeasurementEnvironment()
    )
    line_width_metrics: LineWidthMetrics
    line_start_x_hwpunit: int
    line_start_x_mm: float
    median_char_advance_hwpunit: float | None = None
    median_char_advance_mm: float | None = None
    estimated_capacity_chars: int | None = None
    last_fit_char_index: int | None = None
    wrap_char_index: int | None = None
    last_fit_delta_hwpunit: float | None = None
    last_fit_delta_mm: float | None = None
    wrap_delta_hwpunit: float | None = None
    wrap_delta_mm: float | None = None
    remaining_slack_hwpunit: float | None = None
    remaining_slack_mm: float | None = None
    overflow_on_wrap_hwpunit: float | None = None
    overflow_on_wrap_mm: float | None = None
    steps: list[LineWidthProbeStep] = Field(default_factory=list)
