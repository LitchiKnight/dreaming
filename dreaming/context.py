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


def _extremely_short_fallback(
    memory_dir: Path, total_entries: int, index_path: Path, max_chars: int
) -> str:
    # The header + note alone did not fit (extremely long memory path with a small
    # max_chars). Fall back to progressively shorter forms; the final hard cut keeps
    # the length guarantee and never splits a kept index line (none are kept).
    candidates = [
        f"Long-term memory is in {memory_dir} (read-only). Start at _index.md; treat "
        f"memory as dated notes and re-check facts.\n"
        + _truncation_note(0, total_entries, index_path)
        + "\n",
        f"Memory: {memory_dir} (read-only)\n"
        + _truncation_note(0, total_entries, index_path)
        + "\n",
        f"Memory: {memory_dir} (read-only)\n"
        + f"[... truncated: 0 of {total_entries} index lines shown]\n",
    ]
    for candidate in candidates:
        if len(candidate) <= max_chars:
            return candidate
    return candidates[-1][:max_chars]


def _render_legacy(
    memory_dir: Path, index_path: Path, index_text: str, max_chars: int
) -> str:
    """Original (``context_ranking=disabled``) output: byte-for-byte legacy form."""
    header = _header(memory_dir)
    prefix = header + "\n\n"
    full = prefix + index_text
    if not full.endswith("\n"):
        full += "\n"
    if len(full) <= max_chars:
        return full

    lines = index_text.splitlines(keepends=True)
    total_entries = _count_entries(lines)
    kept: list[str] = []

    def compose(kept_lines: list[str]) -> str:
        body = "".join(kept_lines)
        shown = _count_entries(kept_lines)
        note = _truncation_note(shown, total_entries, index_path)
        if not body:
            text = prefix + note + "\n"
        else:
            sep = "" if body.endswith("\n") else "\n"
            text = prefix + body + sep + note + "\n"
        return text

    for line in lines:
        kept.append(line)
        if len(compose(kept)) <= max_chars:
            continue
        kept.pop()
        break

    result = compose(kept)
    if len(result) <= max_chars:
        return result
    return _extremely_short_fallback(memory_dir, total_entries, index_path, max_chars)


def _render_ranked(
    memory_dir: Path,
    index_path: Path,
    index_text: str,
    max_chars: int,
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
    full = prefix + "".join(entry.line + "\n" for entry in ordered)
    if len(full) <= max_chars:
        return full

    def compose(kept_entries: list[IndexEntry]) -> str:
        body = "".join(entry.line + "\n" for entry in kept_entries)
        note = _truncation_note(len(kept_entries), total_entries, index_path)
        if not body:
            return prefix + note + "\n"
        return prefix + body + note + "\n"

    kept: list[IndexEntry] = []
    for entry in ordered:
        kept.append(entry)
        if len(compose(kept)) <= max_chars:
            continue
        kept.pop()
        break

    result = compose(kept)
    if len(result) <= max_chars:
        return result
    return _extremely_short_fallback(memory_dir, total_entries, index_path, max_chars)


def build_context(
    memory_dir: Path | str,
    max_chars: int = 4096,
    *,
    context_ranking: str = "enabled",
    usage_stats_file: Path | str | None = None,
    err: TextIO | None = None,
    ranking: str | None = None,
) -> str:
    """Return the deterministic memory context text, always <= ``max_chars`` chars.

    Structure: a fixed header naming the absolute memory directory (read-only), a blank
    line, then either the legacy ``_index.md`` content (``context_ranking="disabled"``,
    byte-identical to the pre-ranking output) or, with ranking enabled, the
    ``INDEX_ENTRY_RE`` entry lines sorted by usage frequency + structural importance
    (no ``# Memory index`` / ``## <domain>`` headings). If that exceeds ``max_chars``,
    only whole entry lines are kept and a final truncation note is appended; ``K``/``N``
    count ``INDEX_ENTRY_RE`` lines. No timestamp or random content is included.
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

    max_chars = int(max_chars)
    if max_chars < 1:
        raise ContextError(f"max_chars must be positive, got {max_chars}")

    if ranking is not None:
        context_ranking = ranking
    if context_ranking == "disabled":
        return _render_legacy(memory_dir, index_path, index_text, max_chars)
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
        max_chars,
        stats_path,
        sys.stderr if err is None else err,
    )


def run_context(
    config: Config,
    *,
    max_chars: int | None = None,
    out_path: Path | str | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """``context`` subcommand: print or write the context text (offline, no key)."""
    out = out or sys.stdout
    err = err or sys.stderr
    limit = config.context_max_chars if max_chars is None else max_chars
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
