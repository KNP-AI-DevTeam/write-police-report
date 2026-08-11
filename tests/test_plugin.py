from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = (
    REPO_ROOT
    / "plugins"
    / "write-police-report"
    / "skills"
    / "write-police-report"
)
ASSEMBLER_PATH = SKILL_ROOT / "scripts" / "assemble_report.py"


def load_assembler():
    spec = importlib.util.spec_from_file_location("write_police_report_assembler", ASSEMBLER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to import {ASSEMBLER_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PlatformSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.assembler = load_assembler()

    def test_supported_platform_tags(self) -> None:
        cases = {
            ("Darwin", "arm64"): "macos-arm64",
            ("Darwin", "x86_64"): "macos-x86_64",
            ("Linux", "aarch64"): "linux-arm64",
            ("Linux", "AMD64"): "linux-x86_64",
            ("Windows", "ARM64"): "windows-arm64",
            ("Windows", "x64"): "windows-x86_64",
        }
        for (system, machine), expected in cases.items():
            with self.subTest(system=system, machine=machine):
                self.assertEqual(self.assembler.platform_tag(system, machine), expected)

    def test_current_platform_sidecar_exists(self) -> None:
        sidecar = self.assembler.resolve_sidecar()
        self.assertTrue(sidecar.is_file())
        completed = subprocess.run(
            [str(sidecar), "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("rhwp_layout_cli", completed.stdout)


class HwpxSmokeTests(unittest.TestCase):
    def test_assemble_general_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="write-police-report-test-") as temp_dir:
            output_path = Path(temp_dir) / "smoke.hwpx"
            environment = os.environ.copy()
            environment["WRITE_POLICE_REPORT_PYTHON"] = sys.executable
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ASSEMBLER_PATH),
                    "--markdown-file",
                    str(REPO_ROOT / "tests" / "fixtures" / "smoke.md"),
                    "--title",
                    "멀티플랫폼 일반보고 검증",
                    "--department",
                    "KNP AI Devteam",
                    "--written-date",
                    "’26. 8. 11. (화)",
                    "--output-path",
                    str(output_path),
                ],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            result = json.loads(completed.stdout)
            self.assertEqual(Path(result["output_hwpx_path"]).resolve(), output_path.resolve())
            self.assertGreater(result["size_bytes"], 0)
            with ZipFile(output_path) as archive:
                names = set(archive.namelist())
            self.assertIn("mimetype", names)
            self.assertIn("Contents/section0.xml", names)


if __name__ == "__main__":
    unittest.main()
