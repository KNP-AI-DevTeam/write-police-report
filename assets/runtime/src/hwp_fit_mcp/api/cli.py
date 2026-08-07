"""Command line runner for the local editor API."""

from __future__ import annotations

import argparse
import subprocess
import sys

import uvicorn
from hwp_fit_mcp.runtime_paths import project_root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hwp-pretext-api")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind. Defaults to 127.0.0.1.")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind. Defaults to 8000.")
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable uvicorn reload for local dev.",
    )
    args = parser.parse_args(argv)
    repo_root = project_root()
    if args.reload:
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            "hwp_fit_mcp.api.app:app",
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--reload",
            "--reload-dir",
            str(repo_root / "src"),
        ]
        return subprocess.run(command, cwd=repo_root, check=False).returncode
    uvicorn.run(
        "hwp_fit_mcp.api.app:app",
        host=args.host,
        port=args.port,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
