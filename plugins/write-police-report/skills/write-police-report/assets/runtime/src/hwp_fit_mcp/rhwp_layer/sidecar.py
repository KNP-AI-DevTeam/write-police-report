"""Strict JSON bridge to the real rhwp layout sidecar."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field, ValidationError

from hwp_fit_mcp.runtime_paths import project_root

REPO_ROOT = project_root()
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_GLOBAL_LEASE_TTL_SECONDS = 60.0
_SIDECAR_SEMAPHORE_LOCK = threading.Lock()
_SIDECAR_SEMAPHORE: tuple[int, threading.BoundedSemaphore] | None = None


class RhwpSidecarError(RuntimeError):
    """Raised when the rhwp sidecar cannot produce trusted layout output."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


class RhwpSidecarTimeout(RhwpSidecarError):
    """Raised when the rhwp sidecar exceeds the configured timeout."""


class RhwpCellPathEntry(BaseModel):
    control_index: int = Field(validation_alias=AliasChoices("control_index", "controlIndex"))
    cell_index: int = Field(validation_alias=AliasChoices("cell_index", "cellIndex"))
    cell_para_index: int = Field(
        validation_alias=AliasChoices("cell_para_index", "cellParaIndex")
    )
    text_direction: int = Field(
        default=0,
        validation_alias=AliasChoices("text_direction", "textDirection"),
    )


class RhwpCellContext(BaseModel):
    parent_para_index: int = Field(
        validation_alias=AliasChoices("parent_para_index", "parentParaIndex")
    )
    cell_path: list[RhwpCellPathEntry] = Field(
        default_factory=list,
        validation_alias=AliasChoices("cell_path", "cellPath", "path"),
    )


class RhwpLineOverlay(BaseModel):
    preview_id: str | None = None
    json_path: str | None = None
    paragraph_id: str | None = None
    page_index: int | None = None
    section_index: int | None = None
    paragraph_index: int | None = None
    cell_context: RhwpCellContext | None = None
    line_index: int
    bbox: dict[str, float] = Field(default_factory=dict)
    text_range_utf16: list[int] = Field(default_factory=list)
    text: str = ""


class RhwpRenderPage(BaseModel):
    page_index: int
    render_layer: dict[str, Any]
    line_overlays: list[RhwpLineOverlay] = Field(default_factory=list)


class RhwpRenderDocumentResponse(BaseModel):
    backend: Literal["rhwp_layer"]
    status: Literal["ok"]
    pages: list[RhwpRenderPage]
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class RhwpSpacingCandidate(BaseModel):
    spacing: int
    line_count: int
    line_starts_utf16: list[int] = Field(default_factory=list)
    page_index: int | None = None
    column_index: int | None = None
    line_bboxes: list[dict[str, float]] = Field(default_factory=list)
    fits_target_line_count: bool = False
    timing_ms: float | None = None


class RhwpParagraphMeasurement(BaseModel):
    backend: Literal["rhwp_layer"]
    status: Literal["ok"]
    target: dict[str, Any] = Field(default_factory=dict)
    line_count: int
    line_starts_utf16: list[int] = Field(default_factory=list)
    line_ranges_utf16: list[list[int]] = Field(default_factory=list)
    line_widths_px: list[float] = Field(default_factory=list)
    line_widths_hwpunit: list[int] = Field(default_factory=list)
    line_content_starts_hwpunit: list[int] | None = None
    line_bboxes_px: list[dict[str, float]] = Field(default_factory=list)
    page_index: int | None = None
    column_index: int | None = None
    timing_ms: float
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class RhwpTextRunMeasurement(BaseModel):
    backend: Literal["rhwp_layer"]
    status: Literal["ok"]
    target: dict[str, Any] = Field(default_factory=dict)
    text: str
    range_utf16: list[int]
    text_run_width_px: float
    text_run_width_hwpunit: int
    glyph_positions_px: list[float] = Field(default_factory=list)
    page_index: int | None = None
    line_index: int | None = None
    line_bbox_px: dict[str, float] | None = None
    run_bboxes_px: list[dict[str, float]] = Field(default_factory=list)
    timing_ms: float
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class RhwpFitSpacingResponse(BaseModel):
    backend: Literal["rhwp_layer"]
    status: Literal["fit", "not_fit"]
    selected_spacing: int | None = None
    current_line_count: int | None = None
    resulting_line_count: int | None = None
    candidates: list[RhwpSpacingCandidate] = Field(default_factory=list)
    timing_summary: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)


def render_document(
    *,
    source_path: str | Path,
    timeout_seconds: float | None = None,
) -> RhwpRenderDocumentResponse:
    """Render an assembled HWPX through rhwp and return PageLayerTree JSON pages."""

    payload = {
        "operation": "render_document",
        "source_path": str(source_path),
    }
    data = _run_sidecar(
        payload,
        timeout_seconds=_operation_timeout_seconds(
            "HWP_PRETEXT_RHWP_RENDER_TIMEOUT_SECONDS",
            timeout_seconds,
        ),
    )
    try:
        response = RhwpRenderDocumentResponse.model_validate(data)
    except ValidationError as exc:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp 렌더 결과 schema가 맞지 않습니다.",
            details={"validation": exc.errors()},
        ) from exc
    if not response.pages:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp가 비어 있는 렌더 결과를 반환했습니다.",
        )
    for page in response.pages:
        layer = page.render_layer
        if not isinstance(layer.get("root"), dict):
            raise RhwpSidecarError(
                "rhwp_render_failed",
                "rhwp PageLayerTree에 root가 없습니다.",
                details={"page_index": page.page_index},
            )
    return response


def measure_paragraph_layout(
    *,
    source_path: str | Path,
    target: dict[str, Any],
    timeout_seconds: float | None = None,
) -> RhwpParagraphMeasurement:
    """Measure one paragraph in an assembled HWPX through rhwp."""

    payload = {
        "operation": "measure_paragraph",
        "source_path": str(source_path),
        "target": _normalize_target(target),
    }
    data = _run_sidecar(
        payload,
        timeout_seconds=_operation_timeout_seconds(
            "HWP_PRETEXT_RHWP_PARAGRAPH_MEASURE_TIMEOUT_SECONDS",
            timeout_seconds,
        ),
    )
    data["line_ranges_utf16"] = [
        item for item in data.get("line_ranges_utf16") or data.get("text_ranges_utf16") or []
    ]
    if not data["line_ranges_utf16"] and isinstance(data.get("line_bboxes"), list):
        # Older sidecar output exposed only line starts. Preserve schema stability while
        # Rust catches up with richer line range output.
        data["line_ranges_utf16"] = [
            [start, start] for start in data.get("line_starts_utf16", [])
        ]
    data["line_bboxes_px"] = data.pop("line_bboxes", data.get("line_bboxes_px", []))
    data["line_widths_hwpunit"] = [
        _px_to_hwpunit(width_px) for width_px in data.get("line_widths_px", [])
    ]
    diagnostics = dict(data.get("diagnostics") or {})
    timing_ms = float(diagnostics.get("timing_ms") or data.get("timing_ms") or 0.0)
    data["timing_ms"] = timing_ms
    diagnostics["raw_unit"] = diagnostics.get("unit", "px")
    diagnostics["measurement_unit"] = "HWPUNIT"
    data["diagnostics"] = diagnostics
    try:
        response = RhwpParagraphMeasurement.model_validate(data)
    except ValidationError as exc:
        raise RhwpSidecarError(
            "rhwp_measure_failed",
            "rhwp 문단 측정 결과 schema가 맞지 않습니다.",
            details={"validation": exc.errors()},
        ) from exc
    if response.line_count < 1:
        raise RhwpSidecarError(
            "rhwp_measure_failed",
            "rhwp가 대상 문단의 줄 정보를 찾지 못했습니다.",
            details={"target": target},
        )
    if (
        response.line_content_starts_hwpunit is None
        or len(response.line_content_starts_hwpunit) != response.line_count
    ):
        raise RhwpSidecarError(
            "rhwp_measure_failed",
            "rhwp가 문단 각 줄의 본문 시작 위치를 반환하지 않았습니다.",
            details={"target": target, "line_count": response.line_count},
        )
    return response


def measure_text_run(
    *,
    source_path: str | Path,
    target: dict[str, Any],
    range_utf16: list[int],
    timeout_seconds: float | None = None,
) -> RhwpTextRunMeasurement:
    """Measure the real rhwp textRun width for a UTF-16 range in an assembled HWPX."""

    payload = {
        "operation": "measure_text_run",
        "source_path": str(source_path),
        "target": _normalize_target(target),
        "range_utf16": range_utf16,
    }
    data = _run_sidecar(
        payload,
        timeout_seconds=_operation_timeout_seconds(
            "HWP_PRETEXT_RHWP_TEXT_RUN_TIMEOUT_SECONDS",
            timeout_seconds,
        ),
    )
    data["line_bbox_px"] = data.pop("line_bbox", data.get("line_bbox_px", None))
    data["run_bboxes_px"] = data.pop("run_bboxes", data.get("run_bboxes_px", []))
    data["text_run_width_hwpunit"] = _px_to_hwpunit(data.get("text_run_width_px", 0.0))
    diagnostics = dict(data.get("diagnostics") or {})
    timing_ms = float(diagnostics.get("timing_ms") or data.get("timing_ms") or 0.0)
    data["timing_ms"] = timing_ms
    diagnostics["raw_unit"] = diagnostics.get("unit", "px")
    diagnostics["measurement_unit"] = "HWPUNIT"
    data["diagnostics"] = diagnostics
    try:
        response = RhwpTextRunMeasurement.model_validate(data)
    except ValidationError as exc:
        raise RhwpSidecarError(
            "rhwp_measure_failed",
            "rhwp text run 측정 결과 schema가 맞지 않습니다.",
            details={"validation": exc.errors()},
        ) from exc
    if response.text_run_width_hwpunit <= 0:
        raise RhwpSidecarError(
            "rhwp_measure_failed",
            "rhwp가 대상 text run 폭을 찾지 못했습니다.",
            details={"target": target, "range_utf16": range_utf16},
        )
    return response


def fit_spacing_candidates(
    *,
    source_path: str | Path,
    target: dict[str, Any],
    candidate_spacings: list[int],
    target_line_count: int,
    candidate_paths: dict[int, str | Path] | None = None,
    timeout_seconds: float | None = None,
) -> RhwpFitSpacingResponse:
    """Ask rhwp to evaluate spacing candidates against actual typesetting output."""

    if candidate_paths is not None:
        resolved_timeout_seconds = _operation_timeout_seconds(
            "HWP_PRETEXT_RHWP_PAGE_FIT_TIMEOUT_SECONDS",
            timeout_seconds,
        )
        return _fit_materialized_spacing_candidates(
            source_path=source_path,
            target=target,
            candidate_paths=candidate_paths,
            target_line_count=target_line_count,
            timeout_seconds=resolved_timeout_seconds,
        )

    payload = {
        "operation": "fit_spacing_candidates",
        "source_path": str(source_path),
        "target": target,
        "candidate_spacings": candidate_spacings,
        "target_line_count": target_line_count,
    }
    data = _run_sidecar(
        payload,
        timeout_seconds=_operation_timeout_seconds(
            "HWP_PRETEXT_RHWP_PAGE_FIT_TIMEOUT_SECONDS",
            timeout_seconds,
        ),
    )
    try:
        return RhwpFitSpacingResponse.model_validate(data)
    except ValidationError as exc:
        raise RhwpSidecarError(
            "rhwp_autofit_failed",
            "rhwp 자간 후보 평가 결과 schema가 맞지 않습니다.",
            details={"validation": exc.errors()},
        ) from exc


def _fit_materialized_spacing_candidates(
    *,
    source_path: str | Path,
    target: dict[str, Any],
    candidate_paths: dict[int, str | Path],
    target_line_count: int,
    timeout_seconds: float,
) -> RhwpFitSpacingResponse:
    started_at = time.perf_counter()
    normalized_target = _normalize_target(target)
    current_measurement = measure_paragraph_layout(
        source_path=source_path,
        target=normalized_target,
        timeout_seconds=timeout_seconds,
    )
    attempts: list[RhwpSpacingCandidate] = []
    selected_spacing: int | None = None
    resulting_line_count: int | None = None
    for spacing, candidate_path in candidate_paths.items():
        measurement = measure_paragraph_layout(
            source_path=candidate_path,
            target=normalized_target,
            timeout_seconds=timeout_seconds,
        )
        fits = measurement.line_count <= target_line_count
        attempts.append(
            RhwpSpacingCandidate(
                spacing=spacing,
                line_count=measurement.line_count,
                line_starts_utf16=measurement.line_starts_utf16,
                page_index=measurement.page_index,
                column_index=measurement.column_index,
                line_bboxes=measurement.line_bboxes_px,
                fits_target_line_count=fits,
                timing_ms=measurement.timing_ms,
            )
        )
        if fits and selected_spacing is None:
            selected_spacing = spacing
            resulting_line_count = measurement.line_count
            break
    if resulting_line_count is None and attempts:
        resulting_line_count = attempts[-1].line_count
    elapsed_ms = round((time.perf_counter() - started_at) * 1000.0, 3)
    return RhwpFitSpacingResponse(
        backend="rhwp_layer",
        status="fit" if selected_spacing is not None else "not_fit",
        selected_spacing=selected_spacing,
        current_line_count=current_measurement.line_count,
        resulting_line_count=resulting_line_count,
        candidates=attempts,
        timing_summary={
            "total_ms": elapsed_ms,
            "current_measurement_ms": current_measurement.timing_ms,
            "candidate_count": len(attempts),
        },
        diagnostics={
            "source_path": str(source_path),
            "target": normalized_target,
            "measurement_unit": "HWPUNIT",
        },
    )


def _run_sidecar(payload: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
    binary = _resolve_binary()
    if binary is None:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp 조판 엔진을 실행할 수 없습니다. sidecar binary가 없습니다.",
            details={
                "env": "HWP_PRETEXT_RHWP_LAYOUT_CLI",
                "expected": _candidate_binary_paths(),
            },
        )
    max_concurrency, semaphore = _sidecar_semaphore()
    wait_started_at = time.perf_counter()
    acquired = semaphore.acquire(timeout=max(0.01, float(timeout_seconds)))
    queue_wait_ms = round((time.perf_counter() - wait_started_at) * 1000.0, 3)
    if not acquired:
        raise RhwpSidecarTimeout(
            "rhwp_render_failed",
            "rhwp 조판 엔진 실행 대기 시간이 초과되었습니다.",
            details={
                "timeout_seconds": timeout_seconds,
                "max_concurrency": max_concurrency,
            },
        )
    try:
        global_wait_started_at = time.perf_counter()
        global_lease_token = _acquire_global_sidecar_slot(
            max_concurrency=max_concurrency,
            timeout_seconds=timeout_seconds,
        )
        global_queue_wait_ms = round((time.perf_counter() - global_wait_started_at) * 1000.0, 3)
        if global_lease_token is None:
            raise RhwpSidecarTimeout(
                "rhwp_render_failed",
                "rhwp 조판 엔진 전역 실행 대기 시간이 초과되었습니다.",
                details={
                    "timeout_seconds": timeout_seconds,
                    "max_concurrency": max_concurrency,
                    "scope": "global",
                },
            )
        try:
            started_at = time.perf_counter()
            completed = subprocess.run(
                [str(binary)],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RhwpSidecarTimeout(
                "rhwp_render_failed",
                "rhwp 조판 엔진 응답 시간이 초과되었습니다.",
                details={"timeout_seconds": timeout_seconds},
            ) from exc
        finally:
            _release_global_sidecar_slot(global_lease_token)
    finally:
        semaphore.release()
    elapsed_ms = round((time.perf_counter() - started_at) * 1000.0, 3)

    if completed.returncode != 0:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp 조판 엔진이 실패했습니다.",
            details={
                "returncode": completed.returncode,
                "stderr": completed.stderr[-2000:],
            },
        )
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RhwpSidecarError(
            "rhwp_render_failed",
            "rhwp 조판 엔진이 JSON이 아닌 응답을 반환했습니다.",
            details={"stdout": completed.stdout[:2000], "stderr": completed.stderr[-2000:]},
        ) from exc
    if not isinstance(data, dict):
        raise RhwpSidecarError("rhwp_render_failed", "rhwp 응답이 객체가 아닙니다.")
    if data.get("status") == "error":
        raise RhwpSidecarError(
            str(data.get("code") or "rhwp_render_failed"),
            str(data.get("message") or "rhwp 조판 엔진이 실패했습니다."),
            details=dict(data.get("details") or {}),
        )
    diagnostics = data.get("diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
        data["diagnostics"] = diagnostics
    diagnostics.setdefault("sidecar_call_ms", elapsed_ms)
    diagnostics.setdefault("sidecar_queue_wait_ms", queue_wait_ms)
    diagnostics.setdefault("sidecar_global_queue_wait_ms", global_queue_wait_ms)
    diagnostics.setdefault("sidecar_max_concurrency", max_concurrency)
    return data


def _acquire_global_sidecar_slot(
    *,
    max_concurrency: int,
    timeout_seconds: float,
) -> str | None:
    db_path = _sidecar_concurrency_db_path()
    deadline = time.monotonic() + max(0.01, float(timeout_seconds))
    token = uuid.uuid4().hex
    while time.monotonic() <= deadline:
        now = time.time()
        lease_expires_at = now + _global_lease_ttl_seconds(timeout_seconds)
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with _sidecar_lease_connection(db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=1000")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS rhwp_sidecar_leases (
                      lease_token TEXT PRIMARY KEY,
                      acquired_at REAL NOT NULL,
                      lease_expires_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "DELETE FROM rhwp_sidecar_leases WHERE lease_expires_at < ?",
                    (now,),
                )
                active_count_row = conn.execute(
                    "SELECT COUNT(*) AS active_count FROM rhwp_sidecar_leases"
                ).fetchone()
                active_count = (
                    active_count_row["active_count"]
                    if isinstance(active_count_row, dict)
                    else active_count_row[0]
                )
                if int(active_count) < max_concurrency:
                    conn.execute(
                        """
                        INSERT INTO rhwp_sidecar_leases
                        (lease_token, acquired_at, lease_expires_at)
                        VALUES (?, ?, ?)
                        """,
                        (token, now, lease_expires_at),
                    )
                    conn.commit()
                    return token
                conn.rollback()
        except Exception as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(0.025)
                continue
            raise RhwpSidecarError(
                "rhwp_render_failed",
                "rhwp 조판 엔진 전역 실행 제한을 확인하지 못했습니다.",
                details={"db_path": str(db_path), "error": str(exc)},
            ) from exc
        time.sleep(0.025)
    return None


def _release_global_sidecar_slot(lease_token: str) -> None:
    if not lease_token:
        return
    db_path = _sidecar_concurrency_db_path()
    try:
        with _sidecar_lease_connection(db_path) as conn:
            conn.execute(
                "DELETE FROM rhwp_sidecar_leases WHERE lease_token = ?",
                (lease_token,),
            )
    except Exception:
        # The lease has a TTL; keep the product path moving and let cleanup expire it.
        return


def _sidecar_lease_connection(db_path: Path):
    return sqlite3.connect(db_path, timeout=1.0)


def _sidecar_concurrency_db_path() -> Path:
    configured = os.environ.get("HWP_PRETEXT_RHWP_CONCURRENCY_DB")
    if configured:
        return Path(configured).expanduser()
    return REPO_ROOT / "output" / "editor_sessions" / "document_index.db"


def _global_lease_ttl_seconds(timeout_seconds: float) -> float:
    raw = os.environ.get("HWP_PRETEXT_RHWP_GLOBAL_LEASE_TTL_SECONDS", "")
    try:
        configured = float(raw) if raw.strip() else DEFAULT_GLOBAL_LEASE_TTL_SECONDS
    except ValueError:
        configured = DEFAULT_GLOBAL_LEASE_TTL_SECONDS
    return max(5.0, configured, float(timeout_seconds) + 5.0)


def _sidecar_semaphore() -> tuple[int, threading.BoundedSemaphore]:
    global _SIDECAR_SEMAPHORE
    limit = _sidecar_max_concurrency()
    with _SIDECAR_SEMAPHORE_LOCK:
        if _SIDECAR_SEMAPHORE is None or _SIDECAR_SEMAPHORE[0] != limit:
            _SIDECAR_SEMAPHORE = (limit, threading.BoundedSemaphore(limit))
        return _SIDECAR_SEMAPHORE


def _sidecar_max_concurrency() -> int:
    raw = os.environ.get("HWP_PRETEXT_RHWP_MAX_CONCURRENCY", "")
    try:
        value = int(raw) if raw.strip() else DEFAULT_MAX_CONCURRENCY
    except ValueError:
        value = DEFAULT_MAX_CONCURRENCY
    return max(1, value)


def _operation_timeout_seconds(env_name: str, explicit_timeout: float | None) -> float:
    if explicit_timeout is not None:
        return max(0.01, float(explicit_timeout))
    raw = os.environ.get(env_name, "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_TIMEOUT_SECONDS
    return max(0.01, value)


def _normalize_target(target: dict[str, Any]) -> dict[str, Any]:
    return {
        "section_index": target.get("section_index"),
        "paragraph_index": target.get("paragraph_index"),
        "json_path": target.get("json_path"),
        "target_text": target.get("target_text"),
        "content_start_utf16": target.get("content_start_utf16"),
    }


def _px_to_hwpunit(value: float) -> int:
    return int(round(float(value) * 75.0))


def _resolve_binary() -> Path | None:
    configured = os.environ.get("HWP_PRETEXT_RHWP_LAYOUT_CLI")
    if configured:
        candidate = Path(configured)
        return candidate if candidate.exists() and os.access(candidate, os.X_OK) else None
    for candidate in _candidate_binary_paths():
        path = Path(candidate)
        if path.exists() and os.access(path, os.X_OK):
            return path
    return None


def _candidate_binary_paths() -> list[str]:
    return [
        str(REPO_ROOT / "crates" / "rhwp_layout_cli" / "target" / "release" / "rhwp_layout_cli"),
        str(REPO_ROOT / "crates" / "rhwp_layout_cli" / "target" / "debug" / "rhwp_layout_cli"),
        str(REPO_ROOT / "target" / "release" / "rhwp_layout_cli"),
        str(REPO_ROOT / "target" / "debug" / "rhwp_layout_cli"),
    ]
