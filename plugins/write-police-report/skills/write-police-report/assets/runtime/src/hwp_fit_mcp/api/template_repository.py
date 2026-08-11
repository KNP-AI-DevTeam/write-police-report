"""Repository abstraction for local template package management."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hwp_fit_mcp.api.editor_runtime_policy import editor_runtime_uses_template_raw
from hwp_fit_mcp.templates import (
    DEFAULT_TEMPLATE_ID,
    TemplateContentSchema,
    TemplateManifest,
    TemplateStyleProfile,
    TemplateValidationReport,
    canonical_template_id,
    extract_template_package_from_hwpx,
    load_template_raw_catalog,
    validate_hwpx_template_integrity,
    validate_template_id,
)
from hwp_fit_mcp.templates.identity import LEGACY_TEMPLATE_DIR_NAMES

RAW_PACKAGE_FILE_NAMES = {
    "manifest.json",
    "content_schema.json",
    "template_raw.hwpx",
}
MAX_TEMPLATE_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class TemplatePackageSummary:
    template_id: str
    template_name: str
    status: str
    schema_version: str
    field_count: int
    occurrence_count: int
    updated_at: str
    has_sample_payload: bool
    catalog_visibility: str
    owner_service: str | None


@dataclass(frozen=True)
class TemplatePackageDetail:
    package_dir: Path
    summary: TemplatePackageSummary
    manifest: TemplateManifest
    content_schema: TemplateContentSchema
    style_profile: TemplateStyleProfile
    sample_payload: dict[str, Any] | None


@dataclass(frozen=True)
class TemplateStage:
    stage_id: str
    source_filename: str
    source_hwpx_path: Path
    validation_report: TemplateValidationReport
    extracted_template_id: str | None = None


@dataclass(frozen=True)
class TemplateApplyResult:
    template_id: str
    detail: TemplatePackageDetail
    archived_path: Path | None
    warnings: list[str]


class TemplateRepository(ABC):
    """Storage boundary for template package lifecycle operations."""

    @abstractmethod
    def list(
        self,
        *,
        include_archived: bool = True,
        include_service: bool = False,
    ) -> list[TemplatePackageSummary]:
        raise NotImplementedError

    @abstractmethod
    def get(self, template_id: str, *, include_archived: bool = False) -> TemplatePackageDetail:
        raise NotImplementedError

    @abstractmethod
    def stage(self, *, source_filename: str, content: bytes) -> TemplateStage:
        raise NotImplementedError

    @abstractmethod
    def extract(
        self,
        *,
        stage_id: str,
        template_id: str | None = None,
        template_name: str | None = None,
    ) -> TemplateStage:
        raise NotImplementedError

    @abstractmethod
    def get_staged_detail(self, *, stage_id: str) -> TemplatePackageDetail:
        raise NotImplementedError

    @abstractmethod
    def apply(
        self,
        *,
        stage_id: str,
        template_id: str | None = None,
        template_name: str | None = None,
    ) -> TemplateApplyResult:
        raise NotImplementedError

    @abstractmethod
    def update_sample(self, *, template_id: str, payload: dict[str, Any]) -> TemplatePackageDetail:
        raise NotImplementedError

    @abstractmethod
    def update_content_schema(
        self,
        *,
        template_id: str,
        content_schema: TemplateContentSchema,
    ) -> TemplatePackageDetail:
        raise NotImplementedError

    @abstractmethod
    def soft_delete(self, *, template_id: str) -> Path:
        raise NotImplementedError


class FileTemplateRepository(TemplateRepository):
    """Filesystem-backed template repository for the local editor."""

    def __init__(
        self,
        *,
        template_root: Path,
        staging_root: Path,
        trash_root: Path | None = None,
    ) -> None:
        self.template_root = template_root
        self.staging_root = staging_root
        self.trash_root = trash_root or template_root / ".trash"

    def list(
        self,
        *,
        include_archived: bool = True,
        include_service: bool = False,
    ) -> list[TemplatePackageSummary]:
        if not self.template_root.exists():
            return []
        summaries = [
            self._summary_from_dir(path, status="active")
            for path in sorted(self.template_root.iterdir(), key=lambda item: item.name)
            if self._is_package_dir(path)
        ]
        if include_archived and self.trash_root.exists():
            summaries.extend(
                self._summary_from_dir(path, status="archived")
                for path in sorted(self.trash_root.iterdir(), key=lambda item: item.name)
                if self._is_package_dir(path)
            )
        visible_summaries = (
            summaries
            if include_service
            else [
                summary
                for summary in summaries
                if summary.catalog_visibility != "service"
            ]
        )
        return sorted(
            visible_summaries,
            key=lambda summary: (
                summary.status != "active",
                summary.template_id != DEFAULT_TEMPLATE_ID,
                summary.template_name,
                summary.template_id,
            ),
        )

    def get(self, template_id: str, *, include_archived: bool = False) -> TemplatePackageDetail:
        resolved_template_id = canonical_template_id(template_id)
        template_path = self._resolve_template_dir(resolved_template_id)
        if template_path.exists():
            return self._detail_from_dir(template_path, status="active")
        if self.template_root.exists():
            for active_path in self.template_root.iterdir():
                if not self._is_package_dir(active_path):
                    continue
                manifest = self._read_manifest(active_path)
                if canonical_template_id(manifest.template_id) == resolved_template_id:
                    return self._detail_from_dir(active_path, status="active")
        if include_archived and self.trash_root.exists():
            for archived_path in self.trash_root.iterdir():
                if self._is_package_dir(archived_path):
                    manifest = self._read_manifest(archived_path)
                    if canonical_template_id(manifest.template_id) == resolved_template_id:
                        return self._detail_from_dir(archived_path, status="archived")
        raise FileNotFoundError(f"Template not found: {template_id}")

    def stage(self, *, source_filename: str, content: bytes) -> TemplateStage:
        if not content:
            raise ValueError("올린 템플릿 파일이 비어 있어요. 파일을 확인한 뒤 다시 올려 주세요.")
        if len(content) > MAX_TEMPLATE_UPLOAD_SIZE_BYTES:
            raise ValueError(
                f"HWPX 양식 파일은 {MAX_TEMPLATE_UPLOAD_SIZE_BYTES // (1024 * 1024)}MB까지 올릴 수 있어요."
            )
        stage_id = uuid.uuid4().hex[:12]
        stage_dir = self._stage_dir(stage_id)
        stage_dir.mkdir(parents=True, exist_ok=False)
        safe_filename = _safe_filename(source_filename) or "template_raw.hwpx"
        source_path = stage_dir / safe_filename
        source_path.write_bytes(content)
        validation_report = validate_hwpx_template_integrity(source_path)
        stage = TemplateStage(
            stage_id=stage_id,
            source_filename=safe_filename,
            source_hwpx_path=source_path,
            validation_report=validation_report,
        )
        self._write_stage_metadata(stage)
        return stage

    def extract(
        self,
        *,
        stage_id: str,
        template_id: str | None = None,
        template_name: str | None = None,
    ) -> TemplateStage:
        stage = self._load_stage(stage_id)
        if not stage.validation_report.is_valid:
            raise ValueError("템플릿 검증을 먼저 통과해야 추출할 수 있어요.")
        resolved_template_name = _safe_template_name(
            template_name or Path(stage.source_filename).stem or "새 양식"
        )
        resolved_template_id = (
            _safe_template_id(template_id)
            if template_id
            else stage.extracted_template_id
            or _generated_template_id(stage_id=stage.stage_id, template_name=resolved_template_name)
        )
        extracted_dir = self._stage_dir(stage_id) / "extracted" / resolved_template_id
        if extracted_dir.exists():
            shutil.rmtree(extracted_dir)
        catalog = extract_template_package_from_hwpx(
            stage.source_hwpx_path,
            extracted_dir,
            overwrite=True,
            validation_report=stage.validation_report,
        )
        if (
            catalog.manifest.template_id != resolved_template_id
            or catalog.manifest.template_name != resolved_template_name
        ):
            self._rewrite_template_identity(
                extracted_dir,
                template_id=resolved_template_id,
                template_name=resolved_template_name,
            )
        stage = TemplateStage(
            stage_id=stage.stage_id,
            source_filename=stage.source_filename,
            source_hwpx_path=stage.source_hwpx_path,
            validation_report=stage.validation_report,
            extracted_template_id=resolved_template_id,
        )
        self._write_stage_metadata(stage)
        return stage

    def get_staged_detail(self, *, stage_id: str) -> TemplatePackageDetail:
        stage = self._load_stage(stage_id)
        if not stage.extracted_template_id:
            raise FileNotFoundError(f"Stage has no extracted template package: {stage_id}")
        extracted_dir = self._stage_dir(stage_id) / "extracted" / stage.extracted_template_id
        if not self._is_package_dir(extracted_dir):
            raise FileNotFoundError(f"Extracted template package not found for stage: {stage_id}")
        return self._detail_from_dir(extracted_dir, status="active")

    def apply(
        self,
        *,
        stage_id: str,
        template_id: str | None = None,
        template_name: str | None = None,
    ) -> TemplateApplyResult:
        stage = self._load_stage(stage_id)
        requested_template_name = _safe_template_name(template_name) if template_name else None
        fallback_template_name = requested_template_name or _safe_template_name(
            Path(stage.source_filename).stem or "새 양식"
        )
        resolved_template_id = (
            _safe_template_id(template_id)
            if template_id
            else stage.extracted_template_id
            or _generated_template_id(stage_id=stage.stage_id, template_name=fallback_template_name)
        )
        extracted_template_id = stage.extracted_template_id or resolved_template_id
        extracted_dir = self._stage_dir(stage_id) / "extracted" / extracted_template_id
        if not self._is_package_dir(extracted_dir):
            raise FileNotFoundError(f"Extracted template package not found for stage: {stage_id}")
        manifest = self._read_manifest(extracted_dir)
        resolved_template_name = requested_template_name or _safe_template_name(
            manifest.template_name or Path(stage.source_filename).stem or "새 양식"
        )
        if (
            canonical_template_id(manifest.template_id) != resolved_template_id
            or manifest.template_name != resolved_template_name
        ):
            self._rewrite_template_identity(
                extracted_dir,
                template_id=resolved_template_id,
                template_name=resolved_template_name,
            )
            extracted_template_id = resolved_template_id

        target_dir = self._template_dir(resolved_template_id)
        existing_target_dir = self._resolve_template_dir(resolved_template_id)
        duplicate = self._find_active_by_template_name(
            resolved_template_name,
            exclude_template_id=resolved_template_id,
        )
        if duplicate is not None:
            raise ValueError("이미 같은 이름의 양식이 있어요. 다른 이름을 입력해 주세요.")
        version_dir = self._materialize_version_dir(
            extracted_dir=extracted_dir,
            template_id=resolved_template_id,
            rewrite_identity=extracted_template_id != resolved_template_id,
        )
        next_active_dir = self.template_root / f".{resolved_template_id}-{uuid.uuid4().hex[:8]}.next"
        shutil.copytree(version_dir, next_active_dir)
        archived_path: Path | None = None
        warnings: list[str] = []
        try:
            if existing_target_dir.exists():
                archived_path = self._archive_template_dir(existing_target_dir)
                warnings.append(f"기존 템플릿은 보관함으로 옮겼어요: {archived_path}")
            next_active_dir.replace(target_dir)
        except Exception:
            shutil.rmtree(next_active_dir, ignore_errors=True)
            raise

        detail = self._detail_from_dir(target_dir, status="active")
        return TemplateApplyResult(
            template_id=resolved_template_id,
            detail=detail,
            archived_path=archived_path,
            warnings=warnings,
        )

    def update_sample(self, *, template_id: str, payload: dict[str, Any]) -> TemplatePackageDetail:
        template_path = self._resolve_template_dir(canonical_template_id(template_id))
        if not self._is_package_dir(template_path):
            raise FileNotFoundError(f"Template not found: {template_id}")
        _write_json(template_path / "sample_input.json", payload)
        return self._detail_from_dir(template_path, status="active")

    def update_content_schema(
        self,
        *,
        template_id: str,
        content_schema: TemplateContentSchema,
    ) -> TemplatePackageDetail:
        template_path = self._resolve_template_dir(canonical_template_id(template_id))
        if not self._is_package_dir(template_path):
            raise FileNotFoundError(f"Template not found: {template_id}")
        _write_json(template_path / "content_schema.json", content_schema.model_dump(mode="json"))
        return self._detail_from_dir(template_path, status="active")

    def soft_delete(self, *, template_id: str) -> Path:
        template_path = self._resolve_template_dir(canonical_template_id(template_id))
        if not self._is_package_dir(template_path):
            raise FileNotFoundError(f"Template not found: {template_id}")
        return self._archive_template_dir(template_path)

    def _template_dir(self, template_id: str) -> Path:
        return self.template_root / _safe_template_id(template_id)

    def _resolve_template_dir(self, template_id: str) -> Path:
        resolved_template_id = canonical_template_id(template_id)
        direct_path = self.template_root / resolved_template_id
        if direct_path.exists():
            return direct_path
        for legacy_name in LEGACY_TEMPLATE_DIR_NAMES.get(resolved_template_id, ()):
            legacy_path = self.template_root / legacy_name
            if legacy_path.exists():
                return legacy_path
        return direct_path

    def _stage_dir(self, stage_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{12}", stage_id):
            raise ValueError(f"Invalid stage_id: {stage_id}")
        return self.staging_root / stage_id

    def _archive_template_dir(self, template_path: Path) -> Path:
        self.trash_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        archive_path = self.trash_root / f"{template_path.name}-{timestamp}"
        suffix = 1
        while archive_path.exists():
            archive_path = self.trash_root / f"{template_path.name}-{timestamp}-{suffix}"
            suffix += 1
        shutil.move(str(template_path), archive_path)
        return archive_path

    def _find_active_by_template_name(
        self,
        template_name: str,
        *,
        exclude_template_id: str,
    ) -> TemplatePackageSummary | None:
        normalized_name = _safe_template_name(template_name)
        excluded_id = canonical_template_id(exclude_template_id)
        if not self.template_root.exists():
            return None
        for path in self.template_root.iterdir():
            if not self._is_package_dir(path):
                continue
            summary = self._summary_from_dir(path, status="active")
            if canonical_template_id(summary.template_id) == excluded_id:
                continue
            if _safe_template_name(summary.template_name) == normalized_name:
                return summary
        return None

    def _materialize_version_dir(
        self,
        *,
        extracted_dir: Path,
        template_id: str,
        rewrite_identity: bool,
    ) -> Path:
        self.template_root.mkdir(parents=True, exist_ok=True)
        digest = _digest_template_dir(extracted_dir)
        version_root = self.template_root / ".versions" / template_id
        manifest = self._read_manifest(extracted_dir)
        version = _safe_version_part(manifest.schema_version or "unversioned")
        version_dir = version_root / f"{version}-{digest[:16]}"
        if version_dir.exists():
            return version_dir
        version_root.mkdir(parents=True, exist_ok=True)
        temp_dir = version_root / f".{uuid.uuid4().hex}.tmp"
        shutil.copytree(extracted_dir, temp_dir)
        if rewrite_identity:
            self._rewrite_template_identity(temp_dir, template_id=template_id)
        try:
            temp_dir.replace(version_dir)
        except FileExistsError:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except OSError:
            if version_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                raise
        return version_dir

    def _is_package_dir(self, path: Path) -> bool:
        if not path.is_dir() or not all((path / name).exists() for name in RAW_PACKAGE_FILE_NAMES):
            return False
        if editor_runtime_uses_template_raw():
            return True
        return (path / "style_profile.json").exists()

    def _read_manifest(self, template_dir: Path) -> TemplateManifest:
        manifest = TemplateManifest.model_validate(_read_json(template_dir / "manifest.json"))
        canonical_id = canonical_template_id(manifest.template_id)
        if manifest.template_id == canonical_id:
            return manifest
        return manifest.model_copy(update={"template_id": canonical_id})

    def _summary_from_dir(self, template_dir: Path, *, status: str) -> TemplatePackageSummary:
        manifest = self._read_manifest(template_dir)
        updated_at = manifest.generated_at
        try:
            updated_at = datetime.fromtimestamp(
                (template_dir / "manifest.json").stat().st_mtime,
                tz=UTC,
            ).isoformat()
        except OSError:
            pass
        return TemplatePackageSummary(
            template_id=canonical_template_id(manifest.template_id),
            template_name=manifest.template_name,
            status=status,
            schema_version=manifest.schema_version,
            field_count=manifest.field_count,
            occurrence_count=manifest.occurrence_count,
            updated_at=updated_at,
            has_sample_payload=(template_dir / "sample_input.json").exists(),
            catalog_visibility=manifest.catalog_visibility,
            owner_service=manifest.owner_service,
        )

    def _detail_from_dir(self, template_dir: Path, *, status: str) -> TemplatePackageDetail:
        manifest = self._read_manifest(template_dir)
        content_schema = TemplateContentSchema.model_validate(
            _read_json(template_dir / "content_schema.json"),
        )
        content_schema = content_schema.model_copy(
            update={"template_id": canonical_template_id(content_schema.template_id)}
        )
        style_profile = self._style_profile_from_dir(template_dir)
        style_profile = style_profile.model_copy(
            update={"template_id": canonical_template_id(style_profile.template_id)}
        )
        sample_payload_path = template_dir / "sample_input.json"
        sample_payload = _read_json(sample_payload_path) if sample_payload_path.exists() else None
        if sample_payload is not None and not isinstance(sample_payload, dict):
            raise ValueError(f"Sample payload must be a JSON object: {sample_payload_path}")
        return TemplatePackageDetail(
            package_dir=template_dir,
            summary=self._summary_from_dir(template_dir, status=status),
            manifest=manifest,
            content_schema=content_schema,
            style_profile=style_profile,
            sample_payload=sample_payload,
        )

    def _style_profile_from_dir(self, template_dir: Path) -> TemplateStyleProfile:
        style_profile_path = template_dir / "style_profile.json"
        if editor_runtime_uses_template_raw():
            return load_template_raw_catalog(template_dir).style_profile
        if style_profile_path.exists():
            return TemplateStyleProfile.model_validate(_read_json(style_profile_path))
        raise FileNotFoundError(f"Template style profile not found: {style_profile_path}")

    def _load_stage(self, stage_id: str) -> TemplateStage:
        stage_dir = self._stage_dir(stage_id)
        metadata_path = stage_dir / "stage.json"
        if not metadata_path.exists():
            raise FileNotFoundError(f"Template stage not found: {stage_id}")
        metadata = _read_json(metadata_path)
        return TemplateStage(
            stage_id=stage_id,
            source_filename=metadata["source_filename"],
            source_hwpx_path=Path(metadata["source_hwpx_path"]),
            validation_report=TemplateValidationReport.model_validate(metadata["validation_report"]),
            extracted_template_id=metadata.get("extracted_template_id"),
        )

    def _write_stage_metadata(self, stage: TemplateStage) -> None:
        _write_json(
            self._stage_dir(stage.stage_id) / "stage.json",
            {
                "stage_id": stage.stage_id,
                "source_filename": stage.source_filename,
                "source_hwpx_path": str(stage.source_hwpx_path),
                "validation_report": stage.validation_report.model_dump(mode="json"),
                "extracted_template_id": stage.extracted_template_id,
                "updated_at": datetime.now(tz=UTC).isoformat(),
            },
        )

    def _rewrite_template_identity(
        self,
        template_dir: Path,
        *,
        template_id: str,
        template_name: str | None = None,
    ) -> None:
        resolved_template_name = _safe_template_name(template_name or template_id)
        manifest_payload = _read_json(template_dir / "manifest.json")
        manifest_payload["template_id"] = template_id
        manifest_payload["template_name"] = resolved_template_name
        _write_json(template_dir / "manifest.json", manifest_payload)

        for filename in ("content_schema.json", "style_profile.json"):
            if not (template_dir / filename).exists():
                continue
            payload = _read_json(template_dir / filename)
            payload["template_id"] = template_id
            payload["template_name"] = resolved_template_name
            _write_json(template_dir / filename, payload)


def _safe_template_id(template_id: str) -> str:
    return validate_template_id(template_id)


def _safe_template_name(template_name: str) -> str:
    resolved = " ".join(str(template_name or "").split()).strip()
    if not resolved:
        raise ValueError("양식 이름을 입력해 주세요.")
    return resolved


def _generated_template_id(*, stage_id: str, template_name: str) -> str:
    seed = f"{stage_id}\0{template_name}".encode("utf-8")
    digest = hashlib.sha256(seed).hexdigest()[:12]
    return f"custom-template-{digest}"


def _safe_filename(filename: str) -> str:
    name = Path(filename.strip()).name
    if not name:
        return ""
    return name


def _safe_version_part(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip(".-")
    return safe or "unversioned"


def _digest_template_dir(template_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in template_dir.rglob("*") if item.is_file()):
        relative_path = path.relative_to(template_dir).as_posix()
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as json_file:
        return json.load(json_file)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
