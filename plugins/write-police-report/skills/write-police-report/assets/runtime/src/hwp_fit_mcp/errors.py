"""Shared exception types for the project."""

from __future__ import annotations


class HwpFitError(Exception):
    """Base class for project-specific exceptions."""


class OptionalDependencyError(HwpFitError):
    """Raised when an optional runtime dependency is unavailable."""


class AdapterNotConfiguredError(HwpFitError):
    """Raised when an adapter is intentionally unavailable or incomplete."""


class DocumentReadError(HwpFitError):
    """Raised when a source document cannot be loaded into the internal IR."""

