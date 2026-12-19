"""Transcript exporter source registry (FR-3.2).

Add a new source by creating ``dreaming/exporters/<source>.py`` implementing the
adapter protocol from :mod:`dreaming.exporters.base`, registering it in ``ADAPTERS``
below, adding fixture/golden tests and documenting it in ``docs/exporters.md``.
"""

from __future__ import annotations

from typing import Any

from . import claude_code
from .base import SourceError, UnknownSourceError

ADAPTERS: dict[str, Any] = {claude_code.SOURCE: claude_code}


def register(name: str, adapter: Any) -> Any:
    """Register (or replace) an adapter module under ``name`` and return it."""
    ADAPTERS[name] = adapter
    return adapter


def list_sources() -> list[str]:
    return sorted(ADAPTERS)


def get_adapter(name: str) -> Any:
    """Resolve ``--from <name>`` to a registered adapter module."""
    key = (name or "").strip().lower()
    if key in ADAPTERS:
        return ADAPTERS[key]
    raise UnknownSourceError(
        f"Unknown export source {name!r}; available sources: {', '.join(list_sources())}."
    )


__all__ = [
    "ADAPTERS",
    "SourceError",
    "UnknownSourceError",
    "get_adapter",
    "list_sources",
    "register",
]
