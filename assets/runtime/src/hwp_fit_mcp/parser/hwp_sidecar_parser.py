"""Local sidecar adapter for extracting text from legacy HWP attachments."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

HWP_PARSER_CLI_ENV = "HWP_PRETEXT_HWP_PARSER_CLI"
DEFAULT_HWP_PARSER_TIMEOUT_SECONDS = 15.0
MAX_DIAGNOSTIC_CHARS = 500


@dataclass(frozen=True)
class HwpTextExtractionResult:
    text: str
    warnings: list[str]


def extract_hwp_text_with_sidecar(
    path: str | Path,
    *,
    timeout_seconds: float = DEFAULT_HWP_PARSER_TIMEOUT_SECONDS,
) -> HwpTextExtractionResult:
    """Extract plain text from a .hwp file using the configured local parser sidecar."""

    source_path = Path(path)
    parser_path = _configured_parser_path()
    if parser_path is None:
        return HwpTextExtractionResult(
            text="",
            warnings=[
                "HWP 파일을 읽는 로컬 파서가 설정되지 않았어요. "
                f"{HWP_PARSER_CLI_ENV}에 unhwp 실행 파일 경로를 설정한 뒤 다시 올려 주세요."
            ],
        )
    if not parser_path.exists():
        return HwpTextExtractionResult(
            text="",
            warnings=[
                "HWP 파일을 읽는 로컬 파서를 찾지 못했어요. "
                f"{HWP_PARSER_CLI_ENV} 경로를 확인해 주세요."
            ],
        )
    if not parser_path.is_file():
        return HwpTextExtractionResult(
            text="",
            warnings=[
                "HWP 파일을 읽는 로컬 파서 경로가 실행 파일이 아니에요. "
                f"{HWP_PARSER_CLI_ENV} 설정을 확인해 주세요."
            ],
        )

    try:
        completed = subprocess.run(
            [str(parser_path), "text", str(source_path)],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return HwpTextExtractionResult(
            text="",
            warnings=["HWP 파일을 읽는 시간이 길어졌어요. 파일을 나누거나 다시 확인해 주세요."],
        )
    except OSError as exc:
        return HwpTextExtractionResult(
            text="",
            warnings=[f"HWP 파일을 읽는 로컬 파서를 실행하지 못했어요: {_diagnostic(exc)}"],
        )

    stderr = _diagnostic(completed.stderr)
    if completed.returncode != 0:
        message = (
            "HWP 파일 내용을 읽지 못했어요. "
            "파일이 손상되었거나 암호로 보호되어 있을 수 있어요."
        )
        if stderr:
            message = f"{message} ({stderr})"
        return HwpTextExtractionResult(text="", warnings=[message])

    text = completed.stdout.strip()
    if not text:
        warnings = ["HWP 파일에서 추출할 수 있는 텍스트를 찾지 못했어요."]
        if stderr:
            warnings.append(f"HWP 파서 진단: {stderr}")
        return HwpTextExtractionResult(text="", warnings=warnings)
    return HwpTextExtractionResult(text=text, warnings=[])


def _configured_parser_path() -> Path | None:
    raw_path = os.environ.get(HWP_PARSER_CLI_ENV, "").strip()
    if not raw_path:
        return None
    return Path(raw_path).expanduser()


def _diagnostic(value: object) -> str:
    text = str(value or "").strip()
    text = " ".join(text.split())
    if len(text) <= MAX_DIAGNOSTIC_CHARS:
        return text
    return text[:MAX_DIAGNOSTIC_CHARS].rstrip() + "..."
