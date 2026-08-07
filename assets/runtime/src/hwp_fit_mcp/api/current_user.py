"""Current-user resolution boundary for local API requests.

SSO integration should replace only this resolver's internals. Product code
should depend on the resolved user shape, not on a specific auth protocol.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from hwp_fit_mcp.api.render_settings import resolve_user_id

_TENANT_ID_PATTERN = re.compile(r"[^0-9A-Za-z가-힣_.-]+")
_BEARER_PATTERN = re.compile(r"^Bearer\s+(?P<token>\S+)$", re.IGNORECASE)


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    tenant_id: str = "local_tenant"
    department: str = ""
    department_path: str = ""
    team: str = ""
    role: str = "user"
    display_name: str = ""


def resolve_current_user(request: Request) -> CurrentUser:
    resolved_user = getattr(request, "current_user", None)
    if isinstance(resolved_user, CurrentUser):
        return resolved_user

    authorization = request.headers.get("authorization") or ""
    token = _bearer_token(authorization)
    if token:
        return _current_user_from_jwt(token)

    if _requires_jwt_auth():
        raise HTTPException(
            status_code=401,
            detail="로그인 정보를 확인하지 못했어요.",
        )

    if _proxy_header_auth_enabled():
        header_user_id = request.headers.get("x-hwp-pretext-user-id")
        if not str(header_user_id or "").strip():
            raise HTTPException(
                status_code=401,
                detail="로그인 정보를 확인하지 못했어요.",
            )
        return CurrentUser(
            user_id=resolve_user_id(header_user_id),
            tenant_id=_normalize_tenant_id(request.headers.get("x-hwp-pretext-tenant-id")),
            department=(request.headers.get("x-hwp-pretext-user-department") or "").strip(),
            department_path=(
                request.headers.get("x-hwp-pretext-user-department-path") or ""
            ).strip(),
            team=(request.headers.get("x-hwp-pretext-user-team") or "").strip(),
            role=(request.headers.get("x-hwp-pretext-user-role") or "user").strip() or "user",
            display_name=(request.headers.get("x-hwp-pretext-user-name") or "").strip(),
        )

    if _auth_context_required():
        raise HTTPException(
            status_code=401,
            detail="로그인 정보를 확인하지 못했어요.",
        )

    user_id = resolve_user_id(None)
    return CurrentUser(
        user_id=user_id,
        tenant_id=_normalize_tenant_id(None),
        role="user",
    )


def _requires_jwt_auth() -> bool:
    mode = (os.environ.get("HWP_PRETEXT_AUTH_MODE") or "").strip().lower()
    profile = (os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE") or "").strip().lower()
    return (
        profile == "internal-prod"
        or mode == "production"
        or os.environ.get("HWP_PRETEXT_REQUIRE_JWT") == "1"
    )


def _proxy_header_auth_enabled() -> bool:
    mode = (os.environ.get("HWP_PRETEXT_AUTH_MODE") or "").strip().lower()
    return mode in {"proxy", "sso"} and not _requires_jwt_auth()


def _auth_context_required() -> bool:
    return os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"


def _normalize_tenant_id(tenant_id: str | None) -> str:
    candidate = (tenant_id or os.environ.get("HWP_PRETEXT_TENANT_ID") or "local_tenant").strip()
    normalized = _TENANT_ID_PATTERN.sub("_", candidate).strip("._-")
    return normalized or "local_tenant"


def _bearer_token(authorization: str) -> str:
    match = _BEARER_PATTERN.match(str(authorization or "").strip())
    return match.group("token") if match else ""


def _current_user_from_jwt(token: str) -> CurrentUser:
    claims = _verify_hs256_jwt(token)
    user_id = str(claims.get("internal_user_id") or claims.get("sub") or "").strip()
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰에 사용자 식별자가 없어요.",
        )
    department = str(
        claims.get("department_display_name")
        or claims.get("department_path")
        or claims.get("department_name")
        or claims.get("department_code")
        or ""
    ).strip()
    department_path = str(claims.get("department_path") or "").strip()
    team = str(
        claims.get("department_leaf_name")
        or claims.get("team_name")
        or claims.get("department_leaf_code")
        or ""
    ).strip()
    return CurrentUser(
        user_id=resolve_user_id(user_id),
        tenant_id=_normalize_tenant_id(str(claims.get("tenant_id") or "")),
        department=department,
        department_path=department_path,
        team=team,
        role=str(claims.get("role") or "user").strip() or "user",
        display_name=str(claims.get("name") or claims.get("display_name") or "").strip(),
    )


def _verify_hs256_jwt(token: str) -> dict[str, Any]:
    secret = (os.environ.get("JWT_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=401, detail="JWT 검증 키가 설정되지 않았어요.")
    algorithm = (os.environ.get("JWT_ALGORITHM") or "HS256").strip()
    if algorithm != "HS256":
        raise HTTPException(
            status_code=401,
            detail="지원하지 않는 JWT 알고리즘이에요.",
        )
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 형식이 올바르지 않아요.",
        )
    header = _decode_jwt_json(parts[0])
    payload = _decode_jwt_json(parts[1])
    if str(header.get("alg") or "") != "HS256":
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 알고리즘이 올바르지 않아요.",
        )
    signed = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected_signature = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).digest()
    actual_signature = _decode_jwt_segment(parts[2])
    if not hmac.compare_digest(actual_signature, expected_signature):
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 서명을 확인하지 못했어요.",
        )
    _validate_registered_claims(payload)
    return payload


def _decode_jwt_json(segment: str) -> dict[str, Any]:
    try:
        value = json.loads(_decode_jwt_segment(segment).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 내용을 읽지 못했어요.",
        ) from exc
    if not isinstance(value, dict):
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 내용이 올바르지 않아요.",
        )
    return value


def _decode_jwt_segment(segment: str) -> bytes:
    try:
        padding = "=" * (-len(segment) % 4)
        return base64.urlsafe_b64decode((segment + padding).encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 형식이 올바르지 않아요.",
        ) from exc


def _validate_registered_claims(claims: dict[str, Any]) -> None:
    now = int(time.time())
    exp = claims.get("exp")
    if exp is None:
        raise HTTPException(status_code=401, detail="로그인 토큰 만료 시간이 없어요.")
    try:
        if int(exp) <= now:
            raise HTTPException(status_code=401, detail="로그인 시간이 만료되었어요.")
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 만료 시간이 올바르지 않아요.",
        ) from exc
    nbf = claims.get("nbf")
    if nbf is not None:
        try:
            if int(nbf) > now:
                raise HTTPException(
                    status_code=401,
                    detail="아직 사용할 수 없는 로그인 토큰이에요.",
                )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=401,
                detail="로그인 토큰 유효 시간이 올바르지 않아요.",
            ) from exc
    expected_issuer = (os.environ.get("JWT_ISSUER") or "").strip()
    if expected_issuer and claims.get("iss") != expected_issuer:
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 발급자를 확인하지 못했어요.",
        )
    expected_audience = (os.environ.get("JWT_AUDIENCE") or "").strip()
    if expected_audience and not _audience_matches(claims.get("aud"), expected_audience):
        raise HTTPException(
            status_code=401,
            detail="로그인 토큰 대상 서비스가 올바르지 않아요.",
        )


def _audience_matches(value: Any, expected: str) -> bool:
    if isinstance(value, str):
        return value == expected
    if isinstance(value, list):
        return expected in {str(item) for item in value}
    return False
