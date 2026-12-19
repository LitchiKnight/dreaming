"""Memory directory storage: one in-process lock and atomic writes.

All tool calls that touch the memory directory are serialized through
``MemoryStore.lock``; writes go to a temporary file in the same directory and are
moved into place with ``os.replace`` so readers never see a half-written file.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
from pathlib import Path

INDEX_ENTRY_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\[\[([^\]\n]+)\]\]")
STUB_RE = re.compile(r"MOVED TO \[\[([^\]\n]+)\]\]\.?")


def slugs_for(rel_path: Path | str) -> set[str]:
    """Slugs a memory file answers to: its stem and its path joined by hyphens."""
    p = Path(rel_path).with_suffix("")
    parts = [part for part in p.parts if part not in ("/", "", ".")]
    if not parts:
        return set()
    return {parts[-1], "-".join(parts)}


class MemoryStore:
    def __init__(self, root: Path | str, version_store=None):
        self.root = Path(root).resolve()
        self.lock = threading.RLock()
        # Optional VersionStore + current run id; when absent no versions are recorded
        # and every existing behaviour is unchanged.
        self.version_store = version_store
        self.version_run_id: str | None = None

    # -- memory version capture hooks (no-ops when no VersionStore is attached) ----

    def ensure_version_baseline(self):
        """Record a ``baseline`` snapshot if a version store is attached, it has no
        snapshot yet, and the memory directory already holds files."""
        if self.version_store is None:
            return None
        with self.lock:
            return self.version_store.ensure_baseline(self.root)

    def record_change(
        self,
        path: Path | str,
        action: str,
        before_text: str | None,
        after_text: str | None,
        *,
        context: dict | None = None,
        reason: str = "",
        summary: str = "",
    ):
        """Record one memory-file operation in the attached version store (if any).

        Never changes tool results or file contents; returns the version record or None.
        """
        if self.version_store is None:
            return None
        ctx = context or {}
        with self.lock:
            rel = Path(path).resolve().relative_to(self.root).as_posix()
            return self.version_store.capture_change(
                rel_path=rel,
                action=action,
                before_text=before_text,
                after_text=after_text,
                run_id=ctx.get("run_id") or self.version_run_id or "",
                agent=ctx.get("agent") or "unknown",
                thread_id=ctx.get("thread_id"),
                reason=reason,
                summary=summary,
            )

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    # -- primitive file operations (callers hold or acquire the lock) -------------

    def atomic_write(self, target: Path, content: str) -> None:
        """Atomically replace ``target`` with ``content`` (UTF-8)."""
        target = Path(target)
        with self.lock:
            parent = target.parent
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".dreaming-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def read_text(self, path: Path) -> str:
        with self.lock:
            return Path(path).read_text(encoding="utf-8", errors="replace")

    # -- memory directory inspection ---------------------------------------------

    def iter_memory_files(self) -> list[Path]:
        """Every Markdown file under the memory root (sorted, absolute paths)."""
        with self.lock:
            if not self.root.exists():
                return []
            found: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(".dreaming-"))
                for name in sorted(filenames):
                    if name.startswith(".dreaming-") or not name.lower().endswith(".md"):
                        continue
                    found.append(Path(dirpath) / name)
            return sorted(found)

    def memory_files_excluding_index(self) -> list[Path]:
        return [p for p in self.iter_memory_files() if p.relative_to(self.root).as_posix() != "_index.md"]

    def index_text(self) -> str | None:
        index = self.root / "_index.md"
        with self.lock:
            if not index.exists():
                return None
            return index.read_text(encoding="utf-8", errors="replace")

    def index_entries(self) -> int | None:
        text = self.index_text()
        if text is None:
            return None
        return sum(1 for line in text.splitlines() if INDEX_ENTRY_RE.match(line))

    def index_slugs(self) -> list[str]:
        text = self.index_text() or ""
        out = []
        for line in text.splitlines():
            match = INDEX_ENTRY_RE.match(line)
            if match:
                out.append(match.group(1).strip())
        return out

    def index_consistency(self) -> dict:
        """Compare _index.md entries with the memory files currently present."""
        files = self.memory_files_excluding_index()
        rel_files = [p.relative_to(self.root).as_posix() for p in files]
        file_slugs = {rel: slugs_for(Path(rel)) for rel in rel_files}
        indexed = self.index_slugs()
        indexed_set = set(indexed)
        missing_from_index = [
            rel for rel, slugs in file_slugs.items() if not (slugs & indexed_set)
        ]
        dangling = sorted(
            slug
            for slug in indexed_set
            if not any(slug in slugs for slugs in file_slugs.values())
        )
        return {
            "memory_files": len(rel_files),
            "files": rel_files,
            "index_entries_actual": len(indexed),
            "index_present": (self.root / "_index.md").exists(),
            "missing_from_index": missing_from_index,
            "dangling_index_entries": dangling,
        }

    def snapshot_to(self, dest: Path) -> int:
        """Copy the memory directory to ``dest``; returns the number of files copied."""
        dest = Path(dest)
        with self.lock:
            if not self.root.exists():
                dest.mkdir(parents=True, exist_ok=True)
                return 0
            dest.mkdir(parents=True, exist_ok=True)
            count = 0
            for path in sorted(self.root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(self.root)
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                count += 1
            return count

    def sweep_placeholders(self) -> tuple[list[dict], list[dict]]:
        """Delete one-line ``MOVED TO [[slug]]`` placeholder files whose target exists.

        Returns (deleted, left). Files whose target does not exist are left in place and
        reported in ``left``; the caller records both lists. Deletions are recorded as
        ``delete`` versions (reason ``placeholder-cleanup``) when a version store is
        attached.
        """
        with self.lock:
            files = self.memory_files_excluding_index()
            slugs_by_file = {p: slugs_for(p.relative_to(self.root)) for p in files}
            deleted: list[dict] = []
            left: list[dict] = []
            for path in files:
                rel = path.relative_to(self.root).as_posix()
                try:
                    if path.stat().st_size > 1024:
                        continue
                    text = path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                match = STUB_RE.fullmatch(text)
                if not match:
                    continue
                target = match.group(1).strip()
                exists = any(
                    target in slugs and other != path for other, slugs in slugs_by_file.items()
                )
                if not exists:
                    left.append({"file": rel, "target": target, "reason": "missing target"})
                    continue
                try:
                    raw_before = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    raw_before = None
                self.ensure_version_baseline()
                try:
                    path.unlink()
                except OSError as exc:
                    left.append({"file": rel, "target": target, "reason": f"could not delete: {exc}"})
                else:
                    self.record_change(
                        path,
                        "delete",
                        raw_before,
                        None,
                        context={"run_id": self.version_run_id, "agent": "orchestrator"},
                        reason="placeholder-cleanup",
                        summary=f"MOVED TO [[{target}]] placeholder removed",
                    )
                    deleted.append({"file": rel, "target": target})
            return deleted, left
