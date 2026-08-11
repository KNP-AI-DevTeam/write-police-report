"""Error payload helpers for durable workflow jobs."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException


class WorkflowPayloadValidationError(Exception):
    def __init__(self, *, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def generation_failure_message(detail: str) -> str:
    if detail.strip():
        return f"문서를 만들지 못했어요. {detail}"
    return "문서를 만들지 못했어요. 입력 내용과 모델 설정을 확인한 뒤 다시 시도해 주세요."


def workflow_error_payload(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, WorkflowPayloadValidationError):
        return invalid_workflow_payload_error(code=exc.code, message=exc.message)
    if isinstance(exc, HTTPException):
        message = str(exc.detail or "")
        code = f"http_{exc.status_code}"
    else:
        message = str(exc)
        code = exc.__class__.__name__
    return {
        "code": code,
        "error_code": code,
        "message": generation_failure_message(message),
        "user_message": generation_failure_message(message),
        "diagnostics": {"detail": message},
        "retryable": not isinstance(exc, HTTPException) or exc.status_code >= 500,
    }


def invalid_workflow_payload_error(*, code: str, message: str) -> dict[str, Any]:
    return {
        "code": code,
        "error_code": code,
        "message": message,
        "user_message": message,
        "diagnostics": {},
        "retryable": False,
    }
