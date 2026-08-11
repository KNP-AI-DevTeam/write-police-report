"""End-to-end workflow helpers."""

from hwp_fit_mcp.workflows.general_report import (
    GENERAL_REPORT_SMOKE_CASES,
    GeneralReportWorkflowResult,
    TargetPageGeneralReportResult,
    generate_target_page_general_report,
    run_general_report_smoke_case,
    run_general_report_workflow,
)
from hwp_fit_mcp.workflows.region_police_report import (
    DEFAULT_REGION_POLICE_TEMPLATE_DIR,
    REGION_POLICE_TEMPLATE_IDS,
    RegionPoliceWorkflowResult,
    is_region_police_template_id,
    load_region_police_draft_from_file,
    postprocess_region_police_hwpx,
    run_region_police_report_workflow,
)

__all__ = [
    "DEFAULT_REGION_POLICE_TEMPLATE_DIR",
    "GENERAL_REPORT_SMOKE_CASES",
    "GeneralReportWorkflowResult",
    "REGION_POLICE_TEMPLATE_IDS",
    "RegionPoliceWorkflowResult",
    "TargetPageGeneralReportResult",
    "generate_target_page_general_report",
    "is_region_police_template_id",
    "load_region_police_draft_from_file",
    "postprocess_region_police_hwpx",
    "run_general_report_smoke_case",
    "run_general_report_workflow",
    "run_region_police_report_workflow",
]
