"""Local filesystem storage helpers for editor artifacts."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path


_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_storage_segment(value: object, *, fallback: str) -> str:
    """Return a path segment that cannot escape the configured storage root."""

    raw = str(value or "").strip()
    token = _SAFE_SEGMENT_RE.sub("-", raw).strip("-._")
    return token or fallback


def session_storage_prefix(
    *,
    tenant_id: str,
    user_id: str,
    session_id: str,
) -> str:
    return "/".join(
        [
            "tenants",
            safe_storage_segment(tenant_id, fallback="local_tenant"),
            "users",
            safe_storage_segment(user_id, fallback="local_user"),
            "sessions",
            safe_storage_segment(session_id, fallback="session"),
        ]
    )


def staged_attachment_storage_prefix(
    *,
    tenant_id: str,
    user_id: str,
    attachment_id: str,
) -> str:
    return "/".join(
        [
            "tenants",
            safe_storage_segment(tenant_id, fallback="local_tenant"),
            "users",
            safe_storage_segment(user_id, fallback="local_user"),
            "staging",
            safe_storage_segment(attachment_id, fallback="attachment"),
        ]
    )


class LocalFilesystemStorage:
    """Storage backend that keeps artifact bytes under one local/NAS root."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def put_bytes(self, key: str, content: bytes) -> Path:
        path = self.resolve_local_path_for_sidecar(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def put_file(self, key: str, source_path: Path) -> Path:
        path = self.resolve_local_path_for_sidecar(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, path)
        return path

    def read(self, key: str) -> bytes:
        return self.resolve_local_path_for_sidecar(key).read_bytes()

    def open(self, key: str, mode: str = "rb"):
        return self.resolve_local_path_for_sidecar(key).open(mode)

    def exists(self, key: str) -> bool:
        return self.resolve_local_path_for_sidecar(key).exists()

    def delete(self, key: str) -> None:
        path = self.resolve_local_path_for_sidecar(key)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def resolve_local_path_for_sidecar(self, key: str) -> Path:
        safe_key = self._safe_key(key)
        path = (self.root / safe_key).resolve()
        root = self.root.resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"storage key escapes session root: {key}") from exc
        return path

    def key_for_path(self, path: Path) -> str:
        resolved_path = Path(path).resolve()
        root = self.root.resolve()
        try:
            return resolved_path.relative_to(root).as_posix()
        except ValueError:
            return ""

    @staticmethod
    def _safe_key(key: str) -> Path:
        parts: list[str] = []
        for raw_part in str(key or "").replace("\\", "/").split("/"):
            part = raw_part.strip()
            if not part or part in {".", ".."}:
                continue
            parts.append(safe_storage_segment(part, fallback="item"))
        if not parts:
            raise ValueError("storage key is empty")
        return Path(*parts)


def path_is_under(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def relative_path_key(path: Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return os.path.relpath(path, root).replace(os.sep, "/")
