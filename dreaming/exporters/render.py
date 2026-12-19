"""Shared renderer for canonical plain-text transcripts (the single formatting point).

Every adapter emits IR objects; only this module decides labels, spacing, multi-line tool
input layout, label-collision escaping, ``EVENT`` JSON serialization and output file
names. The format is documented in ``docs/transcript_format.md``.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .base import (
    AgentMessage,
    Event,
    ExportedSession,
    ExportedThread,
    ThreadMessage,
    ToolCall,
    ToolResult,
    UserMessage,
)

TITLE_MAX_CHARS = 120
FILENAME_BASE_MAX_CHARS = 120

# A content line matching any of these forms would be read as structure by the
# analyzer; such lines are prefixed with one space when rendered inside a block.
LABEL_LINE_RE = re.compile(
    r"^(?:"
    r"USER:"
    r"|AGENT:"
    r"|TOOL CALL .+:"
    r"|TOOL RESULT \(.+\)(?::| \[error\]:)"
    r"|THREAD MESSAGE (?:SENT to|RECEIVED from) .+:"
    r"|EVENT [^:]+:"
    r"|=== (?:primary thread|sub-thread) .+ ==="
    r"|SESSION(?: |$)"
    r"|NOTE ABOUT THIS FILE:"
    r")"
)


def compact_json(value: Any) -> str:
    """Deterministic single-line JSON: compact separators, sorted keys, UTF-8 kept."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def sanitize_title(title: Any, max_chars: int = TITLE_MAX_CHARS) -> str:
    """Collapse whitespace, replace ``|`` with ``/``, bound the length."""
    text = one_line(title).replace("|", "/")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "Untitled session"
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def escape_content_line(line: str) -> str:
    if LABEL_LINE_RE.match(line):
        return " " + line
    return line


def escape_content_lines(text: str) -> str:
    return "\n".join(escape_content_line(line) for line in text.split("\n"))


def _block(label: str, text: str) -> str:
    escaped = escape_content_lines(text)
    if escaped == "":
        return label
    return label + "\n" + escaped


def _tool_call_block(event: ToolCall) -> str:
    label = f"TOOL CALL {one_line(event.tool_name)}:"
    lines: list[str] = []
    for raw_key, value in event.fields:
        key = one_line(raw_key) or "arg"
        if isinstance(value, str):
            if "\n" in value:
                lines.append(f"{key}:")
                lines.append(escape_content_lines(value))
            elif value == "":
                lines.append(f"{key}:")
            else:
                lines.append(f"{key}: {escape_content_line(value)}")
        else:
            lines.append(f"{key}: {escape_content_line(compact_json(value))}")
    if not lines:
        return label
    return label + "\n" + "\n".join(lines)


def render_event(event: Any) -> str:
    if isinstance(event, UserMessage):
        return _block("USER:", event.text)
    if isinstance(event, AgentMessage):
        return _block("AGENT:", event.text)
    if isinstance(event, ToolCall):
        return _tool_call_block(event)
    if isinstance(event, ToolResult):
        suffix = " [error]" if event.is_error else ""
        return _block(f"TOOL RESULT ({one_line(event.tool_name)}){suffix}:", event.text)
    if isinstance(event, ThreadMessage):
        if event.direction == "sent":
            label = f"THREAD MESSAGE SENT to {one_line(event.peer_agent)}:"
        else:
            label = f"THREAD MESSAGE RECEIVED from {one_line(event.peer_agent)}:"
        return _block(label, event.text)
    if isinstance(event, Event):
        return f"EVENT {one_line(event.type)}: {compact_json(event.payload)}"
    raise TypeError(f"unsupported exported event: {type(event).__name__}")


def render_thread(thread: ExportedThread) -> str:
    if thread.kind == "primary":
        header = f"=== primary thread {one_line(thread.id)}: {one_line(thread.agent_name)} ==="
    else:
        header = f"=== sub-thread {one_line(thread.id)}: {one_line(thread.agent_name)} ==="
    blocks = [render_event(event) for event in thread.events]
    if not blocks:
        return header
    return header + "\n\n" + "\n\n".join(blocks)


def render_session(session: ExportedSession) -> str:
    """Render an :class:`ExportedSession` into the canonical plain-text transcript."""
    header = (
        f"SESSION {one_line(session.session_id)} | title: {sanitize_title(session.title)} "
        f"| agent: {one_line(session.agent_name)} | created: {one_line(session.created_at)}"
    )
    parts = [header]
    notes = [note for note in (session.notes or []) if one_line(note)]
    if not notes:
        notes = [
            f"Exported by dreaming (agent: {one_line(session.agent_name)}). This note "
            "describes the file itself, not project facts."
        ]
    parts.append("\n".join(f"NOTE ABOUT THIS FILE: {one_line(note)}" for note in notes))
    for thread in session.threads:
        parts.append(render_thread(thread))
    return "\n\n".join(parts) + "\n"


def _safe_base(session_id: Any) -> str:
    raw = str(session_id or "")
    out: list[str] = []
    for ch in raw:
        if ch.isascii() and (ch.isalnum() or ch in "._-"):
            out.append(ch)
        else:
            out.append("_")
    name = "".join(out)
    if not name:
        name = "session"
    if name[0] not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_":
        name = "_" + name[1:]
    if len(name) > FILENAME_BASE_MAX_CHARS:
        name = name[:FILENAME_BASE_MAX_CHARS].rstrip("._-") or "session"
    return name


def safe_output_filename(session_id: Any, taken: set[str] | None = None) -> str:
    """Return a compliant ``<safe-session-id>.txt`` name; dedupe with ``-2``/``-3``.

    Allowed characters are ASCII letters, digits, ``.``, ``_`` and ``-``; the first
    character must be a letter, digit or ``_``. Any other character becomes ``_``.
    When ``taken`` is given it is updated with the chosen name.
    """
    base = _safe_base(session_id)
    candidate = f"{base}.txt"
    if taken is not None:
        counter = 2
        while candidate in taken:
            candidate = f"{base}-{counter}.txt"
            counter += 1
        taken.add(candidate)
    return candidate
