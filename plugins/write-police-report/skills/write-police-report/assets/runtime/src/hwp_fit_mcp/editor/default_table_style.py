"""Access helpers for the packaged default dynamic-table style asset."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import as_file, files
from pathlib import Path

_ASSET_PACKAGE = "hwp_fit_mcp.assets"
_DEFAULT_TABLE_STYLE_ASSET_NAME = "default_table_style.hwpx"


@contextmanager
def default_table_style_path() -> Iterator[Path]:
    """Yield a filesystem path to the packaged default table-style HWPX asset."""

    resource = files(_ASSET_PACKAGE).joinpath(_DEFAULT_TABLE_STYLE_ASSET_NAME)
    with as_file(resource) as extracted_path:
        yield Path(extracted_path)


def default_table_style_asset_name() -> str:
    """Return the canonical packaged default style filename."""

    return _DEFAULT_TABLE_STYLE_ASSET_NAME
