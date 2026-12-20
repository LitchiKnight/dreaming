"""Usage frequency (A): aggregate memory usage from local Claude Code JSONL logs.

The ``usage`` subcommand scans ``**/*.jsonl`` under ``--source`` (default
``~/.claude/projects``), recognizes events that point at slugs currently listed in
``memory_dir/_index.md``, and writes a small aggregated stats file
(``dreaming.memory_usage/v1``, mode 0600, atomic write) read by ``context`` and
``reader`` when ``context_ranking=enabled``.

Event weights per ``(session file, slug)`` (maximum weight once, never summed):

  * ``Read`` tool_use whose ``file_path`` resolves to a memory ``.md`` file whose
    filename stem or frontmatter ``name`` matches an index slug -> 3
  * ``Grep``/``Glob`` tool_use whose ``path`` is inside ``memory_dir`` and whose
    pattern/arguments explicitly contain a slug -> 2
  * explicit ``[[slug]]`` or ``memory_store/<slug>.md`` in user/assistant text
    (excluding ``<system-reminder>`` blocks, ``attachment`` records and
    ``tool_result`` content) -> 1

Session time is the last valid record timestamp in the file (falling back to the
file mtime); sessions outside ``window_days`` are ignored. Each session's per-slug
weight is multiplied by ``0.5 ** (age_days / 30)`` where ``age_days`` is measured
at stats generation time. Only slugs, counts, weighted scores and timestamps are
written: never transcript text, queries or secrets.
"""

from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from .config import Config
from .fsutil import atomic_write_json, iso_utc, parse_iso_utc
from .ranking import HALF_LIFE_DAYS, parse_index_entries, read_frontmatter_name, unique_slugs

SCHEMA = "dreaming.memory_usage/v1"
DEFAULT_SOURCE_DISPLAY = "~/.claude/projects"
DEFAULT_WINDOW_DAYS = 30
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 365
TOP_SLUGS = 10

WEIGHT_READ = 3
WEIGHT_SEARCH = 2
WEIGHT_REFERENCE = 1

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INPUT = 3

_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder\b[^>]*>.*?</system-reminder\s*>",
    re.DOTALL | re.IGNORECASE,
)
_WIKILINK_RE = re.compile(r"\[\[([^\]\n]+)\]\]")
_MEMORY_PATH_RE = re.compile(r"memory_store/([^/\s\)\]\"'<>]+?)\.md")
_SLUG_CHAR_CLASS = "A-Za-z0-9_-"


def default_source_path() -> Path:
    return Path(DEFAULT_SOURCE_DISPLAY).expanduser()


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso_utc(value)
    except (ValueError, TypeError):
        return None


def _slug_mention_re(slug: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![{_SLUG_CHAR_CLASS}]){re.escape(slug)}(?![{_SLUG_CHAR_CLASS}])"
    )


# ---------------------------------------------------------------------------
# Reading the aggregated stats file (used by context / reader)
# ---------------------------------------------------------------------------


def _valid_weight(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) >= 0


def parse_usage_stats_object(obj: Any) -> dict[str, float] | None:
    """Validate a parsed stats document; return slug -> weighted or None."""
    if not isinstance(obj, dict):
        return None
    if obj.get("schema") != SCHEMA:
        return None
    entries = obj.get("entries")
    if not isinstance(entries, dict):
        return None
    weighted: dict[str, float] = {}
    for slug, entry in entries.items():
        if not isinstance(slug, str) or not slug:
            return None
        if not isinstance(entry, dict):
            return None
        value = entry.get("weighted")
        if not _valid_weight(value):
            return None
        weighted[slug] = float(value)
    return weighted


def load_usage_stats(path: Path | str) -> tuple[dict[str, float] | None, bool]:
    """Read a stats file.

    Returns ``(weighted_by_slug, corrupted)``: a missing file yields
    ``(None, False)`` (silent structural fallback); an unreadable file, invalid
    JSON or wrong schema yields ``(None, True)`` (caller prints one warning).
    """
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None, True
    weighted = parse_usage_stats_object(obj)
    if weighted is None:
        return None, True
    return weighted, False


# ---------------------------------------------------------------------------
# Event extraction
# ---------------------------------------------------------------------------


@dataclass
class _SessionScan:
    session_time: datetime
    bad_lines: int = 0
    # slug -> [max weight, latest event timestamp (or None)]
    events: dict[str, list[Any]] = field(default_factory=dict)


def _record_event(
    events: dict[str, list[Any]], slug: str, weight: int, ts: datetime | None
) -> None:
    current = events.get(slug)
    if current is None:
        events[slug] = [weight, ts]
        return
    if weight > current[0]:
        current[0] = weight
    if ts is not None and (current[1] is None or ts > current[1]):
        current[1] = ts


def _read_event_slugs(
    raw_input: Any, memory_dir: Path, index_slugs: list[str]
) -> set[str]:
    if not isinstance(raw_input, dict):
        return set()
    raw_path = raw_input.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return set()
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError:
        return set()
    try:
        rel = resolved.relative_to(memory_dir)
    except ValueError:
        return set()
    if resolved.name == "_index.md":
        return set()
    if resolved.suffix.lower() != ".md":
        return set()
    names = {resolved.stem}
    if resolved.is_file():
        frontmatter = read_frontmatter_name(resolved)
        if frontmatter:
            names.add(frontmatter)
    if not names:
        return set()
    return {slug for slug in index_slugs if slug in names}


def _search_event_slugs(
    raw_input: Any,
    memory_dir: Path,
    mention_patterns: list[tuple[str, re.Pattern[str]]],
) -> set[str]:
    if not isinstance(raw_input, dict):
        return set()
    raw_path = raw_input.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return set()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return set()
    try:
        resolved.relative_to(memory_dir)
    except ValueError:
        return set()

    texts: list[str] = []
    for key, value in raw_input.items():
        if key == "path":
            continue
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, (list, tuple)):
            texts.extend(item for item in value if isinstance(item, str))
    if not texts:
        return set()
    matched: set[str] = set()
    for slug, pattern in mention_patterns:
        if any(pattern.search(text) for text in texts):
            matched.add(slug)
    return matched


def _text_reference_slugs(text: str, index_slug_set: set[str]) -> set[str]:
    """Explicit ``[[slug]]`` / ``memory_store/<slug>.md`` references in text."""
    if not text:
        return set()
    cleaned = _SYSTEM_REMINDER_RE.sub("", text)
    if not cleaned:
        return set()
    found: set[str] = set()
    for match in _WIKILINK_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        if candidate in index_slug_set:
            found.add(candidate)
    for match in _MEMORY_PATH_RE.finditer(cleaned):
        candidate = match.group(1)
        if candidate in index_slug_set:
            found.add(candidate)
    return found


def _scan_session_file(
    path: Path,
    memory_dir: Path,
    index_slugs: list[str],
    index_slug_set: set[str],
    mention_patterns: list[tuple[str, re.Pattern[str]]],
) -> _SessionScan | None:
    """Stream one JSONL file; return None when it cannot be read at all."""
    try:
        stat = path.stat()
    except OSError:
        return None
    mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None

    latest: datetime | None = None
    bad_lines = 0
    events: dict[str, list[Any]] = {}
    try:
        with handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    bad_lines += 1
                    continue
                if not isinstance(obj, dict):
                    bad_lines += 1
                    continue

                ts = _parse_timestamp(obj.get("timestamp"))
                if ts is not None and (latest is None or ts > latest):
                    latest = ts

                etype = obj.get("type")
                if etype == "attachment":
                    continue
                if etype not in ("user", "assistant"):
                    continue
                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")

                text_parts: list[str] = []
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, str):
                            text_parts.append(block)
                            continue
                        if not isinstance(block, dict):
                            continue
                        block_type = block.get("type")
                        if block_type == "tool_result":
                            # Tool results are excluded from explicit references and
                            # never count as tool_use events.
                            continue
                        if block_type == "text":
                            text = block.get("text")
                            if isinstance(text, str):
                                text_parts.append(text)
                            continue
                        if block_type == "tool_use":
                            name = block.get("name")
                            tool_input = block.get("input")
                            if name == "Read":
                                for slug in _read_event_slugs(
                                    tool_input, memory_dir, index_slugs
                                ):
                                    _record_event(events, slug, WEIGHT_READ, ts)
                            elif name in ("Grep", "Glob"):
                                for slug in _search_event_slugs(
                                    tool_input, memory_dir, mention_patterns
                                ):
                                    _record_event(events, slug, WEIGHT_SEARCH, ts)

                if text_parts:
                    combined = "\n".join(text_parts)
                    for slug in _text_reference_slugs(combined, index_slug_set):
                        _record_event(events, slug, WEIGHT_REFERENCE, ts)
    except OSError:
        return None

    session_time = latest if latest is not None else mtime
    return _SessionScan(session_time=session_time, bad_lines=bad_lines, events=events)


@dataclass
class UsageCollection:
    entries: dict[str, dict[str, Any]]
    scanned_files: int
    bad_lines: int
    unreadable_files: int
    warnings: list[str]


def collect_usage(
    source_dir: Path | str,
    memory_dir: Path | str,
    index_slugs: list[str],
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: datetime | None = None,
) -> UsageCollection:
    """Scan ``source_dir/**/*.jsonl`` and aggregate decayed per-slug usage."""
    source_dir = Path(source_dir).resolve()
    memory_dir = Path(memory_dir).resolve()
    now = _as_utc(now) if now is not None else datetime.now(UTC)
    window_start = now - timedelta(days=window_days)

    unique = unique_slugs(index_slugs)
    slug_set = set(unique)
    mention_patterns = [(slug, _slug_mention_re(slug)) for slug in unique]

    files = sorted(
        path
        for path in source_dir.rglob("*")
        if path.is_file() and path.suffix.lower() == ".jsonl"
    )

    entries: dict[str, dict[str, Any]] = {}
    scanned = 0
    total_bad = 0
    unreadable = 0

    for path in files:
        scanned += 1
        scan = _scan_session_file(
            path, memory_dir, unique, slug_set, mention_patterns
        )
        if scan is None:
            unreadable += 1
            continue
        total_bad += scan.bad_lines
        if scan.session_time < window_start:
            continue
        age_days = (now - scan.session_time).total_seconds() / 86400.0
        decay = 0.5 ** (age_days / HALF_LIFE_DAYS)
        for slug, (weight, last_ts) in scan.events.items():
            if slug not in slug_set:
                continue
            used_ts = last_ts if last_ts is not None else scan.session_time
            acc = entries.get(slug)
            if acc is None:
                acc = {"sessions": 0, "weighted": 0.0, "last_used": None}
                entries[slug] = acc
            acc["sessions"] += 1
            acc["weighted"] += float(weight) * decay
            if acc["last_used"] is None or used_ts > acc["last_used"]:
                acc["last_used"] = used_ts

    warnings: list[str] = []
    if total_bad:
        warnings.append(f"{total_bad} malformed JSON lines skipped")
    if unreadable:
        warnings.append(f"{unreadable} session files unreadable")
    return UsageCollection(
        entries=entries,
        scanned_files=scanned,
        bad_lines=total_bad,
        unreadable_files=unreadable,
        warnings=warnings,
    )


def build_usage_document(
    collection: UsageCollection,
    *,
    source_display: str,
    window_days: int,
    now: datetime,
) -> dict[str, Any]:
    entries_out: dict[str, dict[str, Any]] = {}
    for slug in sorted(collection.entries):
        acc = collection.entries[slug]
        last_used = acc["last_used"]
        entries_out[slug] = {
            "sessions": int(acc["sessions"]),
            "weighted": float(acc["weighted"]),
            "last_used": iso_utc(last_used) if last_used is not None else None,
        }
    return {
        "schema": SCHEMA,
        "generated_at": iso_utc(_as_utc(now)),
        "window_days": int(window_days),
        "half_life_days": HALF_LIFE_DAYS,
        "source": source_display,
        "entries": entries_out,
        "warnings": list(collection.warnings),
    }


# ---------------------------------------------------------------------------
# ``usage`` subcommand
# ---------------------------------------------------------------------------


def run_usage(
    config: Config,
    *,
    source: str | Path | None = None,
    window_days: int | str | None = None,
    out_path: Path | str | None = None,
    now: datetime | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """``usage`` subcommand: aggregate local logs into the usage stats file."""
    out = out or sys.stdout
    err = err or sys.stderr

    if window_days is None:
        window = DEFAULT_WINDOW_DAYS
    else:
        try:
            window = int(window_days)
        except (TypeError, ValueError):
            print(
                f"Error: --window-days must be an integer in {MIN_WINDOW_DAYS}-{MAX_WINDOW_DAYS}, got {window_days!r}.",
                file=err,
            )
            return EXIT_CONFIG
    if window < MIN_WINDOW_DAYS or window > MAX_WINDOW_DAYS:
        print(
            f"Error: --window-days must be in {MIN_WINDOW_DAYS}-{MAX_WINDOW_DAYS}, got {window}.",
            file=err,
        )
        return EXIT_CONFIG

    source_display = str(source) if source is not None else DEFAULT_SOURCE_DISPLAY
    source_dir = (
        Path(source).expanduser() if source is not None else default_source_path()
    )
    try:
        source_dir = source_dir.resolve()
    except OSError:
        pass
    if not source_dir.exists() or not source_dir.is_dir():
        print(f"Error: source directory does not exist: {source_dir}", file=err)
        return EXIT_INPUT

    memory_dir = Path(config.memory_dir).resolve()
    if not memory_dir.exists() or not memory_dir.is_dir():
        print(f"Error: memory directory does not exist: {memory_dir}", file=err)
        return EXIT_INPUT
    index_path = memory_dir / "_index.md"
    if not index_path.exists() or not index_path.is_file():
        print(f"Error: memory index not found: {index_path}", file=err)
        return EXIT_INPUT
    try:
        index_text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"Error: could not read memory index {index_path}: {exc}", file=err)
        return EXIT_INPUT

    index_slugs = unique_slugs(
        [entry.slug for entry in parse_index_entries(index_text)]
    )
    current = _as_utc(now) if now is not None else datetime.now(UTC)
    collection = collect_usage(
        source_dir,
        memory_dir,
        index_slugs,
        window_days=window,
        now=current,
    )
    document = build_usage_document(
        collection,
        source_display=source_display,
        window_days=window,
        now=current,
    )

    if out_path is not None:
        target = Path(out_path).expanduser()
        if not target.is_absolute():
            target = target.resolve()
    else:
        target = Path(config.usage_stats_file)
    try:
        atomic_write_json(target, document, mode=0o600)
    except OSError as exc:
        print(f"Error: could not write {target}: {exc}", file=err)
        return EXIT_FAILURE

    entries = document["entries"]
    print(
        f"Scanned {collection.scanned_files} session files, skipped "
        f"{collection.bad_lines} malformed JSON lines; {len(entries)} slugs with usage.",
        file=out,
    )
    if entries:
        print("Top slugs:", file=out)
        top = sorted(
            entries.items(), key=lambda item: (-item[1]["weighted"], item[0])
        )[:TOP_SLUGS]
        for position, (slug, entry) in enumerate(top, start=1):
            print(
                f"  {position}. {slug}: sessions={entry['sessions']} "
                f"weighted={entry['weighted']:.6g}",
                file=out,
            )
    else:
        print("Top slugs: none", file=out)
    print(f"Usage stats written to {target}", file=out)
    return EXIT_OK
