"""Process-local transient source attachment store.

Uploaded source files and extracted source text are kept only in memory. Any
filesystem materialization must happen in a caller-owned temporary directory and
be removed after the active operation finishes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import Any

DEFAULT_TRANSIENT_ATTACHMENT_TTL_SECONDS = 2 * 60 * 60
REATTACH_SOURCE_MESSAGE = "원문 근거를 확인하려면 원문 파일을 다시 첨부해 주세요."


@dataclass(frozen=True)
class TransientAttachment:
    attachment_id: str
    filename: str
    size_bytes: int
    content_type: str | None
    owner_user_id: str
    tenant_id: str
    scope: str
    session_id: str
    created_at: str
    expires_at: str
    content: bytes
    extract_status: str = "queued"
    warnings: list[str] = field(default_factory=list)
    extracted_text: str = ""
    is_truncated: bool = False
    original_text_chars: int = 0
    used_text_chars: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


_LOCK = RLock()
_ATTACHMENTS: dict[str, TransientAttachment] = {}


def put_transient_attachment(
    *,
    filename: str,
    content: bytes,
    content_type: str | None,
    owner_user_id: str,
    tenant_id: str,
    scope: str,
    session_id: str = "",
    ttl_seconds: int = DEFAULT_TRANSIENT_ATTACHMENT_TTL_SECONDS,
) -> TransientAttachment:
    now = datetime.now(tz=UTC)
    attachment_id = uuid.uuid4().hex[:12]
    record = TransientAttachment(
        attachment_id=attachment_id,
        filename=filename,
        size_bytes=len(content),
        content_type=content_type,
        owner_user_id=owner_user_id,
        tenant_id=tenant_id or "local_tenant",
        scope=scope,
        session_id=session_id,
        created_at=now.isoformat(),
        expires_at=(now + timedelta(seconds=max(1, ttl_seconds))).isoformat(),
        content=bytes(content),
    )
    with _LOCK:
        _purge_expired_locked(now=now)
        _ATTACHMENTS[attachment_id] = record
    return record


def get_transient_attachment(
    attachment_id: str,
    *,
    now: datetime | None = None,
) -> TransientAttachment:
    resolved_now = now or datetime.now(tz=UTC)
    with _LOCK:
        _purge_expired_locked(now=resolved_now)
        record = _ATTACHMENTS.get(attachment_id)
        if record is None:
            raise FileNotFoundError(REATTACH_SOURCE_MESSAGE)
        return record


def list_transient_attachments(
    *,
    session_id: str | None = None,
    owner_user_id: str | None = None,
    tenant_id: str | None = None,
    scopes: set[str] | None = None,
) -> list[TransientAttachment]:
    with _LOCK:
        _purge_expired_locked()
        records = list(_ATTACHMENTS.values())
    result: list[TransientAttachment] = []
    for record in records:
        if session_id is not None and record.session_id != session_id:
            continue
        if owner_user_id is not None and record.owner_user_id != owner_user_id:
            continue
        if tenant_id is not None and record.tenant_id != (tenant_id or "local_tenant"):
            continue
        if scopes is not None and record.scope not in scopes:
            continue
        result.append(record)
    return sorted(result, key=lambda item: (item.created_at, item.filename, item.attachment_id))


def update_transient_attachment(attachment_id: str, **changes: Any) -> TransientAttachment:
    with _LOCK:
        _purge_expired_locked()
        record = _ATTACHMENTS.get(attachment_id)
        if record is None:
            raise FileNotFoundError(REATTACH_SOURCE_MESSAGE)
        safe_changes = {
            key: value
            for key, value in changes.items()
            if key in TransientAttachment.__dataclass_fields__
            and key not in {"attachment_id", "created_at", "content"}
        }
        updated = replace(record, **safe_changes)
        _ATTACHMENTS[attachment_id] = updated
        return updated


def merge_transient_attachment_metadata(
    attachment_id: str,
    metadata: dict[str, Any],
) -> TransientAttachment:
    with _LOCK:
        _purge_expired_locked()
        record = _ATTACHMENTS.get(attachment_id)
        if record is None:
            raise FileNotFoundError(REATTACH_SOURCE_MESSAGE)
        merged = {**record.metadata, **metadata}
        updated = replace(record, metadata=merged)
        _ATTACHMENTS[attachment_id] = updated
        return updated


def link_transient_attachments_to_session(
    *,
    attachment_ids: list[str],
    session_id: str,
    owner_user_id: str,
    tenant_id: str,
) -> list[TransientAttachment]:
    linked: list[TransientAttachment] = []
    with _LOCK:
        _purge_expired_locked()
        for attachment_id in attachment_ids:
            record = _ATTACHMENTS.get(attachment_id)
            if record is None:
                raise FileNotFoundError(REATTACH_SOURCE_MESSAGE)
            if record.tenant_id != (tenant_id or "local_tenant"):
                raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
            if record.owner_user_id and record.owner_user_id != owner_user_id:
                raise PermissionError("이 첨부 파일에 접근할 수 없어요.")
            updated = replace(record, session_id=session_id)
            _ATTACHMENTS[attachment_id] = updated
            linked.append(updated)
    return linked


def delete_transient_attachment(attachment_id: str) -> None:
    with _LOCK:
        _ATTACHMENTS.pop(attachment_id, None)


def cleanup_transient_attachments(*, older_than: datetime | None = None) -> int:
    with _LOCK:
        if older_than is None:
            return _purge_expired_locked()
        removed = _purge_expired_locked()
        before = len(_ATTACHMENTS)
        threshold = _aware_utc(older_than)
        for attachment_id, record in list(_ATTACHMENTS.items()):
            created_at = _aware_utc(datetime.fromisoformat(record.created_at))
            if created_at < threshold:
                _ATTACHMENTS.pop(attachment_id, None)
        return removed + before - len(_ATTACHMENTS)


def clear_user_transient_attachments(*, owner_user_id: str, tenant_id: str) -> int:
    with _LOCK:
        before = len(_ATTACHMENTS)
        for attachment_id, record in list(_ATTACHMENTS.items()):
            if (
                record.owner_user_id == owner_user_id
                and record.tenant_id == (tenant_id or "local_tenant")
            ):
                _ATTACHMENTS.pop(attachment_id, None)
        return before - len(_ATTACHMENTS)


def clear_all_transient_attachments() -> None:
    with _LOCK:
        _ATTACHMENTS.clear()


def transient_attachment_usage_bytes(
    *,
    tenant_id: str,
    owner_user_id: str | None = None,
) -> tuple[int, int]:
    with _LOCK:
        _purge_expired_locked()
        records = list(_ATTACHMENTS.values())
    tenant_usage = 0
    user_usage = 0
    for record in records:
        if record.tenant_id != (tenant_id or "local_tenant"):
            continue
        tenant_usage += max(0, record.size_bytes)
        if owner_user_id is not None and record.owner_user_id == owner_user_id:
            user_usage += max(0, record.size_bytes)
    return tenant_usage, user_usage


def _purge_expired_locked(*, now: datetime | None = None) -> int:
    resolved_now = now or datetime.now(tz=UTC)
    before = len(_ATTACHMENTS)
    for attachment_id, record in list(_ATTACHMENTS.items()):
        expires_at = _aware_utc(datetime.fromisoformat(record.expires_at))
        if expires_at <= resolved_now:
            _ATTACHMENTS.pop(attachment_id, None)
    return before - len(_ATTACHMENTS)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
