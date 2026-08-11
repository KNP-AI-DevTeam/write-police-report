"""Admin-only internal routes for Report prompt experiments."""

from __future__ import annotations

import hmac
import os
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hwp_fit_mcp.api.current_user import resolve_current_user
from hwp_fit_mcp.generation.general_report_prompt_experiment import (
    GENERAL_REPORT_MARKDOWN_PROMPT_KEY,
    BaselinePromptChangedError,
    load_general_report_baseline_prompt,
    run_general_report_prompt_experiment,
    run_general_report_prompt_pair_experiment,
)

PROMPT_EXPERIMENTS_ENABLED_ENV = "HWP_PRETEXT_LLMOPS_PROMPT_EXPERIMENTS_ENABLED"
PROMPT_EXPERIMENTS_TOKEN_ENV = "HWP_PRETEXT_LLMOPS_INTERNAL_TOKEN"
PROMPT_EXPERIMENTS_TOKEN_HEADER = "x-hwp-pretext-llmops-token"


class GeneralReportPromptExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_key: str = GENERAL_REPORT_MARKDOWN_PROMPT_KEY
    baseline_digest: str = Field(min_length=64, max_length=64)
    candidate_prompt: str = Field(min_length=1, max_length=65536)
    source_text: str = Field(min_length=1, max_length=200000)
    primary_goal: str = Field(default="", max_length=4000)
    model: str | None = Field(default=None, max_length=256)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)
    max_output_tokens: int | None = Field(default=None, ge=256, le=32768)
    style_flow_prompt: str = Field(default="", max_length=20000)
    forbidden_expressions: list[str] = Field(default_factory=list, max_length=50)


class GeneralReportPromptPairExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_key: str = GENERAL_REPORT_MARKDOWN_PROMPT_KEY
    version_a_prompt: str = Field(min_length=1, max_length=65536)
    version_a_digest: str = Field(min_length=64, max_length=64)
    version_b_prompt: str = Field(min_length=1, max_length=65536)
    version_b_digest: str = Field(min_length=64, max_length=64)
    source_text: str = Field(min_length=1, max_length=200000)
    primary_goal: str = Field(default="", max_length=4000)
    model: str | None = Field(default=None, max_length=256)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)
    max_output_tokens: int | None = Field(default=None, ge=256, le=32768)
    style_flow_prompt: str = Field(default="", max_length=20000)
    forbidden_expressions: list[str] = Field(default_factory=list, max_length=50)


def create_llmops_prompt_experiments_router(
    *,
    experiment_runner: Callable[..., dict[str, Any]] = (
        run_general_report_prompt_experiment
    ),
    pair_experiment_runner: Callable[..., dict[str, Any]] = (
        run_general_report_prompt_pair_experiment
    ),
) -> APIRouter:
    router = APIRouter(prefix="/internal/llmops", tags=["internal-llmops"])

    @router.get("/prompts/{prompt_key}/baseline")
    async def get_prompt_baseline(prompt_key: str, request: Request) -> dict[str, Any]:
        _require_prompt_lab_admin(request)
        _require_supported_prompt_key(prompt_key)
        return load_general_report_baseline_prompt().to_dict()

    @router.post("/prompt-experiments/general-report")
    async def run_general_report_experiment(
        body: GeneralReportPromptExperimentRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_prompt_lab_admin(request)
        _require_supported_prompt_key(body.prompt_key)
        try:
            return experiment_runner(
                source_text=body.source_text,
                candidate_prompt=body.candidate_prompt,
                baseline_digest=body.baseline_digest,
                primary_goal=body.primary_goal,
                model=body.model,
                timeout_seconds=body.timeout_seconds,
                max_output_tokens=body.max_output_tokens,
                style_flow_prompt=body.style_flow_prompt,
                forbidden_expressions=body.forbidden_expressions,
            )
        except BaselinePromptChangedError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "baseline_changed", "message": str(exc)},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_experiment", "message": str(exc)},
            ) from exc

    @router.post("/prompt-experiments/general-report/pair")
    async def run_general_report_pair_experiment(
        body: GeneralReportPromptPairExperimentRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_prompt_lab_admin(request)
        _require_supported_prompt_key(body.prompt_key)
        try:
            return pair_experiment_runner(
                source_text=body.source_text,
                version_a_prompt=body.version_a_prompt,
                version_a_digest=body.version_a_digest,
                version_b_prompt=body.version_b_prompt,
                version_b_digest=body.version_b_digest,
                primary_goal=body.primary_goal,
                model=body.model,
                timeout_seconds=body.timeout_seconds,
                max_output_tokens=body.max_output_tokens,
                style_flow_prompt=body.style_flow_prompt,
                forbidden_expressions=body.forbidden_expressions,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_experiment", "message": str(exc)},
            ) from exc

    return router


def _require_prompt_lab_admin(request: Request) -> None:
    if os.environ.get(PROMPT_EXPERIMENTS_ENABLED_ENV, "").strip() != "1":
        raise HTTPException(status_code=404, detail="Not found.")
    current_user = resolve_current_user(request)
    if current_user.role.strip().lower() != "admin":
        raise HTTPException(status_code=403, detail="관리자만 사용할 수 있어요.")
    expected_token = os.environ.get(PROMPT_EXPERIMENTS_TOKEN_ENV, "").strip()
    if not expected_token:
        raise HTTPException(
            status_code=503,
            detail="프롬프트 실험 내부 인증이 설정되지 않았어요.",
        )
    provided_token = request.headers.get(PROMPT_EXPERIMENTS_TOKEN_HEADER, "").strip()
    if not hmac.compare_digest(provided_token, expected_token):
        raise HTTPException(status_code=403, detail="내부 서비스 인증을 확인하지 못했어요.")


def _require_supported_prompt_key(prompt_key: str) -> None:
    if prompt_key != GENERAL_REPORT_MARKDOWN_PROMPT_KEY:
        raise HTTPException(status_code=404, detail="지원하지 않는 프롬프트예요.")
