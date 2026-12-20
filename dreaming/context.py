"""Build the deterministic, injectable long-term-memory context text (FR-1.1)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TextIO

from .config import Config
from .filedb import INDEX_ENTRY_RE
from .fsutil import atomic_write_text
from .ranking import IndexEntry, parse_index_entries, rank_entries
from .usage import load_usage_stats

HEADER_TEMPLATE = (
    "Long-term memory distilled by dreaming is in {memory_dir} (read-only). Start at "
    "_index.md; the [[slug]] links name the memory files. Treat memory as dated notes "
    "from past sessions and re-check facts that matter."
)

DEFAULT_MAX_ENTRIES = 5
EXIT_CONTEXT_ERROR = 3


class ContextError(ValueError):
    """The memory directory or its ``_index.md`` is missing/empty."""


def default_usage_stats_file() -> Path:
    raw = os.environ.get("DREAMING_USAGE_STATS_FILE", "").strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else path.resolve()
    return Path.home() / ".cache" / "dreaming" / "memory_usage.json"


def _header(memory_dir: Path) -> str:
    return HEADER_TEMPLATE.format(memory_dir=memory_dir)


def _count_entries(lines: list[str]) -> int:
    return sum(1 for line in lines if INDEX_ENTRY_RE.match(line))


def _truncation_note(shown: int, total: int, index_path: Path) -> str:
    return (
        f"[... truncated: {shown} of {total} index lines shown; "
        f"full index: {index_path}]"
    )


def _render_legacy(
    memory_dir: Path, index_path: Path, index_text: str, max_entries: int
) -> str:
    """Original (``context_ranking=disabled``) output: original order and headings.

    Only the first ``max_entries`` entry lines (and every line before them) are kept.
    When the index has at most ``max_entries`` entries the output is byte-identical to
    the full legacy form, without a truncation note.
    """
    header = _header(memory_dir)
    prefix = header + "\n\n"
    lines = index_text.splitlines(keepends=True)
    total_entries = _count_entries(lines)
    if total_entries <= max_entries:
        full = prefix + index_text
        if not full.endswith("\n"):
            full += "\n"
        return full

    kept: list[str] = []
    seen = 0
    for line in lines:
        kept.append(line)
        if INDEX_ENTRY_RE.match(line):
            seen += 1
            if seen == max_entries:
                break
    body = "".join(kept)
    note = _truncation_note(max_entries, total_entries, index_path)
    sep = "" if body.endswith("\n") else "\n"
    return prefix + body + sep + note + "\n"


def _render_ranked(
    memory_dir: Path,
    index_path: Path,
    index_text: str,
    max_entries: int,
    usage_stats_path: Path,
    err: TextIO,
) -> str:
    """Usage + structural ranking output (``context_ranking=enabled``)."""
    entries = parse_index_entries(index_text)
    weighted, corrupted = load_usage_stats(usage_stats_path)
    if corrupted:
        print(
            f"warning: usage stats unreadable ({usage_stats_path}); "
            "using structural ranking only",
            file=err,
        )
    ordered: list[IndexEntry] = rank_entries(entries, memory_dir, weighted)

    header = _header(memory_dir)
    prefix = header + "\n\n"
    total_entries = len(ordered)
    shown = ordered[:max_entries]
    body = "".join(entry.line + "\n" for entry in shown)
    if total_entries <= max_entries:
        return prefix + body
    return prefix + body + _truncation_note(len(shown), total_entries, index_path) + "\n"


def build_context(
    memory_dir: Path | str,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    *,
    context_ranking: str = "enabled",
    usage_stats_file: Path | str | None = None,
    err: TextIO | None = None,
    ranking: str | None = None,
) -> str:
    """Return the deterministic memory context text, limited to ``max_entries`` entries.

    Structure: a fixed header naming the absolute memory directory (read-only), a blank
    line, then up to ``max_entries`` memory entries. With ranking enabled
    (``context_ranking="enabled"``) the ``INDEX_ENTRY_RE`` entry lines are sorted by
    usage frequency + structural importance and only the original-style entry lines are
    output (no ``# Memory index`` / ``## <domain>`` headings). With ranking disabled
    the original ``_index.md`` content is kept in order and format, cut right after the
    ``max_entries``-th entry line. Every entry line is emitted in full: there is no
    character limit and descriptions are never truncated. When the index has more than
    ``max_entries`` entries, a final truncation note reports ``K``/``M`` (counted by
    ``INDEX_ENTRY_RE`` lines). No timestamp or random content is included.
    """
    memory_dir = Path(memory_dir).resolve()
    if not memory_dir.exists():
        raise ContextError(f"Memory directory does not exist: {memory_dir}")
    if not memory_dir.is_dir():
        raise ContextError(f"Memory directory is not a directory: {memory_dir}")
    index_path = memory_dir / "_index.md"
    if not index_path.exists():
        raise ContextError(f"Memory index not found: {index_path}")
    if not index_path.is_file():
        raise ContextError(f"Memory index is not a file: {index_path}")
    try:
        index_text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ContextError(f"Could not read memory index {index_path}: {exc}") from exc
    if not index_text.strip():
        raise ContextError(f"Memory index is empty: {index_path}")

    max_entries = int(max_entries)
    if max_entries < 1:
        raise ContextError(f"max_entries must be positive, got {max_entries}")

    if ranking is not None:
        context_ranking = ranking
    if context_ranking == "disabled":
        return _render_legacy(memory_dir, index_path, index_text, max_entries)
    if context_ranking != "enabled":
        raise ContextError(
            "context_ranking must be 'enabled' or 'disabled', "
            f"got {context_ranking!r}"
        )

    stats_path = (
        Path(usage_stats_file).expanduser()
        if usage_stats_file is not None
        else default_usage_stats_file()
    )
    return _render_ranked(
        memory_dir,
        index_path,
        index_text,
        max_entries,
        stats_path,
        sys.stderr if err is None else err,
    )


def run_context(
    config: Config,
    *,
    max_entries: int | None = None,
    out_path: Path | str | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """``context`` subcommand: print or write the context text (offline, no key)."""
    out = out or sys.stdout
    err = err or sys.stderr
    limit = config.context_max_entries if max_entries is None else max_entries
    try:
        text = build_context(
            config.memory_dir,
            limit,
            context_ranking=config.context_ranking,
            usage_stats_file=config.usage_stats_file,
            err=err,
        )
    except ContextError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_CONTEXT_ERROR
    if out_path is not None:
        target = Path(out_path).expanduser()
        if not target.is_absolute():
            target = target.resolve()
        try:
            atomic_write_text(target, text, mode=0o600)
        except OSError as exc:
            print(f"Error: could not write {target}: {exc}", file=err)
            return 1
    else:
        out.write(text)
    return 0
