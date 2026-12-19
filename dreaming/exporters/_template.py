"""Skeleton for a new transcript source adapter (not registered).

Copy this file to ``dreaming/exporters/<source>.py``, set ``SOURCE``, implement
``discover`` and ``parse`` so they return IR objects (never plain-text transcript
strings), register the module in ``dreaming/exporters/__init__.py`` (one line in
``ADAPTERS``), add fixture + golden tests (see ``tests/test_exporters.py``) and record
the source in ``docs/exporters.md``.

See ``docs/exporters.md`` for the full protocol and ``docs/transcript_format.md`` for
the canonical rendered format (the shared renderer owns all formatting and escaping).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from .base import (
    AgentMessage,
    Candidate,
    ExportedSession,
    ExportedThread,
    ParseResult,
    SourceError,
    ToolCall,
    ToolResult,
    UserMessage,
)

SOURCE = "my-source"  # the value used with --from


def discover(
    source: Path, *, since: datetime | None, settle_seconds: int, now: datetime
) -> list[Candidate]:
    """Find source files and decide which are candidates or skipped.

    - Raise ``SourceError`` when ``source`` is missing/invalid (input error, exit 3).
    - For each file return a ``Candidate(source_path, session_id_hint, last_activity,
      skip_reason)``. Set ``skip_reason`` to one of ``empty``, ``still-active``,
      ``before-since``, ``unsupported-extension`` (or another short slug) when the file
      must not be exported. ``discover`` must not write anything.
    """
    source = Path(source)
    if not source.exists():
        raise SourceError(f"Export source does not exist: {source}")
    # Example: one source file per session, .jsonl only, recursive.
    files = (
        [source.resolve()]
        if source.is_file()
        else sorted(p.resolve() for p in source.rglob("*.jsonl") if p.is_file())
    )
    now = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    out: list[Candidate] = []
    for path in files:
        stat = path.stat()
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
        reason: str | None = None
        if stat.st_size == 0:
            reason = "empty"
        elif settle_seconds and (now - mtime).total_seconds() < settle_seconds:
            reason = "still-active"
        elif since is not None and mtime < since.astimezone(UTC):
            reason = "before-since"
        out.append(
            Candidate(
                source_path=path,
                session_id_hint=path.stem,
                last_activity=mtime,
                skip_reason=reason,
            )
        )
    return out


def parse(candidate: Candidate) -> ParseResult:
    """Parse one candidate file into an ``ExportedSession`` (or a skip reason).

    Return ``ParseResult(session=None, warnings=[...], skip_reason="no-events")`` when
    the file holds no usable events; collect non-fatal line problems in ``warnings``.
    Do not format strings: build IR events (UserMessage, AgentMessage, ToolCall,
    ToolResult, ThreadMessage, Event) and let ``render_session`` render them.
    """
    path = Path(candidate.source_path)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ParseResult(session=None, warnings=[], skip_reason=f"unreadable: {exc}")
    if not raw.strip():
        return ParseResult(session=None, warnings=[], skip_reason="empty")

    # TODO: parse your format into events; keep source order / chronological order.
    events = [
        UserMessage(raw.strip()),
        ToolCall("example_tool", [("query", "value"), ("script", "line one\nline two")]),
        ToolResult("example_tool", "result text", is_error=False),
        AgentMessage("answer text"),
    ]
    # Example only: a real adapter should return "no-events" when nothing was parsed.
    session = ExportedSession(
        session_id=candidate.session_id_hint or path.stem,
        title="Example session",
        agent_name=SOURCE,
        created_at=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat().replace("+00:00", "Z"),
        notes=[f"Source: {path}"],
        threads=[ExportedThread(id="primary", kind="primary", agent_name=SOURCE, events=events)],
    )
    return ParseResult(session=session, warnings=[], skip_reason=None)
