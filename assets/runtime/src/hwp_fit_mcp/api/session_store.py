"""Filesystem-backed editor sessions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zipfile import ZIP_STORED, BadZipFile, ZipFile

from lxml import etree

from hwp_fit_mcp import __version__
from hwp_fit_mcp.api.document_index import (
    delete_document_generation_runs_updated_before,
    delete_document_session,
    delete_saved_document_sessions_updated_before,
    document_index_path,
    get_document_session_record,
    list_document_sessions,
    restore_document_session_record,
    upsert_document_session,
)
from hwp_fit_mcp.api.document_titles import document_title_from_payload_manifest
from hwp_fit_mcp.api.editor_runtime_policy import template_assembly_mode_for_editor_runtime
from hwp_fit_mcp.api.local_env import load_local_env
from hwp_fit_mcp.api.storage import (
    LocalFilesystemStorage,
    path_is_under,
    relative_path_key,
    session_storage_prefix,
)
from hwp_fit_mcp.editor import parse_markdown_table
from hwp_fit_mcp.editor.hwpx_asset_preserver import (
    MEDIA_CONTROL_LOCAL_NAMES,
    restore_missing_template_media,
)
from hwp_fit_mcp.editor.uploaded_hwpx_editor import (
    materialize_uploaded_hwpx_payload_to_hwpx,
)
from hwp_fit_mcp.generation.press_release import normalize_press_release_sample_payload
from hwp_fit_mcp.layout.height_estimator import estimate_hwpx_document_height
from hwp_fit_mcp.layout.line_spacing_fit import (
    materialize_line_spacing_fit_to_hwpx,
    propose_line_spacing_fit,
)
from hwp_fit_mcp.parser import build_uploaded_hwpx_payload, parse_hwpx_document
from hwp_fit_mcp.parser.hwpx_xml_parser import (
    hwpx_section_xml_names,
    read_hwpx_xml_part,
)
from hwp_fit_mcp.preview import (
    PreviewDocument,
    build_preview_document,
    get_value_by_json_path,
    set_value_by_json_path,
    trim_trailing_empty_preview_pages,
)
from hwp_fit_mcp.preview.builder import FIXED_TABLE_ROLES
from hwp_fit_mcp.runtime_paths import project_root, template_root
from hwp_fit_mcp.template_engine import (
    AssembledDocumentArtifact,
    TemplateAssemblyPlan,
    TemplateRenderOptions,
    assemble_template,
)
from hwp_fit_mcp.template_engine.major_work_table_matrix import (
    apply_major_work_table_matrix_assets,
)
from hwp_fit_mcp.templates.identity import (
    GENERAL_REPORT_TEMPLATE_ID,
    LEGACY_TEMPLATE_DIR_NAMES,
    PRESS_RELEASE_TEMPLATE_ID,
    UPLOADED_HWPX_TEMPLATE_ID,
    canonical_template_id,
    is_template_id,
)
from hwp_fit_mcp.workflows.general_report_image_appendix import (
    postprocess_general_report_image_appendix_hwpx,
    prepare_general_report_image_appendix_payload,
)
from hwp_fit_mcp.workflows.region_police_report import (
    postprocess_region_police_hwpx,
)

REPO_ROOT = project_root()
load_local_env(repo_root=REPO_ROOT)
DEFAULT_TEMPLATE_ROOT = template_root()
DEFAULT_DOCUMENT_HISTORY_RETENTION_DAYS = 7
DOCUMENT_HISTORY_RETENTION_DAYS_ENV = "HWP_PRETEXT_DOCUMENT_HISTORY_RETENTION_DAYS"


def _default_session_root() -> Path:
    configured_root = os.environ.get("HWP_PRETEXT_SESSION_ROOT", "").strip()
    if configured_root:
        return Path(configured_root)
    profile = os.environ.get("HWP_PRETEXT_PRODUCT_PROFILE", "").strip().lower()
    auth_mode = os.environ.get("HWP_PRETEXT_AUTH_MODE", "").strip().lower()
    shared_server_mode = (
        profile == "internal-prod"
        or auth_mode in {"proxy", "sso", "production"}
        or os.environ.get("HWP_PRETEXT_REQUIRE_AUTH") == "1"
    )
    if shared_server_mode:
        return Path.home() / ".local" / "share" / "hwp-pretext" / "sessions"
    return REPO_ROOT / "output" / "editor_sessions"


DEFAULT_SESSION_ROOT = _default_session_root()
DEFAULT_TUTORIAL_ASSET_ROOT = Path(__file__).resolve().parent.parent / "assets" / "tutorial"
MAX_UPLOADED_HWPX_SIZE_BYTES = 10 * 1024 * 1024
MAX_EDITOR_EXPORTED_HWPX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
HWPX_MIMETYPE = b"application/hwp+zip"
HWPX_OPF_NAMESPACE = "http://www.idpf.org/2007/opf/"
HWPX_HEAD_NAMESPACE = "http://www.hancom.co.kr/hwpml/2011/head"
HWPX_SECTION_NAMESPACE = "http://www.hancom.co.kr/hwpml/2011/section"
HWPX_CORE_NAMESPACE = "http://www.hancom.co.kr/hwpml/2011/core"
RHWP_SAVE_VERIFICATION_VERSION = "semantic-package-v1"
TEMPLATE_ASSEMBLY_SCHEMA_VERSION = "template-assembly-v1"
ASSEMBLY_BUILD_ID_ENV = "HWP_PRETEXT_ASSEMBLY_BUILD_ID"
RHWP_RUNTIME_PROVENANCE_FIELDS = (
    "rhwp_crate_version",
    "rhwp_source_commit",
    "wasm_sha256",
    "rhwp_studio_build_id",
)
EXPECTED_RHWP_RUNTIME_ENV_BY_FIELD = {
    "rhwp_crate_version": "HWP_PRETEXT_EXPECTED_RHWP_CRATE_VERSION",
    "rhwp_source_commit": "HWP_PRETEXT_EXPECTED_RHWP_SOURCE_COMMIT",
    "wasm_sha256": "HWP_PRETEXT_EXPECTED_RHWP_WASM_SHA256",
    "rhwp_studio_build_id": "HWP_PRETEXT_EXPECTED_RHWP_STUDIO_BUILD_ID",
}
_BUILD_PROVENANCE_VALUE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/@-]{0,127}$")
_SOURCE_COMMIT_PATTERN = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
HWPX_ARTIFACT_SOURCE_KINDS = frozenset({"uploaded_hwpx", "editor_exported_hwpx"})
PAYLOAD_PROJECTION_STATUSES = frozenset({"current", "stale", "failed", "unsupported"})
TUTORIAL_DOCUMENT_KINDS = frozenset({PRESS_RELEASE_TEMPLATE_ID, GENERAL_REPORT_TEMPLATE_ID})
PRESS_RELEASE_HWPX_PROJECTION_KEY = "_press_release_hwpx_projection"
PRESS_RELEASE_HWPX_PROJECTION_VERSION = "press_release_hwpx_projection_v1"
STRUCTURED_HWPX_PROJECTION_KEY = "_structured_hwpx_projection"
STRUCTURED_HWPX_PROJECTION_VERSION = "structured_hwpx_projection_v1"


@dataclass(frozen=True)
class EditorSession:
    session_id: str
    template_id: str
    session_dir: Path
    template_dir: Path
    payload_path: Path
    hwpx_path: Path
    preview_path: Path
    manifest_path: Path
    session_root: Path = DEFAULT_SESSION_ROOT
    storage_prefix: str = ""


@dataclass(frozen=True)
class EditorSessionSummary:
    session_id: str
    template_id: str
    title: str
    updated_at: str
    saved_at: str
    preview_version: str
    warning_count: int
    attachment_count: int
    model_name: str = ""
    model_provider: str = ""
    generation_mode: str = ""
    status: str = "ready"


class TutorialBundleError(RuntimeError):
    """Raised when a packaged tutorial document cannot be trusted or copied."""


@dataclass(frozen=True)
class _TutorialBundle:
    document_kind: str
    display_name: str
    sample_version: str
    template_id: str
    title: str
    template_version: str
    template_digest: str
    bundle_dir: Path
    payload_path: Path
    preview_path: Path
    hwpx_path: Path


@dataclass(frozen=True)
class _HwpxStructureSnapshot:
    section_count: int
    top_level_table_count: int
    body_table_count: int
    paragraph_count: int
    styled_paragraph_count: int
    distinct_paragraph_style_count: int
    header_footer_linesegarray_count: int
    media_control_count: int
    page_layout_signatures: tuple[tuple[tuple[str, str], ...], ...]


@dataclass(frozen=True)
class _HwpxSemanticSignature:
    part_names: tuple[str, ...]
    part_hashes: tuple[tuple[str, str], ...]


def create_session(
    *,
    template_id: str,
    payload: dict[str, Any],
    render_options: TemplateRenderOptions | None = None,
    session_root: Path = DEFAULT_SESSION_ROOT,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
    template_dir: Path | None = None,
    template_snapshot: dict[str, str] | None = None,
    progress_callback: Callable[[str], None] | None = None,
    current_user: Any | None = None,
) -> tuple[EditorSession, PreviewDocument]:
    session_id = uuid.uuid4().hex[:12]
    template_id = canonical_template_id(template_id)
    session = _make_session(
        session_id=session_id,
        template_id=template_id,
        session_root=session_root,
        template_root=template_root,
        template_dir=template_dir,
        current_user=current_user,
    )
    session.session_dir.mkdir(parents=True, exist_ok=True)
    _ensure_legacy_session_entry(session)
    _write_json(session.payload_path, payload)
    _write_json(
        session.manifest_path,
        _initial_manifest(
            session=session,
            current_user=current_user,
            template_snapshot=template_snapshot,
        ),
    )
    preview = reassemble_session(
        session,
        payload=payload,
        render_options=render_options,
        progress_callback=progress_callback,
    )
    return session, preview


def materialize_tutorial_session(
    *,
    document_kind: str,
    current_user: Any,
    reset: bool = False,
    purpose: str = "tutorial",
    session_root: Path = DEFAULT_SESSION_ROOT,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
) -> tuple[EditorSession, PreviewDocument]:
    """Open a user-owned copy of a packaged tutorial document without reassembly."""

    if purpose not in {"tutorial", "admin_example"}:
        raise ValueError(f"Unsupported tutorial session purpose: {purpose}")
    bundle = _load_tutorial_bundle(document_kind, template_root=template_root)
    user_id = str(getattr(current_user, "user_id", "") or "local_user")
    tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
    identity = f"{tenant_id}\0{user_id}\0{purpose}\0{bundle.document_kind}\0{bundle.sample_version}"
    session_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    session = _make_session(
        session_id=session_id,
        template_id=bundle.template_id,
        session_root=session_root,
        template_root=template_root,
        current_user=current_user,
    )
    existing_manifest = _safe_read_manifest(session)
    if existing_manifest:
        _require_tutorial_session_owner(
            existing_manifest,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        if not reset and _tutorial_session_is_reusable(
            session,
            existing_manifest,
            bundle=bundle,
            purpose=purpose,
        ):
            return load_session(
                session.session_id,
                session_root=session_root,
                template_root=template_root,
            ), read_preview(session)

    return _publish_tutorial_bundle(
        session=session,
        bundle=bundle,
        current_user=current_user,
        purpose=purpose,
        previous_manifest=existing_manifest,
    )


def _tutorial_asset_root() -> Path:
    configured = os.environ.get("HWP_PRETEXT_TUTORIAL_ASSET_ROOT", "").strip()
    return Path(configured) if configured else DEFAULT_TUTORIAL_ASSET_ROOT


def _load_tutorial_bundle(
    document_kind: str,
    *,
    template_root: Path,
) -> _TutorialBundle:
    kind = canonical_template_id(document_kind)
    if kind not in TUTORIAL_DOCUMENT_KINDS:
        raise TutorialBundleError("지원하지 않는 연습 문서 종류예요.")
    asset_root = _tutorial_asset_root().resolve()
    catalog_path = asset_root / "report_tutorial.v1.json"
    try:
        catalog = _read_json(catalog_path)
        if not isinstance(catalog, dict) or catalog.get("schema_version") != "report_tutorial.v1":
            raise ValueError("catalog schema mismatch")
        sample = (catalog.get("samples") or {}).get(kind)
        if not isinstance(sample, dict):
            raise ValueError(f"missing tutorial sample: {kind}")
        bundle_dir = (asset_root / str(sample.get("bundle_path") or "")).resolve()
        bundle_dir.relative_to(asset_root)
        catalog_checksums = sample.get("checksums")
        if not isinstance(catalog_checksums, dict):
            raise ValueError("catalog checksums are missing")
        for filename in ("payload.json", "preview.json", "assembled.hwpx", "manifest.json"):
            _require_tutorial_checksum(
                bundle_dir / filename,
                str(catalog_checksums.get(filename) or ""),
            )
        manifest = _read_json(bundle_dir / "manifest.json")
        if not isinstance(manifest, dict) or manifest.get("schema_version") != "tutorial_bundle.v1":
            raise ValueError("bundle schema mismatch")
        template_id = canonical_template_id(str(manifest.get("template_id") or ""))
        if template_id != kind or template_id != canonical_template_id(
            str(sample.get("template_id") or "")
        ):
            raise ValueError("bundle template mismatch")
        if str(manifest.get("sample_version") or "") != str(
            sample.get("sample_version") or ""
        ):
            raise ValueError("bundle version mismatch")
        manifest_checksums = manifest.get("checksums")
        if not isinstance(manifest_checksums, dict):
            raise ValueError("bundle checksums are missing")
        for filename in ("payload.json", "preview.json", "assembled.hwpx"):
            _require_tutorial_checksum(
                bundle_dir / filename,
                str(manifest_checksums.get(filename) or ""),
            )
        payload = _read_json(bundle_dir / "payload.json")
        if not isinstance(payload, dict):
            raise ValueError("bundle payload must be an object")
        preview = PreviewDocument.model_validate(_read_json(bundle_dir / "preview.json"))
        if canonical_template_id(preview.template_id) != template_id:
            raise ValueError("bundle preview template mismatch")
        with ZipFile(bundle_dir / "assembled.hwpx") as archive:
            if archive.testzip() is not None:
                raise ValueError("bundle HWPX is corrupt")
        template_dir = _resolve_template_dir(template_id, template_root)
        template_snapshot = _template_snapshot(template_dir)
        template_digest = str(manifest.get("template_digest") or "")
        if not template_digest or template_digest != template_snapshot.get("template_digest"):
            raise ValueError("bundle template digest mismatch")
    except (BadZipFile, FileNotFoundError, OSError, ValueError, TypeError) as exc:
        raise TutorialBundleError(
            "연습 문서 파일을 확인하지 못했어요. 관리자에게 문의해 주세요."
        ) from exc
    return _TutorialBundle(
        document_kind=kind,
        display_name=str(manifest.get("display_name") or sample.get("display_name") or ""),
        sample_version=str(manifest.get("sample_version") or ""),
        template_id=template_id,
        title=str(manifest.get("title") or preview.title or ""),
        template_version=str(manifest.get("template_version") or ""),
        template_digest=template_digest,
        bundle_dir=bundle_dir,
        payload_path=bundle_dir / "payload.json",
        preview_path=bundle_dir / "preview.json",
        hwpx_path=bundle_dir / "assembled.hwpx",
    )


def _require_tutorial_checksum(path: Path, expected: str) -> None:
    if not expected or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"tutorial checksum mismatch: {path.name}")


def _require_tutorial_session_owner(
    manifest: dict[str, Any],
    *,
    user_id: str,
    tenant_id: str,
) -> None:
    owner_user_id = str(manifest.get("owner_user_id") or manifest.get("user_id") or "")
    owner_tenant_id = str(manifest.get("tenant_id") or "local_tenant")
    if owner_user_id != user_id or owner_tenant_id != tenant_id:
        raise TutorialBundleError("연습 문서의 사용자 정보를 확인하지 못했어요.")


def _tutorial_session_is_reusable(
    session: EditorSession,
    manifest: dict[str, Any],
    *,
    bundle: _TutorialBundle,
    purpose: str,
) -> bool:
    metadata = manifest.get("generation_metadata")
    if not isinstance(metadata, dict):
        return False
    expected_source_kind = "stored_tutorial" if purpose == "tutorial" else "admin_example"
    source_kind = str(manifest.get("source_kind") or "")
    revision = manifest.get("revision")
    is_saved_editor_copy = (
        source_kind == "editor_exported_hwpx"
        and str(metadata.get("source_kind") or "") == expected_source_kind
        and str(manifest.get("source_of_truth") or "") == "hwpx_artifact"
        and isinstance(revision, int)
        and revision > 0
    )
    if (
        canonical_template_id(str(manifest.get("template_id") or "")) != bundle.template_id
        or (source_kind != expected_source_kind and not is_saved_editor_copy)
        or str(metadata.get("sample_version") or "") != bundle.sample_version
        or str(metadata.get("tutorial_kind") or "") != bundle.document_kind
        or str(metadata.get("session_purpose") or "") != purpose
    ):
        return False
    try:
        active_session = _session_with_manifest_artifact_paths(session, manifest)
        return (
            active_session.payload_path.is_file()
            and active_session.preview_path.is_file()
            and active_session.hwpx_path.is_file()
            and canonical_template_id(read_preview(active_session).template_id)
            == bundle.template_id
        )
    except (OSError, ValueError):
        return False


def _publish_tutorial_bundle(
    *,
    session: EditorSession,
    bundle: _TutorialBundle,
    current_user: Any,
    purpose: str,
    previous_manifest: dict[str, Any],
) -> tuple[EditorSession, PreviewDocument]:
    session.session_dir.mkdir(parents=True, exist_ok=True)
    _ensure_legacy_session_entry(session)
    artifact_id = f"tutorial-{uuid.uuid4().hex[:12]}"
    staging_dir = session.session_dir / f".publish-{artifact_id}"
    final_dir = _active_artifact_root(session) / artifact_id
    staging_session = _active_artifact_session(
        session,
        artifact_dir=staging_dir,
        template_dir=session.template_dir,
    )
    final_session = _active_artifact_session(
        session,
        artifact_dir=final_dir,
        template_dir=session.template_dir,
    )
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=False)
    try:
        shutil.copyfile(bundle.payload_path, staging_session.payload_path)
        shutil.copyfile(bundle.hwpx_path, staging_session.hwpx_path)
        preview = PreviewDocument.model_validate(_read_json(bundle.preview_path))
        preview = _preview_with_active_paths(
            preview,
            hwpx_path=final_session.hwpx_path,
            template_dir=final_session.template_dir,
        )
        _write_json(staging_session.preview_path, preview.model_dump(mode="json"))
        manifest = _tutorial_session_manifest(
            session=session,
            final_session=final_session,
            bundle=bundle,
            preview=preview,
            current_user=current_user,
            purpose=purpose,
            previous_manifest=previous_manifest,
        )
        _write_json(staging_session.manifest_path, manifest)
        final_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_dir.replace(final_dir)
        _write_json(session.manifest_path, manifest)
        _refresh_legacy_active_artifact_links(session, final_session)
        _upsert_session_index(session, manifest)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(final_dir, ignore_errors=True)
        raise
    for child in final_dir.parent.iterdir():
        if child != final_dir:
            shutil.rmtree(child, ignore_errors=True)
    shutil.rmtree(session.session_dir / "pending_patches", ignore_errors=True)
    return _session_with_manifest_artifact_paths(session, manifest), preview


def _tutorial_session_manifest(
    *,
    session: EditorSession,
    final_session: EditorSession,
    bundle: _TutorialBundle,
    preview: PreviewDocument,
    current_user: Any,
    purpose: str,
    previous_manifest: dict[str, Any],
) -> dict[str, Any]:
    now = datetime.now(tz=UTC).isoformat()
    user_id = str(getattr(current_user, "user_id", "") or "local_user")
    tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
    source_kind = "stored_tutorial" if purpose == "tutorial" else "admin_example"
    return {
        "session_id": session.session_id,
        "template_id": bundle.template_id,
        "template_dir": str(session.template_dir),
        "template_version": bundle.template_version,
        "template_digest": bundle.template_digest,
        "resolved_template_path": str(session.template_dir),
        "source_kind": source_kind,
        "source_filename": "",
        "source_of_truth": "template_payload",
        "payload_projection_status": "current",
        "payload_projection_revision": 0,
        "payload_projection_error": "",
        "active_artifact_id": final_session.session_dir.name,
        **_artifact_storage_keys(final_session),
        "manifest_key": _storage_key_for_path(session, session.manifest_path),
        "session_storage_key": _storage_key_for_path(session, session.session_dir),
        "payload_path": str(final_session.payload_path),
        "assembled_hwpx_path": str(final_session.hwpx_path),
        "manifest_path": str(session.manifest_path),
        "preview_path": str(final_session.preview_path),
        "preview_version": preview.preview_version,
        "status": "ready",
        "missing_reason": "",
        "missing_detected_at": "",
        "created_at": str(previous_manifest.get("created_at") or now),
        "updated_at": now,
        "saved_at": None,
        "is_saved": False,
        "runtime_provenance": _runtime_provenance(
            template_dir=session.template_dir,
            previous=previous_manifest.get("runtime_provenance"),
        ),
        "user_id": user_id,
        "owner_user_id": user_id,
        "tenant_id": tenant_id,
        "user_department": str(getattr(current_user, "department", "") or ""),
        "user_team": str(getattr(current_user, "team", "") or ""),
        "acl": {"read_user_ids": [], "write_user_ids": []},
        "revision": 0,
        "warnings": list(preview.warnings),
        "tutorial": purpose == "tutorial",
        "tutorial_kind": bundle.document_kind,
        "sample_version": bundle.sample_version,
        "generation_metadata": {
            "generation_mode": "stored_tutorial" if purpose == "tutorial" else "stored_example",
            "source_kind": source_kind,
            "tutorial_kind": bundle.document_kind,
            "sample_version": bundle.sample_version,
            "session_purpose": purpose,
        },
    }


def create_uploaded_hwpx_session(
    *,
    content: bytes,
    source_filename: str,
    session_root: Path = DEFAULT_SESSION_ROOT,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
    current_user: Any | None = None,
) -> tuple[EditorSession, PreviewDocument, dict[str, Any]]:
    if not content:
        raise ValueError("HWPX 파일이 비어 있어요. 파일을 확인한 뒤 다시 올려 주세요.")
    if len(content) > MAX_UPLOADED_HWPX_SIZE_BYTES:
        raise ValueError(
            f"HWPX 파일은 {MAX_UPLOADED_HWPX_SIZE_BYTES // (1024 * 1024)}MB까지 올릴 수 있어요."
        )
    session_id = uuid.uuid4().hex[:12]
    session = _make_session(
        session_id=session_id,
        template_id=UPLOADED_HWPX_TEMPLATE_ID,
        session_root=session_root,
        template_root=template_root,
        current_user=current_user,
    )
    session.session_dir.mkdir(parents=True, exist_ok=True)
    _ensure_legacy_session_entry(session)
    revision = 0
    artifact_id = _new_active_artifact_id(revision)
    artifact_root = _active_artifact_root(session)
    artifact_root.mkdir(parents=True, exist_ok=True)
    staging_session = _active_artifact_session(
        session,
        artifact_dir=artifact_root / f".publish-{artifact_id}",
        template_dir=session.template_dir,
    )
    final_session = _active_artifact_session(
        session,
        artifact_dir=artifact_root / artifact_id,
        template_dir=session.template_dir,
    )
    staging_session.session_dir.mkdir(parents=True, exist_ok=False)
    staging_session.hwpx_path.write_bytes(content)
    payload, structure = build_uploaded_hwpx_payload(
        staging_session.hwpx_path,
        source_filename=source_filename,
    )
    _write_json(staging_session.payload_path, _persistable_uploaded_hwpx_payload(payload))
    preview = _build_uploaded_hwpx_preview(
        session=staging_session,
        payload=payload,
        output_hwpx_path=staging_session.hwpx_path,
        source_filename=source_filename,
    )
    preview = _preview_with_active_paths(
        preview,
        hwpx_path=final_session.hwpx_path,
        template_dir=final_session.template_dir,
    )
    _write_json(staging_session.preview_path, preview.model_dump(mode="json"))

    manifest = _uploaded_hwpx_manifest(
        session=session,
        final_session=final_session,
        preview=preview,
        source_filename=source_filename,
        current_user=current_user,
        revision=revision,
    )
    _write_json(staging_session.manifest_path, manifest)
    staging_session.session_dir.replace(final_session.session_dir)
    _write_json(session.manifest_path, manifest)
    _refresh_legacy_active_artifact_links(session, final_session)
    _upsert_session_index(session, manifest)
    return _session_with_manifest_artifact_paths(session, manifest), preview, structure


def promote_editor_exported_hwpx(
    session: EditorSession,
    *,
    content: bytes,
    source_filename: str,
    increment_revision: bool = True,
    publish_lease_token: str | None = None,
    client_verification_version: str | None = None,
    client_runtime_provenance: dict[str, str] | None = None,
    save_current_user: Any | None = None,
) -> tuple[PreviewDocument, dict[str, Any], dict[str, Any]]:
    if not content:
        raise ValueError("저장할 HWPX 문서가 비어 있어요. 편집기 내용을 확인해 주세요.")
    if len(content) > MAX_UPLOADED_HWPX_SIZE_BYTES:
        raise ValueError(
            f"HWPX 문서는 {MAX_UPLOADED_HWPX_SIZE_BYTES // (1024 * 1024)}MB까지 저장할 수 있어요."
        )
    previous_manifest = _safe_read_manifest(session)
    previous_payload = read_payload(session)
    if client_verification_version not in {None, RHWP_SAVE_VERIFICATION_VERSION}:
        raise ValueError(
            "현재 편집기의 저장 검증 형식을 서버가 지원하지 않아요. 화면을 새로 연 뒤 다시 저장해 주세요."
        )
    client_verified = client_verification_version == RHWP_SAVE_VERIFICATION_VERSION
    normalized_runtime_provenance = _normalize_client_runtime_provenance(
        client_verification_version=client_verification_version,
        client_runtime_provenance=client_runtime_provenance,
    )
    _require_active_publish_lease(
        previous_manifest=previous_manifest,
        publish_lease_token=publish_lease_token,
    )
    previous_preview = read_preview(session)
    previous_hwpx_path = _path_from_manifest(
        session,
        previous_manifest,
        "assembled_hwpx_path",
        session.hwpx_path,
    )
    revision = _next_revision(previous_manifest, increment=increment_revision)
    artifact_id = _new_active_artifact_id(revision)
    artifact_root = _active_artifact_root(session)
    artifact_root.mkdir(parents=True, exist_ok=True)
    staging_dir = artifact_root / f".publish-{artifact_id}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_session = _active_artifact_session(
        session,
        artifact_dir=staging_dir,
        template_dir=session.template_dir,
    )
    final_session = _active_artifact_session(
        session,
        artifact_dir=artifact_root / artifact_id,
        template_dir=session.template_dir,
    )
    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        staging_session.hwpx_path.write_bytes(content)
        _validate_editor_exported_hwpx(staging_session.hwpx_path)
        if previous_hwpx_path.exists() and not client_verified:
            restore_missing_template_media(
                active_hwpx_path=previous_hwpx_path,
                candidate_hwpx_path=staging_session.hwpx_path,
                template_hwpx_path=session.template_dir / "template_raw.hwpx",
            )
        if not client_verified:
            _validate_editor_export_preserves_active_structure(
                session=session,
                previous_manifest=previous_manifest,
                candidate_hwpx_path=staging_session.hwpx_path,
            )
        if previous_hwpx_path.exists() and _editor_export_is_semantic_noop(
            previous_hwpx_path=previous_hwpx_path,
            candidate_hwpx_path=staging_session.hwpx_path,
        ):
            structure = _structure_for_existing_hwpx_artifact(
                previous_hwpx_path,
                source_filename=str(previous_manifest.get("source_filename") or source_filename),
            )
            shutil.rmtree(staging_dir)
            return previous_preview, previous_manifest, structure
        payload, structure = build_uploaded_hwpx_payload(
            staging_session.hwpx_path,
            source_filename=source_filename,
        )
        preview = _build_uploaded_hwpx_preview(
            session=staging_session,
            payload=payload,
            output_hwpx_path=staging_session.hwpx_path,
            source_filename=source_filename,
        )
        preview = _restore_editor_preview_side_labels(preview, previous_preview)
        projected_payload, projection_status, projection_error = (
            _editor_exported_payload_projection(
                template_id=session.template_id,
                previous_payload=previous_payload,
                hwpx_payload=payload,
                previous_preview=previous_preview,
                hwpx_preview=preview,
            )
        )
        _write_json(staging_session.payload_path, projected_payload)
        preview = _preview_with_active_paths(
            preview,
            hwpx_path=final_session.hwpx_path,
            template_dir=final_session.template_dir,
        )
        _write_json(staging_session.preview_path, preview.model_dump(mode="json"))
        generation_metadata = dict(previous_manifest.get("generation_metadata") or {})
        generation_metadata.update(
            {
                "last_editor_save_source": "rhwp_studio",
                "last_editor_save_filename": source_filename,
                "last_editor_save_verification": (
                    client_verification_version or "legacy-server-guard"
                ),
            }
        )
        saved_manifest_fields = (
            _saved_session_manifest_fields(
                previous_manifest=previous_manifest,
                current_user=save_current_user,
            )
            if save_current_user is not None
            else {}
        )
        manifest = _publish_active_artifact_bundle(
            session=session,
            staging_session=staging_session,
            final_session=final_session,
            output_hwpx_path=str(final_session.hwpx_path),
            preview=preview,
            previous_manifest=previous_manifest,
            revision=revision,
            increment_revision=increment_revision,
            candidate_manifest={
                "source_kind": "editor_exported_hwpx",
                "source_filename": source_filename,
                "source_of_truth": "hwpx_artifact",
                "payload_projection_status": projection_status,
                "payload_projection_revision": revision,
                "payload_projection_error": projection_error,
                "generation_metadata": generation_metadata,
                **saved_manifest_fields,
                "runtime_provenance": _runtime_provenance(
                    template_dir=session.template_dir,
                    previous=previous_manifest.get("runtime_provenance"),
                    client=normalized_runtime_provenance,
                    save_contract_version=client_verification_version,
                ),
            },
        )
        return preview, manifest, structure
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        raise


def _editor_export_is_semantic_noop(
    *,
    previous_hwpx_path: Path,
    candidate_hwpx_path: Path,
) -> bool:
    try:
        previous_signature = _read_hwpx_semantic_signature(previous_hwpx_path)
        candidate_signature = _read_hwpx_semantic_signature(candidate_hwpx_path)
    except Exception as exc:
        raise ValueError(
            "저장 전후 HWPX 의미 구조를 비교할 수 없어 "
            "저장 결과를 승격하지 않았어요. "
            "문서를 다시 연 뒤 저장해 주세요."
        ) from exc
    return previous_signature == candidate_signature


def _structure_for_existing_hwpx_artifact(
    hwpx_path: Path,
    *,
    source_filename: str,
) -> dict[str, Any]:
    _payload, structure = build_uploaded_hwpx_payload(
        hwpx_path,
        source_filename=source_filename,
    )
    return structure


def _validate_editor_exported_hwpx(path: Path) -> None:
    with path.open("rb") as file:
        head = file.read(512)
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError(
            "저장 결과가 HWP 이진 형식이에요. HWPX로 저장할 수 있는 편집기 경로에서 다시 시도해 주세요."
        )
    lowered = head.lstrip().lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        raise ValueError("저장 결과가 HWPX 문서가 아니에요. 편집기를 다시 연 뒤 저장해 주세요.")
    if not head.startswith(b"PK"):
        raise ValueError("저장 결과가 HWPX ZIP 문서가 아니에요. 편집기 저장 내용을 확인해 주세요.")
    try:
        with ZipFile(path) as archive:
            bad_name = archive.testzip()
            if bad_name is not None:
                raise ValueError(f"HWPX 내부 파일이 손상됐어요: {bad_name}")
            infos = archive.infolist()
            names_in_order = [info.filename for info in infos]
            names = set(names_in_order)
            if len(names) != len(names_in_order):
                raise ValueError("저장 결과 HWPX에 이름이 중복된 내부 파일이 있어요.")
            unsafe_name = next(
                (name for name in names_in_order if not _is_safe_hwpx_part_name(name)),
                None,
            )
            if unsafe_name is not None:
                raise ValueError(
                    f"저장 결과 HWPX에 안전하지 않은 내부 경로가 있어요: {unsafe_name}"
                )
            if any(info.flag_bits & 0x1 for info in infos):
                raise ValueError("암호화된 내부 파일이 있는 HWPX는 세션에 저장할 수 없어요.")
            uncompressed_bytes = sum(info.file_size for info in infos)
            if uncompressed_bytes > MAX_EDITOR_EXPORTED_HWPX_UNCOMPRESSED_BYTES:
                raise ValueError(
                    "저장 결과 HWPX의 압축 해제 크기가 "
                    f"{MAX_EDITOR_EXPORTED_HWPX_UNCOMPRESSED_BYTES // (1024 * 1024)}MB 제한을 넘었어요."
                )
            if not infos or infos[0].filename != "mimetype" or infos[0].compress_type != ZIP_STORED:
                raise ValueError("저장 결과의 HWPX mimetype 항목 순서나 압축 방식이 올바르지 않아요.")
            if archive.read("mimetype") != HWPX_MIMETYPE:
                raise ValueError("저장 결과의 HWPX mimetype 값이 올바르지 않아요.")
            _validate_editor_exported_hwpx_package_contract(archive, names, path)
    except BadZipFile as exc:
        raise ValueError("저장 결과 HWPX 압축 파일을 열 수 없어요. 편집기 저장 내용을 확인해 주세요.") from exc


def _validate_editor_exported_hwpx_package_contract(
    archive: ZipFile,
    names: set[str],
    path: Path,
) -> None:
    required = {"Contents/content.hpf", "Contents/header.xml"}
    if not required <= names:
        raise ValueError("저장 결과에 필요한 HWPX manifest나 머리글 파일이 없어요.")

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )
    try:
        content_root = etree.fromstring(archive.read("Contents/content.hpf"), parser=parser)
        header_root = etree.fromstring(archive.read("Contents/header.xml"), parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError("저장 결과의 HWPX manifest나 머리글 XML을 읽을 수 없어요.") from exc

    if etree.QName(content_root).text != f"{{{HWPX_OPF_NAMESPACE}}}package":
        raise ValueError("저장 결과의 HWPX manifest 네임스페이스가 올바르지 않아요.")
    if etree.QName(header_root).text != f"{{{HWPX_HEAD_NAMESPACE}}}head":
        raise ValueError("저장 결과의 HWPX 머리글 네임스페이스가 올바르지 않아요.")
    for intent in header_root.xpath(".//*[local-name()='intent']"):
        if etree.QName(intent).namespace != HWPX_CORE_NAMESPACE:
            raise ValueError(
                "저장 결과의 HWPX 문단 들여쓰기 네임스페이스가 올바르지 않아요."
            )

    item_by_id: dict[str, str] = {}
    for item in content_root.xpath("./opf:manifest/opf:item", namespaces={"opf": HWPX_OPF_NAMESPACE}):
        item_id = str(item.get("id") or "").strip()
        href = str(item.get("href") or "").strip()
        if not item_id or not href or item_id in item_by_id:
            raise ValueError("저장 결과의 HWPX manifest 항목 ID나 경로가 올바르지 않아요.")
        if not _is_safe_hwpx_part_name(href):
            raise ValueError(f"저장 결과의 HWPX manifest 경로가 안전하지 않아요: {href}")
        if href not in names:
            raise ValueError(f"저장 결과의 HWPX manifest가 없는 내부 파일을 참조해요: {href}")
        item_by_id[item_id] = href

    spine_hrefs: list[str] = []
    for item_ref in content_root.xpath("./opf:spine/opf:itemref", namespaces={"opf": HWPX_OPF_NAMESPACE}):
        item_id = str(item_ref.get("idref") or "").strip()
        href = item_by_id.get(item_id)
        if href is None:
            raise ValueError(f"저장 결과의 HWPX spine이 없는 manifest 항목을 참조해요: {item_id}")
        spine_hrefs.append(href)

    section_names = hwpx_section_xml_names(archive, path)
    spine_sections = [href for href in spine_hrefs if href in section_names]
    if not section_names or set(spine_sections) != set(section_names):
        raise ValueError("저장 결과의 HWPX manifest와 본문 section 연결이 일치하지 않아요.")

    for section_name in section_names:
        try:
            section_root = etree.fromstring(archive.read(section_name), parser=parser)
        except etree.XMLSyntaxError as exc:
            raise ValueError(f"저장 결과의 HWPX 본문 XML을 읽을 수 없어요: {section_name}") from exc
        if etree.QName(section_root).text != f"{{{HWPX_SECTION_NAMESPACE}}}sec":
            raise ValueError(f"저장 결과의 HWPX 본문 네임스페이스가 올바르지 않아요: {section_name}")


def _read_hwpx_semantic_signature(path: Path) -> _HwpxSemanticSignature:
    with ZipFile(path) as archive:
        part_names = tuple(sorted(name for name in archive.namelist() if not name.endswith("/")))
        part_hashes = tuple(
            (name, hashlib.sha256(_semantic_hwpx_part_bytes(name, archive.read(name))).hexdigest())
            for name in part_names
        )
    return _HwpxSemanticSignature(part_names=part_names, part_hashes=part_hashes)


def _semantic_hwpx_part_bytes(part_name: str, payload: bytes) -> bytes:
    if not _is_semantic_hwpx_xml_part(part_name):
        return payload
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        remove_blank_text=False,
        huge_tree=False,
    )
    root = etree.fromstring(payload, parser=parser)
    if part_name.startswith("Contents/section") and part_name.endswith(".xml"):
        _remove_hwpx_layout_provenance(root)
    return etree.tostring(root, method="c14n", exclusive=True, with_comments=False)


def _is_semantic_hwpx_xml_part(part_name: str) -> bool:
    return (
        part_name == "Contents/header.xml"
        or part_name == "Contents/content.hpf"
        or (part_name.startswith("Contents/section") and part_name.endswith(".xml"))
        or part_name.endswith(".xml")
    )


def _remove_hwpx_layout_provenance(root: etree._Element) -> None:
    for element in list(root.iter()):
        if _hwpx_local_name(element) == "linesegarray":
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
    for run in list(root.iter()):
        if _hwpx_local_name(run) != "run" or _run_has_semantic_hwpx_content(run):
            continue
        parent = run.getparent()
        if parent is not None:
            parent.remove(run)


def _run_has_semantic_hwpx_content(run: etree._Element) -> bool:
    for child in run:
        if _hwpx_local_name(child) != "t":
            return True
        if len(child):
            return True
        if _hwpx_text_node_content(child):
            return True
    return False


def _hwpx_text_node_content(element: etree._Element) -> str:
    return "".join(element.itertext())


def _is_safe_hwpx_part_name(name: str) -> bool:
    if not name or name.startswith(("/", "\\")) or "\\" in name:
        return False
    components = name.rstrip("/").split("/")
    return bool(components) and all(component not in {"", ".", ".."} for component in components)


def _validate_editor_export_preserves_active_structure(
    *,
    session: EditorSession,
    previous_manifest: dict[str, Any],
    candidate_hwpx_path: Path,
) -> None:
    previous_hwpx_path = _path_from_manifest(
        session,
        previous_manifest,
        "assembled_hwpx_path",
        session.hwpx_path,
    )
    if not previous_hwpx_path.exists():
        raise ValueError(
            "기존 HWPX 문서를 찾지 못해 저장 결과를 검증하지 못했어요. "
            "문서를 다시 연 뒤 저장해 주세요."
        )
    if _same_path(previous_hwpx_path, candidate_hwpx_path):
        return
    try:
        previous = _read_hwpx_structure_snapshot(previous_hwpx_path)
    except Exception as exc:
        raise ValueError(
            "기존 HWPX 구조를 확인할 수 없어 저장 결과를 검증하지 못했어요. "
            "문서를 다시 연 뒤 저장해 주세요."
        ) from exc
    try:
        candidate = _read_hwpx_structure_snapshot(candidate_hwpx_path)
    except Exception as exc:
        raise ValueError(
            "저장 결과의 HWPX 구조를 확인할 수 없어요. 편집기 저장 내용을 확인해 주세요."
        ) from exc

    missing: list[str] = []
    if previous.body_table_count > 0 and candidate.body_table_count == 0:
        missing.append("본문 표 구조")
    elif previous.top_level_table_count > 0 and candidate.top_level_table_count == 0:
        missing.append("표 구조")
    if previous.page_layout_signatures and not candidate.page_layout_signatures:
        missing.append("용지 크기와 여백")
    if previous.styled_paragraph_count > 0 and candidate.styled_paragraph_count == 0:
        missing.append("문단 속성")
    elif (
        previous.distinct_paragraph_style_count > 1
        and candidate.distinct_paragraph_style_count <= 1
    ):
        missing.append("문단 속성")
    if (
        previous.header_footer_linesegarray_count > 0
        and candidate.header_footer_linesegarray_count
        < previous.header_footer_linesegarray_count
    ):
        missing.append("머리말/꼬리말 줄 배치")
    if previous.media_control_count > candidate.media_control_count:
        missing.append("그림/도형")

    if not missing:
        return
    missing_text = ", ".join(dict.fromkeys(missing))
    raise ValueError(
        "저장 결과에서 기존 HWPX의 "
        f"{missing_text}가 보존되지 않았어요. "
        "원본 문서를 유지했으니 편집기를 다시 연 뒤 저장해 주세요."
    )


def _read_hwpx_structure_snapshot(path: Path) -> _HwpxStructureSnapshot:
    with ZipFile(path) as archive:
        section_names = hwpx_section_xml_names(archive, path)
        section_roots = [read_hwpx_xml_part(archive, name) for name in section_names]

    top_level_table_count = 0
    body_table_count = 0
    paragraph_count = 0
    styled_paragraph_count = 0
    header_footer_linesegarray_count = 0
    media_control_count = 0
    paragraph_style_signatures: set[tuple[str, str]] = set()
    page_layout_signatures: list[tuple[tuple[str, str], ...]] = []

    for section_root in section_roots:
        for table in _iter_hwpx_elements(section_root, "tbl"):
            if _hwpx_ancestor_by_local_name(table, "tbl") is not None:
                continue
            top_level_table_count += 1
            if (
                _hwpx_ancestor_by_local_name(table, "header") is None
                and _hwpx_ancestor_by_local_name(table, "footer") is None
            ):
                body_table_count += 1
        for paragraph in _iter_hwpx_elements(section_root, "p"):
            paragraph_count += 1
            paragraph_style = (
                str(paragraph.get("paraPrIDRef") or ""),
                str(paragraph.get("styleIDRef") or ""),
            )
            if any(paragraph_style):
                styled_paragraph_count += 1
                paragraph_style_signatures.add(paragraph_style)
        for linesegarray in _iter_hwpx_elements(section_root, "linesegarray"):
            if (
                _hwpx_ancestor_by_local_name(linesegarray, "header") is not None
                or _hwpx_ancestor_by_local_name(linesegarray, "footer") is not None
            ):
                header_footer_linesegarray_count += 1
        for element in section_root.iter():
            if _hwpx_local_name(element) not in MEDIA_CONTROL_LOCAL_NAMES:
                continue
            if any(
                _hwpx_local_name(ancestor) in MEDIA_CONTROL_LOCAL_NAMES
                for ancestor in element.iterancestors()
            ):
                continue
            media_control_count += 1
        page_layout_signatures.extend(_hwpx_page_layout_signatures(section_root))

    return _HwpxStructureSnapshot(
        section_count=len(section_roots),
        top_level_table_count=top_level_table_count,
        body_table_count=body_table_count,
        paragraph_count=paragraph_count,
        styled_paragraph_count=styled_paragraph_count,
        distinct_paragraph_style_count=len(paragraph_style_signatures),
        header_footer_linesegarray_count=header_footer_linesegarray_count,
        media_control_count=media_control_count,
        page_layout_signatures=tuple(page_layout_signatures),
    )


def _iter_hwpx_elements(root: Any, local_name: str) -> list[Any]:
    return [element for element in root.iter() if _hwpx_local_name(element) == local_name]


def _hwpx_page_layout_signatures(root: Any) -> list[tuple[tuple[str, str], ...]]:
    signatures: list[tuple[tuple[str, str], ...]] = []
    for section_properties in _iter_hwpx_elements(root, "secPr"):
        page_properties = _hwpx_child_by_local_name(section_properties, "pagePr")
        if page_properties is None:
            continue
        margin = _hwpx_child_by_local_name(page_properties, "margin")
        column = _hwpx_child_by_local_name(section_properties, "colPr")
        signatures.append(
            (
                *_hwpx_attr_signature(
                    "page",
                    page_properties,
                    ("width", "height", "landscape"),
                ),
                *_hwpx_attr_signature(
                    "margin",
                    margin,
                    ("top", "right", "bottom", "left", "header", "footer", "gutter"),
                ),
                *_hwpx_attr_signature(
                    "column",
                    column,
                    ("colCount", "sameSz", "sameGap"),
                ),
            )
        )
    return signatures


def _hwpx_attr_signature(
    prefix: str,
    element: Any | None,
    names: tuple[str, ...],
) -> tuple[tuple[str, str], ...]:
    return tuple(
        (
            f"{prefix}.{name}",
            str(element.get(name) or "") if element is not None else "",
        )
        for name in names
    )


def _hwpx_child_by_local_name(element: Any, local_name: str) -> Any | None:
    for child in element:
        if _hwpx_local_name(child) == local_name:
            return child
    return None


def _hwpx_ancestor_by_local_name(element: Any, local_name: str) -> Any | None:
    current = element.getparent()
    while current is not None:
        if _hwpx_local_name(current) == local_name:
            return current
        current = current.getparent()
    return None


def _hwpx_local_name(element: Any) -> str:
    try:
        return etree.QName(element).localname
    except (TypeError, ValueError):
        return ""


def load_session(
    session_id: str,
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
) -> EditorSession:
    manifest_path = _find_session_manifest_path(session_id, session_root=session_root)
    if not manifest_path.exists():
        raise FileNotFoundError(f"Editor session not found: {session_id}")
    manifest = _read_json(manifest_path)
    session = _make_session(
        session_id=session_id,
        template_id=canonical_template_id(manifest["template_id"]),
        session_root=session_root,
        template_root=template_root,
        session_dir=manifest_path.parent,
    )
    resolved_template_path = str(manifest.get("resolved_template_path") or "").strip()
    if resolved_template_path:
        template_dir = Path(resolved_template_path)
        if template_dir.exists():
            session = EditorSession(
                session_id=session.session_id,
                template_id=session.template_id,
                session_dir=session.session_dir,
                template_dir=template_dir,
                payload_path=session.payload_path,
                hwpx_path=session.hwpx_path,
                preview_path=session.preview_path,
                manifest_path=session.manifest_path,
                session_root=session.session_root,
                storage_prefix=session.storage_prefix,
            )
    return _session_with_manifest_artifact_paths(session, manifest)


def list_sessions(
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    saved_only: bool = True,
    user_id: str | None = None,
    tenant_id: str | None = None,
    limit: int = 100,
) -> list[EditorSessionSummary]:
    if saved_only:
        indexed = list_document_sessions(
            document_index_path(session_root),
            user_id=user_id,
            tenant_id=tenant_id,
            limit=limit,
        )
        if indexed:
            return [
                EditorSessionSummary(
                    session_id=str(item.get("session_id") or ""),
                    template_id=canonical_template_id(str(item.get("template_id") or "")),
                    title=str(item.get("title") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                    saved_at=str(item.get("saved_at") or ""),
                    preview_version=str(item.get("preview_version") or ""),
                    warning_count=int(item.get("warning_count") or 0),
                    attachment_count=int(item.get("attachment_count") or 0),
                    model_name=str(item.get("model_name") or ""),
                    model_provider=str(item.get("model_provider") or ""),
                    generation_mode=str(item.get("generation_mode") or ""),
                    status=str(item.get("status") or "ready"),
                )
                for item in indexed
            ]
        if user_id is not None or tenant_id is not None:
            return []
    if not session_root.exists():
        return []
    summaries: list[EditorSessionSummary] = []
    for manifest_path in session_root.glob("*/manifest.json"):
        try:
            manifest = _read_json(manifest_path)
        except Exception:
            continue
        saved_at = str(manifest.get("saved_at") or "")
        if saved_only and not saved_at:
            continue
        summaries.append(
            EditorSessionSummary(
                session_id=str(manifest.get("session_id") or manifest_path.parent.name),
                template_id=canonical_template_id(str(manifest.get("template_id") or "")),
                title=_session_title_from_manifest(manifest, manifest_path.parent),
                updated_at=saved_at or str(manifest.get("updated_at") or ""),
                saved_at=saved_at,
                preview_version=str(manifest.get("preview_version") or ""),
                warning_count=len(manifest.get("warnings") or []),
                attachment_count=_attachment_count(manifest_path.parent),
                model_name=str((manifest.get("generation_metadata") or {}).get("model_name") or ""),
                model_provider=str(
                    (manifest.get("generation_metadata") or {}).get("model_provider") or ""
                ),
                generation_mode=str(
                    (manifest.get("generation_metadata") or {}).get("generation_mode") or ""
                ),
                status=str(manifest.get("status") or "ready"),
            )
        )
    return sorted(summaries, key=lambda item: item.updated_at, reverse=True)[: max(1, min(500, int(limit or 100)))]


def read_manifest(session: EditorSession) -> dict[str, Any]:
    return _read_json(session.manifest_path)


def runtime_build_diagnostic_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    expected = {
        field: os.environ.get(env_name, "").strip()
        for field, env_name in EXPECTED_RHWP_RUNTIME_ENV_BY_FIELD.items()
        if os.environ.get(env_name, "").strip()
    }
    raw_actual = manifest.get("runtime_provenance")
    actual = {
        field: str(raw_actual.get(field) or "").strip()
        for field in RHWP_RUNTIME_PROVENANCE_FIELDS
        if isinstance(raw_actual, dict) and str(raw_actual.get(field) or "").strip()
    }
    differing_fields = [
        field
        for field, expected_value in expected.items()
        if actual.get(field) and actual[field].lower() != expected_value.lower()
    ]
    if not expected:
        status = "unconfigured"
    elif any(field not in actual for field in expected):
        status = "actual_unknown"
    elif differing_fields:
        status = "different"
    else:
        status = "matched"
    return {
        "status": status,
        "expected": expected,
        "actual": actual,
        "differing_fields": differing_fields,
        "first_mismatch_path": "",
        "blocking": False,
    }


def payload_projection_info_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    status = str(manifest.get("payload_projection_status") or "current").strip().lower()
    if status not in PAYLOAD_PROJECTION_STATUSES:
        status = "current"
    revision = _coerce_projection_revision(manifest.get("payload_projection_revision"))
    error = str(manifest.get("payload_projection_error") or "").strip()
    return {
        "status": status,
        "revision": revision,
        "error": error,
        "user_message": _payload_projection_user_message(status=status, error=error),
    }


def source_of_truth_from_manifest(manifest: dict[str, Any]) -> str:
    value = str(manifest.get("source_of_truth") or "").strip()
    if value in {"template_payload", "hwpx_artifact"}:
        return value
    source_kind = str(manifest.get("source_kind") or "").strip()
    return "hwpx_artifact" if source_kind in HWPX_ARTIFACT_SOURCE_KINDS else "template_payload"


def read_active_hwpx_path(session: EditorSession) -> Path:
    manifest = _safe_read_manifest(session)
    return _path_from_manifest(
        session,
        manifest,
        "assembled_hwpx_path",
        session.hwpx_path,
    )


def save_session(session: EditorSession, *, current_user: Any | None = None) -> dict[str, Any]:
    manifest = read_manifest(session)
    saved_at = datetime.now(tz=UTC).isoformat()
    manifest["saved_at"] = saved_at
    manifest["updated_at"] = saved_at
    manifest["is_saved"] = True
    manifest["status"] = "ready"
    manifest["missing_reason"] = ""
    manifest["missing_detected_at"] = ""
    if current_user is not None:
        manifest["user_id"] = str(getattr(current_user, "user_id", "") or "")
        manifest["owner_user_id"] = str(
            manifest.get("owner_user_id") or getattr(current_user, "user_id", "") or ""
        )
        manifest["tenant_id"] = str(getattr(current_user, "tenant_id", "") or "local_tenant")
        manifest["user_department"] = str(getattr(current_user, "department", "") or "")
        manifest["user_team"] = str(getattr(current_user, "team", "") or "")
    _write_json(session.manifest_path, manifest)
    _upsert_session_index(session, manifest)
    prune_superseded_hwpx_artifacts(session)
    return manifest


def delete_session(
    session_id: str,
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
) -> None:
    session = load_session(session_id, session_root=session_root)
    session_dir = session.session_dir
    manifest_path = session_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Editor session not found: {session_id}")
    legacy_dir = session_root / session_id
    if legacy_dir.is_symlink():
        legacy_dir.unlink()
    if session_dir.is_symlink():
        session_dir.unlink()
    else:
        shutil.rmtree(session_dir)
    delete_document_session(document_index_path(session_root), session_id)


def document_history_retention_days() -> int:
    raw_value = os.environ.get(DOCUMENT_HISTORY_RETENTION_DAYS_ENV, "").strip()
    if not raw_value:
        return DEFAULT_DOCUMENT_HISTORY_RETENTION_DAYS
    try:
        return max(1, int(raw_value))
    except ValueError:
        return DEFAULT_DOCUMENT_HISTORY_RETENTION_DAYS


def prune_expired_history_sessions(
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> int:
    cutoff = _document_history_cutoff(now=now, retention_days=retention_days)
    deleted_count = 0
    for manifest_path in _session_manifest_paths(session_root):
        try:
            manifest = _read_json(manifest_path)
        except Exception:
            continue
        if not str(manifest.get("saved_at") or "").strip():
            continue
        history_at = _manifest_datetime(
            manifest.get("updated_at") or manifest.get("saved_at") or manifest.get("created_at")
        )
        if history_at is None or history_at >= cutoff:
            continue
        session_id = str(manifest.get("session_id") or manifest_path.parent.name)
        try:
            delete_session(session_id, session_root=session_root)
        except FileNotFoundError:
            delete_document_session(document_index_path(session_root), session_id)
        deleted_count += 1
    deleted_count += delete_saved_document_sessions_updated_before(
        document_index_path(session_root),
        cutoff.isoformat(),
    )
    return deleted_count


def prune_expired_generation_runs(
    *,
    session_root: Path = DEFAULT_SESSION_ROOT,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> int:
    cutoff = _document_history_cutoff(now=now, retention_days=retention_days)
    return delete_document_generation_runs_updated_before(
        document_index_path(session_root),
        cutoff.isoformat(),
    )


def update_session_generation_metadata(
    session: EditorSession,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    manifest = read_manifest(session)
    existing = dict(manifest.get("generation_metadata") or {})
    manifest["generation_metadata"] = _sanitize_generation_metadata(
        {**existing, **metadata}
    )
    _write_json(session.manifest_path, manifest)
    _upsert_session_index(session, manifest)
    return manifest


def update_session_acl(
    session: EditorSession,
    *,
    read_user_ids: list[str],
    write_user_ids: list[str],
) -> dict[str, Any]:
    manifest = read_manifest(session)
    owner_user_id = str(manifest.get("owner_user_id") or manifest.get("user_id") or "").strip()
    normalized_write = _normalize_acl_user_ids(write_user_ids, owner_user_id=owner_user_id)
    normalized_read = _normalize_acl_user_ids(
        [*read_user_ids, *normalized_write],
        owner_user_id=owner_user_id,
    )
    manifest["acl"] = {
        "read_user_ids": normalized_read,
        "write_user_ids": normalized_write,
        "updated_at": datetime.now(tz=UTC).isoformat(),
    }
    _write_json(session.manifest_path, manifest)
    _upsert_session_index(session, manifest)
    return manifest


def read_payload(session: EditorSession) -> dict[str, Any]:
    if _is_hwpx_artifact_session(session):
        manifest = _safe_read_manifest(session)
        if str(manifest.get("source_kind") or "") == "editor_exported_hwpx":
            stored_payload = _read_json(
                _path_from_manifest(
                    session,
                    manifest,
                    "payload_path",
                    session.payload_path,
                )
            )
            if isinstance(
                stored_payload.get(PRESS_RELEASE_HWPX_PROJECTION_KEY), dict
            ) or isinstance(stored_payload.get(STRUCTURED_HWPX_PROJECTION_KEY), dict):
                return stored_payload
        source_filename = str(manifest.get("source_filename") or "")
        hwpx_path = _path_from_manifest(
            session,
            manifest,
            "assembled_hwpx_path",
            session.hwpx_path,
        )
        payload, _structure = build_uploaded_hwpx_payload(
            hwpx_path,
            source_filename=source_filename,
        )
        return payload
    return _read_json(_manifest_artifact_path(session, "payload_path", session.payload_path))


def read_preview(session: EditorSession) -> PreviewDocument:
    preview = PreviewDocument.model_validate(
        _read_json(_manifest_artifact_path(session, "preview_path", session.preview_path))
    )
    return preview.model_copy(
        update={
            "template_id": canonical_template_id(preview.template_id),
            "pages": trim_trailing_empty_preview_pages(preview.pages),
        }
    )


def prune_superseded_hwpx_artifacts(session: EditorSession) -> int:
    """Remove materialized HWPX files for inactive active-artifact revisions."""

    try:
        manifest = read_manifest(session)
    except Exception:
        return 0
    active_hwpx_path = _path_from_manifest(
        session,
        manifest,
        "assembled_hwpx_path",
        session.hwpx_path,
    )
    if not active_hwpx_path.exists():
        return 0
    artifact_root = _active_artifact_root(session)
    if not artifact_root.exists():
        return 0
    removed_count = 0
    for hwpx_path in sorted(artifact_root.glob("*/assembled.hwpx")):
        if _same_path(hwpx_path, active_hwpx_path):
            continue
        try:
            hwpx_path.unlink()
        except FileNotFoundError:
            continue
        removed_count += 1
    return removed_count


def reassemble_session(
    session: EditorSession,
    *,
    payload: dict[str, Any] | None = None,
    render_options: TemplateRenderOptions | None = None,
    progress_callback: Callable[[str], None] | None = None,
    increment_revision: bool = False,
    publish_lease_token: str | None = None,
) -> PreviewDocument:
    resolved_payload = payload if payload is not None else read_payload(session)
    resolved_payload = _prepare_payload_for_template(session, resolved_payload)
    resolved_render_options = _normalize_render_options(render_options)
    if resolved_render_options is None:
        resolved_render_options = TemplateRenderOptions(include_header_table=True)
    if "include_header_table" not in resolved_render_options.model_fields_set:
        resolved_render_options = resolved_render_options.model_copy(
            update={"include_header_table": True}
        )
    previous_manifest = _safe_read_manifest(session)
    _require_active_publish_lease(
        previous_manifest=previous_manifest,
        publish_lease_token=publish_lease_token,
    )
    revision = _next_revision(previous_manifest, increment=increment_revision)
    artifact_id = _new_active_artifact_id(revision)
    artifact_root = _active_artifact_root(session)
    artifact_root.mkdir(parents=True, exist_ok=True)
    staging_dir = artifact_root / f".publish-{artifact_id}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_session = _active_artifact_session(
        session,
        artifact_dir=staging_dir,
        template_dir=session.template_dir,
    )
    final_session = _active_artifact_session(
        session,
        artifact_dir=artifact_root / artifact_id,
        template_dir=session.template_dir,
    )
    staging_dir.mkdir(parents=True, exist_ok=False)
    _write_json(staging_session.payload_path, resolved_payload)
    if progress_callback is not None:
        progress_callback("assembling")
    artifact = assemble_template(
        staging_session.template_dir,
        resolved_payload,
        output_path=staging_session.hwpx_path,
        render_options=resolved_render_options,
        assembly_mode=template_assembly_mode_for_editor_runtime(),
    )
    artifact = _postprocess_artifact_for_template(
        session=staging_session,
        artifact=artifact,
        payload=resolved_payload,
    )
    if progress_callback is not None:
        progress_callback("rendering")
    preview = build_preview_document(
        template_id=session.template_id,
        payload=resolved_payload,
        artifact=artifact,
        template_dir=staging_session.template_dir,
        render_options=resolved_render_options,
    )
    preview = _preview_with_active_paths(
        preview,
        hwpx_path=final_session.hwpx_path,
        template_dir=final_session.template_dir,
    )
    _write_json(staging_session.preview_path, preview.model_dump(mode="json"))
    _publish_active_artifact_bundle(
        session=session,
        staging_session=staging_session,
        final_session=final_session,
        output_hwpx_path=str(final_session.hwpx_path),
        preview=preview,
        previous_manifest=previous_manifest,
        revision=revision,
        increment_revision=increment_revision,
    )
    return preview


def promote_candidate_preview_artifact(
    session: EditorSession,
    *,
    candidate_artifact_id: str,
    after_payload: dict[str, Any],
    increment_revision: bool = False,
    publish_lease_token: str | None = None,
) -> PreviewDocument | None:
    """Promote a persisted pending preview artifact into the active session."""

    candidate_session = _pending_candidate_session(
        session,
        candidate_artifact_id=candidate_artifact_id,
    )
    if not (
        candidate_session.payload_path.exists()
        and candidate_session.hwpx_path.exists()
        and candidate_session.preview_path.exists()
        and candidate_session.manifest_path.exists()
    ):
        return None
    try:
        candidate_payload = _read_json(candidate_session.payload_path)
    except Exception:
        return None
    prepared_after_payload = _prepare_payload_for_template(session, after_payload)
    if not _is_hwpx_artifact_session(session) and candidate_payload != prepared_after_payload:
        return None

    previous_manifest = _safe_read_manifest(session)
    _require_active_publish_lease(
        previous_manifest=previous_manifest,
        publish_lease_token=publish_lease_token,
    )
    revision = _next_revision(previous_manifest, increment=increment_revision)
    artifact_id = _new_active_artifact_id(revision)
    artifact_root = _active_artifact_root(session)
    artifact_root.mkdir(parents=True, exist_ok=True)
    staging_dir = artifact_root / f".publish-{artifact_id}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_session = _active_artifact_session(
        session,
        artifact_dir=staging_dir,
        template_dir=session.template_dir,
    )
    final_session = _active_artifact_session(
        session,
        artifact_dir=artifact_root / artifact_id,
        template_dir=session.template_dir,
    )
    staging_dir.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(candidate_session.payload_path, staging_session.payload_path)
    shutil.copyfile(candidate_session.hwpx_path, staging_session.hwpx_path)
    preview = PreviewDocument.model_validate(_read_json(candidate_session.preview_path))
    preview = _preview_with_active_paths(
        preview,
        hwpx_path=final_session.hwpx_path,
        template_dir=final_session.template_dir,
    )
    _write_json(staging_session.preview_path, preview.model_dump(mode="json"))
    candidate_manifest = _read_json(candidate_session.manifest_path)
    _publish_active_artifact_bundle(
        session=session,
        staging_session=staging_session,
        final_session=final_session,
        output_hwpx_path=str(final_session.hwpx_path),
        preview=preview,
        previous_manifest=previous_manifest,
        revision=revision,
        increment_revision=increment_revision,
        candidate_manifest=candidate_manifest,
    )
    return preview


def build_candidate_preview(
    session: EditorSession,
    *,
    payload: dict[str, Any],
    render_options: TemplateRenderOptions | None = None,
    candidate_artifact_id: str | None = None,
) -> PreviewDocument:
    """Build a preview for a candidate payload without mutating session artifacts."""

    prepared_payload = _prepare_payload_for_template(session, payload)
    if _is_hwpx_artifact_session(session):
        return _build_uploaded_hwpx_candidate_preview(
            session,
            requested_payload=prepared_payload,
            candidate_artifact_id=candidate_artifact_id,
        )
    resolved_render_options = _normalize_render_options(render_options)
    if resolved_render_options is None:
        resolved_render_options = TemplateRenderOptions(include_header_table=True)
    if "include_header_table" not in resolved_render_options.model_fields_set:
        resolved_render_options = resolved_render_options.model_copy(
            update={"include_header_table": True}
        )
    if candidate_artifact_id is not None:
        temp_session = _pending_candidate_session(
            session,
            candidate_artifact_id=candidate_artifact_id,
        )
        if temp_session.session_dir.exists():
            shutil.rmtree(temp_session.session_dir)
        temp_session.session_dir.mkdir(parents=True, exist_ok=True)
        _write_json(temp_session.payload_path, prepared_payload)
        artifact = assemble_template(
            temp_session.template_dir,
            prepared_payload,
            output_path=temp_session.hwpx_path,
            render_options=resolved_render_options,
            assembly_mode=template_assembly_mode_for_editor_runtime(),
        )
        artifact = _postprocess_artifact_for_template(
            session=temp_session,
            artifact=artifact,
            payload=prepared_payload,
        )
        preview = build_preview_document(
            template_id=temp_session.template_id,
            payload=prepared_payload,
            artifact=artifact,
            template_dir=temp_session.template_dir,
            render_options=resolved_render_options,
        )
        _write_json(temp_session.preview_path, preview.model_dump(mode="json"))
        _write_candidate_manifest(session=temp_session, artifact=artifact, preview=preview)
        return preview

    with tempfile.TemporaryDirectory(
        prefix=f"hwp-pretext-pending-{session.session_id}-"
    ) as temp_dir:
        temp_session = EditorSession(
            session_id=session.session_id,
            template_id=session.template_id,
            session_dir=Path(temp_dir),
            template_dir=session.template_dir,
            payload_path=Path(temp_dir) / "master_payload.json",
            hwpx_path=Path(temp_dir) / "assembled.hwpx",
            preview_path=Path(temp_dir) / "preview.json",
            manifest_path=Path(temp_dir) / "manifest.json",
            session_root=Path(temp_dir),
            storage_prefix="",
        )
        artifact = assemble_template(
            temp_session.template_dir,
            prepared_payload,
            output_path=temp_session.hwpx_path,
            render_options=resolved_render_options,
            assembly_mode=template_assembly_mode_for_editor_runtime(),
        )
        artifact = _postprocess_artifact_for_template(
            session=temp_session,
            artifact=artifact,
            payload=prepared_payload,
        )
        return build_preview_document(
            template_id=temp_session.template_id,
            payload=prepared_payload,
            artifact=artifact,
            template_dir=temp_session.template_dir,
            render_options=resolved_render_options,
        )


def _build_uploaded_hwpx_candidate_preview(
    session: EditorSession,
    *,
    requested_payload: dict[str, Any],
    candidate_artifact_id: str | None,
) -> PreviewDocument:
    if candidate_artifact_id is None:
        with tempfile.TemporaryDirectory(
            prefix=f"hwp-pretext-uploaded-pending-{session.session_id}-"
        ) as temp_dir:
            temp_session = EditorSession(
                session_id=session.session_id,
                template_id=session.template_id,
                session_dir=Path(temp_dir),
                template_dir=session.template_dir,
                payload_path=Path(temp_dir) / "master_payload.json",
                hwpx_path=Path(temp_dir) / "assembled.hwpx",
                preview_path=Path(temp_dir) / "preview.json",
                manifest_path=Path(temp_dir) / "manifest.json",
                session_root=Path(temp_dir),
                storage_prefix="",
            )
            return _materialize_uploaded_hwpx_candidate(
                session=session,
                candidate_session=temp_session,
                requested_payload=requested_payload,
                persist=False,
            )

    candidate_session = _pending_candidate_session(
        session,
        candidate_artifact_id=candidate_artifact_id,
    )
    if candidate_session.session_dir.exists():
        shutil.rmtree(candidate_session.session_dir)
    candidate_session.session_dir.mkdir(parents=True, exist_ok=True)
    return _materialize_uploaded_hwpx_candidate(
        session=session,
        candidate_session=candidate_session,
        requested_payload=requested_payload,
        persist=True,
    )


def _materialize_uploaded_hwpx_candidate(
    *,
    session: EditorSession,
    candidate_session: EditorSession,
    requested_payload: dict[str, Any],
    persist: bool,
) -> PreviewDocument:
    current_payload = read_payload(session)
    before_payload = _sync_structured_projected_hwpx_paragraphs(
        current_payload,
        _sync_press_release_projected_hwpx_paragraphs(current_payload),
    )
    materialized_payload = _sync_structured_projected_hwpx_paragraphs(
        current_payload,
        _sync_press_release_projected_hwpx_paragraphs(requested_payload),
    )
    materialize_uploaded_hwpx_payload_to_hwpx(
        session.hwpx_path,
        before_payload=before_payload,
        after_payload=materialized_payload,
        output_path=candidate_session.hwpx_path,
    )
    source_filename = str(
        (before_payload.get("_uploaded_hwpx") or {}).get("source_filename")
        or (read_manifest(session).get("source_filename") if session.manifest_path.exists() else "")
        or ""
    )
    normalized_payload, _structure = build_uploaded_hwpx_payload(
        candidate_session.hwpx_path,
        source_filename=source_filename,
    )
    preview = _build_uploaded_hwpx_preview(
        session=candidate_session,
        payload=normalized_payload,
        output_hwpx_path=candidate_session.hwpx_path,
        source_filename=source_filename,
    )
    preview = _restore_editor_preview_side_labels(preview, read_preview(session))
    projected_payload, projection_status, projection_error = _editor_exported_payload_projection(
        template_id=session.template_id,
        previous_payload=requested_payload,
        hwpx_payload=normalized_payload,
        previous_preview=read_preview(session),
        hwpx_preview=preview,
    )
    if projection_status != "current":
        raise ValueError(projection_error or "양식 문단 구조를 현재 HWPX에 반영하지 못했어요.")
    _write_json(candidate_session.payload_path, projected_payload)
    if persist:
        _write_json(candidate_session.preview_path, preview.model_dump(mode="json"))
        _write_candidate_manifest(
            session=candidate_session,
            artifact=_uploaded_hwpx_artifact(
                session=candidate_session,
                payload=normalized_payload,
                output_hwpx_path=candidate_session.hwpx_path,
                source_filename=source_filename,
            ),
            preview=preview,
        )
    return preview


def _pending_candidate_session(
    session: EditorSession,
    *,
    candidate_artifact_id: str,
) -> EditorSession:
    safe_id = "".join(
        char for char in candidate_artifact_id if char.isalnum() or char in {"-", "_"}
    ).strip("-_")
    if not safe_id:
        raise ValueError("후보 미리보기 식별자가 비어 있어요.")
    candidate_dir = session.session_dir / "pending_patches" / safe_id
    return EditorSession(
        session_id=session.session_id,
        template_id=session.template_id,
        session_dir=candidate_dir,
        template_dir=session.template_dir,
        payload_path=candidate_dir / "master_payload.json",
        hwpx_path=candidate_dir / "assembled.hwpx",
        preview_path=candidate_dir / "preview.json",
        manifest_path=candidate_dir / "manifest.json",
        session_root=session.session_root,
        storage_prefix=relative_path_key(candidate_dir, session.session_root)
        if path_is_under(candidate_dir, session.session_root)
        else "",
    )


def _session_with_manifest_artifact_paths(
    session: EditorSession,
    manifest: dict[str, Any],
) -> EditorSession:
    return EditorSession(
        session_id=session.session_id,
        template_id=session.template_id,
        session_dir=session.session_dir,
        template_dir=session.template_dir,
        payload_path=_path_from_manifest(session, manifest, "payload_path", session.payload_path),
        hwpx_path=_path_from_manifest(
            session,
            manifest,
            "assembled_hwpx_path",
            session.hwpx_path,
        ),
        preview_path=_path_from_manifest(session, manifest, "preview_path", session.preview_path),
        manifest_path=session.manifest_path,
        session_root=session.session_root,
        storage_prefix=session.storage_prefix,
    )


def _manifest_artifact_path(session: EditorSession, key: str, fallback: Path) -> Path:
    try:
        manifest = _read_json(session.manifest_path)
    except Exception:
        return fallback
    return _path_from_manifest(session, manifest, key, fallback)


def _path_from_manifest(
    session: EditorSession,
    manifest: dict[str, Any],
    key: str,
    fallback: Path,
) -> Path:
    storage_key = str(manifest.get(_storage_key_name_for_path_key(key)) or "").strip()
    if storage_key:
        return LocalFilesystemStorage(session.session_root).resolve_local_path_for_sidecar(
            storage_key
        )
    value = str(manifest.get(key) or "").strip()
    if not value:
        return fallback
    return Path(value)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _storage_key_name_for_path_key(key: str) -> str:
    return {
        "payload_path": "payload_key",
        "assembled_hwpx_path": "assembled_hwpx_key",
        "preview_path": "preview_key",
        "manifest_path": "manifest_key",
    }.get(key, key.replace("_path", "_key"))


def _storage_key_for_path(session: EditorSession, path: Path) -> str:
    if not path_is_under(path, session.session_root):
        return ""
    return LocalFilesystemStorage(session.session_root).key_for_path(path)


def _artifact_storage_keys(session: EditorSession) -> dict[str, str]:
    return {
        "manifest_key": _storage_key_for_path(session, session.manifest_path),
        "payload_key": _storage_key_for_path(session, session.payload_path),
        "assembled_hwpx_key": _storage_key_for_path(session, session.hwpx_path),
        "preview_key": _storage_key_for_path(session, session.preview_path),
    }


def _safe_read_manifest(session: EditorSession) -> dict[str, Any]:
    if not session.manifest_path.exists():
        return {}
    try:
        manifest = _read_json(session.manifest_path)
    except Exception:
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _require_active_publish_lease(
    *,
    previous_manifest: dict[str, Any],
    publish_lease_token: str | None,
) -> None:
    if not previous_manifest.get("active_artifact_id"):
        return
    if not str(publish_lease_token or "").strip():
        raise RuntimeError("active artifact publish requires a session write lock lease.")


def _active_artifact_root(session: EditorSession) -> Path:
    return session.session_dir / "artifacts"


def _new_active_artifact_id(revision: int) -> str:
    return f"rev-{max(0, int(revision))}-{uuid.uuid4().hex[:10]}"


def _active_artifact_session(
    session: EditorSession,
    *,
    artifact_dir: Path,
    template_dir: Path,
) -> EditorSession:
    return EditorSession(
        session_id=session.session_id,
        template_id=session.template_id,
        session_dir=artifact_dir,
        template_dir=template_dir,
        payload_path=artifact_dir / "master_payload.json",
        hwpx_path=artifact_dir / "assembled.hwpx",
        preview_path=artifact_dir / "preview.json",
        manifest_path=artifact_dir / "manifest.json",
        session_root=session.session_root,
        storage_prefix=relative_path_key(artifact_dir, session.session_root)
        if path_is_under(artifact_dir, session.session_root)
        else "",
    )


def _preview_with_active_paths(
    preview: PreviewDocument,
    *,
    hwpx_path: Path,
    template_dir: Path,
) -> PreviewDocument:
    preview_source = dict(preview.source or {})
    preview_source["output_hwpx_path"] = str(hwpx_path)
    preview_source["template_dir"] = str(template_dir)
    return preview.model_copy(update={"source": preview_source})


def _restore_editor_preview_side_labels(
    preview: PreviewDocument,
    previous_preview: PreviewDocument,
) -> PreviewDocument:
    """Carry semantic body labels across HWPX-based preview regeneration."""

    labels_by_key: dict[tuple[Any, ...], str] = {}
    for page in previous_preview.pages:
        for line in page.line_overlays:
            if not line.side_label or line.table_role in FIXED_TABLE_ROLES:
                continue
            for key in _preview_line_semantic_keys(line):
                labels_by_key.setdefault(key, line.side_label)

    if not labels_by_key:
        return preview

    changed = False
    restored_pages = []
    for page in preview.pages:
        restored_lines = []
        for line in page.line_overlays:
            if line.side_label or line.table_role in FIXED_TABLE_ROLES:
                restored_lines.append(line)
                continue
            if not line.text.strip():
                restored_lines.append(line)
                continue
            side_label = next(
                (
                    labels_by_key[key]
                    for key in _preview_line_semantic_keys(line)
                    if key in labels_by_key
                ),
                None,
            )
            if side_label is None:
                restored_lines.append(line)
                continue
            restored_lines.append(line.model_copy(update={"side_label": side_label}))
            changed = True
        restored_pages.append(page.model_copy(update={"line_overlays": restored_lines}))

    if not changed:
        return preview
    return preview.model_copy(update={"pages": restored_pages})


def _preview_line_semantic_keys(line: Any) -> list[tuple[Any, ...]]:
    keys: list[tuple[Any, ...]] = []
    if line.section_index is not None and line.paragraph_index is not None:
        cell_context = (
            json.dumps(line.cell_context, ensure_ascii=False, sort_keys=True)
            if line.cell_context
            else ""
        )
        keys.append(
            (
                "structure",
                line.section_index,
                line.paragraph_index,
                line.container_kind or "",
                cell_context,
            )
        )
    for key_name in (
        "source_paragraph_id",
        "paragraph_id",
        "json_path",
        "preview_id",
    ):
        value = getattr(line, key_name, None)
        if value:
            keys.append((key_name, value))
    return keys


def _build_uploaded_hwpx_preview(
    *,
    session: EditorSession,
    payload: dict[str, Any],
    output_hwpx_path: Path,
    source_filename: str,
) -> PreviewDocument:
    artifact = _uploaded_hwpx_artifact(
        session=session,
        payload=payload,
        output_hwpx_path=output_hwpx_path,
        source_filename=source_filename,
    )
    preview_template_id = (
        session.template_id
        if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID)
        else UPLOADED_HWPX_TEMPLATE_ID
    )
    preview = build_preview_document(
        template_id=preview_template_id,
        payload=payload,
        artifact=artifact,
        template_dir=session.template_dir,
        render_options=TemplateRenderOptions(),
    )
    if not is_template_id(preview.template_id, session.template_id):
        preview = preview.model_copy(update={"template_id": session.template_id})
    return preview


def _uploaded_hwpx_artifact(
    *,
    session: EditorSession,
    payload: dict[str, Any],
    output_hwpx_path: Path,
    source_filename: str,
) -> AssembledDocumentArtifact:
    return AssembledDocumentArtifact(
        template_id=session.template_id,
        template_name="업로드 HWPX",
        template_dir=str(session.template_dir),
        output_hwpx_path=str(output_hwpx_path),
        assembled_field_count=len(payload.get("paragraphs") or []),
        rendered_repeat_counts={},
        warnings=[],
        document_ir=parse_hwpx_document(output_hwpx_path),
        assembly_plan=TemplateAssemblyPlan(
            template_id=session.template_id,
            template_name="업로드 HWPX",
        ),
        diagnostics={
            "source_kind": "uploaded_hwpx",
            "source_filename": source_filename,
        },
    )


def _uploaded_hwpx_manifest(
    *,
    session: EditorSession,
    final_session: EditorSession,
    preview: PreviewDocument,
    source_filename: str,
    current_user: Any | None,
    revision: int,
) -> dict[str, Any]:
    now = datetime.now(tz=UTC).isoformat()
    user_id = str(getattr(current_user, "user_id", "") or "")
    tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
    return {
        "session_id": session.session_id,
        "template_id": session.template_id,
        "template_dir": str(session.template_dir),
        "template_version": "",
        "template_digest": "",
        "resolved_template_path": str(session.template_dir),
        "source_kind": "uploaded_hwpx",
        "source_filename": source_filename,
        "source_of_truth": "hwpx_artifact",
        "runtime_provenance": _runtime_provenance(template_dir=session.template_dir),
        "payload_projection_status": "current",
        "payload_projection_revision": revision,
        "payload_projection_error": "",
        "active_artifact_id": final_session.session_dir.name,
        **_artifact_storage_keys(final_session),
        "manifest_key": _storage_key_for_path(session, session.manifest_path),
        "session_storage_key": _storage_key_for_path(session, session.session_dir),
        "payload_path": str(final_session.payload_path),
        "assembled_hwpx_path": str(final_session.hwpx_path),
        "manifest_path": str(session.manifest_path),
        "preview_path": str(final_session.preview_path),
        "preview_version": preview.preview_version,
        "status": "ready",
        "missing_reason": "",
        "missing_detected_at": "",
        "created_at": now,
        "updated_at": now,
        "saved_at": None,
        "is_saved": False,
        "user_id": user_id,
        "owner_user_id": user_id,
        "tenant_id": tenant_id,
        "user_department": str(getattr(current_user, "department", "") or ""),
        "user_team": str(getattr(current_user, "team", "") or ""),
        "acl": {"read_user_ids": [], "write_user_ids": []},
        "revision": revision,
        "warnings": preview.warnings,
        "generation_metadata": {
            "generation_mode": "uploaded_hwpx",
            "source_filename": source_filename,
        },
    }


def _is_uploaded_hwpx_session(session: EditorSession) -> bool:
    if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID):
        return True
    try:
        manifest = read_manifest(session)
    except Exception:
        return False
    return str(manifest.get("source_kind") or "") == "uploaded_hwpx"


def _is_hwpx_artifact_session(session: EditorSession) -> bool:
    if is_template_id(session.template_id, UPLOADED_HWPX_TEMPLATE_ID):
        return True
    try:
        manifest = read_manifest(session)
    except Exception:
        return False
    return str(manifest.get("source_kind") or "") in HWPX_ARTIFACT_SOURCE_KINDS


def _persistable_uploaded_hwpx_payload(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(payload.get("_uploaded_hwpx") or {})
    metadata.pop("source_path", None)
    return {
        "_uploaded_hwpx": {
            **metadata,
            "content_policy": "derived_from_active_hwpx",
        },
        "paragraphs": [
            {
                "_anchor": deepcopy(item.get("_anchor") or {}),
            }
            for item in payload.get("paragraphs") or []
            if isinstance(item, dict)
        ],
        "tables": [
            {
                "table_id": str(item.get("table_id") or ""),
                "kind": str(item.get("kind") or "body_table"),
                "_anchor": deepcopy(item.get("_anchor") or {}),
            }
            for item in payload.get("tables") or []
            if isinstance(item, dict)
        ],
    }


def _editor_exported_payload_projection(
    *,
    template_id: str,
    previous_payload: dict[str, Any],
    hwpx_payload: dict[str, Any],
    previous_preview: PreviewDocument | None = None,
    hwpx_preview: PreviewDocument | None = None,
) -> tuple[dict[str, Any], str, str]:
    if not is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        if is_template_id(template_id, UPLOADED_HWPX_TEMPLATE_ID):
            return _persistable_uploaded_hwpx_payload(hwpx_payload), "current", ""
        return _structured_editor_exported_payload_projection(
            previous_payload=previous_payload,
            hwpx_payload=hwpx_payload,
            previous_preview=previous_preview,
            hwpx_preview=hwpx_preview,
        )

    body_entries = [
        (index, item)
        for index, item in enumerate(hwpx_payload.get("paragraphs") or [])
        if isinstance(item, dict)
        and str(item.get("text") or "").strip()
        and isinstance(item.get("_anchor"), dict)
        and str(item["_anchor"].get("container") or "") == "body"
    ]
    previous_items = previous_payload.get("문단목록")
    if not isinstance(previous_items, list):
        previous_items = []
    if previous_items and len(previous_items) != len(body_entries):
        preserved = _press_release_payload_with_hwpx_fields(
            previous_payload,
            hwpx_payload=hwpx_payload,
            body_paragraph_indexes=[],
        )
        return (
            preserved,
            "failed",
            "저장된 HWPX의 본문 문단 수가 기존 보도자료 구조와 달라 문단 구조를 갱신하지 못했어요.",
        )
    if not body_entries:
        preserved = _press_release_payload_with_hwpx_fields(
            previous_payload,
            hwpx_payload=hwpx_payload,
            body_paragraph_indexes=[],
        )
        return preserved, "failed", "저장된 HWPX에서 보도자료 본문 문단을 찾지 못했어요."

    projected = deepcopy(previous_payload)
    if not previous_items:
        projected["문단목록"] = [
            {"문단명": "", "내용": str(item.get("text") or "")}
            for _paragraph_index, item in body_entries
        ]
    else:
        projected_items = projected.get("문단목록")
        for item, (_paragraph_index, hwpx_item) in zip(
            projected_items,
            body_entries,
            strict=True,
        ):
            if isinstance(item, dict):
                item["내용"] = str(hwpx_item.get("text") or "")

    body_parts = [
        str(item.get("내용") or "").strip()
        for item in projected.get("문단목록") or []
        if isinstance(item, dict) and str(item.get("내용") or "").strip()
    ]
    existing_sections = projected.get("_press_release_body_sections")
    projected["_press_release_body_sections"] = [
        {
            **(
                existing_sections[index]
                if isinstance(existing_sections, list)
                and index < len(existing_sections)
                and isinstance(existing_sections[index], dict)
                else {}
            ),
            "label": str(item.get("문단명") or ""),
            "text": str(item.get("내용") or ""),
        }
        for index, item in enumerate(projected.get("문단목록") or [])
        if isinstance(item, dict)
    ]
    projected["본문"] = "\n\n".join(body_parts)
    projected = _press_release_payload_with_hwpx_fields(
        projected,
        hwpx_payload=hwpx_payload,
        body_paragraph_indexes=[index for index, _item in body_entries],
    )
    return projected, "current", ""


def _structured_editor_exported_payload_projection(
    *,
    previous_payload: dict[str, Any],
    hwpx_payload: dict[str, Any],
    previous_preview: PreviewDocument | None,
    hwpx_preview: PreviewDocument | None,
) -> tuple[dict[str, Any], str, str]:
    existing_projection = previous_payload.get(STRUCTURED_HWPX_PROJECTION_KEY)
    if isinstance(existing_projection, dict):
        entries = existing_projection.get("entries")
        if not isinstance(entries, list) or not entries:
            preserved = _structured_payload_with_hwpx_fields(
                previous_payload,
                hwpx_payload=hwpx_payload,
                entries=[],
            )
            return preserved, "failed", "저장된 문서의 문단 연결 정보를 확인하지 못했어요."
        return _project_structured_payload_from_hwpx(
            previous_payload=previous_payload,
            hwpx_payload=hwpx_payload,
            entries=entries,
        )

    if previous_preview is None or hwpx_preview is None:
        preserved = _structured_payload_with_hwpx_fields(
            previous_payload,
            hwpx_payload=hwpx_payload,
            entries=[],
        )
        return (
            preserved,
            "failed",
            "저장 전후 문단 정보를 확인하지 못해 양식 구조를 연결하지 못했어요.",
        )

    entries = _structured_projection_entries_from_previews(
        previous_payload=previous_payload,
        previous_preview=previous_preview,
        hwpx_preview=hwpx_preview,
    )
    if not entries:
        preserved = _structured_payload_with_hwpx_fields(
            previous_payload,
            hwpx_payload=hwpx_payload,
            entries=[],
        )
        return preserved, "failed", "저장된 HWPX에서 기존 양식과 연결할 본문 문단을 찾지 못했어요."
    return _project_structured_payload_from_hwpx(
        previous_payload=previous_payload,
        hwpx_payload=hwpx_payload,
        entries=entries,
    )


def _structured_projection_entries_from_previews(
    *,
    previous_payload: dict[str, Any],
    previous_preview: PreviewDocument,
    hwpx_preview: PreviewDocument,
) -> list[dict[str, Any]]:
    previous_groups = _preview_lines_by_source_paragraph_id(previous_preview)
    hwpx_groups = _preview_lines_by_source_paragraph_id(hwpx_preview)
    entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for source_paragraph_id, previous_lines in previous_groups.items():
        hwpx_lines = hwpx_groups.get(source_paragraph_id)
        if not hwpx_lines:
            continue
        structured_paths = {
            str(line.json_path or "") for line in previous_lines if str(line.json_path or "")
        }
        generic_paths = {
            str(line.json_path or "")
            for line in hwpx_lines
            if _generic_paragraph_index(str(line.json_path or "")) is not None
        }
        if len(structured_paths) != 1 or len(generic_paths) != 1:
            continue
        structured_path = next(iter(structured_paths))
        if structured_path in seen_paths:
            continue
        try:
            structured_value = get_value_by_json_path(previous_payload, structured_path)
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        if not isinstance(structured_value, str):
            continue
        rendered_text = _preview_paragraph_text(previous_lines)
        bounds = _rendered_value_bounds(rendered_text, structured_value)
        if bounds is None:
            continue
        generic_path = next(iter(generic_paths))
        paragraph_index = _generic_paragraph_index(generic_path)
        if paragraph_index is None:
            continue
        prefix, suffix = bounds
        entries.append(
            {
                "json_path": structured_path,
                "paragraph_index": paragraph_index,
                "source_paragraph_id": source_paragraph_id,
                "prefix": prefix,
                "suffix": suffix,
            }
        )
        seen_paths.add(structured_path)
    return entries


def _preview_lines_by_source_paragraph_id(
    preview: PreviewDocument,
) -> dict[str, list[Any]]:
    groups: dict[str, list[Any]] = {}
    for page in preview.pages:
        for line in page.line_overlays:
            source_paragraph_id = str(line.source_paragraph_id or "").strip()
            if source_paragraph_id:
                groups.setdefault(source_paragraph_id, []).append(line)
    return groups


def _preview_paragraph_text(lines: list[Any]) -> str:
    ordered = sorted(
        enumerate(lines),
        key=lambda item: (
            item[1].section_index if item[1].section_index is not None else -1,
            item[1].paragraph_index if item[1].paragraph_index is not None else -1,
            item[1].line_index,
            item[0],
        ),
    )
    return "".join(str(line.text or "") for _index, line in ordered)


def _generic_paragraph_index(json_path: str) -> int | None:
    match = re.fullmatch(r"paragraphs\[(\d+)]\.text", json_path)
    return int(match.group(1)) if match else None


def _rendered_value_bounds(rendered_text: str, value: str) -> tuple[str, str] | None:
    if not value:
        return (rendered_text, "") if rendered_text else None
    first = rendered_text.find(value)
    if first < 0 or rendered_text.find(value, first + len(value)) >= 0:
        return None
    return rendered_text[:first], rendered_text[first + len(value) :]


def _project_structured_payload_from_hwpx(
    *,
    previous_payload: dict[str, Any],
    hwpx_payload: dict[str, Any],
    entries: list[dict[str, Any]],
) -> tuple[dict[str, Any], str, str]:
    projected = deepcopy(previous_payload)
    paragraphs = hwpx_payload.get("paragraphs")
    if not isinstance(paragraphs, list):
        preserved = _structured_payload_with_hwpx_fields(
            previous_payload,
            hwpx_payload=hwpx_payload,
            entries=entries,
        )
        return preserved, "failed", "저장된 HWPX의 문단 목록을 읽지 못했어요."
    for entry in entries:
        json_path = str(entry.get("json_path") or "")
        paragraph_index = entry.get("paragraph_index")
        if (
            not json_path
            or not isinstance(paragraph_index, int)
            or not 0 <= paragraph_index < len(paragraphs)
            or not isinstance(paragraphs[paragraph_index], dict)
        ):
            preserved = _structured_payload_with_hwpx_fields(
                previous_payload,
                hwpx_payload=hwpx_payload,
                entries=entries,
            )
            return preserved, "failed", "저장된 HWPX에서 양식 문단의 위치를 찾지 못했어요."
        value = _extract_projected_value(
            str(paragraphs[paragraph_index].get("text") or ""),
            prefix=str(entry.get("prefix") or ""),
            suffix=str(entry.get("suffix") or ""),
        )
        if value is None:
            preserved = _structured_payload_with_hwpx_fields(
                previous_payload,
                hwpx_payload=hwpx_payload,
                entries=entries,
            )
            return (
                preserved,
                "failed",
                f"저장된 HWPX의 문단 모양이 기존 양식과 달라 `{json_path}` 내용을 연결하지 못했어요.",
            )
        try:
            projected = set_value_by_json_path(projected, json_path, value)
        except (IndexError, KeyError, TypeError, ValueError):
            preserved = _structured_payload_with_hwpx_fields(
                previous_payload,
                hwpx_payload=hwpx_payload,
                entries=entries,
            )
            return preserved, "failed", f"기존 양식에서 `{json_path}` 문단을 찾지 못했어요."
    projected = _structured_payload_with_hwpx_fields(
        projected,
        hwpx_payload=hwpx_payload,
        entries=entries,
    )
    return projected, "current", ""


def _extract_projected_value(text: str, *, prefix: str, suffix: str) -> str | None:
    if not text.startswith(prefix) or (suffix and not text.endswith(suffix)):
        return None
    end = len(text) - len(suffix) if suffix else len(text)
    if end < len(prefix):
        return None
    return text[len(prefix) : end]


def _structured_payload_with_hwpx_fields(
    payload: dict[str, Any],
    *,
    hwpx_payload: dict[str, Any],
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    projected = deepcopy(payload)
    projected["_uploaded_hwpx"] = deepcopy(hwpx_payload.get("_uploaded_hwpx") or {})
    projected["paragraphs"] = deepcopy(hwpx_payload.get("paragraphs") or [])
    projected["tables"] = deepcopy(hwpx_payload.get("tables") or [])
    projected[STRUCTURED_HWPX_PROJECTION_KEY] = {
        "schema_version": STRUCTURED_HWPX_PROJECTION_VERSION,
        "entries": deepcopy(entries),
    }
    return projected


def _press_release_payload_with_hwpx_fields(
    payload: dict[str, Any],
    *,
    hwpx_payload: dict[str, Any],
    body_paragraph_indexes: list[int],
) -> dict[str, Any]:
    projected = deepcopy(payload)
    projected["_uploaded_hwpx"] = deepcopy(hwpx_payload.get("_uploaded_hwpx") or {})
    projected["paragraphs"] = deepcopy(hwpx_payload.get("paragraphs") or [])
    projected["tables"] = deepcopy(hwpx_payload.get("tables") or [])
    projected[PRESS_RELEASE_HWPX_PROJECTION_KEY] = {
        "schema_version": PRESS_RELEASE_HWPX_PROJECTION_VERSION,
        "body_paragraph_indexes": list(body_paragraph_indexes),
    }
    return projected


def _sync_press_release_projected_hwpx_paragraphs(payload: dict[str, Any]) -> dict[str, Any]:
    projection = payload.get(PRESS_RELEASE_HWPX_PROJECTION_KEY)
    if not isinstance(projection, dict):
        return payload
    body_indexes = projection.get("body_paragraph_indexes")
    body_items = payload.get("문단목록")
    paragraphs = payload.get("paragraphs")
    if not isinstance(body_indexes, list) or not isinstance(body_items, list):
        raise ValueError(
            "저장된 보도자료 문단 구조를 확인하지 못했어요. 문서를 다시 저장해 주세요."
        )
    if not isinstance(paragraphs, list) or len(body_indexes) != len(body_items):
        raise ValueError("보도자료 문단 구조가 현재 HWPX와 맞지 않아요. 문서를 다시 저장해 주세요.")
    updated = deepcopy(payload)
    for body_index, paragraph_index in enumerate(body_indexes):
        if not isinstance(paragraph_index, int) or not 0 <= paragraph_index < len(paragraphs):
            raise ValueError(
                "보도자료 문단 위치를 현재 HWPX에서 찾지 못했어요. 문서를 다시 저장해 주세요."
            )
        item = body_items[body_index]
        paragraph = updated["paragraphs"][paragraph_index]
        if not isinstance(item, dict) or not isinstance(paragraph, dict):
            raise ValueError("보도자료 문단 구조를 읽지 못했어요. 문서를 다시 저장해 주세요.")
        paragraph["text"] = str(item.get("내용") or "")
    return updated


def _sync_structured_projected_hwpx_paragraphs(
    previous_payload: dict[str, Any],
    requested_payload: dict[str, Any],
) -> dict[str, Any]:
    projection = previous_payload.get(STRUCTURED_HWPX_PROJECTION_KEY)
    if not isinstance(projection, dict):
        return requested_payload
    entries = projection.get("entries")
    paragraphs = requested_payload.get("paragraphs")
    if not isinstance(entries, list) or not entries or not isinstance(paragraphs, list):
        raise ValueError(
            "저장된 문서의 문단 연결 정보를 확인하지 못했어요. 문서를 다시 저장해 주세요."
        )

    mapped_paths = {
        str(entry.get("json_path") or "") for entry in entries if isinstance(entry, dict)
    }
    changed_paths = _changed_structured_string_paths(previous_payload, requested_payload)
    unmapped_paths = sorted(path for path in changed_paths if path not in mapped_paths)
    if unmapped_paths:
        raise ValueError(
            f"수정할 양식 문단 `{unmapped_paths[0]}`을 현재 HWPX와 연결하지 못했어요. "
            "문서를 다시 저장한 뒤 해당 문단을 선택해 주세요."
        )

    updated = deepcopy(requested_payload)
    for entry in entries:
        json_path = str(entry.get("json_path") or "")
        paragraph_index = entry.get("paragraph_index")
        if not json_path or not isinstance(paragraph_index, int):
            raise ValueError("저장된 문서의 문단 연결 정보가 올바르지 않아요.")
        if not 0 <= paragraph_index < len(paragraphs):
            raise ValueError(
                "수정할 문단을 현재 HWPX에서 찾지 못했어요. 문서를 다시 저장해 주세요."
            )
        paragraph = updated["paragraphs"][paragraph_index]
        if not isinstance(paragraph, dict):
            raise ValueError("수정할 HWPX 문단을 읽지 못했어요. 문서를 다시 저장해 주세요.")
        try:
            previous_value = get_value_by_json_path(previous_payload, json_path)
            requested_value = get_value_by_json_path(requested_payload, json_path)
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"수정할 양식 문단 `{json_path}`을 찾지 못했어요. 문서를 다시 저장해 주세요."
            ) from exc
        if not isinstance(previous_value, str) or not isinstance(requested_value, str):
            raise ValueError(f"양식 문단 `{json_path}`의 내용 형식이 올바르지 않아요.")
        if previous_value == requested_value:
            continue
        prefix = str(entry.get("prefix") or "")
        suffix = str(entry.get("suffix") or "")
        previous_text = str(paragraph.get("text") or "")
        expected_text = f"{prefix}{previous_value}{suffix}"
        if previous_text != expected_text:
            raise ValueError(
                f"현재 HWPX의 `{json_path}` 문단이 저장된 양식 구조와 달라 수정하지 못했어요."
            )
        paragraph["text"] = f"{prefix}{requested_value}{suffix}"
    return updated


def _changed_structured_string_paths(
    previous_payload: dict[str, Any],
    requested_payload: dict[str, Any],
) -> set[str]:
    changed: set[str] = set()

    def visit(previous: Any, requested: Any, path: str) -> None:
        if isinstance(previous, str) and isinstance(requested, str):
            if previous != requested and path:
                changed.add(path)
            return
        if isinstance(previous, dict) and isinstance(requested, dict):
            for key in previous.keys() & requested.keys():
                key_text = str(key)
                if key_text.startswith("_") or key_text in {"paragraphs", "tables"}:
                    continue
                child_path = f"{path}.{key_text}" if path else key_text
                visit(previous[key], requested[key], child_path)
            return
        if isinstance(previous, list) and isinstance(requested, list):
            for index, (previous_item, requested_item) in enumerate(
                zip(previous, requested, strict=False)
            ):
                visit(previous_item, requested_item, f"{path}[{index}]")

    visit(previous_payload, requested_payload, "")
    return changed


def _scrub_ephemeral_source_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    scrubbed = dict(manifest)
    scrubbed.pop("original_hwpx_path", None)
    return scrubbed


def _publish_active_artifact_bundle(
    *,
    session: EditorSession,
    staging_session: EditorSession,
    final_session: EditorSession,
    output_hwpx_path: str,
    preview: PreviewDocument,
    previous_manifest: dict[str, Any],
    revision: int,
    increment_revision: bool,
    candidate_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    manifest = _active_manifest(
        session=session,
        final_session=final_session,
        output_hwpx_path=output_hwpx_path,
        preview=preview,
        previous_manifest=previous_manifest,
        revision=revision,
        increment_revision=increment_revision,
        candidate_manifest=candidate_manifest,
    )
    _write_json(staging_session.manifest_path, manifest)
    if final_session.session_dir.exists():
        raise FileExistsError(f"Active artifact already exists: {final_session.session_dir}")
    legacy_artifact_snapshot = _capture_legacy_active_artifact_files(session)
    index_snapshot = get_document_session_record(
        document_index_path(session.session_root),
        session.session_id,
    )
    staging_session.session_dir.replace(final_session.session_dir)
    try:
        _write_json(session.manifest_path, manifest)
        _refresh_legacy_active_artifact_links(session, final_session)
        _upsert_session_index(session, manifest)
    except Exception as exc:
        rollback_errors = _rollback_active_artifact_publication(
            session=session,
            final_session=final_session,
            previous_manifest=previous_manifest,
            legacy_artifact_snapshot=legacy_artifact_snapshot,
            index_snapshot=index_snapshot,
        )
        if rollback_errors:
            raise RuntimeError(
                "저장 승격에 실패했고 이전 문서 복원도 완료하지 못했어요: "
                + "; ".join(rollback_errors)
            ) from exc
        raise
    manifest["publication_cleanup"] = _publication_cleanup_diagnostic(
        session=session,
        final_session=final_session,
        manifest=manifest,
    )
    return manifest


def _publication_cleanup_diagnostic(
    *,
    session: EditorSession,
    final_session: EditorSession,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    try:
        prune_superseded_hwpx_artifacts(session)
    except OSError as exc:
        diagnostic = {
            "status": "warning",
            "code": "superseded_artifact_prune_failed",
            "message": (
                "문서는 저장됐지만 이전 버전 파일 정리를 마치지 못했어요. "
                "저장한 문서는 그대로 사용할 수 있어요."
            ),
            "error_type": type(exc).__name__,
            "persistence_error_type": "",
            "blocking": False,
        }
        manifest["publication_cleanup"] = diagnostic
        try:
            _write_json(final_session.manifest_path, manifest)
            _write_json(session.manifest_path, manifest)
        except OSError as persistence_exc:
            diagnostic["persistence_error_type"] = type(persistence_exc).__name__
        return diagnostic
    return {
        "status": "completed",
        "code": "",
        "message": "",
        "error_type": "",
        "persistence_error_type": "",
        "blocking": False,
    }


def _capture_legacy_active_artifact_files(session: EditorSession) -> dict[Path, bytes | None]:
    snapshot: dict[Path, bytes | None] = {}
    for path in (
        session.session_dir / "master_payload.json",
        session.session_dir / "assembled.hwpx",
        session.session_dir / "preview.json",
    ):
        snapshot[path] = path.read_bytes() if path.exists() else None
    return snapshot


def _rollback_active_artifact_publication(
    *,
    session: EditorSession,
    final_session: EditorSession,
    previous_manifest: dict[str, Any],
    legacy_artifact_snapshot: dict[Path, bytes | None],
    index_snapshot: dict[str, Any] | None,
) -> list[str]:
    errors: list[str] = []
    try:
        _write_json(session.manifest_path, previous_manifest)
    except Exception as exc:
        errors.append(f"manifest: {exc}")
    for path, content in legacy_artifact_snapshot.items():
        try:
            if content is None:
                path.unlink(missing_ok=True)
            else:
                _replace_file_bytes(path, content)
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")
    try:
        restore_document_session_record(
            document_index_path(session.session_root),
            session_id=session.session_id,
            record=index_snapshot,
        )
    except Exception as exc:
        errors.append(f"index: {exc}")
    try:
        shutil.rmtree(final_session.session_dir)
    except FileNotFoundError:
        pass
    except Exception as exc:
        errors.append(f"artifact: {exc}")
    return errors


def _replace_file_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "wb",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(content)
        temp_file.flush()
        os.fsync(temp_file.fileno())
    temp_path.replace(path)


def _active_manifest(
    *,
    session: EditorSession,
    final_session: EditorSession,
    output_hwpx_path: str,
    preview: PreviewDocument,
    previous_manifest: dict[str, Any],
    revision: int,
    increment_revision: bool,
    candidate_manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    template_snapshot = _template_snapshot(session.template_dir)
    source_manifest = _scrub_ephemeral_source_manifest(candidate_manifest or {})
    saved_at = (
        source_manifest.get("saved_at")
        if "saved_at" in source_manifest
        else previous_manifest.get("saved_at")
    )
    source_kind = str(
        source_manifest.get("source_kind") or previous_manifest.get("source_kind") or ""
    )
    source_of_truth = str(
        source_manifest.get("source_of_truth")
        or previous_manifest.get("source_of_truth")
        or ("hwpx_artifact" if source_kind in HWPX_ARTIFACT_SOURCE_KINDS else "template_payload")
    )
    projection_status = str(
        source_manifest.get("payload_projection_status")
        or previous_manifest.get("payload_projection_status")
        or "current"
    )
    if projection_status not in PAYLOAD_PROJECTION_STATUSES:
        projection_status = "current"
    projection_revision = _coerce_projection_revision(
        source_manifest.get("payload_projection_revision")
        if "payload_projection_revision" in source_manifest
        else previous_manifest.get("payload_projection_revision", revision)
    )
    if projection_status == "current":
        projection_revision = revision
    projection_error = str(
        source_manifest.get("payload_projection_error")
        if "payload_projection_error" in source_manifest
        else previous_manifest.get("payload_projection_error") or ""
    )
    generation_metadata = _sanitize_generation_metadata(
        {
            **(previous_manifest.get("generation_metadata") or {}),
            **(source_manifest.get("generation_metadata") or {}),
        }
    )
    runtime_provenance = _runtime_provenance(
        template_dir=session.template_dir,
        previous=previous_manifest.get("runtime_provenance"),
        client=source_manifest.get("runtime_provenance"),
    )
    return {
        **source_manifest,
        "session_id": session.session_id,
        "template_id": session.template_id,
        "template_dir": str(session.template_dir),
        "template_version": str(
            previous_manifest.get("template_version")
            or source_manifest.get("template_version")
            or template_snapshot.get("template_version")
            or ""
        ),
        "template_digest": str(
            previous_manifest.get("template_digest")
            or source_manifest.get("template_digest")
            or template_snapshot.get("template_digest")
            or ""
        ),
        "resolved_template_path": str(
            previous_manifest.get("resolved_template_path")
            or source_manifest.get("resolved_template_path")
            or template_snapshot.get("resolved_template_path")
            or session.template_dir
        ),
        "source_kind": source_kind,
        "source_filename": str(
            source_manifest.get("source_filename") or previous_manifest.get("source_filename") or ""
        ),
        "source_of_truth": source_of_truth,
        "payload_projection_status": projection_status,
        "payload_projection_revision": projection_revision,
        "payload_projection_error": projection_error,
        "active_artifact_id": final_session.session_dir.name,
        **_artifact_storage_keys(final_session),
        "manifest_key": _storage_key_for_path(session, session.manifest_path),
        "session_storage_key": _storage_key_for_path(session, session.session_dir),
        "payload_path": str(final_session.payload_path),
        "assembled_hwpx_path": output_hwpx_path,
        "manifest_path": str(session.manifest_path),
        "preview_path": str(final_session.preview_path),
        "preview_version": preview.preview_version,
        "status": "ready",
        "missing_reason": "",
        "missing_detected_at": "",
        "created_at": str(
            previous_manifest.get("created_at")
            or source_manifest.get("created_at")
            or datetime.now(tz=UTC).isoformat()
        ),
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "saved_at": saved_at,
        "is_saved": bool(saved_at),
        "user_id": str(
            source_manifest.get("user_id") or previous_manifest.get("user_id") or ""
        ),
        "owner_user_id": str(
            source_manifest.get("owner_user_id")
            or previous_manifest.get("owner_user_id")
            or source_manifest.get("user_id")
            or previous_manifest.get("user_id")
            or ""
        ),
        "tenant_id": str(
            source_manifest.get("tenant_id")
            or previous_manifest.get("tenant_id")
            or "local_tenant"
        ),
        "user_department": str(
            source_manifest.get("user_department")
            or previous_manifest.get("user_department")
            or ""
        ),
        "user_team": str(
            source_manifest.get("user_team") or previous_manifest.get("user_team") or ""
        ),
        "acl": previous_manifest.get("acl") or {"read_user_ids": [], "write_user_ids": []},
        "revision": revision if increment_revision else _revision_from_manifest(previous_manifest),
        "warnings": preview.warnings,
        "generation_metadata": generation_metadata,
        "runtime_provenance": runtime_provenance,
    }


def _refresh_legacy_active_artifact_links(
    session: EditorSession,
    final_session: EditorSession,
) -> None:
    legacy_paths = {
        session.session_dir / "master_payload.json": final_session.payload_path,
        session.session_dir / "assembled.hwpx": final_session.hwpx_path,
        session.session_dir / "preview.json": final_session.preview_path,
    }
    for legacy_path, artifact_path in legacy_paths.items():
        _replace_legacy_artifact_link(legacy_path, artifact_path)


def _replace_legacy_artifact_link(legacy_path: Path, artifact_path: Path) -> None:
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = legacy_path.parent / f".{legacy_path.name}.{uuid.uuid4().hex[:10]}.link"
    try:
        relative_target = os.path.relpath(artifact_path, legacy_path.parent)
        os.symlink(relative_target, temp_path)
    except OSError:
        shutil.copyfile(artifact_path, temp_path)
    temp_path.replace(legacy_path)


def _normalize_render_options(
    render_options: TemplateRenderOptions | dict[str, Any] | None,
) -> TemplateRenderOptions | None:
    if render_options is None:
        return None
    if isinstance(render_options, TemplateRenderOptions):
        return render_options
    return TemplateRenderOptions(**render_options)


def _prepare_payload_for_template(
    session: EditorSession,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        return prepare_general_report_image_appendix_payload(payload)
    return payload


def _postprocess_artifact_for_template(
    *,
    session: EditorSession,
    artifact: AssembledDocumentArtifact,
    payload: dict[str, Any],
) -> AssembledDocumentArtifact:
    warnings = list(artifact.warnings)
    if is_template_id(session.template_id, GENERAL_REPORT_TEMPLATE_ID):
        image_appendix_result = postprocess_general_report_image_appendix_hwpx(
            session.hwpx_path,
            payload=payload,
        )
        warnings.extend(image_appendix_result.warnings)
        if image_appendix_result.applied_count:
            warnings.append(
                f"이미지 붙임 {image_appendix_result.applied_count}개를 마지막 붙임에 넣었어요."
            )
            return artifact.model_copy(
                update={
                    "warnings": warnings,
                    "document_ir": parse_hwpx_document(session.hwpx_path),
                }
            )
        if warnings != artifact.warnings:
            return artifact.model_copy(update={"warnings": warnings})
    postprocess_policy = _template_postprocess_policy(session.template_dir)
    if postprocess_policy == "major_work_table_matrix":
        table_matrix_result = apply_major_work_table_matrix_assets(
            hwpx_path=session.hwpx_path,
            payload=payload,
        )
        warnings.extend(table_matrix_result.warnings)
        if table_matrix_result.applied_count:
            warnings.append(
                "주요업무 표 양식 "
                f"{table_matrix_result.applied_count}개를 지난 업무 자산 형식으로 조립했어요."
            )
            return artifact.model_copy(
                update={
                    "warnings": warnings,
                    "document_ir": parse_hwpx_document(session.hwpx_path),
                }
            )
        if warnings != artifact.warnings:
            return artifact.model_copy(update={"warnings": warnings})
        return artifact
    if postprocess_policy != "region_police_one_page":
        return artifact

    postprocess_result = postprocess_region_police_hwpx(
        session.hwpx_path,
        payload=payload,
        template_dir=session.template_dir,
    )
    warnings.extend(postprocess_result.warnings)
    height_estimate = estimate_hwpx_document_height(session.hwpx_path)
    if height_estimate.overflows_one_page:
        proposal = propose_line_spacing_fit(session.hwpx_path)
        if proposal.proposed_line_spacing_percent is not None:
            fitted_path = session.session_dir / "assembled.region_police_fit.hwpx"
            materialize_line_spacing_fit_to_hwpx(
                session.hwpx_path,
                output_path=fitted_path,
                min_line_spacing_percent=135,
                step=5,
            )
            shutil.copyfile(fitted_path, session.hwpx_path)
            height_estimate = estimate_hwpx_document_height(session.hwpx_path)
    if height_estimate.overflows_one_page:
        warnings.append(
            "현재 문서 기준으로는 1쪽을 넘을 가능성이 있어요. "
            "시간대별 부가설명을 조금 줄이면 한 쪽 안에 맞추기 쉽습니다."
        )
    return artifact.model_copy(
        update={
            "warnings": warnings,
            "document_ir": parse_hwpx_document(session.hwpx_path),
        }
    )


def default_payload_for_template(
    template_id: str,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
) -> dict[str, Any]:
    template_id = canonical_template_id(template_id)
    sample_path = _resolve_template_dir(template_id, template_root) / "sample_input.json"
    if not sample_path.exists():
        raise FileNotFoundError(f"Sample payload not found for template: {template_id}")
    payload = _read_json(sample_path)
    if is_template_id(template_id, PRESS_RELEASE_TEMPLATE_ID):
        return normalize_press_release_sample_payload(payload)
    return _normalize_template_payload_for_current_schema(template_id, payload)


def template_snapshot_for_template(
    template_id: str,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
) -> dict[str, str]:
    canonical_id = canonical_template_id(template_id)
    source_template_dir = _resolve_template_dir(canonical_id, template_root)
    source_snapshot = _template_snapshot(source_template_dir)
    return _materialize_immutable_template_snapshot(
        template_id=canonical_id,
        source_template_dir=source_template_dir,
        source_snapshot=source_snapshot,
    )


def _normalize_template_payload_for_current_schema(
    template_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Adapt bundled default payloads from older template schema versions."""

    if not is_template_id(template_id, GENERAL_REPORT_TEMPLATE_ID):
        return payload
    return _normalize_general_report_default_payload(payload)


def _normalize_general_report_default_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep older general-report payloads compatible with the body wrapper block."""

    normalized = deepcopy(payload)
    if "본문" in payload and "헤드라인목록" not in payload:
        return _normalize_general_report_default_tables(normalized)
    headlines = normalized.get("헤드라인목록")
    if not isinstance(headlines, list):
        return _normalize_general_report_default_tables(normalized)
    normalized["본문"] = [{"헤드라인목록": headlines}]
    normalized.pop("헤드라인목록", None)
    return _normalize_general_report_default_tables(normalized)


def _normalize_general_report_default_tables(payload: dict[str, Any]) -> dict[str, Any]:
    """Convert legacy markdown table fields into structured table payloads."""

    _normalize_general_report_tables_in_node(payload, path="general-report")
    return payload


def _normalize_general_report_tables_in_node(node: Any, *, path: str) -> None:
    if isinstance(node, list):
        for index, item in enumerate(node):
            _normalize_general_report_tables_in_node(item, path=f"{path}-{index}")
        return
    if not isinstance(node, dict):
        return
    _promote_general_report_markdown_tables(node, path=path)
    for key, value in list(node.items()):
        _normalize_general_report_tables_in_node(value, path=f"{path}-{_table_id_token(key)}")


def _promote_general_report_markdown_tables(item: dict[str, Any], *, path: str) -> None:
    tables = list(item.get("tables") or [])
    for key in ("_markdown_tables", "markdown_tables"):
        raw_value = item.pop(key, None)
        if raw_value is None:
            continue
        candidate_values = [raw_value] if isinstance(raw_value, str) else raw_value
        if not isinstance(candidate_values, list):
            item[key] = raw_value
            continue
        unconverted: list[str] = []
        for table_index, markdown_table in enumerate(candidate_values):
            if not isinstance(markdown_table, str) or not markdown_table.strip():
                continue
            try:
                table_spec = parse_markdown_table(
                    markdown_table,
                    table_id=f"{path}-table-{table_index}",
                    width_policy="measured_text_width",
                )
            except ValueError:
                unconverted.append(markdown_table)
                continue
            table_spec = table_spec.model_copy(
                update={
                    "rows": [
                        [_clean_general_report_default_table_cell(cell) for cell in row]
                        for row in table_spec.rows
                    ]
                }
            )
            tables.append(table_spec.model_dump(mode="json"))
        if unconverted:
            item[key] = unconverted
    if tables:
        item["tables"] = tables


def _table_id_token(value: Any) -> str:
    token = "".join(char if char.isalnum() else "-" for char in str(value).strip())
    return token.strip("-") or "item"


def _clean_general_report_default_table_cell(value: str) -> str:
    """Drop markdown emphasis markers after structural table parsing."""

    return value.replace("**", "")


def _template_postprocess_policy(template_dir: Path) -> str:
    manifest_path = template_dir / "manifest.json"
    if not manifest_path.exists():
        return ""
    try:
        manifest = _read_json(manifest_path)
    except Exception:
        return ""
    postprocess = manifest.get("postprocess")
    if not isinstance(postprocess, dict):
        return ""
    return str(postprocess.get("policy") or "")


def _make_session(
    *,
    session_id: str,
    template_id: str,
    session_root: Path,
    template_root: Path,
    template_dir: Path | None = None,
    current_user: Any | None = None,
    session_dir: Path | None = None,
) -> EditorSession:
    template_id = canonical_template_id(template_id)
    resolved_template_dir = template_dir or _resolve_template_dir(template_id, template_root)
    storage_prefix = ""
    if session_dir is None and current_user is not None:
        storage_prefix = session_storage_prefix(
            tenant_id=str(getattr(current_user, "tenant_id", "") or "local_tenant"),
            user_id=str(getattr(current_user, "user_id", "") or "local_user"),
            session_id=session_id,
        )
        session_dir = LocalFilesystemStorage(session_root).resolve_local_path_for_sidecar(
            storage_prefix
        )
    elif session_dir is None:
        session_dir = session_root / session_id
    else:
        storage_prefix = relative_path_key(session_dir, session_root) if path_is_under(session_dir, session_root) else ""
    return EditorSession(
        session_id=session_id,
        template_id=template_id,
        session_dir=session_dir,
        template_dir=resolved_template_dir,
        payload_path=session_dir / "master_payload.json",
        hwpx_path=session_dir / "assembled.hwpx",
        preview_path=session_dir / "preview.json",
        manifest_path=session_dir / "manifest.json",
        session_root=session_root,
        storage_prefix=storage_prefix,
    )


def _find_session_manifest_path(session_id: str, *, session_root: Path) -> Path:
    legacy_manifest = session_root / session_id / "manifest.json"
    if legacy_manifest.exists():
        if (session_root / session_id).is_symlink():
            return legacy_manifest.resolve()
        return legacy_manifest
    record = get_document_session_record(document_index_path(session_root), session_id)
    if record:
        manifest_key = str(record.get("manifest_key") or "").strip()
        if manifest_key:
            manifest_path = LocalFilesystemStorage(session_root).resolve_local_path_for_sidecar(
                manifest_key
            )
            if manifest_path.exists():
                return manifest_path
        manifest_path = Path(str(record.get("manifest_path") or ""))
        if manifest_path.exists():
            return manifest_path
    for manifest_path in session_root.glob(f"tenants/*/users/*/sessions/{session_id}/manifest.json"):
        if manifest_path.exists():
            return manifest_path
    return legacy_manifest


def _session_manifest_paths(session_root: Path) -> list[Path]:
    if not session_root.exists():
        return []
    paths: dict[str, Path] = {}
    for pattern in ("*/manifest.json", "tenants/*/users/*/sessions/*/manifest.json"):
        for path in session_root.glob(pattern):
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            paths[key] = path
    return sorted(paths.values(), key=lambda item: item.as_posix())


def _manifest_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _document_history_cutoff(
    *,
    now: datetime | None,
    retention_days: int | None,
) -> datetime:
    resolved_now = now or datetime.now(tz=UTC)
    if resolved_now.tzinfo is None:
        resolved_now = resolved_now.replace(tzinfo=UTC)
    return resolved_now - timedelta(
        days=retention_days if retention_days is not None else document_history_retention_days()
    )


def _ensure_legacy_session_entry(session: EditorSession) -> None:
    legacy_dir = session.session_root / session.session_id
    if legacy_dir == session.session_dir or legacy_dir.exists():
        return
    try:
        relative_target = os.path.relpath(session.session_dir.resolve(), legacy_dir.parent.resolve())
        os.symlink(relative_target, legacy_dir)
    except OSError:
        return


def _resolve_template_dir(template_id: str, template_root: Path) -> Path:
    resolved_template_id = canonical_template_id(template_id)
    direct_path = template_root / resolved_template_id
    if direct_path.exists():
        return direct_path
    for legacy_name in LEGACY_TEMPLATE_DIR_NAMES.get(resolved_template_id, ()):
        legacy_path = template_root / legacy_name
        if legacy_path.exists():
            return legacy_path
    if template_root.exists():
        for candidate in sorted(template_root.iterdir(), key=lambda item: item.name):
            manifest_path = candidate / "manifest.json"
            if not manifest_path.exists():
                continue
            try:
                manifest = _read_json(manifest_path)
            except Exception:
                continue
            if (
                canonical_template_id(str(manifest.get("template_id") or ""))
                == resolved_template_id
            ):
                return candidate
    return direct_path


def _write_manifest(
    *,
    session: EditorSession,
    artifact: AssembledDocumentArtifact,
    preview: PreviewDocument,
    increment_revision: bool = False,
) -> None:
    previous_manifest: dict[str, Any] = {}
    if session.manifest_path.exists():
        try:
            previous_manifest = _read_json(session.manifest_path)
        except Exception:
            previous_manifest = {}
    saved_at = previous_manifest.get("saved_at")
    template_snapshot = _template_snapshot(session.template_dir)
    manifest = {
        "session_id": session.session_id,
        "template_id": session.template_id,
        "template_dir": str(session.template_dir),
        "template_version": str(
            previous_manifest.get("template_version")
            or template_snapshot.get("template_version")
            or ""
        ),
        "template_digest": str(
            previous_manifest.get("template_digest")
            or template_snapshot.get("template_digest")
            or ""
        ),
        "resolved_template_path": str(
            previous_manifest.get("resolved_template_path")
            or template_snapshot.get("resolved_template_path")
            or session.template_dir
        ),
        "payload_path": str(session.payload_path),
        "assembled_hwpx_path": artifact.output_hwpx_path,
        "manifest_path": str(session.manifest_path),
        "preview_path": str(session.preview_path),
        "preview_version": preview.preview_version,
        "created_at": str(previous_manifest.get("created_at") or datetime.now(tz=UTC).isoformat()),
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "saved_at": saved_at,
        "is_saved": bool(saved_at),
        "user_id": str(previous_manifest.get("user_id") or ""),
        "owner_user_id": str(
            previous_manifest.get("owner_user_id") or previous_manifest.get("user_id") or ""
        ),
        "tenant_id": str(previous_manifest.get("tenant_id") or "local_tenant"),
        "user_department": str(previous_manifest.get("user_department") or ""),
        "user_team": str(previous_manifest.get("user_team") or ""),
        "acl": previous_manifest.get("acl") or {"read_user_ids": [], "write_user_ids": []},
        "revision": _next_revision(previous_manifest, increment=increment_revision),
        "warnings": preview.warnings,
        "generation_metadata": _sanitize_generation_metadata(
            previous_manifest.get("generation_metadata") or {}
        ),
        "runtime_provenance": _runtime_provenance(
            template_dir=session.template_dir,
            previous=previous_manifest.get("runtime_provenance"),
        ),
    }
    _write_json(session.manifest_path, manifest)
    _upsert_session_index(session, manifest)


def _write_candidate_manifest(
    *,
    session: EditorSession,
    artifact: AssembledDocumentArtifact,
    preview: PreviewDocument,
) -> None:
    template_snapshot = _template_snapshot(session.template_dir)
    manifest = {
        "session_id": session.session_id,
        "template_id": session.template_id,
        "template_dir": str(session.template_dir),
        "template_version": str(template_snapshot.get("template_version") or ""),
        "template_digest": str(template_snapshot.get("template_digest") or ""),
        "resolved_template_path": str(
            template_snapshot.get("resolved_template_path") or session.template_dir
        ),
        "payload_path": str(session.payload_path),
        "assembled_hwpx_path": artifact.output_hwpx_path,
        "manifest_path": str(session.manifest_path),
        "preview_path": str(session.preview_path),
        "preview_version": preview.preview_version,
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "saved_at": None,
        "is_saved": False,
        "user_id": "",
        "owner_user_id": "",
        "tenant_id": "local_tenant",
        "user_department": "",
        "user_team": "",
        "acl": {"read_user_ids": [], "write_user_ids": []},
        "revision": 0,
        "warnings": preview.warnings,
        "generation_metadata": {},
        "runtime_provenance": _runtime_provenance(template_dir=session.template_dir),
    }
    _write_json(session.manifest_path, manifest)


def _template_snapshot(template_dir: Path) -> dict[str, str]:
    manifest: dict[str, Any] = {}
    manifest_path = template_dir / "manifest.json"
    if manifest_path.exists():
        try:
            raw_manifest = _read_json(manifest_path)
            if isinstance(raw_manifest, dict):
                manifest = raw_manifest
        except Exception:
            manifest = {}
    digest = hashlib.sha256()
    if template_dir.exists():
        for path in sorted(item for item in template_dir.rglob("*") if item.is_file()):
            relative_path = path.relative_to(template_dir).as_posix()
            digest.update(relative_path.encode("utf-8"))
            digest.update(b"\0")
            try:
                digest.update(path.read_bytes())
            except OSError:
                continue
            digest.update(b"\0")
    return {
        "template_version": str(
            manifest.get("template_version")
            or manifest.get("version")
            or manifest.get("schema_version")
            or ""
        ),
        "template_digest": digest.hexdigest() if template_dir.exists() else "",
        "resolved_template_path": str(template_dir),
    }


def _materialize_immutable_template_snapshot(
    *,
    template_id: str,
    source_template_dir: Path,
    source_snapshot: dict[str, str],
) -> dict[str, str]:
    digest = str(source_snapshot.get("template_digest") or "").strip()
    if not digest or not source_template_dir.exists():
        return source_snapshot
    snapshot_root = Path(
        os.environ.get("HWP_PRETEXT_TEMPLATE_SNAPSHOT_ROOT")
        or DEFAULT_SESSION_ROOT / "_template_packages"
    )
    version = _safe_template_snapshot_path_part(
        source_snapshot.get("template_version") or "unversioned"
    )
    safe_template_id = _safe_template_snapshot_path_part(template_id)
    snapshot_dir = snapshot_root / safe_template_id / f"{version}-{digest[:16]}"
    if snapshot_dir.exists() and not _template_snapshot_copy_complete(
        source_template_dir=source_template_dir,
        snapshot_dir=snapshot_dir,
    ):
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    if not snapshot_dir.exists():
        snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = snapshot_root / f".{safe_template_id}-{uuid.uuid4().hex}.tmp"
        shutil.copytree(source_template_dir, temp_dir)
        try:
            temp_dir.replace(snapshot_dir)
        except FileExistsError:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except OSError:
            if snapshot_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                raise
    return {
        **source_snapshot,
        "resolved_template_path": str(snapshot_dir),
        "source_template_path": str(source_template_dir),
        "immutable": "true",
    }


def _template_snapshot_copy_complete(
    *,
    source_template_dir: Path,
    snapshot_dir: Path,
) -> bool:
    if not source_template_dir.exists() or not snapshot_dir.exists():
        return False
    for source_path in sorted(item for item in source_template_dir.rglob("*") if item.is_file()):
        relative_path = source_path.relative_to(source_template_dir)
        if not (snapshot_dir / relative_path).is_file():
            return False
    return True


def _safe_template_snapshot_path_part(value: Any) -> str:
    token = "".join(char if char.isalnum() or char in {"-", "_", "."} else "-" for char in str(value))
    return token.strip("-._") or "snapshot"


def _read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as json_file:
        return json.load(json_file)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        temp_file.flush()
        os.fsync(temp_file.fileno())
    temp_path.replace(path)


def session_revision(session: EditorSession) -> int:
    try:
        manifest = read_manifest(session)
    except Exception:
        return 0
    return _revision_from_manifest(manifest)


def _revision_from_manifest(manifest: dict[str, Any]) -> int:
    try:
        return max(0, int(manifest.get("revision") or 0))
    except (TypeError, ValueError):
        return 0


def _coerce_projection_revision(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _payload_projection_user_message(*, status: str, error: str) -> str:
    if status == "current":
        return ""
    if status == "stale":
        return "문서 원본이 먼저 바뀌어 구조화 편집을 다시 준비해야 해요."
    if status == "failed":
        if error:
            return f"문서 구조를 다시 읽지 못했어요. {error}"
        return "문서 구조를 다시 읽지 못했어요. HWPX 편집 내용은 유지됩니다."
    if status == "unsupported":
        return "이 문서는 구조화 편집을 지원하지 않아요. HWPX 원본 편집과 저장만 사용할 수 있어요."
    return ""


def _next_revision(manifest: dict[str, Any], *, increment: bool) -> int:
    current = _revision_from_manifest(manifest)
    return current + 1 if increment else current


def _normalize_acl_user_ids(user_ids: list[str], *, owner_user_id: str = "") -> list[str]:
    owner_user_id = owner_user_id.strip()
    normalized: list[str] = []
    seen: set[str] = set()
    for user_id in user_ids:
        value = str(user_id or "").strip()
        if not value or value == owner_user_id or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return normalized


def _initial_manifest(
    *,
    session: EditorSession,
    current_user: Any | None,
    template_snapshot: dict[str, str] | None = None,
) -> dict[str, Any]:
    now = datetime.now(tz=UTC).isoformat()
    user_id = str(getattr(current_user, "user_id", "") or "")
    tenant_id = str(getattr(current_user, "tenant_id", "") or "local_tenant")
    resolved_template_snapshot = template_snapshot or _template_snapshot(session.template_dir)
    return {
        "session_id": session.session_id,
        "template_id": session.template_id,
        "template_dir": str(session.template_dir),
        "template_version": str(resolved_template_snapshot.get("template_version") or ""),
        "template_digest": str(resolved_template_snapshot.get("template_digest") or ""),
        "resolved_template_path": str(
            resolved_template_snapshot.get("resolved_template_path") or session.template_dir
        ),
        **_artifact_storage_keys(session),
        "session_storage_key": _storage_key_for_path(session, session.session_dir),
        "payload_path": str(session.payload_path),
        "assembled_hwpx_path": str(session.hwpx_path),
        "manifest_path": str(session.manifest_path),
        "preview_path": str(session.preview_path),
        "preview_version": "",
        "source_kind": "",
        "source_filename": "",
        "source_of_truth": "template_payload",
        "payload_projection_status": "current",
        "payload_projection_revision": 0,
        "payload_projection_error": "",
        "status": "ready",
        "missing_reason": "",
        "missing_detected_at": "",
        "created_at": now,
        "updated_at": now,
        "saved_at": None,
        "is_saved": False,
        "user_id": user_id,
        "owner_user_id": user_id,
        "tenant_id": tenant_id,
        "user_department": str(getattr(current_user, "department", "") or ""),
        "user_team": str(getattr(current_user, "team", "") or ""),
        "acl": {"read_user_ids": [], "write_user_ids": []},
        "revision": 0,
        "warnings": [],
        "generation_metadata": {},
        "runtime_provenance": _runtime_provenance(template_dir=session.template_dir),
    }


def _runtime_provenance(
    *,
    template_dir: Path,
    previous: Any = None,
    client: Any = None,
    save_contract_version: str | None = None,
) -> dict[str, str]:
    provenance = {
        str(key): str(value)
        for key, value in (previous.items() if isinstance(previous, dict) else [])
        if str(value).strip()
    }
    template_hwpx_path = template_dir / "template_raw.hwpx"
    provenance.setdefault(
        "template_artifact_sha256",
        _file_sha256(template_hwpx_path) if template_hwpx_path.is_file() else "",
    )
    provenance.setdefault("assembly_schema_version", TEMPLATE_ASSEMBLY_SCHEMA_VERSION)
    provenance.setdefault(
        "assembly_build_id",
        os.environ.get(ASSEMBLY_BUILD_ID_ENV, "").strip() or f"hwp-fit-mcp-{__version__}",
    )
    if isinstance(client, dict):
        provenance.update(
            {
                str(key): str(value)
                for key, value in client.items()
                if str(value).strip()
            }
        )
    if save_contract_version:
        provenance["save_contract_version"] = save_contract_version
    return provenance


def _saved_session_manifest_fields(
    *,
    previous_manifest: dict[str, Any],
    current_user: Any,
) -> dict[str, Any]:
    saved_at = datetime.now(tz=UTC).isoformat()
    user_id = str(
        getattr(current_user, "user_id", "") or previous_manifest.get("user_id") or ""
    )
    return {
        "saved_at": saved_at,
        "is_saved": True,
        "user_id": user_id,
        "owner_user_id": str(
            previous_manifest.get("owner_user_id") or user_id
        ),
        "tenant_id": str(
            getattr(current_user, "tenant_id", "")
            or previous_manifest.get("tenant_id")
            or "local_tenant"
        ),
        "user_department": str(
            getattr(current_user, "department", "")
            or previous_manifest.get("user_department")
            or ""
        ),
        "user_team": str(
            getattr(current_user, "team", "") or previous_manifest.get("user_team") or ""
        ),
    }


def _normalize_client_runtime_provenance(
    *,
    client_verification_version: str | None,
    client_runtime_provenance: dict[str, str] | None,
) -> dict[str, str]:
    raw = client_runtime_provenance or {}
    normalized = {
        field: str(raw.get(field) or "").strip() for field in RHWP_RUNTIME_PROVENANCE_FIELDS
    }
    supplied_fields = [field for field, value in normalized.items() if value]
    if client_verification_version != RHWP_SAVE_VERIFICATION_VERSION:
        if supplied_fields:
            raise ValueError(
                "런타임 빌드 정보는 검증된 HWPX 저장 요청에서만 사용할 수 있어요."
            )
        return {}
    missing_fields = [field for field, value in normalized.items() if not value]
    if missing_fields:
        raise ValueError(
            "검증된 저장에 필요한 런타임 빌드 정보가 빠졌어요: "
            + ", ".join(missing_fields)
        )
    for field in ("rhwp_crate_version", "rhwp_studio_build_id"):
        if not _BUILD_PROVENANCE_VALUE_PATTERN.fullmatch(normalized[field]):
            raise ValueError(f"저장 요청의 {field} 값이 올바르지 않아요.")
    if not _SOURCE_COMMIT_PATTERN.fullmatch(normalized["rhwp_source_commit"]):
        raise ValueError("저장 요청의 rhwp_source_commit 값이 올바르지 않아요.")
    if not _SHA256_PATTERN.fullmatch(normalized["wasm_sha256"]):
        raise ValueError("저장 요청의 wasm_sha256 값이 올바르지 않아요.")
    normalized["rhwp_source_commit"] = normalized["rhwp_source_commit"].lower()
    normalized["wasm_sha256"] = normalized["wasm_sha256"].lower()
    return normalized


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sanitize_generation_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    sanitized = deepcopy(metadata)
    for key in ("source_text", "attachment_text", "source_summary"):
        sanitized.pop(key, None)
    context = sanitized.get("press_release_evidence_context")
    if isinstance(context, dict):
        safe_context = dict(context)
        safe_context.pop("source_text", None)
        safe_supplements: list[dict[str, Any]] = []
        for item in safe_context.get("supplements") or []:
            if not isinstance(item, dict):
                continue
            safe_item = dict(item)
            safe_item.pop("supplement_text", None)
            safe_supplements.append(safe_item)
        safe_context["supplements"] = safe_supplements
        sanitized["press_release_evidence_context"] = safe_context
    return sanitized


def _attachment_count(session_dir: Path) -> int:
    _ = session_dir
    return 0


def _upsert_session_index(session: EditorSession, manifest: dict[str, Any]) -> None:
    try:
        payload = read_payload(session) if session.payload_path.exists() else {}
        upsert_document_session(
            document_index_path(session.session_root),
            manifest=manifest,
            payload=payload,
            attachment_count=_attachment_count(session.session_dir),
        )
    except Exception:
        return


def _session_title_from_manifest(manifest: dict[str, Any], session_dir: Path) -> str:
    payload_path = Path(str(manifest.get("payload_path") or session_dir / "master_payload.json"))
    try:
        payload = _read_json(payload_path)
    except Exception:
        payload = {}
    return document_title_from_payload_manifest(
        payload if isinstance(payload, dict) else {},
        manifest,
    )
