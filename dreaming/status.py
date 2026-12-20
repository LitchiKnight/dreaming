"""Offline, read-only monitoring summary for dreaming runs (`status`).

Aggregates ``records/<UTC timestamp>/report.json`` (+ ``nightly.json``), the
append-only nightly history JSONL, the nightly state file, the memory directory and
the memory version store into one stable payload (``dreaming.status/v1``) plus a
human-readable table and the HTML dashboard data model.

Nothing in this module calls an LLM, raises a network request or writes to the
records / memory / state / history / version stores.  Only ``status --html`` (and
the automatic refresh at the end of a non-dry-run ``nightly``) writes the dashboard
file named by ``--dashboard-html``.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, TextIO

from .config import Config, redact_secret
from .filedb import INDEX_ENTRY_RE, MemoryStore
from .fsutil import iso_utc, parse_iso_utc
from .orchestrator import EXIT_CONFIG, EXIT_OK
from .report import format_seconds, format_usd

STATUS_SCHEMA = "dreaming.status/v1"
HISTORY_SCHEMA = "dreaming.nightly_history/v1"
STATE_SCHEMA = "dreaming.nightly_state/v1"
CONTEXT_STATE_SCHEMA = "dreaming.context_refresh/v1"

DEFAULT_LAST = 10
MIN_LAST = 1
MAX_LAST = 1000
KINDS = ("all", "nightly", "run")

ALERT_WINDOW_DAYS = 7
SUMMARY_WINDOW_DAYS = 30
DASHBOARD_WINDOW_DAYS = 30
DASHBOARD_MAX_ROWS = 50

FAILURE_REASON_MAX = 200
DETAIL_TEXT_MAX = 500
DETAIL_ITEMS_MAX = 20

_STATE_FIELDS = (
    "last_run",
    "last_status",
    "last_finished_at",
    "last_attempt_at",
    "last_exit_code",
    "last_records_dir",
)
_RECORD_TS_RE = re.compile(r"^(\d{8}T\d{6}Z)")


# ---------------------------------------------------------------------------
# Small safe coercion / formatting helpers
# ---------------------------------------------------------------------------


def safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else default
    if isinstance(value, str):
        try:
            f = float(value.strip())
        except ValueError:
            return default
        return f if f == f and f not in (float("inf"), float("-inf")) else default
    return default


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _clean_text(value: Any, *, limit: int, secret: str | None = None) -> str:
    text = "" if value is None else str(value)
    if secret:
        text = redact_secret(text, secret)
    return _truncate(text, limit)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso_utc(value)
    except (ValueError, TypeError):
        return None


def _ts_from_dir(name: str) -> str | None:
    match = _RECORD_TS_RE.match(name)
    if not match:
        return None
    try:
        dt = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return iso_utc(dt)


def _norm_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(Path(value).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return os.path.normpath(value)


def _norm_ts(value: Any) -> str | None:
    dt = _parse_ts(value)
    return iso_utc(dt) if dt is not None else None


def _issue(source: str, path: Any, reason: str) -> str:
    return _truncate(f"{source}: {path}: {reason}", DETAIL_TEXT_MAX)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count_index_entries(directory: Path) -> int:
    index = Path(directory) / "_index.md"
    try:
        text = index.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if INDEX_ENTRY_RE.match(line))


# ---------------------------------------------------------------------------
# Read-only data sources
# ---------------------------------------------------------------------------


def load_state_readonly(path: Path | str) -> tuple[dict[str, Any], list[str]]:
    """Load the nightly state file without creating or modifying anything."""
    empty = {key: None for key in _STATE_FIELDS}
    target = Path(path)
    issues: list[str] = []
    if not target.exists():
        return empty, issues
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        return empty, [_issue("state", target, f"unreadable: {exc}")]
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return empty, [_issue("state", target, f"invalid JSON: {exc}")]
    if not isinstance(obj, dict):
        return empty, [_issue("state", target, "not a JSON object")]
    schema = obj.get("schema")
    if schema is not None and schema != STATE_SCHEMA:
        return empty, [_issue("state", target, f"unexpected schema {schema!r}")]
    out: dict[str, Any] = {}
    for key in _STATE_FIELDS:
        value = obj.get(key)
        if key == "last_exit_code":
            out[key] = safe_int(value, 0) if value is not None else None
        elif key == "last_status":
            out[key] = value if value in ("ok", "nothing", "failed") else None
        elif key in ("last_run", "last_finished_at", "last_attempt_at"):
            if isinstance(value, str) and _parse_ts(value) is not None:
                out[key] = value
            else:
                if value is not None:
                    issues.append(_issue("state", target, f"invalid {key} timestamp"))
                out[key] = None
        else:
            out[key] = value if isinstance(value, str) and value else None
    return out, issues


def load_context_state_readonly(path: Path | str) -> tuple[dict[str, Any], list[str]]:
    """Read the context refresh state file (read-only); missing = not recorded.

    Corrupt/unexpected files are skipped and reported in ``issues``. The returned dict
    always has the same keys (with ``recorded: False`` and ``null`` values when missing).
    """
    target = Path(path)
    empty: dict[str, Any] = {
        "recorded": False,
        "path": str(target),
        "status": None,
        "updated_at": None,
        "exit_code": None,
        "output_path": None,
        "entries_shown": None,
        "entries_total": None,
        "context_max_entries": None,
        "context_ranking": None,
        "error": None,
    }
    issues: list[str] = []
    if not target.exists():
        return empty, issues
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        return empty, [_issue("context_refresh", target, f"unreadable: {exc}")]
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return empty, [_issue("context_refresh", target, f"invalid JSON: {exc}")]
    if not isinstance(obj, dict):
        return empty, [_issue("context_refresh", target, "not a JSON object")]
    schema = obj.get("schema")
    if schema != CONTEXT_STATE_SCHEMA:
        return empty, [_issue("context_refresh", target, f"unexpected schema {schema!r}")]
    status = obj.get("status")
    if status not in ("ok", "failed"):
        return empty, [_issue("context_refresh", target, f"invalid status {status!r}")]
    out = dict(empty)
    out["recorded"] = True
    out["path"] = str(target)
    out["status"] = status
    updated_raw = obj.get("updated_at")
    if isinstance(updated_raw, str) and _parse_ts(updated_raw) is not None:
        out["updated_at"] = updated_raw
    else:
        issues.append(_issue("context_refresh", target, "invalid updated_at timestamp"))
    exit_raw = obj.get("exit_code")
    out["exit_code"] = safe_int(exit_raw, 0) if exit_raw is not None else None
    output_path = obj.get("output_path")
    out["output_path"] = output_path if isinstance(output_path, str) and output_path else None
    for key in ("entries_shown", "entries_total", "context_max_entries"):
        value = obj.get(key)
        out[key] = safe_int(value, 0) if value is not None else None
    ranking = obj.get("context_ranking")
    out["context_ranking"] = ranking if isinstance(ranking, str) and ranking else None
    error = obj.get("error")
    out["error"] = error if isinstance(error, str) else None
    return out, issues


def read_memory(config: Config) -> dict[str, Any]:
    """Memory overview (file count, _index.md entries, consistency), read-only."""
    root = Path(config.memory_dir)
    files = 0
    index_entries = 0
    consistent = False
    try:
        store = MemoryStore(root)
        files = len(store.iter_memory_files())
        consistency = store.index_consistency()
        index_present = bool(consistency.get("index_present"))
        index_entries = safe_int(consistency.get("index_entries_actual"), 0) if index_present else 0
        consistent = bool(
            index_present
            and not consistency.get("missing_from_index")
            and not consistency.get("dangling_index_entries")
            and consistency.get("memory_files") == consistency.get("index_entries_actual")
        )
    except Exception:  # noqa: BLE001 - status must never crash on filesystem surprises
        pass
    return {
        "dir": str(root),
        "files": files,
        "index_entries": index_entries,
        "index_consistent": consistent,
    }


def read_versions_readonly(config: Config) -> tuple[dict[str, Any], list[str]]:
    """Version store overview without touching the lock file or pruning anything."""
    root = Path(config.versions_dir)
    versions_file = root / "versions.jsonl"
    empty = {"total": 0, "latest_id": None}
    issues: list[str] = []
    if not versions_file.exists():
        return empty, issues
    try:
        text = versions_file.read_text(encoding="utf-8")
    except OSError as exc:
        return empty, [_issue("versions", versions_file, f"unreadable: {exc}")]
    total = 0
    latest_id: str | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError) as exc:
            issues.append(_issue("versions", versions_file, f"line {lineno} invalid JSON: {exc}"))
            continue
        if not isinstance(obj, dict):
            issues.append(_issue("versions", versions_file, f"line {lineno} is not a JSON object"))
            continue
        total += 1
        rid = obj.get("id")
        if isinstance(rid, str) and rid:
            latest_id = rid
    return {"total": total, "latest_id": latest_id}, issues


def read_history(config: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """Read the append-only nightly history JSONL, skipping corrupt lines."""
    path = Path(config.nightly_history_file)
    issues: list[str] = []
    entries: list[dict[str, Any]] = []
    if not path.exists():
        return entries, issues
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return entries, [_issue("history", path, f"unreadable: {exc}")]
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError) as exc:
            issues.append(_issue("history", path, f"line {lineno} invalid JSON: {exc}"))
            continue
        if not isinstance(obj, dict):
            issues.append(_issue("history", path, f"line {lineno} is not a JSON object"))
            continue
        schema = obj.get("schema")
        if schema is not None and schema != HISTORY_SCHEMA:
            issues.append(_issue("history", path, f"line {lineno} unexpected schema {schema!r}"))
            continue
        if obj.get("status") not in ("ok", "nothing", "failed"):
            issues.append(_issue("history", path, f"line {lineno} invalid status"))
            continue
        ts = obj.get("ts") or obj.get("finished_at")
        if _parse_ts(ts) is None:
            issues.append(_issue("history", path, f"line {lineno} missing/invalid timestamp"))
            continue
        entries.append(obj)
    return entries, issues


def _row_from_history(entry: dict[str, Any], config: Config) -> dict[str, Any]:
    status = {"ok": "success", "nothing": "nothing", "failed": "failed"}[entry["status"]]
    ts = entry.get("ts") or entry.get("finished_at")
    finished = entry.get("finished_at") if isinstance(entry.get("finished_at"), str) else None
    exit_code = safe_int(entry.get("exit_code"), 0)
    failure_summary = None
    if status == "failed":
        raw_reason = entry.get("reason")
        failure_summary = (
            _clean_text(raw_reason, limit=FAILURE_REASON_MAX, secret=config.api_key)
            if raw_reason
            else ""
        )
        if not failure_summary:
            failure_summary = f"exit code {exit_code}"
    since = entry.get("since") if isinstance(entry.get("since"), str) else None
    since_source = entry.get("since_source")
    if since_source not in ("cli", "state", "default_24h"):
        since_source = None
    records_dir = entry.get("records_dir")
    if not isinstance(records_dir, str) or not records_dir:
        records_dir = None
    return {
        "ts": ts,
        "kind": "nightly",
        "status": status,
        "exit_code": exit_code,
        "records_dir": records_dir,
        "started_at": ts if isinstance(ts, str) else None,
        "ended_at": finished,
        "duration_s": round(safe_float(entry.get("duration_s"), 0.0), 3),
        "window_since": since,
        "since_source": since_source,
        "candidates": safe_int(entry.get("candidates"), 0),
        "expected_inputs": 0,
        "processed": 0,
        "failures": 0,
        "tokens_total": 0,
        "cost_estimate_usd": 0.0,
        "cost_actual_usd": 0.0,
        "memory_files_before": 0,
        "memory_files_after": 0,
        "index_entries_before": 0,
        "index_entries_after": 0,
        "versions_captured": 0,
        "warnings_count": 0,
        "problems_count": 0,
        "failure_summary": failure_summary,
        "warnings": [],
        "problems": [],
        "source": "history",
    }


def _row_from_report(
    report: dict[str, Any],
    record_dir: Path,
    is_nightly: bool,
    nightly: dict[str, Any] | None,
    config: Config,
) -> dict[str, Any]:
    exit_code = safe_int(report.get("exit_code"), 0)
    raw_status = report.get("status")
    if raw_status == "success":
        status = "success" if exit_code == 0 else "failed"
    elif raw_status == "nothing":
        status = "nothing"
    elif raw_status in ("failed", "budget_exceeded"):
        status = "failed"
    else:
        status = "failed" if exit_code != 0 else "success"

    transcripts = _as_dict(report.get("transcripts"))
    recon = _as_dict(report.get("reconciliation"))
    engine = _as_dict(report.get("engine"))
    lead = _as_dict(report.get("lead"))
    lead_report = _as_dict(lead.get("report"))
    memory = _as_dict(report.get("memory"))
    usage = _as_dict(report.get("usage"))
    usage_total = _as_dict(usage.get("total"))
    estimate = _as_dict(report.get("estimate"))
    estimate_costs = _as_dict(estimate.get("cost_usd"))
    versions = _as_dict(report.get("versions"))
    nightly_obj = nightly or {}

    ts = None
    for candidate in (report.get("started_at"), nightly_obj.get("started_at")):
        if isinstance(candidate, str) and _parse_ts(candidate) is not None:
            ts = candidate
            break
    if ts is None:
        ts = _ts_from_dir(record_dir.name)
    if ts is None:
        try:
            ts = iso_utc(datetime.fromtimestamp(record_dir.stat().st_mtime, tz=UTC))
        except OSError:
            ts = None

    transcript_files = _as_list(transcripts.get("files"))
    transcript_count = safe_int(transcripts.get("count"), len(transcript_files))
    candidates = None
    if is_nightly and isinstance(nightly_obj.get("candidates"), list):
        candidates = len(nightly_obj["candidates"])
    if candidates is None:
        candidates = transcript_count

    expected_inputs = safe_int(recon.get("expected_inputs"), transcript_count)
    if "analyzed_count" in recon:
        processed = safe_int(recon.get("analyzed_count"), 0)
    else:
        processed = safe_int(lead_report.get("inputs_processed"), 0)

    if isinstance(recon.get("engine_failures"), list):
        failures = len(recon["engine_failures"])
        engine_failures = recon["engine_failures"]
    else:
        lead_failures = _as_list(lead_report.get("failures"))
        failures = len(lead_failures)
        engine_failures = []

    raw_warnings = (
        report["warnings"]
        if isinstance(report.get("warnings"), list)
        else _as_list(recon.get("warnings"))
    )
    raw_problems = _as_list(report.get("problems"))
    warnings = [
        _clean_text(item, limit=DETAIL_TEXT_MAX, secret=config.api_key)
        for item in raw_warnings[:DETAIL_ITEMS_MAX]
    ]
    problems = [
        _clean_text(item, limit=DETAIL_TEXT_MAX, secret=config.api_key)
        for item in raw_problems[:DETAIL_ITEMS_MAX]
    ]

    failure_summary: str | None = None
    if status == "failed":
        parts = [str(item) for item in raw_problems]
        if not parts:
            parts = [
                f"{item.get('input_file') or item.get('input') or 'analyzer'}: {item.get('reason')}"
                for item in engine_failures
                if isinstance(item, dict)
            ]
        if not parts and lead.get("error"):
            parts = [str(lead.get("error"))]
        if not parts and engine.get("error"):
            parts = [str(engine.get("error"))]
        if not parts:
            parts = [f"exit code {exit_code}"]
        failure_summary = _clean_text(
            "; ".join(parts), limit=FAILURE_REASON_MAX, secret=config.api_key
        ) or f"exit code {exit_code}"

    index_after_raw = memory.get("index_entries_actual")
    index_entries_after = (
        safe_int(index_after_raw, 0)
        if index_after_raw is not None
        else _count_index_entries(record_dir / "memory_after")
    )
    index_before_raw = memory.get("index_entries_before")
    index_entries_before = (
        safe_int(index_before_raw, 0)
        if index_before_raw is not None
        else _count_index_entries(record_dir / "memory_before")
    )

    since = nightly_obj.get("since") if isinstance(nightly_obj.get("since"), str) else None
    since_source = nightly_obj.get("since_source")
    if since_source not in ("cli", "state", "default_24h"):
        since_source = None

    records_dir = report.get("records_dir")
    if not isinstance(records_dir, str) or not records_dir:
        records_dir = str(record_dir)

    started_at = report.get("started_at") if isinstance(report.get("started_at"), str) else None
    ended_at = report.get("ended_at") if isinstance(report.get("ended_at"), str) else None

    return {
        "ts": ts,
        "kind": "nightly" if is_nightly else "run",
        "status": status,
        "exit_code": exit_code,
        "records_dir": records_dir,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_s": round(safe_float(report.get("duration_s"), 0.0), 3),
        "window_since": since,
        "since_source": since_source,
        "candidates": candidates,
        "expected_inputs": expected_inputs,
        "processed": processed,
        "failures": failures,
        "tokens_total": safe_int(usage_total.get("prompt_tokens"), 0)
        + safe_int(usage_total.get("completion_tokens"), 0),
        "cost_estimate_usd": round(safe_float(estimate_costs.get("total"), 0.0), 6),
        "cost_actual_usd": round(safe_float(usage_total.get("estimated_cost_usd"), 0.0), 6),
        "memory_files_before": safe_int(memory.get("files_before"), 0),
        "memory_files_after": safe_int(memory.get("files_after"), 0),
        "index_entries_before": index_entries_before,
        "index_entries_after": index_entries_after,
        "versions_captured": safe_int(versions.get("captured"), 0),
        "warnings_count": len(raw_warnings),
        "problems_count": len(raw_problems),
        "failure_summary": failure_summary,
        "warnings": warnings,
        "problems": problems,
        "source": "records",
    }


def scan_records(config: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """Scan ``records_dir/*/report.json``; corrupt entries are skipped and noted."""
    root = Path(config.records_dir)
    rows: list[dict[str, Any]] = []
    issues: list[str] = []
    if not root.exists():
        return rows, issues
    if not root.is_dir():
        return rows, [_issue("records", root, "not a directory")]
    try:
        children = sorted(
            (p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True
        )
    except OSError as exc:
        return rows, [_issue("records", root, f"unreadable: {exc}")]
    for child in children:
        report_path = child / "report.json"
        if not report_path.is_file():
            continue
        try:
            raw = report_path.read_text(encoding="utf-8")
        except OSError as exc:
            issues.append(_issue("report", report_path, f"unreadable: {exc}"))
            continue
        try:
            report = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            issues.append(_issue("report", report_path, f"invalid JSON: {exc}"))
            continue
        if not isinstance(report, dict):
            issues.append(_issue("report", report_path, "not a JSON object"))
            continue
        if "status" not in report and "exit_code" not in report:
            issues.append(_issue("report", report_path, "missing status/exit_code; skipped"))
            continue
        nightly_path = child / "nightly.json"
        is_nightly = nightly_path.is_file()
        nightly_obj: dict[str, Any] | None = None
        if is_nightly:
            try:
                parsed = json.loads(nightly_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                issues.append(_issue("nightly.json", nightly_path, f"unreadable/invalid: {exc}"))
            else:
                if isinstance(parsed, dict):
                    nightly_obj = parsed
                else:
                    issues.append(_issue("nightly.json", nightly_path, "not a JSON object"))
        rows.append(_row_from_report(report, child, is_nightly, nightly_obj, config))
    return rows, issues


def merge_runs(
    record_rows: list[dict[str, Any]],
    history_entries: list[dict[str, Any]],
    config: Config,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Merge records and nightly history, deduplicating the same night.

    Records are authoritative.  History only supplements ``nothing`` / ``failed``
    nights that have no matching record (same records_dir or same start timestamp).
    """
    rows = list(record_rows)
    issues: list[str] = []
    seen_dirs = {_norm_path(row.get("records_dir")) for row in rows if row.get("records_dir")}
    seen_nightly_ts = {
        _norm_ts(row.get("ts")) for row in rows if row.get("kind") == "nightly" and row.get("ts")
    }
    seen_history: set[tuple[Any, Any, Any]] = set()
    for entry in history_entries:
        if entry.get("status") not in ("nothing", "failed"):
            continue
        entry_dir = _norm_path(entry.get("records_dir"))
        if entry_dir and entry_dir in seen_dirs:
            continue
        entry_ts = _norm_ts(entry.get("ts") or entry.get("finished_at"))
        if entry_ts and entry_ts in seen_nightly_ts:
            continue
        key = (entry_ts, entry.get("status"), entry_dir)
        if key in seen_history:
            continue
        seen_history.add(key)
        row = _row_from_history(entry, config)
        rows.append(row)
        if entry_dir:
            seen_dirs.add(entry_dir)
        if entry_ts:
            seen_nightly_ts.add(entry_ts)

    def sort_key(row: dict[str, Any]):
        dt = _parse_ts(row.get("ts"))
        return (dt or datetime.min.replace(tzinfo=UTC), str(row.get("ts") or ""))

    rows.sort(key=sort_key, reverse=True)
    return rows, issues


# ---------------------------------------------------------------------------
# Summary and alerts
# ---------------------------------------------------------------------------


def _summarize(runs: list[dict[str, Any]], *, now: datetime | None = None, days: int | None = None) -> dict[str, Any]:
    if days is not None and now is not None:
        cutoff = now - timedelta(days=days)
        selected = []
        for row in runs:
            dt = _parse_ts(row.get("ts"))
            if dt is not None and dt >= cutoff:
                selected.append(row)
    else:
        selected = list(runs)
    last_success_at = None
    for row in selected:
        if row.get("status") == "success" and _parse_ts(row.get("ts")) is not None:
            last_success_at = row.get("ts")
            break
    return {
        "runs_total": len(selected),
        "ok": sum(1 for row in selected if row.get("status") == "success"),
        "failed": sum(1 for row in selected if row.get("status") == "failed"),
        "nothing": sum(1 for row in selected if row.get("status") == "nothing"),
        "processed_total": sum(safe_int(row.get("processed"), 0) for row in selected),
        "failures_total": sum(safe_int(row.get("failures"), 0) for row in selected),
        "tokens_total": sum(safe_int(row.get("tokens_total"), 0) for row in selected),
        "cost_estimate_usd": round(
            sum(safe_float(row.get("cost_estimate_usd"), 0.0) for row in selected), 6
        ),
        "cost_actual_usd": round(
            sum(safe_float(row.get("cost_actual_usd"), 0.0) for row in selected), 6
        ),
        "last_success_at": last_success_at,
    }


def _build_alerts(
    runs: list[dict[str, Any]],
    state: dict[str, Any],
    now: datetime,
    context_refresh: dict[str, Any] | None = None,
) -> dict[str, Any]:
    nightly_rows = [row for row in runs if row.get("kind") == "nightly"]
    if nightly_rows:
        latest_nightly = nightly_rows[0]
        latest_status = {
            "success": "ok",
            "nothing": "nothing",
            "failed": "failed",
        }.get(str(latest_nightly.get("status")), "unknown")
    elif state.get("last_status") in ("ok", "nothing", "failed"):
        latest_status = str(state["last_status"])
    else:
        latest_status = "unknown"
    latest_failed = latest_status == "failed"

    cutoff = now - timedelta(days=ALERT_WINDOW_DAYS)
    recent_failures: list[dict[str, Any]] = []
    recent_warnings: list[dict[str, Any]] = []
    for row in runs:
        dt = _parse_ts(row.get("ts"))
        if dt is None or dt < cutoff:
            continue
        if row.get("status") == "failed":
            exit_code = safe_int(row.get("exit_code"), 0)
            reason = row.get("failure_summary") or f"exit code {exit_code}"
            recent_failures.append(
                {
                    "ts": row.get("ts"),
                    "exit_code": exit_code,
                    "records_dir": row.get("records_dir"),
                    "reason": _truncate(str(reason), FAILURE_REASON_MAX),
                }
            )
        warnings_count = safe_int(row.get("warnings_count"), 0)
        problems_count = safe_int(row.get("problems_count"), 0)
        if warnings_count > 0 or problems_count > 0:
            recent_warnings.append(
                {
                    "ts": row.get("ts"),
                    "warnings_count": warnings_count,
                    "problems_count": problems_count,
                    "records_dir": row.get("records_dir"),
                }
            )
    ctx = context_refresh or {}
    latest_context_failed = bool(
        ctx.get("recorded") is True and ctx.get("status") == "failed"
    )
    has_issue = bool(
        latest_failed or recent_failures or recent_warnings or latest_context_failed
    )
    return {
        "latest_status": latest_status,
        "latest_failed": latest_failed,
        "latest_context_failed": latest_context_failed,
        "recent_failures": recent_failures,
        "recent_warnings_or_problems": recent_warnings,
        "has_issue": has_issue,
    }


# ---------------------------------------------------------------------------
# Model / payload assembly
# ---------------------------------------------------------------------------


def build_status_model(
    config: Config, *, now: datetime | None = None
) -> dict[str, Any]:
    """Collect everything the status command and the dashboard need (read-only)."""
    if now is None:
        now_dt = datetime.now(UTC)
    elif now.tzinfo is None:
        now_dt = now.replace(tzinfo=UTC)
    else:
        now_dt = now.astimezone(UTC)

    state, state_issues = load_state_readonly(config.nightly_state_file)
    context_refresh, context_issues = load_context_state_readonly(config.context_state_file)
    if isinstance(context_refresh.get("error"), str) and context_refresh.get("error"):
        context_refresh["error"] = _clean_text(
            context_refresh["error"], limit=DETAIL_TEXT_MAX, secret=config.api_key
        )
    memory = read_memory(config)
    versions, version_issues = read_versions_readonly(config)
    record_rows, record_issues = scan_records(config)
    history_entries, history_issues = read_history(config)
    runs, merge_issues = merge_runs(record_rows, history_entries, config)
    issues = (
        state_issues
        + context_issues
        + record_issues
        + history_issues
        + version_issues
        + merge_issues
    )

    summary = _summarize(runs)
    summary["last_7d"] = _summarize(runs, now=now_dt, days=ALERT_WINDOW_DAYS)
    summary["last_30d"] = _summarize(runs, now=now_dt, days=SUMMARY_WINDOW_DAYS)
    alerts = _build_alerts(runs, state, now_dt, context_refresh)
    return {
        "schema": STATUS_SCHEMA,
        "generated_at": iso_utc(now_dt),
        "nightly_state": state,
        "context_refresh": context_refresh,
        "memory": memory,
        "versions": versions,
        "summary": summary,
        "runs_all": runs,
        "alerts": alerts,
        "issues": issues,
    }


def status_payload(
    model: dict[str, Any], *, last: int = DEFAULT_LAST, kind: str = "all"
) -> dict[str, Any]:
    runs = model["runs_all"]
    if kind in ("nightly", "run"):
        runs = [row for row in runs if row.get("kind") == kind]
    runs = runs[:last]
    return {
        "schema": model["schema"],
        "generated_at": model["generated_at"],
        "nightly_state": model["nightly_state"],
        "context_refresh": model["context_refresh"],
        "memory": model["memory"],
        "versions": model["versions"],
        "summary": model["summary"],
        "runs": runs,
        "alerts": model["alerts"],
        "issues": model["issues"],
    }


# ---------------------------------------------------------------------------
# Human-readable output
# ---------------------------------------------------------------------------


def _format_runs_table(runs: list[dict[str, Any]]) -> list[str]:
    if not runs:
        return ["Runs: none."]
    headers = [
        "Time (UTC)",
        "Kind",
        "Status",
        "Exit",
        "Since (UTC)",
        "Cand/Exp/Proc/Fail",
        "Duration",
        "Tokens",
        "Est $",
        "Actual $",
        "Mem files",
        "Index",
        "Versions",
        "Warn/Prob",
        "Records",
    ]
    rows: list[list[str]] = []
    for row in runs:
        rows.append(
            [
                str(row.get("ts") or "—"),
                str(row.get("kind") or "—"),
                str(row.get("status") or "—"),
                str(row.get("exit_code")),
                str(row.get("window_since") or "—"),
                f"{row.get('candidates', 0)}/{row.get('expected_inputs', 0)}/"
                f"{row.get('processed', 0)}/{row.get('failures', 0)}",
                format_seconds(float(row.get("duration_s") or 0.0)),
                str(safe_int(row.get("tokens_total"), 0)),
                format_usd(safe_float(row.get("cost_estimate_usd"), 0.0)),
                format_usd(safe_float(row.get("cost_actual_usd"), 0.0)),
                f"{row.get('memory_files_before', 0)}→{row.get('memory_files_after', 0)}",
                f"{row.get('index_entries_before', 0)}→{row.get('index_entries_after', 0)}",
                str(row.get("versions_captured", 0)),
                f"{row.get('warnings_count', 0)}/{row.get('problems_count', 0)}",
                str(row.get("records_dir") or "—"),
            ]
        )
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers) - 1)
    ]

    def fmt(values: list[str]) -> str:
        left = "  ".join(str(values[i]).ljust(widths[i]) for i in range(len(widths)))
        return f"{left}  {values[-1]}"

    lines = [fmt(headers), fmt(["-" * w for w in widths] + ["-" * len(headers[-1])])]
    lines.extend(fmt(row) for row in rows)
    return lines


def _fmt_summary_line(label: str, summary: dict[str, Any]) -> str:
    return (
        f"Summary ({label}, UTC): runs={summary.get('runs_total', 0)} "
        f"ok={summary.get('ok', 0)} failed={summary.get('failed', 0)} "
        f"nothing={summary.get('nothing', 0)} processed={summary.get('processed_total', 0)} "
        f"failures={summary.get('failures_total', 0)} tokens={summary.get('tokens_total', 0)} "
        f"est={format_usd(safe_float(summary.get('cost_estimate_usd'), 0.0))} "
        f"actual={format_usd(safe_float(summary.get('cost_actual_usd'), 0.0))} "
        f"last_success_at={summary.get('last_success_at') or '—'}"
    )


def _latest_report_path(runs: list[dict[str, Any]]) -> str | None:
    for row in runs:
        records_dir = row.get("records_dir")
        if not isinstance(records_dir, str) or not records_dir:
            continue
        candidate = Path(records_dir) / "report.md"
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def format_status_text(
    model: dict[str, Any],
    *,
    last: int = DEFAULT_LAST,
    kind: str = "all",
    dashboard_html: Path | str | None = None,
) -> str:
    state = model["nightly_state"]
    memory = model["memory"]
    versions = model["versions"]
    summary = model["summary"]
    alerts = model["alerts"]
    runs_all = model["runs_all"]

    lines: list[str] = []
    lines.append(f"Dreaming status — generated {model['generated_at']} (UTC)")
    lines.append(
        "Nightly state: "
        f"last_status={state.get('last_status') or '—'} "
        f"last_run={state.get('last_run') or '—'} "
        f"last_finished_at={state.get('last_finished_at') or '—'} "
        f"last_attempt_at={state.get('last_attempt_at') or '—'} "
        f"last_exit_code={state.get('last_exit_code') if state.get('last_exit_code') is not None else '—'} "
        f"last_records_dir={state.get('last_records_dir') or '—'}"
    )
    lines.append(
        f"Memory: dir={memory.get('dir')} files={memory.get('files', 0)} "
        f"index_entries={memory.get('index_entries', 0)} "
        f"index_consistent={'yes' if memory.get('index_consistent') else 'no'}"
    )
    lines.append(
        f"Versions: total={versions.get('total', 0)} "
        f"latest_id={versions.get('latest_id') or '—'}"
    )
    ctx = model.get("context_refresh") or {}
    if ctx.get("recorded"):
        ctx_line = (
            f"Context refresh: status={ctx.get('status') or '—'} "
            f"updated_at={ctx.get('updated_at') or '—'} "
            f"exit_code={ctx.get('exit_code') if ctx.get('exit_code') is not None else '—'} "
            f"entries={ctx.get('entries_shown') if ctx.get('entries_shown') is not None else '—'}/"
            f"{ctx.get('entries_total') if ctx.get('entries_total') is not None else '—'} "
            f"output={ctx.get('output_path') or '—'} "
            f"ranking={ctx.get('context_ranking') or '—'}"
        )
        if ctx.get("error"):
            ctx_line += f" error={ctx.get('error')}"
    else:
        ctx_line = f"Context refresh: not recorded ({ctx.get('path') or '—'})"
    lines.append(ctx_line)
    lines.append(_fmt_summary_line("last 7 days", summary.get("last_7d") or {}))
    lines.append(_fmt_summary_line("last 30 days", summary.get("last_30d") or {}))
    lines.append(_fmt_summary_line("all", summary))

    lines.append("")
    lines.append("Runs (newest first, UTC):")
    filtered = runs_all
    if kind in ("nightly", "run"):
        filtered = [row for row in filtered if row.get("kind") == kind]
    filtered = filtered[:last]
    lines.extend(_format_runs_table(filtered))

    lines.append("")
    lines.append("Anomalies:")
    latest_failed = bool(alerts.get("latest_failed"))
    if latest_failed:
        failed_row = next((row for row in runs_all if row.get("status") == "failed"), None)
        if failed_row is not None:
            lines.append(
                f"  Latest nightly FAILED: exit={failed_row.get('exit_code')} "
                f"reason={failed_row.get('failure_summary') or '—'} "
                f"records={failed_row.get('records_dir') or '—'}"
            )
        else:
            lines.append("  Latest nightly FAILED.")
    else:
        lines.append(f"  Latest nightly status: {alerts.get('latest_status')}")
    last_failure = next((row for row in runs_all if row.get("status") == "failed"), None)
    if alerts.get("latest_context_failed"):
        lines.append(
            f"  Latest context refresh FAILED: updated_at={ctx.get('updated_at') or '—'} "
            f"exit={ctx.get('exit_code') if ctx.get('exit_code') is not None else '—'} "
            f"error={ctx.get('error') or '—'} output={ctx.get('output_path') or '—'}"
        )
    if last_failure is not None:
        lines.append(
            f"  Last failure: {last_failure.get('ts')} exit={last_failure.get('exit_code')} "
            f"reason={last_failure.get('failure_summary') or '—'} "
            f"records={last_failure.get('records_dir') or '—'}"
        )
    else:
        lines.append("  Last failure: none")
    recent_failures = alerts.get("recent_failures") or []
    lines.append(f"  Recent failures (last 7 days, UTC): {len(recent_failures)}")
    for item in recent_failures:
        lines.append(
            f"    - {item.get('ts')} exit={item.get('exit_code')} "
            f"reason={item.get('reason') or '—'} records={item.get('records_dir') or '—'}"
        )
    recent_warn = alerts.get("recent_warnings_or_problems") or []
    lines.append(f"  Runs with warnings/problems (last 7 days, UTC): {len(recent_warn)}")
    for item in recent_warn:
        lines.append(
            f"    - {item.get('ts')} warnings={item.get('warnings_count', 0)} "
            f"problems={item.get('problems_count', 0)} "
            f"records={item.get('records_dir') or '—'}"
        )
    issues = model.get("issues") or []
    if issues:
        lines.append(f"  Data issues: {len(issues)}")
        for issue in issues:
            lines.append(f"    - {issue}")

    lines.append("")
    latest_report = _latest_report_path(runs_all)
    if latest_report:
        lines.append(f"Latest report.md: {latest_report}")
    if dashboard_html is not None:
        dashboard_path = Path(dashboard_html)
        try:
            exists = dashboard_path.is_file()
        except OSError:
            exists = False
        lines.append(
            f"Dashboard HTML: {dashboard_path} ({'exists' if exists else 'not generated yet'})"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command handler
# ---------------------------------------------------------------------------


def validate_last(last: Any) -> int:
    if last is None:
        return DEFAULT_LAST
    if isinstance(last, bool) or not isinstance(last, int):
        raise ValueError("--last must be an integer")
    if last < MIN_LAST or last > MAX_LAST:
        raise ValueError(f"--last must be between {MIN_LAST} and {MAX_LAST}")
    return last


def run_status(
    config: Config,
    *,
    last: Any = DEFAULT_LAST,
    kind: str = "all",
    as_json: bool = False,
    html: bool = False,
    now_fn: Callable[[], datetime] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """``status`` subcommand handler: offline, read-only (except ``--html``)."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        last_n = validate_last(last)
    except ValueError as exc:
        print(f"Error: {exc}.", file=err)
        return EXIT_CONFIG
    if kind not in KINDS:
        print(f"Error: --kind must be one of: {' | '.join(KINDS)}.", file=err)
        return EXIT_CONFIG

    now_dt = now_fn() if now_fn is not None else datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    else:
        now_dt = now_dt.astimezone(UTC)

    model = build_status_model(config, now=now_dt)
    payload = status_payload(model, last=last_n, kind=kind)

    if html:
        from .dashboard import write_dashboard

        try:
            write_dashboard(model, config.dashboard_html)
            html_written = True
            html_error = None
        except Exception as exc:  # noqa: BLE001 - dashboard failures never break status
            html_written = False
            html_error = _truncate(f"{type(exc).__name__}: {exc}", DETAIL_TEXT_MAX)
            print(
                f"Warning: could not write dashboard HTML {config.dashboard_html}: {exc}",
                file=err,
            )
        if as_json:
            payload["dashboard_html"] = str(config.dashboard_html)
            payload["dashboard_html_written"] = html_written
            if html_error is not None:
                payload["dashboard_error"] = html_error

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=out)
        return EXIT_OK

    text = format_status_text(
        model, last=last_n, kind=kind, dashboard_html=config.dashboard_html
    )
    if html and html_written:
        text += f"\nDashboard HTML written: {config.dashboard_html}"
    print(text, file=out)
    return EXIT_OK
