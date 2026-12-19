"""Build the deterministic, injectable long-term-memory context text (FR-1.1)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TextIO

from .config import Config
from .filedb import INDEX_ENTRY_RE
from .fsutil import atomic_write_text

HEADER_TEMPLATE = (
    "Long-term memory distilled by dreaming is in {memory_dir} (read-only). Start at "
    "_index.md; the [[slug]] links name the memory files. Treat memory as dated notes "
    "from past sessions and re-check facts that matter."
)

EXIT_CONTEXT_ERROR = 3


class ContextError(ValueError):
    """The memory directory or its ``_index.md`` is missing/empty."""


def _header(memory_dir: Path) -> str:
    return HEADER_TEMPLATE.format(memory_dir=memory_dir)


def _count_entries(lines: list[str]) -> int:
    return sum(1 for line in lines if INDEX_ENTRY_RE.match(line))


def _truncation_note(shown: int, total: int, index_path: Path) -> str:
    return (
        f"[... truncated: {shown} of {total} index lines shown; "
        f"full index: {index_path}]"
    )


def build_context(memory_dir: Path | str, max_chars: int = 4096) -> str:
    """Return the deterministic memory context text, always <= ``max_chars`` chars.

    Structure: a fixed header naming the absolute memory directory (read-only), a blank
    line, then the complete ``_index.md`` content. If that exceeds ``max_chars``, only
    whole index lines are kept and a final truncation note is appended; ``K``/``N`` count
    index entry lines (``INDEX_ENTRY_RE``). No timestamp or random content is included.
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
        text = build_context(config.memory_dir, limit)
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
