"""Per-run records directory: records/<UTC timestamp>/ with config, inputs, lead
conversation, workflow scripts, thread records, reports and memory snapshots."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .filedb import MemoryStore


def _git_output(project_root: Path, args: list[str], *, timeout_s: float) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except Exception:  # best effort: missing git, timeouts, unexpected OS errors
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def capture_git_state(project_root: Path | str, *, timeout_s: float = 3.0) -> dict[str, Any]:
    """Best-effort capture of the deployment code version: ``{"head", "dirty"}``.

    Returns ``{"head": None, "dirty": None}`` when ``project_root`` is not a git
    repository, git is unavailable, or either command fails/times out. Never raises and
    never modifies the repository.
    """
    root = Path(project_root)
    head_raw = _git_output(root, ["rev-parse", "HEAD"], timeout_s=timeout_s)
    if head_raw is None:
        return {"head": None, "dirty": None}
    head = head_raw.strip() or None
    if head is None:
        return {"head": None, "dirty": None}
    status_raw = _git_output(root, ["status", "--porcelain"], timeout_s=timeout_s)
    dirty = None if status_raw is None else bool(status_raw.strip())
    return {"head": head, "dirty": dirty}


class RunRecords:
    def __init__(self, root: Path | str, started_at: datetime | None = None):
        self.root = Path(root)
        started_at = started_at or datetime.now(UTC)
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        base = started_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        self.root.mkdir(parents=True, exist_ok=True)
        candidate = self.root / base
        suffix = 1
        while candidate.exists():
            suffix += 1
            candidate = self.root / f"{base}-{suffix}"
        candidate.mkdir(parents=True)
        self.dir = candidate
        self.run_id = candidate.name

    def write_text(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(self, name: str, obj: Any) -> Path:
        return self.write_text(name, json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n")

    def snapshot_memory(self, name: str, memory_dir: Path | str) -> int:
        dest = self.dir / name
        store = MemoryStore(memory_dir)
        return store.snapshot_to(dest)
