#!/usr/bin/env python3
"""Assemble parser-friendly Markdown into the bundled police general-report HWPX."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from zipfile import ZipFile, is_zipfile

SKILL_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = SKILL_ROOT / "assets" / "runtime"
TEMPLATE_DIR = RUNTIME_ROOT / "templates" / "일반보고"

SUPPORTED_RUNTIME_TAGS = (
    "macos-arm64",
    "macos-x86_64",
    "linux-arm64",
    "linux-x86_64",
    "windows-arm64",
    "windows-x86_64",
)


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Assemble Markdown with the bundled police general-report template."
    )
    parser.add_argument(
        "--show-context",
        action="store_true",
        help="Print bundled prompt, style, schema, template, and runtime paths as JSON.",
    )
    parser.add_argument("--markdown-file", type=Path)
    parser.add_argument("--title")
    parser.add_argument("--department", default="부서명")
    parser.add_argument("--written-date")
    parser.add_argument("--output-path", type=Path)
    return parser


def normalize_machine(machine: str) -> str:
    normalized = machine.strip().lower().replace("-", "_")
    if normalized in {"arm64", "aarch64"}:
        return "arm64"
    if normalized in {"amd64", "x64", "x86_64"}:
        return "x86_64"
    raise RuntimeError(f"Unsupported CPU architecture: {machine or 'unknown'}")


def platform_tag(system: str | None = None, machine: str | None = None) -> str:
    system_name = (system or platform.system()).strip().lower()
    system_aliases = {
        "darwin": "macos",
        "linux": "linux",
        "windows": "windows",
    }
    operating_system = system_aliases.get(system_name)
    if not operating_system:
        raise RuntimeError(f"Unsupported operating system: {system_name or 'unknown'}")
    return f"{operating_system}-{normalize_machine(machine or platform.machine())}"


def sidecar_filename(runtime_tag: str) -> str:
    return "rhwp_layout_cli.exe" if runtime_tag.startswith("windows-") else "rhwp_layout_cli"


def validate_sidecar(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise RuntimeError(f"rhwp sidecar not found: {resolved}")
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        raise RuntimeError(f"rhwp sidecar is not executable: {resolved}")
    return resolved


def resolve_sidecar() -> Path:
    configured = os.environ.get("WRITE_POLICE_REPORT_RHWP_LAYOUT_CLI", "").strip()
    if configured:
        return validate_sidecar(Path(configured))

    runtime_tag = platform_tag()
    bundled = RUNTIME_ROOT / "bin" / runtime_tag / sidecar_filename(runtime_tag)
    if not bundled.is_file():
        supported = ", ".join(SUPPORTED_RUNTIME_TAGS)
        raise RuntimeError(
            f"No bundled rhwp sidecar for {runtime_tag}. Supported targets: {supported}. "
            "Set WRITE_POLICE_REPORT_RHWP_LAYOUT_CLI to a compatible native executable."
        )
    return validate_sidecar(bundled)


def context_paths(sidecar_path: Path | None = None) -> dict[str, str]:
    resolved_sidecar = sidecar_path or resolve_sidecar()
    return {
        "markdown_prompt": str(TEMPLATE_DIR / "SYSTEM_PROMPT_MARKDOWN.md"),
        "public_document_style": str(
            RUNTIME_ROOT
            / "src"
            / "hwp_fit_mcp"
            / "assets"
            / "prompts"
            / "public_document_style_ko.md"
        ),
        "content_schema": str(TEMPLATE_DIR / "content_schema.json"),
        "template_manifest": str(TEMPLATE_DIR / "manifest.json"),
        "template_hwpx": str(TEMPLATE_DIR / "template_raw.hwpx"),
        "assembly_runtime": str(RUNTIME_ROOT / "src" / "hwp_fit_mcp"),
        "rhwp_sidecar": str(resolved_sidecar),
        "runtime_platform": platform_tag(),
    }


def validate_runtime() -> Path:
    sidecar_path = resolve_sidecar()
    context = context_paths(sidecar_path)
    required_paths = [
        Path(context[key])
        for key in (
            "markdown_prompt",
            "public_document_style",
            "content_schema",
            "template_manifest",
            "template_hwpx",
            "assembly_runtime",
        )
    ]
    required_paths.extend(
        [RUNTIME_ROOT / "pyproject.toml", RUNTIME_ROOT / "uv.lock"]
    )
    missing = [str(path) for path in required_paths if not path.exists()]
    if missing:
        raise RuntimeError(f"Bundled runtime is incomplete: {', '.join(missing)}")
    return sidecar_path


def validate_markdown(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise RuntimeError(f"Markdown file not found: {resolved}")
    text = resolved.read_text(encoding="utf-8-sig")
    first_nonempty = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not first_nonempty.startswith("□ "):
        raise RuntimeError("The first non-empty Markdown line must start with '□ '.")
    return resolved


def validate_output_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.suffix.lower() != ".hwpx":
        raise RuntimeError("Output path must end with .hwpx.")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


def format_local_date(value: date) -> str:
    weekday = ("월", "화", "수", "목", "금", "토", "일")[value.weekday()]
    return f"’{value.year % 100:02d}. {value.month}. {value.day}. ({weekday})"


def python_has_runtime_dependencies(candidate: Path) -> bool:
    completed = subprocess.run(
        [
            str(candidate),
            "-c",
            "import lxml, PIL, pydantic, tzdata",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def resolve_runtime_python() -> Path:
    configured = os.environ.get("WRITE_POLICE_REPORT_PYTHON", "").strip()
    runtime_python_root = (
        Path.home()
        / ".cache"
        / "codex-runtimes"
        / "codex-primary-runtime"
        / "dependencies"
        / "python"
    )
    candidates = [
        Path(configured).expanduser() if configured else None,
        Path(sys.executable),
        runtime_python_root / "bin" / "python3",
        runtime_python_root / "python.exe",
        runtime_python_root / "Scripts" / "python.exe",
    ]
    candidates.extend(
        Path(discovered)
        for name in ("python3.12", "python3", "python")
        if (discovered := shutil.which(name))
    )

    seen: set[Path] = set()
    for candidate in candidates:
        if not candidate:
            continue
        candidate = candidate.expanduser().resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        if (
            candidate.is_file()
            and (os.name == "nt" or os.access(candidate, os.X_OK))
            and python_has_runtime_dependencies(candidate)
        ):
            return candidate
    raise RuntimeError(
        "No Python runtime with lxml, Pillow, pydantic, and tzdata is available. "
        "Set WRITE_POLICE_REPORT_PYTHON to a compatible Python 3.12 executable."
    )


def assemble(args: argparse.Namespace) -> dict[str, object]:
    sidecar_path = validate_runtime()
    if not args.markdown_file or not args.title or not args.output_path:
        raise RuntimeError(
            "--markdown-file, --title, and --output-path are required for assembly."
        )

    runtime_python = resolve_runtime_python()

    markdown_path = validate_markdown(args.markdown_file)
    output_path = validate_output_path(args.output_path)
    written_date = args.written_date or format_local_date(datetime.now().astimezone().date())
    environment = os.environ.copy()
    writable_runtime_root = Path(tempfile.gettempdir()) / "write-police-report-runtime"
    python_path = str(RUNTIME_ROOT / "src")
    if existing_python_path := environment.get("PYTHONPATH"):
        python_path = f"{python_path}{os.pathsep}{existing_python_path}"
    environment.update(
        {
            "HWP_PRETEXT_REPO_ROOT": str(RUNTIME_ROOT),
            "HWP_PRETEXT_TEMPLATE_ROOT": str(RUNTIME_ROOT / "templates"),
            "HWP_PRETEXT_RHWP_LAYOUT_CLI": str(sidecar_path),
            "HWP_PRETEXT_RHWP_CONCURRENCY_DB": str(
                writable_runtime_root / "document_index.db"
            ),
            "HWP_PRETEXT_SESSION_ROOT": str(writable_runtime_root / "sessions"),
            "PYTHONPATH": python_path,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )

    command = [
        str(runtime_python),
        str(SKILL_ROOT / "scripts" / "runtime_assemble.py"),
        "--template-dir",
        str(TEMPLATE_DIR),
        "--markdown-file",
        str(markdown_path),
        "--title",
        args.title.strip(),
        "--department",
        args.department.strip() or "부서명",
        "--written-date",
        written_date.strip(),
        "--output-path",
        str(output_path),
        "--render-config",
        str(RUNTIME_ROOT / "config" / "template_rendering.toml"),
    ]
    completed = subprocess.run(
        command,
        cwd=RUNTIME_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown failure"
        raise RuntimeError(f"HWPX assembly failed: {detail}")

    validate_hwpx(output_path)
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Assembly runtime returned invalid JSON.") from exc
    result["output_hwpx_path"] = str(output_path)
    result["size_bytes"] = output_path.stat().st_size
    return result


def validate_hwpx(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Assembly did not create a non-empty HWPX: {path}")
    if not is_zipfile(path):
        raise RuntimeError(f"Assembled output is not a valid ZIP-based HWPX package: {path}")
    with ZipFile(path) as archive:
        names = set(archive.namelist())
    required_members = {"mimetype", "Contents/section0.xml"}
    missing = sorted(required_members - names)
    if missing:
        raise RuntimeError(f"Assembled HWPX is missing required members: {', '.join(missing)}")


def main() -> int:
    configure_utf8_stdio()
    args = build_parser().parse_args()
    try:
        if args.show_context:
            sidecar_path = validate_runtime()
            print(json.dumps(context_paths(sidecar_path), ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(assemble(args), ensure_ascii=False, indent=2))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
