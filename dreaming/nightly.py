"""Nightly incremental dreaming (FR-2): state file, mtime window, logs, built-in export.

State file (default ``~/.cache/dreaming/nightly.json``, 0600, atomic)::

    {"schema": "dreaming.nightly_state/v1", "last_run": ISO|null,
     "last_status": "ok|nothing|failed", "last_finished_at": ISO|null,
     "last_attempt_at": ISO|null, "last_exit_code": int|null,
     "last_records_dir": path|null}

Window: ``since = --since (this run only) else state.last_run else start-24h``.
A successful night (exit 0, including "nothing") advances ``last_run`` to the run
start; any failure keeps ``last_run`` unchanged so the next night retries the window.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from .config import Config, redact_secret
from .estimate import estimate_files, print_estimate
from .exporters import UnknownSourceError, get_adapter
from .exporters.base import SourceError
from .exporters.command import export_sessions, plan_export, project_export_sessions
from .fsutil import (
    atomic_write_json,
    atomic_write_text,
    ensure_private_dir,
    iso_utc,
    parse_iso_utc,
)
from .orchestrator import (
    EXIT_BUDGET,
    EXIT_CONFIG,
    EXIT_FAILURE,
    EXIT_INPUT,
    EXIT_OK,
    SAFE_NAME,
    TRANSCRIPT_SUFFIXES,
    InputError,
    Orchestrator,
    TranscriptFile,
)
from .records import RunRecords

STATE_SCHEMA = "dreaming.nightly_state/v1"
NIGHTLY_SCHEMA = "dreaming.nightly/v1"
HISTORY_SCHEMA = "dreaming.nightly_history/v1"
DEFAULT_WINDOW_HOURS = 24
HISTORY_REASON_MAX = 200


class NightlyStateError(ValueError):
    """The nightly state file is corrupt or has an unexpected schema (exit 2)."""


class _Tee:
    def __init__(self, stream: TextIO):
        self.stream = stream
        self.buffer = io.StringIO()

    def write(self, text: str) -> int:
        self.buffer.write(text)
        return self.stream.write(text)

    def flush(self) -> None:
        try:
            self.stream.flush()
        except Exception:
            pass

    def getvalue(self) -> str:
        return self.buffer.getvalue()


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


def load_state(path: Path) -> dict[str, Any] | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise NightlyStateError(f"Could not read nightly state file {path}: {exc}") from exc
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise NightlyStateError(
            f"Nightly state file {path} is corrupt (invalid JSON: {exc}). "
            "Delete it (first run again) or repair it, then re-run."
        ) from exc
    if not isinstance(obj, dict):
        raise NightlyStateError(
            f"Nightly state file {path} is corrupt (not a JSON object). "
            "Delete it or repair it, then re-run."
        )
    if obj.get("schema") != STATE_SCHEMA:
        raise NightlyStateError(
            f"Nightly state file {path} is corrupt or has an unexpected format (schema="
            f"{obj.get('schema')!r}, expected {STATE_SCHEMA!r}). "
            "Delete it or repair it, then re-run."
        )
    last_run = obj.get("last_run")
    if last_run is not None:
        try:
            parse_iso_utc(last_run)
        except (ValueError, TypeError) as exc:
            raise NightlyStateError(
                f"Nightly state file {path} has an invalid last_run timestamp "
                f"({last_run!r}). Delete it or repair it, then re-run."
            ) from exc
    status = obj.get("last_status")
    if status not in (None, "ok", "nothing", "failed"):
        raise NightlyStateError(
            f"Nightly state file {path} has an invalid last_status ({status!r}). "
            "Delete it or repair it, then re-run."
        )
    return obj


def _state_payload(
    *,
    last_run: str | None,
    last_status: str,
    last_finished_at: str | None,
    last_attempt_at: str | None,
    last_exit_code: int | None,
    last_records_dir: str | None,
) -> dict[str, Any]:
    return {
        "schema": STATE_SCHEMA,
        "last_run": last_run,
        "last_status": last_status,
        "last_finished_at": last_finished_at,
        "last_attempt_at": last_attempt_at,
        "last_exit_code": last_exit_code,
        "last_records_dir": last_records_dir,
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_json(path, state, mode=0o600)


def _success_state(
    status: str, started_iso: str, finished_iso: str, records_dir: Path | None
) -> dict[str, Any]:
    return _state_payload(
        last_run=started_iso,
        last_status=status,
        last_finished_at=finished_iso,
        last_attempt_at=started_iso,
        last_exit_code=0,
        last_records_dir=str(records_dir) if records_dir is not None else None,
    )


def _failure_state(
    prev: dict[str, Any] | None, exit_code: int, started_iso: str
) -> dict[str, Any]:
    prev = prev or {}
    return _state_payload(
        last_run=prev.get("last_run"),
        last_status="failed",
        last_finished_at=prev.get("last_finished_at"),
        last_attempt_at=started_iso,
        last_exit_code=int(exit_code),
        last_records_dir=prev.get("last_records_dir"),
    )


# ---------------------------------------------------------------------------
# Window / candidate selection
# ---------------------------------------------------------------------------


def select_transcripts(folder: Path | str, since: datetime) -> tuple[list[TranscriptFile], list[dict[str, str]], list[dict[str, str]]]:
    """Validate a transcripts directory and filter valid files by ``mtime >= since``.

    Returns ``(candidates, candidate_rows, skipped_rows)``. An empty candidate list
    (when valid transcript files exist but are all older) means "nothing to distill";
    missing/unsafe/empty directories follow the usual run input validation (InputError).
    """
    folder = Path(folder)
    if not folder.exists():
        raise InputError(f"Transcripts directory does not exist: {folder}")
    if not folder.is_dir():
        raise InputError(f"Transcripts path is not a directory: {folder}")
    since_utc = _as_utc(since)
    candidates: list[TranscriptFile] = []
    candidate_rows: list[dict[str, str]] = []
    skipped_rows: list[dict[str, str]] = []
    unsafe: list[str] = []
    valid_total = 0
    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        entry_path = str(entry.resolve())
        if entry.is_dir():
            skipped_rows.append({"path": entry_path, "reason": "a folder"})
            continue
        if entry.name == "export_manifest.json":
            skipped_rows.append({"path": entry_path, "reason": "exporter manifest"})
            continue
        if entry.suffix.lower() not in TRANSCRIPT_SUFFIXES:
            skipped_rows.append(
                {
                    "path": entry_path,
                    "reason": f"not one of {' '.join(sorted(TRANSCRIPT_SUFFIXES))}",
                }
            )
            continue
        if not SAFE_NAME.fullmatch(entry.name):
            unsafe.append(entry.name)
            continue
        try:
            stat = entry.stat()
        except OSError as exc:
            skipped_rows.append({"path": entry_path, "reason": f"unreadable: {exc}"})
            continue
        if stat.st_size == 0:
            skipped_rows.append({"path": entry_path, "reason": "empty"})
            continue
        valid_total += 1
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
        if mtime >= since_utc:
            candidates.append(TranscriptFile(path=entry.resolve(), name=entry.name, size=stat.st_size))
            candidate_rows.append(
                {
                    "path": entry_path,
                    "name": entry.name,
                    "size": str(stat.st_size),
                    "mtime": iso_utc(mtime),
                }
            )
        else:
            skipped_rows.append({"path": entry_path, "reason": "older-than-window"})
    if unsafe:
        shown = ", ".join(repr(name) for name in unsafe[:5])
        more = f" and {len(unsafe) - 5} more" if len(unsafe) > 5 else ""
        raise InputError(
            f"Rename {len(unsafe)} transcript file(s) in {folder}: {shown}{more}. A "
            "transcript's file name goes into the message the lead agent reads, so it may "
            'use only ASCII letters, digits, ".", "_" and "-", starting with a letter, a digit or "_".'
        )
    if valid_total == 0:
        raise InputError(
            f"No transcript files found in {folder}. Accepted extensions: "
            f"{', '.join(sorted(TRANSCRIPT_SUFFIXES))} (non-empty files)."
        )
    return candidates, candidate_rows, skipped_rows


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------


def write_log(
    config: Config,
    *,
    started: datetime,
    since_iso: str | None,
    since_source: str | None,
    exit_code: int | None,
    records_dir: Path | str | None,
    stdout_text: str,
    stderr_text: str,
    extra: list[str] | None = None,
) -> Path | None:
    try:
        log_dir = ensure_private_dir(config.nightly_log_dir, 0o700)
        base = started.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        candidate = log_dir / f"{base}.log"
        suffix = 1
        while candidate.exists():
            suffix += 1
            candidate = log_dir / f"{base}-{suffix}.log"
        lines = [
            f"nightly started_at: {iso_utc(started)}",
            f"window since: {since_iso or '(unknown)'} ({since_source or 'unknown'})",
            "effective config (secrets redacted): "
            + json.dumps(config.display_dict(), ensure_ascii=False, sort_keys=True),
            f"exit code: {exit_code}",
            f"records dir: {records_dir if records_dir is not None else '-'}",
        ]
        if extra:
            lines.extend(extra)
        lines.extend(
            [
                "--- stdout ---",
                stdout_text.rstrip("\n"),
                "--- stderr ---",
                stderr_text.rstrip("\n"),
            ]
        )
        atomic_write_text(candidate, "\n".join(lines) + "\n", mode=0o600)
        return candidate
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def _write_nightly_json(records: RunRecords | None, payload: dict[str, Any]) -> None:
    if records is None:
        return
    try:
        records.write_json("nightly.json", payload)
    except OSError:
        pass


def append_history(path: Path | str, record: dict[str, Any]) -> Path:
    """Append one JSON line to the nightly history file.

    Best-effort append-only write: parent directory 0700, file 0600, an exclusive
    file lock around the write, and fsync before returning.  Raises ``OSError`` on
    failure; callers must never let a history write change the nightly exit code.
    """
    target = Path(path)
    ensure_private_dir(target.parent, 0o700)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(str(target), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            pass
        try:
            prefix = b""
            size = os.fstat(fd).st_size
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                prefix = b"\n"
            data = prefix + line.encode("utf-8")
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError("short write appending nightly history")
                offset += written
            os.fsync(fd)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)
    return target


def _refresh_dashboard(config: Config, now_dt: datetime) -> None:
    """Rebuild the HTML dashboard from the current status model (best effort)."""
    from .dashboard import write_dashboard
    from .status import build_status_model

    model = build_status_model(config, now=now_dt)
    write_dashboard(model, config.dashboard_html)


def _nightly_payload(
    *,
    started_iso: str,
    since_iso: str,
    since_source: str,
    state_file: Path,
    candidates: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    export: dict[str, Any] | None,
    result: str,
    run_exit_code: int,
) -> dict[str, Any]:
    normalised_candidates = []
    for item in candidates:
        normalised_candidates.append(
            {
                "path": item.get("path"),
                "size": int(item.get("size", 0)) if not isinstance(item.get("size"), int) else item["size"],
                "mtime": item.get("mtime"),
            }
        )
    return {
        "schema": NIGHTLY_SCHEMA,
        "started_at": started_iso,
        "since": since_iso,
        "since_source": since_source,
        "window_end": started_iso,
        "state_file": str(state_file),
        "candidates": normalised_candidates,
        "skipped": [
            {"path": s.get("path") or s.get("source_path"), "reason": s.get("reason")}
            for s in skipped
        ],
        "export": export,
        "result": result,
        "run_exit_code": int(run_exit_code),
    }


def run_nightly(
    config: Config,
    *,
    since_text: str | None = None,
    from_source: str | None = None,
    source_path: str | None = None,
    dry_run: bool = False,
    transcripts_explicit: bool = False,
    llm: Any | None = None,
    ledger: Any | None = None,
    thread_runner: Any | None = None,
    now_fn=None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """``nightly`` subcommand handler."""
    real_out = out or sys.stdout
    real_err = err or sys.stderr
    now_func = now_fn or (lambda: datetime.now(UTC))
    started = _as_utc(now_func())
    started_iso = iso_utc(started)
    state_file = Path(config.nightly_state_file)
    since_iso_holder: dict[str, str | None] = {"iso": None}
    since_source_holder: dict[str, str | None] = {"source": None}
    counts_holder: dict[str, Any] = {"candidates": 0, "exported": None}

    def _history_record(
        *,
        ended: datetime,
        status: str,
        exit_code: int,
        records_dir: Path | str | None,
        reason: str | None,
    ) -> dict[str, Any]:
        return {
            "schema": HISTORY_SCHEMA,
            "ts": started_iso,
            "finished_at": iso_utc(ended),
            "since": since_iso_holder.get("iso"),
            "since_source": since_source_holder.get("source"),
            "status": status,
            "exit_code": int(exit_code),
            "records_dir": str(records_dir) if records_dir is not None else None,
            "candidates": int(counts_holder.get("candidates") or 0),
            "exported": (
                int(counts_holder["exported"])
                if counts_holder.get("exported") is not None
                else None
            ),
            "duration_s": round(max(0.0, (ended - started).total_seconds()), 3),
            "reason": reason,
        }

    def _derive_failure_reason(exit_code: int) -> str:
        err_text = tee_err.getvalue() if isinstance(tee_err, _Tee) else ""
        lines = [line.strip() for line in err_text.splitlines() if line.strip()]
        error_lines = [line for line in lines if line.startswith("Error:")]
        raw = (
            error_lines[-1][len("Error:"):].strip()
            if error_lines
            else (lines[-1] if lines else "")
        )
        raw = redact_secret(str(raw or ""), config.api_key)
        raw = " ".join(raw.split())
        if not raw:
            raw = f"exit code {exit_code}"
        return raw[: HISTORY_REASON_MAX - 3] + "..." if len(raw) > HISTORY_REASON_MAX else raw

    # Corrupt state is always exit 2 (never silently treated as a first run).
    try:
        prev_state = load_state(state_file)
    except NightlyStateError as exc:
        print(f"Error: {exc}", file=real_err)
        if not dry_run:
            ended = _as_utc(now_func())
            reason = " ".join(redact_secret(str(exc), config.api_key).split())
            if len(reason) > HISTORY_REASON_MAX:
                reason = reason[: HISTORY_REASON_MAX - 3] + "..."
            extra_lines: list[str] = []
            try:
                append_history(
                    config.nightly_history_file,
                    _history_record(
                        ended=ended,
                        status="failed",
                        exit_code=EXIT_CONFIG,
                        records_dir=None,
                        reason=reason or f"exit code {EXIT_CONFIG}",
                    ),
                )
            except Exception as hist_exc:  # noqa: BLE001 - history is best effort
                extra_lines.append(
                    f"Warning: could not append nightly history "
                    f"{config.nightly_history_file}: {hist_exc}"
                )
            try:
                _refresh_dashboard(config, ended)
            except Exception as dash_exc:  # noqa: BLE001 - dashboard is best effort
                extra_lines.append(
                    f"Warning: could not write dashboard HTML {config.dashboard_html}: {dash_exc}"
                )
            for line in extra_lines:
                print(line, file=real_err)
            write_log(
                config,
                started=started,
                since_iso=None,
                since_source=None,
                exit_code=EXIT_CONFIG,
                records_dir=None,
                stdout_text="",
                stderr_text=f"Error: {exc}\n",
                extra=extra_lines,
            )
        return EXIT_CONFIG

    tee_out: TextIO = real_out if dry_run else _Tee(real_out)
    tee_err: TextIO = real_err if dry_run else _Tee(real_err)

    def finish_failure(exit_code: int, *, records_dir: Path | None = None, extra: list[str] | None = None) -> int:
        nonlocal prev_state
        ended = _as_utc(now_func())
        if not dry_run:
            try:
                save_state(state_file, _failure_state(prev_state, exit_code, started_iso))
            except OSError as exc:
                print(f"Warning: could not update nightly state {state_file}: {exc}", file=tee_err)
            reason = _derive_failure_reason(exit_code)
            try:
                append_history(
                    config.nightly_history_file,
                    _history_record(
                        ended=ended,
                        status="failed",
                        exit_code=exit_code,
                        records_dir=records_dir,
                        reason=reason,
                    ),
                )
            except Exception as hist_exc:  # noqa: BLE001 - history is best effort
                print(
                    f"Warning: could not append nightly history "
                    f"{config.nightly_history_file}: {hist_exc}",
                    file=tee_err,
                )
            try:
                _refresh_dashboard(config, ended)
            except Exception as dash_exc:  # noqa: BLE001 - dashboard is best effort
                print(
                    f"Warning: could not write dashboard HTML {config.dashboard_html}: {dash_exc}",
                    file=tee_err,
                )
            write_log(
                config,
                started=started,
                since_iso=since_iso_holder.get("iso"),
                since_source=since_source_holder.get("source"),
                exit_code=exit_code,
                records_dir=records_dir,
                stdout_text=tee_out.getvalue() if isinstance(tee_out, _Tee) else "",
                stderr_text=tee_err.getvalue() if isinstance(tee_err, _Tee) else "",
                extra=extra,
            )
        return exit_code

    def finish_success(status: str, *, records_dir: Path | None = None, extra: list[str] | None = None) -> int:
        ended = _as_utc(now_func())
        if not dry_run:
            try:
                save_state(
                    state_file,
                    _success_state(status, started_iso, iso_utc(ended), records_dir),
                )
            except OSError as exc:
                print(f"Warning: could not update nightly state {state_file}: {exc}", file=tee_err)
            try:
                append_history(
                    config.nightly_history_file,
                    _history_record(
                        ended=ended,
                        status=status,
                        exit_code=0,
                        records_dir=records_dir,
                        reason=None,
                    ),
                )
            except Exception as hist_exc:  # noqa: BLE001 - history is best effort
                print(
                    f"Warning: could not append nightly history "
                    f"{config.nightly_history_file}: {hist_exc}",
                    file=tee_err,
                )
            try:
                _refresh_dashboard(config, ended)
            except Exception as dash_exc:  # noqa: BLE001 - dashboard is best effort
                print(
                    f"Warning: could not write dashboard HTML {config.dashboard_html}: {dash_exc}",
                    file=tee_err,
                )
            write_log(
                config,
                started=started,
                since_iso=since_iso_holder.get("iso"),
                since_source=since_source_holder.get("source"),
                exit_code=0,
                records_dir=records_dir,
                stdout_text=tee_out.getvalue() if isinstance(tee_out, _Tee) else "",
                stderr_text=tee_err.getvalue() if isinstance(tee_err, _Tee) else "",
                extra=extra,
            )
        return 0

    # -- argument validation -----------------------------------------------------
    has_from = from_source is not None
    has_source = source_path is not None
    if has_from != has_source:
        print("Error: --from and --source must be given together.", file=tee_err)
        return finish_failure(EXIT_CONFIG)
    if has_from and transcripts_explicit:
        print(
            "Error: use either --from/--source or --transcripts, not both.",
            file=tee_err,
        )
        return finish_failure(EXIT_CONFIG)

    # -- window ------------------------------------------------------------------
    if since_text is not None:
        try:
            since = parse_iso_utc(since_text)
        except (ValueError, TypeError):
            print(
                f"Error: invalid --since timestamp {since_text!r}; use ISO-8601 "
                "(for example 2026-12-19T00:00:00Z).",
                file=tee_err,
            )
            return finish_failure(EXIT_CONFIG)
        since_source = "cli"
    elif prev_state is not None and prev_state.get("last_run"):
        since = parse_iso_utc(prev_state["last_run"])
        since_source = "state"
    else:
        since = started - timedelta(hours=DEFAULT_WINDOW_HOURS)
        since_source = "default_24h"
    since_iso = iso_utc(since)
    since_iso_holder["iso"] = since_iso
    since_source_holder["source"] = since_source
    print(f"Nightly window since: {since_iso} (source: {since_source})", file=tee_out)

    # -- export source validation -------------------------------------------------
    adapter = None
    if has_from:
        assert from_source is not None
        try:
            adapter = get_adapter(from_source)
        except UnknownSourceError as exc:
            print(f"Error: {exc.args[0] if exc.args else exc}", file=tee_err)
            return finish_failure(EXIT_CONFIG)

    # -- dry run -----------------------------------------------------------------
    if dry_run:
        print(
            f"Secret redaction: {config.export_secret_redaction} "
            "(matching secrets in exported transcripts and transcript text sent to the LLM "
            "will be replaced with [REDACTED]; source files unchanged).",
            file=tee_out,
        )
        if has_from:
            try:
                rows = plan_export(
                    from_source, source_path, since=since, settle_seconds=0, now=started
                )
            except SourceError as exc:
                print(f"Error: {exc}", file=tee_err)
                return EXIT_INPUT
            print(f"Dry run: would export from {from_source} ({Path(source_path).resolve()}):", file=tee_out)
            exportable = 0
            for row in rows:
                if row["reason"]:
                    print(f"  skip {row['source_path']}: {row['reason']}", file=tee_out)
                else:
                    exportable += 1
                    print(
                        f"  export {row['source_path']} -> {row['output_name']}",
                        file=tee_out,
                    )
            if exportable == 0:
                print(
                    f"Nothing to distill: no transcript modified since {since_iso}",
                    file=tee_out,
                )
            return EXIT_OK
        try:
            candidates, candidate_rows, skipped_rows = select_transcripts(config.transcripts, since)
        except InputError as exc:
            print(f"Error: {exc}", file=tee_err)
            return EXIT_INPUT
        print(
            f"Dry run: {len(candidates)} candidate(s) from {config.transcripts.resolve()}",
            file=tee_out,
        )
        for row in candidate_rows:
            print(
                f"  candidate {row['name']} ({row['size']} bytes, mtime {row['mtime']}) "
                f"at {row['path']}",
                file=tee_out,
            )
        for row in skipped_rows:
            print(f"  skip {row['path']}: {row['reason']}", file=tee_out)
        if not candidates:
            print(
                f"Nothing to distill: no transcript modified since {since_iso}",
                file=tee_out,
            )
        return EXIT_OK

    # -- non-dry-run: transcripts mode -------------------------------------------
    if not has_from:
        try:
            candidates, candidate_rows, skipped_rows = select_transcripts(config.transcripts, since)
        except InputError as exc:
            print(f"Error: {exc}", file=tee_err)
            return finish_failure(EXIT_INPUT)
        counts_holder["candidates"] = len(candidates)
        if not candidates:
            print(
                f"Nothing to distill: no transcript modified since {since_iso}",
                file=tee_out,
            )
            return finish_success("nothing", records_dir=None)
        orch = Orchestrator(
            config,
            llm=llm,
            ledger=ledger,
            thread_runner=thread_runner,
            now_fn=now_func,
            out=tee_out,
            err=tee_err,
            preselected_files=candidates,
            pre_skipped=[
                {"name": Path(row["path"]).name, "reason": row["reason"]}
                for row in skipped_rows
            ],
        )
        try:
            code = orch.run()
        except Exception as exc:  # keep state/log consistent on unexpected failures
            print(f"Error: {type(exc).__name__}: {exc}", file=tee_err)
            code = EXIT_FAILURE
        records = orch.records
        payload_candidates = [
            {"path": row["path"], "size": int(row["size"]), "mtime": row["mtime"]}
            for row in candidate_rows
        ]
        if code == EXIT_OK:
            result = "run_ok"
        elif code == EXIT_BUDGET:
            result = "over_budget"
        else:
            result = "run_failed"
        if records is not None:
            _write_nightly_json(
                records,
                _nightly_payload(
                    started_iso=started_iso,
                    since_iso=since_iso,
                    since_source=since_source,
                    state_file=state_file,
                    candidates=payload_candidates,
                    skipped=skipped_rows,
                    export=None,
                    result=result,
                    run_exit_code=code,
                ),
            )
        records_dir = records.dir if records is not None else None
        if code == EXIT_OK:
            return finish_success("ok", records_dir=records_dir)
        return finish_failure(code, records_dir=records_dir)

    # -- non-dry-run: built-in export mode ---------------------------------------
    assert from_source is not None
    try:
        plan_rows = plan_export(
            from_source, source_path, since=since, settle_seconds=0, now=started
        )
    except SourceError as exc:
        print(f"Error: {exc}", file=tee_err)
        return finish_failure(EXIT_INPUT)
    exportable_rows = [row for row in plan_rows if not row["reason"]]
    counts_holder["candidates"] = len(exportable_rows)
    counts_holder["exported"] = 0
    export_info: dict[str, Any] | None = None
    if not exportable_rows:
        for row in plan_rows:
            print(f"skipped {row['source_path']}: {row['reason']}", file=tee_out)
        print(
            f"Nothing to distill: no transcript modified since {since_iso}",
            file=tee_out,
        )
        return finish_success("nothing", records_dir=None)

    # Pre-export estimate on projected rendered transcript sizes (in memory, no files).
    secret_redaction_enabled = config.export_secret_redaction == "enabled"
    try:
        projected_rows = project_export_sessions(
            source_name=from_source,
            source_path=source_path,
            since=since,
            settle_seconds=0,
            now=started,
            secret_redaction=secret_redaction_enabled,
        )
    except UnknownSourceError as exc:
        print(f"Error: {exc.args[0] if exc.args else exc}", file=tee_err)
        return finish_failure(EXIT_CONFIG)
    except SourceError as exc:
        print(f"Error: {exc}", file=tee_err)
        return finish_failure(EXIT_INPUT)
    projected_sizes = [(row["output_name"], row["size"]) for row in projected_rows]
    pre_estimate = estimate_files(projected_sizes, config, started, basis="projected_export")
    print(
        "Pre-export budget check (projected exported transcript sizes, rendered in memory "
        "with the export adapter/renderer; nothing written yet):",
        file=tee_out,
    )
    print_estimate(pre_estimate, tee_out)
    if not pre_estimate["within_budget"]:
        over = float(pre_estimate["cost_usd"]["total"]) - float(config.budget_usd)
        print(
            f"Error: estimated cost ${pre_estimate['cost_usd']['total']:.4f} exceeds budget "
            f"${config.budget_usd:.2f} by ${over:.4f}; stopping before export and dream.",
            file=tee_err,
        )
        return finish_failure(EXIT_BUDGET)

    records = RunRecords(config.records_dir, started)
    exported_dir = records.dir / "transcripts_exported"
    manifest: dict[str, Any] | None = None
    try:
        manifest = export_sessions(
            source_name=from_source,
            source_path=source_path,
            out_dir=exported_dir,
            since=since,
            settle_seconds=0,
            now=started,
            secret_redaction=secret_redaction_enabled,
        )
    except UnknownSourceError as exc:
        print(f"Error: {exc.args[0] if exc.args else exc}", file=tee_err)
        return finish_failure(EXIT_CONFIG, records_dir=records.dir)
    except SourceError as exc:
        print(f"Error: {exc}", file=tee_err)
        return finish_failure(EXIT_INPUT, records_dir=records.dir)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: export failed: {type(exc).__name__}: {exc}", file=tee_err)
        export_info = {
            "source": from_source,
            "source_path": str(Path(source_path).expanduser().resolve()),
            "exported_dir": str(exported_dir.resolve()),
            "sessions": [],
            "skipped": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
        _write_nightly_json(
            records,
            _nightly_payload(
                started_iso=started_iso,
                since_iso=since_iso,
                since_source=since_source,
                state_file=state_file,
                candidates=[],
                skipped=[],
                export=export_info,
                result="run_failed",
                run_exit_code=EXIT_FAILURE,
            ),
        )
        return finish_failure(EXIT_FAILURE, records_dir=records.dir)

    export_info = {
        "source": manifest.get("source", from_source),
        "source_path": str(Path(source_path).expanduser().resolve()),
        "exported_dir": str(exported_dir.resolve()),
        "sessions": [item["output"] for item in manifest.get("exported", [])],
        "skipped": [
            {"path": item.get("source_path"), "reason": item.get("reason")}
            for item in manifest.get("skipped", [])
        ],
        "secret_redaction": manifest.get("secret_redaction", config.export_secret_redaction),
        "redacted_total": int(manifest.get("redacted_total", 0) or 0),
    }
    print(
        f"Export secret redaction ({export_info['secret_redaction']}): "
        f"{export_info['redacted_total']} occurrence(s) replaced with [REDACTED] in "
        f"{len(manifest.get('exported', []))} exported transcript(s).",
        file=tee_out,
    )
    exported_files: list[TranscriptFile] = []
    export_candidate_rows: list[dict[str, Any]] = []
    for item in manifest.get("exported", []):
        out_path = Path(item["output"])
        try:
            stat = out_path.stat()
        except OSError:
            continue
        exported_files.append(
            TranscriptFile(path=out_path.resolve(), name=out_path.name, size=stat.st_size)
        )
        export_candidate_rows.append(
            {
                "path": str(out_path.resolve()),
                "size": stat.st_size,
                "mtime": iso_utc(datetime.fromtimestamp(stat.st_mtime, tz=UTC)),
            }
        )

    counts_holder["exported"] = len(exported_files)
    counts_holder["candidates"] = len(exported_files)
    if not exported_files:
        print(
            f"Nothing to distill: no transcript modified since {since_iso}",
            file=tee_out,
        )
        _write_nightly_json(
            records,
            _nightly_payload(
                started_iso=started_iso,
                since_iso=since_iso,
                since_source=since_source,
                state_file=state_file,
                candidates=[],
                skipped=manifest.get("skipped", []),
                export=export_info,
                result="nothing",
                run_exit_code=0,
            ),
        )
        return finish_success("nothing", records_dir=records.dir)

    orch = Orchestrator(
        config,
        llm=llm,
        ledger=ledger,
        thread_runner=thread_runner,
        now_fn=now_func,
        out=tee_out,
        err=tee_err,
        records=records,
        preselected_files=exported_files,
        pre_skipped=[],
        transcripts_dir=exported_dir,
    )
    try:
        code = orch.run()
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {type(exc).__name__}: {exc}", file=tee_err)
        code = EXIT_FAILURE
    if code == EXIT_OK:
        result = "run_ok"
    elif code == EXIT_BUDGET:
        result = "over_budget"
    else:
        result = "run_failed"
    _write_nightly_json(
        records,
        _nightly_payload(
            started_iso=started_iso,
            since_iso=since_iso,
            since_source=since_source,
            state_file=state_file,
            candidates=export_candidate_rows,
            skipped=manifest.get("skipped", []),
            export=export_info,
            result=result,
            run_exit_code=code,
        ),
    )
    if code == EXIT_OK:
        return finish_success("ok", records_dir=records.dir)
    return finish_failure(code, records_dir=records.dir)
