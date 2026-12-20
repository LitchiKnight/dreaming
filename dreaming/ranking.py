"""Structural importance (C) and merged ranking for memory index entries.

C is computed in real time from the memory directory (no extra state):
  * inbound links: distinct memory ``.md`` files (excluding ``_index.md`` and the
    target file itself) that contain ``[[slug]]``, ``[[slug|alias]]`` or
    ``[[slug#heading]]``;
  * relative freshness: ``0.5 ** ((newest_mtime - file_mtime) / 86400 / 30)``
    relative to the newest memory ``.md`` mtime (no system clock involved).

``C_raw(slug) = ln(1 + backlinks) + 0.5 * fresh`` and ``c = C_raw / max C_raw``.

When validated usage statistics are supplied with a positive maximum A_raw, the
final score is ``0.7 * a + 0.3 * c`` with ``a = A_raw / max A_raw``; otherwise the
score is the structural score ``c`` alone. Ties keep the original ``_index.md``
entry order (then slug lexicographic order).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .filedb import INDEX_ENTRY_RE, MemoryStore

HALF_LIFE_DAYS = 30
FRESHNESS_WEIGHT = 0.5
USAGE_WEIGHT = 0.7
STRUCTURAL_WEIGHT = 0.3
SCORE_ROUND_DIGITS = 12

_FRONTMATTER_NAME_RE = re.compile(r"^\s*name\s*:\s*(.+?)\s*$")


@dataclass(frozen=True)
class IndexEntry:
    """One ``INDEX_ENTRY_RE`` line from ``_index.md`` (original text preserved)."""

    line: str
    slug: str
    order: int


@dataclass(frozen=True)
class _MemoryFile:
    path: Path
    text: str
    mtime: float
    names: frozenset[str]


def parse_index_entries(index_text: str) -> list[IndexEntry]:
    """Return the index entry lines in their original ``_index.md`` order."""
    entries: list[IndexEntry] = []
    for line in index_text.splitlines():
        match = INDEX_ENTRY_RE.match(line)
        if not match:
            continue
        raw_slug = match.group(1).strip()
        slug = raw_slug.split("|", 1)[0].split("#", 1)[0].strip()
        entries.append(IndexEntry(line=line, slug=slug, order=len(entries)))
    return entries


def unique_slugs(slugs: Sequence[str]) -> list[str]:
    """Deduplicate slugs preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for slug in slugs:
        if not slug or slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
    return out


def read_frontmatter_name(path: Path | str) -> str | None:
    """Read the YAML frontmatter ``name`` field of a memory Markdown file."""
    target = Path(path)
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
            if first.startswith("\ufeff"):
                first = first[1:]
            if first.strip() != "---":
                return None
            for _ in range(80):
                line = handle.readline()
                if not line or line.strip() == "---":
                    break
                match = _FRONTMATTER_NAME_RE.match(line)
                if match:
                    value = match.group(1).strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                        value = value[1:-1].strip()
                    return value or None
    except OSError:
        return None
    return None


def _memory_file_names(path: Path) -> frozenset[str]:
    names = {path.stem}
    frontmatter = read_frontmatter_name(path)
    if frontmatter:
        names.add(frontmatter)
    return frozenset(names)


def _load_memory_files(memory_dir: Path) -> list[_MemoryFile]:
    if not memory_dir.exists() or not memory_dir.is_dir():
        return []
    loaded: list[_MemoryFile] = []
    for path in MemoryStore(memory_dir).memory_files_excluding_index():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        loaded.append(
            _MemoryFile(
                path=path,
                text=text,
                mtime=mtime,
                names=_memory_file_names(path),
            )
        )
    return loaded


def _link_regex(slug: str) -> re.Pattern[str]:
    return re.compile(rf"\[\[{re.escape(slug)}(?:[|#][^\]\n]*)?\]\]")


def _targets_for(
    files: Sequence[_MemoryFile], slug: str
) -> list[_MemoryFile]:
    return [item for item in files if slug in item.names]


def backlink_counts(
    memory_dir: Path | str, slugs: Sequence[str]
) -> dict[str, int]:
    """Inbound-link counts per slug (distinct citing files, exclusions applied)."""
    memory_dir = Path(memory_dir).resolve()
    unique = unique_slugs(slugs)
    files = _load_memory_files(memory_dir)
    counts: dict[str, int] = {}
    for slug in unique:
        targets = _targets_for(files, slug)
        if not targets:
            counts[slug] = 0
            continue
        target_paths = {item.path for item in targets}
        pattern = _link_regex(slug)
        count = 0
        for item in files:
            if item.path in target_paths:
                continue
            if pattern.search(item.text):
                count += 1
        counts[slug] = count
    return counts


def freshness_values(
    memory_dir: Path | str, slugs: Sequence[str]
) -> dict[str, float]:
    """Relative freshness in (0, 1] per slug (0 when the target file is missing)."""
    memory_dir = Path(memory_dir).resolve()
    unique = unique_slugs(slugs)
    files = _load_memory_files(memory_dir)
    if not files:
        return {slug: 0.0 for slug in unique}
    newest = max(item.mtime for item in files)
    values: dict[str, float] = {}
    for slug in unique:
        targets = _targets_for(files, slug)
        if not targets:
            values[slug] = 0.0
            continue
        target_mtime = max(item.mtime for item in targets)
        age_days = (newest - target_mtime) / 86400.0
        if age_days < 0:
            age_days = 0.0
        values[slug] = 0.5 ** (age_days / HALF_LIFE_DAYS)
    return values


def structural_scores(
    memory_dir: Path | str, slugs: Sequence[str]
) -> dict[str, float]:
    """Normalized structural importance ``c`` for each slug (0..1)."""
    memory_dir = Path(memory_dir).resolve()
    unique = unique_slugs(slugs)
    if not unique:
        return {}
    files = _load_memory_files(memory_dir)
    newest = max((item.mtime for item in files), default=None)
    raws: dict[str, float] = {}
    for slug in unique:
        targets = _targets_for(files, slug)
        if not targets or newest is None:
            raws[slug] = 0.0
            continue
        target_paths = {item.path for item in targets}
        pattern = _link_regex(slug)
        backlinks = 0
        for item in files:
            if item.path in target_paths:
                continue
            if pattern.search(item.text):
                backlinks += 1
        target_mtime = max(item.mtime for item in targets)
        age_days = (newest - target_mtime) / 86400.0
        if age_days < 0:
            age_days = 0.0
        fresh = 0.5 ** (age_days / HALF_LIFE_DAYS)
        raws[slug] = math.log(1 + backlinks) + FRESHNESS_WEIGHT * fresh
    max_raw = max(raws.values())
    if max_raw <= 0:
        return {slug: 0.0 for slug in unique}
    return {slug: raws[slug] / max_raw for slug in unique}


def compute_scores(
    slugs: Sequence[str],
    memory_dir: Path | str,
    usage_weighted: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Merge usage scores A (when usable) with structural scores C."""
    unique = unique_slugs(slugs)
    if not unique:
        return {}
    c_scores = structural_scores(memory_dir, unique)
    max_a = 0.0
    a_raw: dict[str, float] = {}
    if usage_weighted is not None:
        for slug in unique:
            value = usage_weighted.get(slug, 0.0)
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = 0.0
            if not math.isfinite(value) or value < 0:
                value = 0.0
            a_raw[slug] = value
        if a_raw:
            max_a = max(a_raw.values())
    if usage_weighted is not None and max_a > 0:
        return {
            slug: USAGE_WEIGHT * (a_raw[slug] / max_a)
            + STRUCTURAL_WEIGHT * c_scores.get(slug, 0.0)
            for slug in unique
        }
    return {slug: c_scores.get(slug, 0.0) for slug in unique}


def rank_entries(
    entries: Sequence[IndexEntry],
    memory_dir: Path | str,
    usage_weighted: Mapping[str, float] | None = None,
) -> list[IndexEntry]:
    """Sort entries by score desc, then original index order, then slug."""
    slugs = [entry.slug for entry in entries]
    scores = compute_scores(slugs, memory_dir, usage_weighted)
    return sorted(
        entries,
        key=lambda entry: (
            -round(scores.get(entry.slug, 0.0), SCORE_ROUND_DIGITS),
            entry.order,
            entry.slug,
        ),
    )
