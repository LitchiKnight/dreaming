"""``export`` subcommand: discover -> parse -> render -> write/keep -> manifest."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from ..fsutil import (
    atomic_write_json,
    atomic_write_text,
    ensure_private_dir,
    iso_utc,
    parse_iso_utc,
)
from ..redaction import redact_text
from . import get_adapter
from .base import Candidate, SourceError, UnknownSourceError
from .render import render_session, safe_output_filename

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INPUT = 3


def parse_since_text(text: str | None) -> datetime | None:
    if text is None:
        return None
    return parse_iso_utc(text)


def plan_export(
    source_name: str,
    source_path: Path | str,
    *,
    since: datetime | None = None,
    settle_seconds: int = 0,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Discover candidates and pre-compute output names (no files written).

    Each returned row is ``{"candidate": Candidate, "source_path": str,
    "session_id": str|None, "output_name": str|None, "reason": str|None}``.
    """
    adapter = get_adapter(source_name)
    now = now or datetime.now(UTC)
    candidates: list[Candidate] = adapter.discover(
        Path(source_path).expanduser(), since=since, settle_seconds=settle_seconds, now=now
    )
    taken: set[str] = set()
    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        source_str = str(Path(candidate.source_path).resolve())
        if candidate.skip_reason:
            rows.append(
                {
                    "candidate": candidate,
                    "source_path": source_str,
                    "session_id": candidate.session_id_hint,
                    "output_name": None,
                    "reason": candidate.skip_reason,
                }
            )
            continue
        session_hint = candidate.session_id_hint or Path(candidate.source_path).stem
        output_name = safe_output_filename(session_hint, taken)
        rows.append(
            {
                "candidate": candidate,
                "source_path": source_str,
                "session_id": session_hint,
                "output_name": output_name,
                "reason": None,
            }
        )
    return rows


def project_export_sessions(
    *,
    source_name: str,
    source_path: Path | str,
    since: datetime | None = None,
    settle_seconds: int = 0,
    now: datetime | None = None,
    secret_redaction: bool = True,
) -> list[dict[str, Any]]:
    """Render the sessions an export would write entirely in memory (no files).

    Uses the same adapter ``discover``/``parse``, ``render_session`` and (when
    ``secret_redaction`` is enabled) secret-redaction logic as :func:`export_sessions`,
    so the returned ``size`` (UTF-8 bytes of the rendered canonical transcript) is
    exactly what the export would write for each session. Returns a list of
    ``{"source_path", "output_name", "session_id", "size", "events", "redactions"}``
    dicts for exportable sessions (parse skips and skip reasons are omitted, matching
    what ``export_sessions`` would actually write).
    """
    adapter = get_adapter(source_name)
    now = now or datetime.now(UTC)
    source_arg = Path(source_path).expanduser()
    candidates: list[Candidate] = adapter.discover(
        source_arg, since=since, settle_seconds=settle_seconds, now=now
    )
    taken: set[str] = set()
    projected: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.skip_reason:
            continue
        result = adapter.parse(candidate)
        if result.session is None:
            continue
        session = result.session
        output_name = safe_output_filename(session.session_id, taken)
        rendered = render_session(session)
        redactions = 0
        if secret_redaction:
            rendered, redactions = redact_text(rendered)
        projected.append(
            {
                "source_path": str(Path(candidate.source_path).resolve()),
                "output_name": output_name,
                "session_id": session.session_id,
                "size": len(rendered.encode("utf-8")),
                "events": sum(len(t.events) for t in session.threads),
                "redactions": redactions,
            }
        )
    return projected


def export_sessions(
    *,
    source_name: str,
    source_path: Path | str,
    out_dir: Path | str,
    since: datetime | None = None,
    settle_seconds: int = 0,
    now: datetime | None = None,
    secret_redaction: bool = True,
) -> dict[str, Any]:
    """Export sessions into ``out_dir`` and write ``export_manifest.json``.

    Returns the manifest dict. Unchanged output files are not rewritten (mtime kept).
    """
    adapter = get_adapter(source_name)
    now = now or datetime.now(UTC)
    source_arg = Path(source_path).expanduser()
    # Validate/discover the source before creating the output directory.
    candidates: list[Candidate] = adapter.discover(
        source_arg, since=since, settle_seconds=settle_seconds, now=now
    )
    out = Path(out_dir).expanduser().resolve()
    ensure_private_dir(out, 0o700)

    taken: set[str] = set()
    exported: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []
    for candidate in candidates:
        source_str = str(Path(candidate.source_path).resolve())
        if candidate.skip_reason:
            skipped.append({"source_path": source_str, "reason": candidate.skip_reason})
            continue
        result = adapter.parse(candidate)
        warnings.extend(result.warnings)
        if result.session is None:
            skipped.append(
                {"source_path": source_str, "reason": result.skip_reason or "no-events"}
            )
            continue
        session = result.session
        output_name = safe_output_filename(session.session_id, taken)
        rendered = render_session(session)
        redactions = 0
        if secret_redaction:
            rendered, redactions = redact_text(rendered)
        target = out / output_name
        if target.exists():
            try:
                existing = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing = None
            if existing == rendered:
                status = "unchanged"
            else:
                atomic_write_text(target, rendered, mode=0o600)
                status = "written"
        else:
            atomic_write_text(target, rendered, mode=0o600)
            status = "written"
        last_activity = (
            iso_utc(candidate.last_activity)
            if candidate.last_activity is not None
            else (session.last_activity or session.created_at)
        )
        exported.append(
            {
                "source_path": source_str,
                "output": str(target),
                "session_id": session.session_id,
                "events": sum(len(t.events) for t in session.threads),
                "created": session.created_at,
                "last_activity": last_activity,
                "status": status,
                "redactions": redactions,
            }
        )

    totals = {
        "written": sum(1 for item in exported if item["status"] == "written"),
        "unchanged": sum(1 for item in exported if item["status"] == "unchanged"),
        "skipped": len(skipped),
        "warnings": len(warnings),
    }
    manifest = {
        "schema": "dreaming.export_manifest/v1",
        "source": adapter.SOURCE if hasattr(adapter, "SOURCE") else source_name,
        "source_path": str(source_arg.resolve()),
        "since": iso_utc(since) if since is not None else None,
        "settle_seconds": int(settle_seconds),
        "secret_redaction": "enabled" if secret_redaction else "disabled",
        "redacted_total": sum(int(item.get("redactions", 0)) for item in exported),
        "exported": exported,
        "skipped": skipped,
        "warnings": warnings,
        "totals": totals,
    }
    atomic_write_json(out / "export_manifest.json", manifest, mode=0o600)
    return manifest


def run_export(
    *,
    source_name: str,
    source_path: str,
    out_dir: str,
    since_text: str | None = None,
    settle_seconds: int = 0,
    secret_redaction: bool = True,
    out: TextIO | None = None,
    err: TextIO | None = None,
    now_fn=None,
) -> int:
    """CLI ``export`` subcommand handler (offline, no API key)."""
    out = out or sys.stdout
    err = err or sys.stderr
    if not source_name:
        print("Error: --from is required.", file=err)
        return EXIT_CONFIG
    if not source_path:
        print("Error: --source is required.", file=err)
        return EXIT_CONFIG
    if not out_dir:
        print("Error: --out is required.", file=err)
        return EXIT_CONFIG
    if not isinstance(settle_seconds, int) or settle_seconds < 0:
        print("Error: --settle-seconds must be an integer >= 0.", file=err)
        return EXIT_CONFIG
    try:
        since = parse_since_text(since_text)
    except (ValueError, TypeError):
        print(f"Error: invalid --since timestamp {since_text!r}; use ISO-8601 (e.g. 2026-12-19T00:00:00Z).", file=err)
        return EXIT_CONFIG
    try:
        get_adapter(source_name)
    except UnknownSourceError as exc:
        print(f"Error: {exc.args[0] if exc.args else exc}", file=err)
        return EXIT_CONFIG
    now = now_fn() if now_fn is not None else datetime.now(UTC)
    try:
        manifest = export_sessions(
            source_name=source_name,
            source_path=source_path,
            out_dir=out_dir,
            since=since,
            settle_seconds=settle_seconds,
            now=now,
            secret_redaction=secret_redaction,
        )
    except UnknownSourceError as exc:
        print(f"Error: {exc.args[0] if exc.args else exc}", file=err)
        return EXIT_CONFIG
    except SourceError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_INPUT
    except OSError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_FAILURE

    out_path = Path(out_dir).expanduser().resolve()
    exported = manifest["exported"]
    skipped = manifest["skipped"]
    warnings = manifest["warnings"]
    for item in exported:
        print(
            f"{item['status']:<9} {item['output']} <- {item['source_path']} "
            f"({item['events']} events)",
            file=out,
        )
    for item in skipped:
        print(f"skipped   {item['source_path']}: {item['reason']}", file=out)
    for warning in warnings:
        print(f"warning   {warning}", file=out)
    totals = manifest["totals"]
    redacted_total = int(manifest.get("redacted_total", 0) or 0)
    if exported:
        print(
            f"Exported {len(exported)} session(s) to {out_path}: "
            f"written={totals['written']} unchanged={totals['unchanged']} "
            f"skipped={totals['skipped']} warnings={totals['warnings']} "
            f"redacted={redacted_total}.",
            file=out,
        )
    else:
        print(
            f"No sessions exported to {out_path} (skipped={totals['skipped']} "
            f"warnings={totals['warnings']} redacted={redacted_total}).",
            file=out,
        )
    print(
        f"Secret redaction ({manifest.get('secret_redaction', 'disabled')}): "
        f"{redacted_total} occurrence(s) replaced with [REDACTED].",
        file=out,
    )
    return EXIT_OK
