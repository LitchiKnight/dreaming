"""Per-run records directory: records/<UTC timestamp>/ with config, inputs, lead
conversation, workflow scripts, thread records, reports and memory snapshots."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .filedb import MemoryStore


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
