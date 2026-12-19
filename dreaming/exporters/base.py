"""Exporter intermediate representation (IR), candidates and adapter protocol.

Adapters only parse their source logs into :class:`ExportedSession` values; the shared
renderer in :mod:`dreaming.exporters.render` turns the IR into the canonical plain-text
transcript format documented in ``docs/transcript_format.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Union


class SourceError(ValueError):
    """The export source path is missing or cannot be read (input error, exit 3)."""


class UnknownSourceError(KeyError):
    """No adapter is registered for the requested ``--from`` source (exit 2)."""


@dataclass
class UserMessage:
    text: str


@dataclass
class AgentMessage:
    text: str


@dataclass
class ToolCall:
    tool_name: str
    # Ordered (field name, value) pairs. Non-string values are rendered as compact JSON.
    fields: list[tuple[str, Any]] = field(default_factory=list)


@dataclass
class ToolResult:
    tool_name: str
    text: str
    is_error: bool = False


@dataclass
class ThreadMessage:
    direction: Literal["sent", "received"]
    peer_agent: str
    text: str


@dataclass
class Event:
    """A meta event, rendered as ``EVENT <type>: <compact deterministic JSON>``."""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)


ExportedEvent = Union[UserMessage, AgentMessage, ToolCall, ToolResult, ThreadMessage, Event]


@dataclass
class ExportedThread:
    id: str
    kind: Literal["primary", "sub"]
    agent_name: str
    events: list[ExportedEvent] = field(default_factory=list)


@dataclass
class ExportedSession:
    session_id: str
    title: str
    agent_name: str
    created_at: str  # ISO 8601 UTC
    notes: list[str] = field(default_factory=list)
    threads: list[ExportedThread] = field(default_factory=list)
    # Optional metadata for the manifest (not rendered into the transcript).
    last_activity: str | None = None


@dataclass
class Candidate:
    """One discovered source file; ``skip_reason`` set means it will not be parsed."""

    source_path: Path
    session_id_hint: str | None
    last_activity: datetime | None
    skip_reason: str | None = None


@dataclass
class ParseResult:
    session: ExportedSession | None
    warnings: list[str] = field(default_factory=list)
    skip_reason: str | None = None


# Adapter protocol (module-level functions/attributes):
#
#   SOURCE: str
#   def discover(source: Path, *, since: datetime | None, settle_seconds: int,
#                now: datetime) -> list[Candidate]
#   def parse(candidate: Candidate) -> ParseResult
