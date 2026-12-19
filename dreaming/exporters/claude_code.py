"""``claude-code`` adapter: Claude Code session ``.jsonl`` logs -> exporter IR."""

from __future__ import annotations

import json
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..fsutil import iso_utc, parse_iso_utc
from .base import (
    AgentMessage,
    Candidate,
    Event,
    ExportedSession,
    ExportedThread,
    ParseResult,
    SourceError,
    ThreadMessage,  # noqa: F401 - kept available for adapters extending this pattern
    ToolCall,
    ToolResult,
    UserMessage,
)
from .render import one_line

SOURCE = "claude-code"


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso_utc(value)
    except (ValueError, TypeError):
        return None


def _source_files(source: Path) -> tuple[list[Path], list[Candidate]]:
    """List ``.jsonl`` files under ``source`` (recursive for directories)."""
    if not source.exists():
        raise SourceError(f"Export source does not exist: {source}")
    if source.is_file():
        resolved = source.resolve()
        if resolved.suffix.lower() != ".jsonl":
            return [], [
                Candidate(
                    source_path=resolved,
                    session_id_hint=resolved.stem,
                    last_activity=None,
                    skip_reason="unsupported-extension",
                )
            ]
        return [resolved], []
    if source.is_dir():
        files = sorted(
            p.resolve()
            for p in source.rglob("*")
            if p.is_file() and p.suffix.lower() == ".jsonl"
        )
        return files, []
    raise SourceError(f"Export source is not a file or directory: {source}")


def _scan_metadata(path: Path) -> tuple[str | None, datetime | None]:
    """Quickly scan JSONL lines for sessionId and the latest timestamp."""
    session_id: str | None = None
    latest: datetime | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped or stripped[0] != "{":
                    continue
                try:
                    obj = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                if session_id is None:
                    sid = obj.get("sessionId") or obj.get("session_id")
                    if isinstance(sid, str) and sid.strip():
                        session_id = sid.strip()
                ts = _parse_timestamp(obj.get("timestamp"))
                if ts is not None and (latest is None or ts > latest):
                    latest = ts
    except OSError:
        pass
    return session_id, latest


def discover(
    source: Path, *, since: datetime | None, settle_seconds: int, now: datetime
) -> list[Candidate]:
    """Discover source JSONL files and filter by mtime/settle window and last activity."""
    source = Path(source)
    now = _as_utc(now)
    since_utc = _as_utc(since) if since is not None else None
    files, extra = _source_files(source)
    candidates: list[Candidate] = []
    for path in files:
        try:
            stat = path.stat()
        except OSError as exc:
            candidates.append(
                Candidate(path, path.stem, None, skip_reason=f"unreadable: {exc}")
            )
            continue
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
        session_hint, latest = _scan_metadata(path)
        last_activity = latest or mtime
        reason: str | None = None
        if stat.st_size == 0:
            reason = "empty"
        elif settle_seconds and (now - mtime).total_seconds() < settle_seconds:
            reason = "still-active"
        elif since_utc is not None and last_activity < since_utc:
            reason = "before-since"
        candidates.append(
            Candidate(
                source_path=path,
                session_id_hint=session_hint or path.stem,
                last_activity=last_activity,
                skip_reason=reason,
            )
        )
    return candidates + extra


def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif "text" in item and isinstance(item["text"], str):
                    parts.append(item["text"])
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _event_sort_key(item: tuple[datetime | None, int, Any]) -> tuple[float, int]:
    ts, idx, _event = item
    return (ts.timestamp() if ts is not None else float("-inf"), idx)


def parse(candidate: Candidate) -> ParseResult:
    """Parse one Claude Code JSONL file into an :class:`ExportedSession`."""
    path = Path(candidate.source_path)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ParseResult(session=None, warnings=[], skip_reason=f"unreadable: {exc}")
    if not raw.strip():
        return ParseResult(session=None, warnings=[], skip_reason="empty")
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        mtime = None

    warnings: list[str] = []
    entries: list[tuple[int, dict[str, Any]]] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError) as exc:
            msg = getattr(exc, "msg", str(exc))
            warnings.append(f"{path}: line {lineno}: skipped invalid JSON ({msg})")
            continue
        if not isinstance(obj, dict):
            warnings.append(f"{path}: line {lineno}: skipped non-object JSON value")
            continue
        entries.append((lineno, obj))

    # First pass: session id, titles, tool_use id -> tool name pairs.
    session_id: str | None = None
    summary_title: str | None = None
    custom_title: str | None = None
    tool_names: dict[str, str] = {}
    timestamps: list[datetime] = []
    for _lineno, obj in entries:
        sid = obj.get("sessionId") or obj.get("session_id")
        if session_id is None and isinstance(sid, str) and sid.strip():
            session_id = sid.strip()
        ts = _parse_timestamp(obj.get("timestamp"))
        if ts is not None:
            timestamps.append(ts)
        etype = obj.get("type")
        if etype == "summary" and summary_title is None:
            summary = obj.get("summary")
            if isinstance(summary, str) and summary.strip():
                summary_title = summary.strip()
        elif etype == "custom-title" and custom_title is None:
            title = obj.get("customTitle") or obj.get("custom_title")
            if isinstance(title, str) and title.strip():
                custom_title = title.strip()
        elif etype == "assistant":
            message = obj.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_use"
                        and isinstance(block.get("id"), str)
                        and block.get("id")
                    ):
                        name = block.get("name")
                        tool_names[block["id"]] = name if isinstance(name, str) and name else "tool"

    primary_events: list[tuple[datetime | None, int, Any]] = []
    sub_threads: "OrderedDict[str, list[tuple[datetime | None, int, Any]]]" = OrderedDict()
    first_user_text: str | None = None
    ordinal = 0

    def target_for(obj: dict[str, Any]):
        sidechain = bool(obj.get("isSidechain") or obj.get("is_sidechain"))
        if sidechain:
            sub_id = obj.get("agentId") or obj.get("agent_id") or "sidechain"
            sub_id = str(sub_id)
            return sub_threads.setdefault(sub_id, [])
        return primary_events

    def add(target, ts, event) -> None:
        nonlocal ordinal
        ordinal += 1
        target.append((ts, ordinal, event))

    for lineno, obj in entries:
        etype = obj.get("type")
        ts = _parse_timestamp(obj.get("timestamp"))
        if etype == "summary" or etype == "custom-title":
            continue
        if etype == "system":
            payload = {k: v for k, v in obj.items() if k != "type"}
            add(target_for(obj), ts, Event(type="system", payload=payload))
            continue
        if etype not in ("user", "assistant"):
            continue
        message = obj.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        target = target_for(obj)
        if etype == "assistant":
            if isinstance(content, str):
                if content:
                    add(target, ts, AgentMessage(content))
                continue
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text:
                        add(target, ts, AgentMessage(text))
                elif btype == "tool_use":
                    name = block.get("name")
                    tool_name = name if isinstance(name, str) and name else "tool"
                    tool_id = block.get("id")
                    if isinstance(tool_id, str) and tool_id:
                        tool_names.setdefault(tool_id, tool_name)
                    raw_input = block.get("input")
                    if isinstance(raw_input, dict):
                        fields = list(raw_input.items())
                    elif raw_input is None:
                        fields = []
                    else:
                        fields = [("input", raw_input)]
                    add(target, ts, ToolCall(tool_name=tool_name, fields=fields))
        else:  # user
            if isinstance(content, str):
                if content:
                    if first_user_text is None and not obj.get("isSidechain"):
                        first_user_text = content
                    add(target, ts, UserMessage(content))
                continue
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text:
                        if first_user_text is None and not obj.get("isSidechain"):
                            first_user_text = text
                        add(target, ts, UserMessage(text))
                elif btype == "tool_result":
                    tool_id = block.get("tool_use_id")
                    tool_name = tool_names.get(tool_id, "unknown") if isinstance(tool_id, str) else "unknown"
                    add(
                        target,
                        ts,
                        ToolResult(
                            tool_name=tool_name,
                            text=_tool_result_text(block.get("content")),
                            is_error=bool(block.get("is_error")),
                        ),
                    )

    total_events = len(primary_events) + sum(len(v) for v in sub_threads.values())
    if total_events == 0:
        return ParseResult(session=None, warnings=warnings, skip_reason="no-events")

    sid = session_id or candidate.session_id_hint or path.stem
    created_dt = min(timestamps) if timestamps else mtime
    if created_dt is None:
        created_dt = candidate.last_activity or datetime.now(UTC)
    if timestamps:
        last_dt = max(timestamps)
    elif candidate.last_activity is not None:
        last_dt = _as_utc(candidate.last_activity)
    elif mtime is not None:
        last_dt = mtime
    else:
        last_dt = created_dt

    title = summary_title or custom_title or first_user_text or sid
    title = one_line(title)
    if len(title) > 120:
        title = title[:117].rstrip() + "..."

    threads: list[ExportedThread] = [
        ExportedThread(
            id=sid,
            kind="primary",
            agent_name=SOURCE,
            events=[event for _ts, _idx, event in sorted(primary_events, key=_event_sort_key)],
        )
    ]
    for sub_id, raw_events in sub_threads.items():
        threads.append(
            ExportedThread(
                id=sub_id,
                kind="sub",
                agent_name=SOURCE,
                events=[event for _ts, _idx, event in sorted(raw_events, key=_event_sort_key)],
            )
        )

    notes = [
        f"Source: {path}",
        "Exported by dreaming's claude-code exporter; this note describes the file itself "
        "and is not a fact about the project.",
    ]
    session = ExportedSession(
        session_id=sid,
        title=title,
        agent_name=SOURCE,
        created_at=iso_utc(created_dt),
        notes=notes,
        threads=threads,
        last_activity=iso_utc(last_dt),
    )
    return ParseResult(session=session, warnings=warnings, skip_reason=None)
