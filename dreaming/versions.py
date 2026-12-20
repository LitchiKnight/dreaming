"""Memory version store (FR-4): capture, content-addressed storage, audit/restore/redact.

Layout under ``versions_dir``::

    objects/<sha256>   content-addressed UTF-8 blobs (deduplicated)
    versions.jsonl     append-only version records / snapshots (one JSON per line)
    audit.jsonl        redact / prune audit entries (time + counts only, never secrets)
    lock               cross-process lock file (plus an in-process RLock)

A version record is either a file operation (``kind="file"``) or a full-state snapshot
(``kind="snapshot"``: baseline / pre-restore / restore / redact / pre-rollback /
rollback / checkpoint). The state represented by any version is the latest snapshot at
or before it plus all later file operations.
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import sys
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, TextIO

from .config import Config
from .filedb import MemoryStore
from .fsutil import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_private_dir,
    iso_utc,
    parse_iso_utc,
)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INPUT = 3

SNAPSHOT_ACTIONS = {"baseline", "pre-restore", "restore", "redact", "checkpoint", "pre-rollback", "rollback"}
FILE_ACTIONS = {"create", "write", "edit", "delete"}

_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_TLS = threading.local()


class VersionError(ValueError):
    """A version/file/memory directory lookup or data error (exit 3)."""


def _get_process_lock(root: Path) -> threading.RLock:
    key = str(root)
    with _LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_memory_tree(memory_dir: Path | str, *, exclude: Path | str | None = None) -> dict[str, str]:
    """Read every regular non-temp file under ``memory_dir`` as ``{rel_posix: text}``."""
    root = Path(memory_dir)
    out: dict[str, str] = {}
    if not root.exists() or not root.is_dir():
        return out
    exclude_res = Path(exclude).resolve() if exclude is not None else None
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dpath = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".dreaming-"))
        if exclude_res is not None:
            kept_dirs = []
            for d in dirnames:
                child = (dpath / d).resolve()
                if child == exclude_res or exclude_res in child.parents:
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            if dpath.resolve() == exclude_res:
                continue
        for name in sorted(filenames):
            if name.startswith(".dreaming-"):
                continue
            path = dpath / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            out[path.relative_to(root).as_posix()] = text
    return out


class VersionStore:
    def __init__(
        self,
        root: Path | str,
        *,
        memory_dir: Path | str | None = None,
        retention_days: int = 30,
        now_fn=None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.memory_dir = Path(memory_dir).expanduser().resolve() if memory_dir is not None else None
        self.retention_days = int(retention_days)
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._local_lock = _get_process_lock(self.root)

    # -- paths ---------------------------------------------------------------------

    @property
    def objects_dir(self) -> Path:
        return self.root / "objects"

    @property
    def versions_file(self) -> Path:
        return self.root / "versions.jsonl"

    @property
    def audit_file(self) -> Path:
        return self.root / "audit.jsonl"

    @property
    def lock_file(self) -> Path:
        return self.root / "lock"

    # -- locking -------------------------------------------------------------------

    @contextmanager
    def _locked(self, *, create: bool = True) -> Iterator[None]:
        with self._local_lock:
            depth_map = getattr(_TLS, "depth", None)
            if depth_map is None:
                depth_map = {}
                _TLS.depth = depth_map
            key = str(self.root)
            depth = depth_map.get(key, 0)
            if depth > 0:
                depth_map[key] = depth + 1
                try:
                    yield
                finally:
                    depth_map[key] = depth
                return
            if not self.root.exists() and not create:
                depth_map[key] = 1
                try:
                    yield
                finally:
                    depth_map[key] = 0
                return
            ensure_private_dir(self.root, 0o700)
            fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except Exception:
                os.close(fd)
                raise
            depth_map[key] = 1
            try:
                yield
            finally:
                depth_map[key] = 0
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    # -- low-level record / blob helpers (caller holds the lock) -------------------

    def _append_line(self, path: Path, line: str) -> None:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _append_record_locked(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._append_line(self.versions_file, line)

    def _append_audit_locked(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._append_line(self.audit_file, line)

    def _read_records_locked(self) -> list[dict[str, Any]]:
        if not self.versions_file.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            text = self.versions_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise VersionError(f"Could not read {self.versions_file}: {exc}") from exc
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, ValueError) as exc:
                raise VersionError(
                    f"{self.versions_file} line {lineno} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(rec, dict):
                raise VersionError(f"{self.versions_file} line {lineno} is not a JSON object")
            records.append(rec)
        return records

    def read_records(self) -> list[dict[str, Any]]:
        with self._locked(create=False):
            return self._read_records_locked()

    def record_count(self) -> int:
        return len(self.read_records())

    def _store_blob_locked(self, text: str) -> str:
        sha = sha256_text(text)
        ensure_private_dir(self.objects_dir, 0o700)
        target = self.objects_dir / sha
        if not target.exists():
            atomic_write_text(target, text, mode=0o600)
        return sha

    def _next_id_locked(self, now: datetime) -> str:
        prefix = (
            f"v-{now.astimezone(UTC).strftime('%Y%m%dT%H%M%S')}"
            f"{now.astimezone(UTC).microsecond:06d}Z-"
        )
        seq = 0
        if self.versions_file.exists():
            try:
                lines = self.versions_file.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    rid = json.loads(line).get("id", "")
                except Exception:
                    rid = ""
                if isinstance(rid, str) and rid.startswith(prefix):
                    try:
                        seq = int(rid.rsplit("-", 1)[1])
                    except (ValueError, IndexError):
                        seq = 0
                break
        return f"{prefix}{seq + 1:04d}"

    def _has_snapshot_locked(self, records: list[dict[str, Any]] | None = None) -> bool:
        if records is None:
            records = self._read_records_locked()
        for rec in records:
            if rec.get("kind") == "snapshot" or "files" in rec:
                return True
        return False

    # -- capture -------------------------------------------------------------------

    def ensure_baseline(self, memory_dir: Path | str | None = None) -> dict[str, Any] | None:
        """Record a ``baseline`` snapshot once if there is no snapshot yet and the
        memory directory already holds files."""
        mem = Path(memory_dir) if memory_dir is not None else self.memory_dir
        if mem is None:
            return None
        mem = mem.resolve()
        if not mem.exists() or not mem.is_dir():
            return None
        if not self.root.exists():
            # Do not create the version store for an empty memory directory.
            files = read_memory_tree(mem, exclude=self.root)
            if not files:
                return None
        with self._locked(create=True):
            try:
                if self.versions_file.exists() and self.versions_file.stat().st_size > 0:
                    return None
            except OSError:
                pass
            records = self._read_records_locked()
            if records:
                # Baseline is only for a fresh version store whose memory directory
                # already held files; later writes are captured by their own records.
                return None
            files = read_memory_tree(mem, exclude=self.root)
            if not files:
                return None
            ensure_private_dir(self.objects_dir, 0o700)
            file_map = {
                rel: self._store_blob_locked(text) for rel, text in sorted(files.items())
            }
            now = _as_utc(self._now())
            record = {
                "kind": "snapshot",
                "id": self._next_id_locked(now),
                "ts": iso_utc(now),
                "run_id": "",
                "agent": "versions",
                "action": "baseline",
                "reason": "initial memory state before first captured version",
                "files": file_map,
            }
            self._append_record_locked(record)
            return record

    def capture_change(
        self,
        *,
        rel_path: str,
        action: str,
        before_text: str | None,
        after_text: str | None,
        run_id: str = "",
        agent: str = "unknown",
        thread_id: str | None = None,
        reason: str = "",
        summary: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = _as_utc(now) if now is not None else _as_utc(self._now())
        with self._locked(create=True):
            ensure_private_dir(self.objects_dir, 0o700)
            before_sha = self._store_blob_locked(before_text) if before_text is not None else None
            after_sha = self._store_blob_locked(after_text) if after_text is not None else None
            record = {
                "kind": "file",
                "id": self._next_id_locked(now_dt),
                "ts": iso_utc(now_dt),
                "run_id": run_id or "",
                "agent": agent or "unknown",
                "thread_id": thread_id,
                "action": action,
                "path": str(rel_path),
                "before": before_sha,
                "after": after_sha,
                "reason": reason,
                "summary": summary,
            }
            self._append_record_locked(record)
            return record

    def snapshot_tree(
        self,
        memory_dir: Path | str,
        *,
        action: str,
        reason: str = "",
        run_id: str = "",
        agent: str = "versions-cli",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        mem = Path(memory_dir).resolve()
        now_dt = _as_utc(now) if now is not None else _as_utc(self._now())
        with self._locked(create=True):
            ensure_private_dir(self.objects_dir, 0o700)
            files = read_memory_tree(mem, exclude=self.root)
            file_map = {
                rel: self._store_blob_locked(text) for rel, text in sorted(files.items())
            }
            return self._append_snapshot_locked(
                action, file_map, now_dt, reason=reason, run_id=run_id, agent=agent
            )

    def _append_snapshot_locked(
        self,
        action: str,
        file_map: dict[str, str],
        now_dt: datetime,
        *,
        reason: str = "",
        run_id: str = "",
        agent: str = "versions-cli",
    ) -> dict[str, Any]:
        record = {
            "kind": "snapshot",
            "id": self._next_id_locked(now_dt),
            "ts": iso_utc(now_dt),
            "run_id": run_id or "",
            "agent": agent,
            "action": action,
            "reason": reason,
            "files": dict(file_map),
        }
        self._append_record_locked(record)
        return record

    # -- state / blobs -------------------------------------------------------------

    def read_blob(self, sha: str) -> str:
        target = self.objects_dir / sha
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise VersionError(f"Missing or unreadable version blob {sha}: {exc}") from exc

    @staticmethod
    def _apply_record(state: dict[str, str], rec: dict[str, Any]) -> dict[str, str]:
        """Apply one version record to a state map (snapshots replace it outright)."""
        if rec.get("kind") == "snapshot" or "files" in rec:
            return dict(rec.get("files") or {})
        path = rec.get("path")
        if path:
            if rec.get("action") == "delete" or rec.get("after") is None:
                state.pop(path, None)
            else:
                state[path] = rec["after"]
        return state

    @staticmethod
    def state_at(records: list[dict[str, Any]], index: int) -> dict[str, str]:
        """Full file map (rel path -> blob sha) represented by ``records[index]``."""
        state: dict[str, str] = {}
        if index < 0:
            return state
        for rec in records[: index + 1]:
            state = VersionStore._apply_record(state, rec)
        return state

    def _checkpoint_id_locked(
        self, base_ts: datetime, used_ids: set[str], all_ids: set[str]
    ) -> str:
        """Allocate a sortable checkpoint id at/before ``base_ts`` that collides with nothing."""
        id_ts = _as_utc(base_ts)
        for _ in range(1_000_000):
            prefix = (
                f"v-{id_ts.strftime('%Y%m%dT%H%M%S')}{id_ts.microsecond:06d}Z-"
            )
            if not any(rid.startswith(prefix) for rid in all_ids):
                for seq in range(1, 10_000):
                    candidate = f"{prefix}{seq:04d}"
                    if candidate not in used_ids:
                        return candidate
            id_ts = id_ts - timedelta(microseconds=1)
        raise VersionError("Could not allocate a checkpoint version id.")

    def state_texts(self, state: dict[str, str]) -> dict[str, str]:
        return {rel: self.read_blob(sha) for rel, sha in state.items()}

    # -- retention -----------------------------------------------------------------

    def prune_expired(
        self, *, now: datetime | None = None, retention_days: int | None = None
    ) -> dict[str, Any]:
        """Drop version records older than the retention window and unreferenced blobs.

        Before removing expired records, a ``checkpoint`` snapshot (action
        ``checkpoint``, reason ``retention-checkpoint``) is recorded at the retention
        boundary whenever the state left behind is non-empty. It captures the state
        produced by the expired records so that every surviving version keeps the exact
        same ``state_at`` result (show/diff/restore never lose files that existed at the
        boundary but were not modified in the retained window). Blobs referenced by the
        checkpoint or any surviving record are kept; only truly unreferenced blobs are
        deleted. The current memory directory is never touched.
        """
        now_dt = _as_utc(now) if now is not None else _as_utc(self._now())
        days = self.retention_days if retention_days is None else int(retention_days)
        cutoff = now_dt - timedelta(days=days)
        result = {"pruned_versions": 0, "pruned_blobs": 0, "kept_versions": 0}
        if not self.root.exists():
            return result
        with self._locked(create=False):
            if not self.root.exists() or not self.versions_file.exists():
                return result
            records = self._read_records_locked()
            if not records:
                return result
            ts_values: list[datetime | None] = []
            expired_flags: list[bool] = []
            for rec in records:
                ts_raw = rec.get("ts")
                try:
                    ts = parse_iso_utc(ts_raw) if isinstance(ts_raw, str) else None
                except (ValueError, TypeError):
                    ts = None
                ts_values.append(ts)
                expired_flags.append(ts is not None and ts < cutoff)
            pruned = sum(1 for flag in expired_flags if flag)
            result["kept_versions"] = len(records) - pruned
            if pruned == 0:
                return result

            all_ids = {str(rec.get("id", "")) for rec in records if rec.get("id")}
            used_ids: set[str] = set()
            new_records: list[dict[str, Any]] = []
            checkpoint_ids: list[str] = []
            old_state: dict[str, str] = {}
            pending_removed = False

            def make_checkpoint(state: dict[str, str], base_ts: datetime) -> dict[str, Any]:
                # The checkpoint is anchored at the boundary of the next surviving
                # record (so it expires together with that record, never churning on
                # the next prune); its id is allocated just before that record's id.
                cp_id = self._checkpoint_id_locked(base_ts, used_ids, all_ids | used_ids)
                used_ids.add(cp_id)
                checkpoint_ids.append(cp_id)
                return {
                    "kind": "snapshot",
                    "id": cp_id,
                    "ts": iso_utc(base_ts),
                    "run_id": "",
                    "agent": "versions",
                    "action": "checkpoint",
                    "reason": "retention-checkpoint",
                    "files": dict(state),
                }

            for rec, expired, rec_ts in zip(records, expired_flags, ts_values):
                if expired:
                    old_state = VersionStore._apply_record(old_state, rec)
                    pending_removed = True
                    continue
                if pending_removed:
                    # Removed records precede this surviving record: freeze their net
                    # result as a checkpoint so replaying from here is unchanged.
                    if old_state:
                        new_records.append(
                            make_checkpoint(old_state, rec_ts if rec_ts is not None else cutoff)
                        )
                    pending_removed = False
                old_state = VersionStore._apply_record(old_state, rec)
                new_records.append(rec)
            if pending_removed and old_state:
                # Expired records formed a suffix (or all records expired): anchor the
                # checkpoint now so future writes build on it and it is not re-pruned
                # on the next command.
                new_records.append(make_checkpoint(old_state, now_dt))

            text = "".join(
                json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
                for rec in new_records
            )
            atomic_write_text(self.versions_file, text, mode=0o600)
            referenced: set[str] = set()
            for rec in new_records:
                for key in ("before", "after"):
                    value = rec.get(key)
                    if isinstance(value, str):
                        referenced.add(value)
                files = rec.get("files")
                if isinstance(files, dict):
                    for sha in files.values():
                        if isinstance(sha, str):
                            referenced.add(sha)
            pruned_blobs = 0
            if self.objects_dir.exists():
                for path in sorted(self.objects_dir.iterdir()):
                    if not path.is_file():
                        continue
                    if path.name not in referenced:
                        try:
                            path.unlink()
                            pruned_blobs += 1
                        except OSError:
                            pass
            result["pruned_versions"] = pruned
            result["pruned_blobs"] = pruned_blobs
            self._append_audit_locked(
                {
                    "ts": iso_utc(now_dt),
                    "event": "prune",
                    "action": "prune",
                    "pruned_versions": pruned,
                    "pruned_blobs": pruned_blobs,
                    "kept_versions": len(records) - pruned,
                    "retention_days": days,
                    "checkpoint_ids": checkpoint_ids,
                }
            )
            return result


# ---------------------------------------------------------------------------
# Helpers for commands
# ---------------------------------------------------------------------------


def _normalize_rel(file: str | None, memory_dir: Path | None) -> str | None:
    if file is None:
        return None
    raw = str(file).strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute() and memory_dir is not None:
        try:
            return p.resolve().relative_to(Path(memory_dir).resolve()).as_posix()
        except ValueError:
            pass
    rel = p.as_posix()
    if rel.startswith("./"):
        rel = rel[2:]
    return rel


def _find_record(records: list[dict[str, Any]], ref: str) -> tuple[int, dict[str, Any]]:
    ref = str(ref or "").strip()
    if not ref:
        raise VersionError("A version id is required.")
    exact = [(i, r) for i, r in enumerate(records) if r.get("id") == ref]
    if exact:
        return exact[0]
    prefixed = [
        (i, r) for i, r in enumerate(records) if str(r.get("id", "")).startswith(ref)
    ]
    if not prefixed:
        raise VersionError(f"Version not found: {ref}")
    if len(prefixed) > 1:
        ids = ", ".join(str(r.get("id")) for _i, r in prefixed[:5])
        raise VersionError(f"Version id {ref!r} is ambiguous (matches: {ids}).")
    return prefixed[0]


def _diff_text(old: str | None, new: str | None, old_label: str, new_label: str) -> str:
    if old == new:
        return ""
    old_lines = (old or "").splitlines(keepends=True)
    new_lines = (new or "").splitlines(keepends=True)
    diff = difflib.unified_diff(old_lines, new_lines, fromfile=old_label, tofile=new_label)
    text = "".join(diff)
    if not text:
        # Files differ only by trailing newline handling; show a minimal marker.
        text = f"--- {old_label}\n+++ {new_label}\n"
    return text


def _write_preserving_mode(path: Path, text: str) -> None:
    mode = 0o600
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    atomic_write_text(path, text, mode=mode)


def _is_snapshot(rec: dict[str, Any]) -> bool:
    return rec.get("kind") == "snapshot" or "files" in rec


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def list_versions(
    store: VersionStore,
    *,
    limit: int = 20,
    file: str | None = None,
    as_json: bool = False,
    out: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    if not isinstance(limit, int) or limit < 1:
        print("Error: --limit must be an integer >= 1.", file=sys.stderr)
        return EXIT_CONFIG
    rel_file = _normalize_rel(file, store.memory_dir)
    records = store.read_records()
    if rel_file is not None:
        selected = []
        for rec in records:
            if _is_snapshot(rec):
                if rel_file in (rec.get("files") or {}):
                    selected.append(rec)
            elif rec.get("path") == rel_file:
                selected.append(rec)
    else:
        selected = list(records)
    selected = list(reversed(selected))[:limit]
    if as_json:
        print(json.dumps(selected, indent=2, ensure_ascii=False), file=out)
        return EXIT_OK
    if not selected:
        print("No versions found.", file=out)
        return EXIT_OK
    for rec in selected:
        rid = rec.get("id", "")
        ts = rec.get("ts", "")
        action = rec.get("action", "")
        agent = rec.get("agent", "")
        reason = rec.get("reason", "") or ""
        if _is_snapshot(rec):
            files = rec.get("files") or {}
            line = (
                f"{rid}  {ts}  {action:<12} [snapshot] files={len(files)} "
                f"agent={agent}"
            )
            if reason:
                line += f"  reason={reason}"
            print(line, file=out)
        else:
            line = (
                f"{rid}  {ts}  {action:<12} {rec.get('path', '')}  agent={agent} "
                f"thread={rec.get('thread_id') or '-'} run={rec.get('run_id') or '-'}"
            )
            if reason:
                line += f"  reason={reason}"
            summary = rec.get("summary") or ""
            if summary:
                line += f"  summary={summary}"
            print(line, file=out)
    return EXIT_OK


def show_version(
    store: VersionStore,
    version_ref: str,
    *,
    file: str | None = None,
    out: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    records = store.read_records()
    index, rec = _find_record(records, version_ref)
    current = VersionStore.state_at(records, index)
    previous = VersionStore.state_at(records, index - 1)
    rid = rec.get("id", "")
    print(f"Version: {rid}", file=out)
    print(f"Time: {rec.get('ts', '')}", file=out)
    print(f"Action: {rec.get('action', '')}", file=out)
    if rec.get("action") == "checkpoint":
        print("Checkpoint: retention boundary snapshot state", file=out)
    print(f"Agent: {rec.get('agent', '')}", file=out)
    if rec.get("run_id"):
        print(f"Run: {rec.get('run_id')}", file=out)
    if rec.get("thread_id"):
        print(f"Thread: {rec.get('thread_id')}", file=out)
    if not _is_snapshot(rec):
        print(f"Path: {rec.get('path', '')}", file=out)
        print(f"Before: {rec.get('before') or '-'}", file=out)
        print(f"After: {rec.get('after') or '-'}", file=out)
    if rec.get("reason"):
        print(f"Reason: {rec.get('reason')}", file=out)
    if rec.get("summary"):
        print(f"Summary: {rec.get('summary')}", file=out)

    rel_file = _normalize_rel(file, store.memory_dir)
    if rel_file is None and not _is_snapshot(rec):
        rel_file = rec.get("path")

    if rel_file is not None:
        if rel_file not in current and rel_file not in previous:
            raise VersionError(f"File not found in version {rid}: {rel_file}")
        old_sha = previous.get(rel_file)
        new_sha = current.get(rel_file)
        old_text = store.read_blob(old_sha) if old_sha else None
        new_text = store.read_blob(new_sha) if new_sha else None
        print(f"\nFile: {rel_file}", file=out)
        if new_sha is None:
            print("Status: deleted in this version", file=out)
        elif old_sha is None:
            print("Status: added in this version", file=out)
        elif old_text == new_text:
            print("Status: unchanged in this version", file=out)
        else:
            print("Status: modified in this version", file=out)
        diff = _diff_text(old_text, new_text, f"before/{rel_file}", f"{rid}/{rel_file}")
        if diff:
            print(diff.rstrip("\n"), file=out)
        return EXIT_OK

    # Snapshot without --file: summarise every changed file and show diffs.
    added = sorted(set(current) - set(previous))
    deleted = sorted(set(previous) - set(current))
    modified = sorted(
        rel
        for rel in (set(current) & set(previous))
        if store.read_blob(current[rel]) != store.read_blob(previous[rel])
    )
    print(f"Files: {len(current)}", file=out)
    changes: list[tuple[str, str]] = (
        [("added", rel) for rel in added]
        + [("deleted", rel) for rel in deleted]
        + [("modified", rel) for rel in modified]
    )
    if not changes:
        print("No file changes in this snapshot.", file=out)
        return EXIT_OK
    for status, rel in changes:
        print(f"{status} {rel}", file=out)
    for _status, rel in changes:
        old_text = store.read_blob(previous[rel]) if rel in previous else None
        new_text = store.read_blob(current[rel]) if rel in current else None
        diff = _diff_text(old_text, new_text, f"before/{rel}", f"{rid}/{rel}")
        if diff:
            print(diff.rstrip("\n"), file=out)
    return EXIT_OK


def diff_versions(
    store: VersionStore,
    ref1: str,
    ref2: str | None = None,
    *,
    memory_dir: Path | str | None = None,
    out: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    records = store.read_records()
    index1, rec1 = _find_record(records, ref1)
    state1 = VersionStore.state_at(records, index1)
    texts1 = store.state_texts(state1)
    if ref2 is not None:
        index2, rec2 = _find_record(records, ref2)
        state2 = VersionStore.state_at(records, index2)
        texts2 = store.state_texts(state2)
        label2 = rec2.get("id", ref2)
    else:
        mem = Path(memory_dir) if memory_dir is not None else store.memory_dir
        if mem is None or not mem.exists() or not mem.is_dir():
            raise VersionError(f"Memory directory not found: {mem}")
        texts2 = read_memory_tree(mem, exclude=store.root)
        label2 = "current"
    label1 = rec1.get("id", ref1)

    added = sorted(set(texts2) - set(texts1))
    deleted = sorted(set(texts1) - set(texts2))
    modified = sorted(
        rel for rel in (set(texts1) & set(texts2)) if texts1[rel] != texts2[rel]
    )
    if not (added or deleted or modified):
        print("No differences.", file=out)
        return EXIT_OK
    for rel in added:
        print(f"added {rel}", file=out)
    for rel in deleted:
        print(f"deleted {rel}", file=out)
    for rel in modified:
        print(f"modified {rel}", file=out)
    for rel in added:
        diff = _diff_text(None, texts2[rel], f"{label1}/{rel}", f"{label2}/{rel}")
        if diff:
            print(diff.rstrip("\n"), file=out)
    for rel in deleted:
        diff = _diff_text(texts1[rel], None, f"{label1}/{rel}", f"{label2}/{rel}")
        if diff:
            print(diff.rstrip("\n"), file=out)
    for rel in modified:
        diff = _diff_text(texts1[rel], texts2[rel], f"{label1}/{rel}", f"{label2}/{rel}")
        if diff:
            print(diff.rstrip("\n"), file=out)
    return EXIT_OK


def _prune_empty_dirs(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        path = Path(dirpath)
        if path == root:
            continue
        try:
            if not any(path.iterdir()):
                path.rmdir()
        except OSError:
            pass


def restore_version(
    store: VersionStore,
    version_ref: str,
    *,
    yes: bool = False,
    memory_dir: Path | str | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    is_tty: bool | None = None,
    input_fn=None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    mem = Path(memory_dir) if memory_dir is not None else store.memory_dir
    if mem is None:
        print("Error: memory directory is not configured.", file=err)
        return EXIT_INPUT
    mem = mem.expanduser().resolve()
    if not mem.exists() or not mem.is_dir():
        print(f"Error: memory directory not found: {mem}", file=err)
        return EXIT_INPUT
    # Validate the target version before asking for confirmation or changing anything.
    try:
        early_records = store.read_records()
        _find_record(early_records, version_ref)
    except VersionError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_INPUT

    if not yes:
        tty = sys.stdin.isatty() if is_tty is None else is_tty
        if not tty:
            print(
                "Error: refusing to restore without --yes because stdin is not a TTY.",
                file=err,
            )
            return EXIT_CONFIG
        prompt = f"Restore memory directory {mem} to version {version_ref}? [y/N] "
        if input_fn is not None:
            answer = input_fn(prompt)
        else:
            answer = input(prompt)
        if str(answer).strip().lower() not in ("y", "yes"):
            print("Restore cancelled.", file=out)
            return EXIT_FAILURE

    mem_store = MemoryStore(mem)
    with mem_store.lock:
        with store._locked(create=True):
            records = store._read_records_locked()
            index, rec = _find_record(records, version_ref)
            target_id = rec.get("id", version_ref)
            target_state = VersionStore.state_at(records, index)
            # Load every referenced blob before changing anything.
            target_texts = store.state_texts(target_state)
            current_texts = read_memory_tree(mem, exclude=store.root)
            ensure_private_dir(store.objects_dir, 0o700)
            pre_map = {
                rel: store._store_blob_locked(text)
                for rel, text in sorted(current_texts.items())
            }
            now = _as_utc(store._now())
            pre_rec = store._append_snapshot_locked(
                "pre-restore",
                pre_map,
                now,
                reason=f"state before restoring {target_id}",
                agent="versions-cli",
            )

            # Apply: remove files not in the target state, restore/add target files.
            for rel in sorted(set(current_texts) - set(target_state)):
                path = mem / rel
                try:
                    path.unlink()
                except OSError:
                    pass
            _prune_empty_dirs(mem)
            for rel, text in sorted(target_texts.items()):
                path = mem / rel
                if current_texts.get(rel) == text and path.exists():
                    continue
                mem_store.atomic_write(path, text)
            restore_rec = store._append_snapshot_locked(
                "restore",
                target_state,
                _as_utc(store._now()),
                reason=f"restored to {target_id}",
                agent="versions-cli",
            )
    print(
        f"Restored {mem} to version {target_id} ({len(target_texts)} file(s)). "
        f"pre-restore={pre_rec['id']} restore={restore_rec['id']}",
        file=out,
    )
    return EXIT_OK


def redact_secrets(
    store: VersionStore,
    secrets: list[str],
    *,
    replacement: str = "[REDACTED]",
    include_records: bool = False,
    memory_dir: Path | str | None = None,
    records_dir: Path | str | None = None,
    out: TextIO | None = None,
    now: datetime | None = None,
) -> int:
    out = out or sys.stdout
    secrets = [s for s in secrets if isinstance(s, str) and s != ""]
    if not secrets:
        raise VersionError("No non-empty secrets were provided.")
    mem = Path(memory_dir).resolve() if memory_dir is not None else store.memory_dir
    now_dt = _as_utc(now) if now is not None else _as_utc(store._now())

    hit_summary: list[tuple[str, int]] = []
    totals = {"objects": 0, "memory": 0, "records": 0}
    total_hits = 0
    hit_files = 0

    def redact_text(text: str) -> tuple[str, int]:
        hits = 0
        for secret in secrets:
            count = text.count(secret)
            if count:
                hits += count
                text = text.replace(secret, replacement)
        return text, hits

    mem_store = MemoryStore(mem) if mem is not None and mem.exists() else None
    memory_lock = mem_store.lock if mem_store is not None else None

    if memory_lock is not None:
        memory_lock.acquire()
    try:
        with store._locked(create=True):
            ensure_private_dir(store.objects_dir, 0o700)
            records_before = store._read_records_locked()
            latest_state = (
                VersionStore.state_at(records_before, len(records_before) - 1)
                if records_before
                else None
            )
            # Map blob sha -> example memory relative path (for reporting hits).
            blob_paths: dict[str, str] = {}
            for rec in records_before:
                if _is_snapshot(rec):
                    for rel, sha in (rec.get("files") or {}).items():
                        if isinstance(sha, str) and sha not in blob_paths:
                            blob_paths[sha] = rel
                else:
                    path = rec.get("path")
                    for key in ("before", "after"):
                        sha = rec.get(key)
                        if isinstance(sha, str) and sha not in blob_paths and path:
                            blob_paths[sha] = path

            # 1) Version store blobs (all snapshots / historical file contents).
            if store.objects_dir.exists():
                for blob in sorted(store.objects_dir.iterdir()):
                    if not blob.is_file():
                        continue
                    try:
                        text = blob.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    new_text, hits = redact_text(text)
                    if hits:
                        atomic_write_text(blob, new_text, mode=0o600)
                        total_hits += hits
                        hit_files += 1
                        totals["objects"] += hits
                        rel = blob_paths.get(blob.name)
                        label = f"objects/{blob.name}" + (f" ({rel})" if rel else "")
                        hit_summary.append((label, hits))

            # 2) Current memory directory files.
            if mem is not None and mem.exists() and mem.is_dir():
                current = read_memory_tree(mem, exclude=store.root)
                for rel in sorted(current):
                    new_text, hits = redact_text(current[rel])
                    if hits:
                        path = mem / rel
                        _write_preserving_mode(path, new_text)
                        total_hits += hits
                        hit_files += 1
                        totals["memory"] += hits
                        hit_summary.append((str(path), hits))

            # 3) Optional records memory_before / memory_after snapshot copies.
            if include_records and records_dir is not None:
                rec_root = Path(records_dir).expanduser()
                if rec_root.exists() and rec_root.is_dir():
                    snapshot_dirs: list[Path] = []
                    for dirpath, dirnames, _filenames in os.walk(rec_root, followlinks=False):
                        dpath = Path(dirpath)
                        dirnames[:] = sorted(
                            d for d in dirnames if not d.startswith(".dreaming-")
                        )
                        if dpath.name in ("memory_before", "memory_after"):
                            snapshot_dirs.append(dpath)
                            dirnames[:] = []
                    for snap_dir in snapshot_dirs:
                        for path in sorted(snap_dir.rglob("*")):
                            if path.is_symlink() or not path.is_file():
                                continue
                            if path.name.startswith(".dreaming-"):
                                continue
                            try:
                                text = path.read_text(encoding="utf-8", errors="replace")
                            except OSError:
                                continue
                            new_text, hits = redact_text(text)
                            if hits:
                                _write_preserving_mode(path, new_text)
                                total_hits += hits
                                hit_files += 1
                                totals["records"] += hits
                                hit_summary.append((str(path), hits))

            # 4) Snapshot record + audit entry (never include secrets).
            if latest_state is None and mem is not None and mem.exists():
                current_after = read_memory_tree(mem, exclude=store.root)
                latest_state = {
                    rel: store._store_blob_locked(text)
                    for rel, text in sorted(current_after.items())
                }
            snapshot = store._append_snapshot_locked(
                "redact",
                latest_state or {},
                now_dt,
                reason=(
                    f"redacted {total_hits} occurrence(s) in {hit_files} file(s) "
                    f"(objects={totals['objects']}, memory={totals['memory']}, "
                    f"records={totals['records']})"
                ),
                agent="versions-cli",
            )
            store._append_audit_locked(
                {
                    "ts": iso_utc(now_dt),
                    "event": "redact",
                    "action": "redact",
                    "files": hit_files,
                    "files_hit": hit_files,
                    "hits": total_hits,
                    "include_records": bool(include_records),
                    "scope_hits": dict(totals),
                    "snapshot_id": snapshot["id"],
                }
            )
    finally:
        if memory_lock is not None:
            memory_lock.release()

    for label, hits in hit_summary:
        print(f"  {label}: {hits} hit(s)", file=out)
    if total_hits:
        print(f"Redacted {total_hits} occurrence(s) in {hit_files} file(s).", file=out)
    else:
        print("No occurrences found.", file=out)
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI dispatch
# ---------------------------------------------------------------------------


def run_versions(ns: Any, config: Config, *, out: TextIO | None = None, err: TextIO | None = None, now_fn=None) -> int:
    """Dispatch the parsed ``versions`` subcommand namespace."""
    out = out or sys.stdout
    err = err or sys.stderr
    command = getattr(ns, "versions_command", None)
    store = VersionStore(
        config.versions_dir,
        memory_dir=config.memory_dir,
        retention_days=config.version_retention_days,
        now_fn=now_fn,
    )
    if command is None:
        print("Error: a versions subcommand is required (list|show|diff|restore|redact).", file=err)
        return EXIT_CONFIG
    try:
        # Retention cleanup runs on every versions command.
        store.prune_expired()
        if command == "list":
            limit = getattr(ns, "limit", None)
            if limit is None:
                limit = 20
            if not isinstance(limit, int) or limit < 1:
                print("Error: --limit must be an integer >= 1.", file=err)
                return EXIT_CONFIG
            return list_versions(
                store,
                limit=limit,
                file=getattr(ns, "file", None),
                as_json=bool(getattr(ns, "json", False)),
                out=out,
            )
        if command == "show":
            version_id = getattr(ns, "version_id", None)
            if not version_id:
                print("Error: versions show requires a version id.", file=err)
                return EXIT_CONFIG
            return show_version(store, version_id, file=getattr(ns, "file", None), out=out)
        if command == "diff":
            v1 = getattr(ns, "version1", None)
            if not v1:
                print("Error: versions diff requires at least one version id.", file=err)
                return EXIT_CONFIG
            return diff_versions(
                store,
                v1,
                getattr(ns, "version2", None),
                memory_dir=config.memory_dir,
                out=out,
            )
        if command == "restore":
            version_id = getattr(ns, "version_id", None)
            if not version_id:
                print("Error: versions restore requires a version id.", file=err)
                return EXIT_CONFIG
            return restore_version(
                store,
                version_id,
                yes=bool(getattr(ns, "yes", False)),
                memory_dir=config.memory_dir,
                out=out,
                err=err,
            )
        if command == "redact":
            secret_file = getattr(ns, "secret_file", None)
            secret = getattr(ns, "secret", None)
            if (secret_file is None) == (secret is None):
                print("Error: provide exactly one of --secret-file or --secret.", file=err)
                return EXIT_CONFIG
            secrets: list[str]
            if secret_file is not None:
                sf = Path(secret_file).expanduser()
                if not sf.exists() or not sf.is_file():
                    print(f"Error: secret file not found: {sf}", file=err)
                    return EXIT_INPUT
                try:
                    content = sf.read_text(encoding="utf-8")
                except OSError as exc:
                    print(f"Error: could not read secret file {sf}: {exc}", file=err)
                    return EXIT_INPUT
                secrets = [line for line in content.splitlines() if line != ""]
                if not secrets:
                    print(f"Error: secret file contains no secrets: {sf}", file=err)
                    return EXIT_CONFIG
            else:
                if not isinstance(secret, str) or secret == "":
                    print("Error: --secret must be a non-empty string.", file=err)
                    return EXIT_CONFIG
                secrets = [secret]
            replacement = getattr(ns, "replacement", None)
            if replacement is None:
                replacement = "[REDACTED]"
            return redact_secrets(
                store,
                secrets,
                replacement=replacement,
                include_records=bool(getattr(ns, "include_records", False)),
                memory_dir=config.memory_dir,
                records_dir=config.records_dir,
                out=out,
                now=now_fn() if now_fn is not None else None,
            )
        print(f"Error: unknown versions subcommand {command!r}.", file=err)
        return EXIT_CONFIG
    except VersionError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_INPUT
    except OSError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_FAILURE
