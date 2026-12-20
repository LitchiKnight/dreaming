"""Pre-run cost estimate and budget gate (FR-5, ``ready_to_run``).

Formulas (per file f, N files, T(f) = ceil(bytes(f) / 3)):
- analyzer input  = 2.5 * T(f) + 5,000;  analyzer output  = 0.5 * T(f) + 2,000
- S_mem = sum of analyzer output tokens
- organizer input = 1.5 * S_mem + 15,000; organizer output = 0.15 * S_mem + 4,000
- lead input      = 30,000 + 300 * N;     lead output      = 4,000

Input is priced at the cache-miss rate, output at the output rate, with the DeepSeek
list prices for the current UTC period (peak/off-peak). Estimates are approximate;
actual usage reported by the API is authoritative.
"""

from __future__ import annotations

import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from .config import Config
from .fsutil import iso_utc
from .pricing import model_prices, period_name

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INPUT = 3
EXIT_BUDGET = 4

# Formula constants (PRD §7 / changes list §8.1, adopted verbatim).
ANALYZER_IN_MULT = 2.5
ANALYZER_IN_BASE = 5000.0
ANALYZER_OUT_MULT = 0.5
ANALYZER_OUT_BASE = 2000.0
ORGANIZER_IN_MULT = 1.5
ORGANIZER_IN_BASE = 15000.0
ORGANIZER_OUT_MULT = 0.15
ORGANIZER_OUT_BASE = 4000.0
LEAD_IN_BASE = 30000.0
LEAD_IN_PER_FILE = 300.0
LEAD_OUT = 4000.0


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _num(value: float) -> int | float:
    rounded = round(float(value), 6)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def _file_item(item: Any) -> tuple[str, int]:
    if hasattr(item, "name") and hasattr(item, "size"):
        return str(item.name), int(item.size)
    if isinstance(item, dict):
        name = item.get("name") or Path(str(item.get("path", ""))).name
        return str(name), int(item.get("size", 0))
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return str(item[0]), int(item[1])
    path = Path(str(item))
    return path.name, path.stat().st_size


def estimate_files(
    files: Any,
    config: Config,
    now: datetime | None = None,
    *,
    basis: str = "transcripts",
) -> dict[str, Any]:
    """Compute the deterministic pre-run cost estimate for ``files`` at ``now``.

    ``basis`` is ``"transcripts"`` for plain transcript files, or
    ``"projected_export"`` when ``files`` are sizes of transcripts projected by the
    export adapter/renderer in memory (same formula, same pricing).
    """
    now = _as_utc(now) if now is not None else datetime.now(UTC)
    items = sorted((_file_item(item) for item in files), key=lambda entry: entry[0])
    file_count = len(items)
    total_bytes = sum(size for _name, size in items)
    total_tokens = 0

    analyzer_prices, _pl, analyzer_note = model_prices(config.analyzer_model, now)
    organizer_prices, _po, organizer_note = model_prices(config.organizer_model, now)
    lead_prices, _ple, lead_note = model_prices(config.lead_model, now)
    notes = sorted({note for note in (analyzer_note, organizer_note, lead_note) if note})

    analyzer_in_total = 0.0
    analyzer_out_total = 0.0
    analyzers_cost = 0.0
    per_file: list[tuple[str, float]] = []
    most_expensive_name = ""
    most_expensive_cost = 0.0
    for name, size in items:
        tokens = math.ceil(size / 3)
        total_tokens += tokens
        analyzer_in = ANALYZER_IN_MULT * tokens + ANALYZER_IN_BASE
        analyzer_out = ANALYZER_OUT_MULT * tokens + ANALYZER_OUT_BASE
        cost = (
            analyzer_in * analyzer_prices["input_miss"]
            + analyzer_out * analyzer_prices["output"]
        ) / 1_000_000.0
        analyzer_in_total += analyzer_in
        analyzer_out_total += analyzer_out
        analyzers_cost += cost
        per_file.append((name, cost))
        if not most_expensive_name or cost > most_expensive_cost:
            most_expensive_name = name
            most_expensive_cost = cost

    s_mem = analyzer_out_total
    organizer_in = ORGANIZER_IN_MULT * s_mem + ORGANIZER_IN_BASE
    organizer_out = ORGANIZER_OUT_MULT * s_mem + ORGANIZER_OUT_BASE
    organizer_cost = (
        organizer_in * organizer_prices["input_miss"]
        + organizer_out * organizer_prices["output"]
    ) / 1_000_000.0

    lead_in = LEAD_IN_BASE + LEAD_IN_PER_FILE * file_count
    lead_out = LEAD_OUT
    lead_cost = (
        lead_in * lead_prices["input_miss"] + lead_out * lead_prices["output"]
    ) / 1_000_000.0

    total_cost = analyzers_cost + organizer_cost + lead_cost
    within_budget = total_cost <= float(config.budget_usd)
    period_key = period_name(now)
    period_label = "off-peak" if period_key == "off_peak" else "peak"

    most_expensive: dict[str, Any]
    if most_expensive_name:
        most_expensive = {"name": most_expensive_name, "cost_usd": round(most_expensive_cost, 6)}
    else:
        most_expensive = {"name": None, "cost_usd": 0.0}

    return {
        "files": file_count,
        "total_bytes": total_bytes,
        "approx_tokens": total_tokens,
        "tokens": {
            "analyzer_in": _num(analyzer_in_total),
            "analyzer_out": _num(analyzer_out_total),
            "organizer_in": _num(organizer_in),
            "organizer_out": _num(organizer_out),
            "lead_in": _num(lead_in),
            "lead_out": _num(lead_out),
        },
        "cost_usd": {
            "analyzers": round(analyzers_cost, 6),
            "organizer": round(organizer_cost, 6),
            "lead": round(lead_cost, 6),
            "total": round(total_cost, 6),
        },
        "most_expensive_file": most_expensive,
        "pricing_period": period_label,
        "pricing_time": iso_utc(now),
        "models": {
            "lead": config.lead_model,
            "analyzer": config.analyzer_model,
            "organizer": config.organizer_model,
        },
        "budget_usd": float(config.budget_usd),
        "within_budget": bool(within_budget),
        "basis": basis,
        "notes": notes,
    }


def format_estimate_lines(est: dict[str, Any]) -> list[str]:
    n = int(est.get("files", 0))
    total_bytes = int(est.get("total_bytes", 0))
    approx = int(est.get("approx_tokens", 0))
    costs = est.get("cost_usd", {})
    models = est.get("models", {})
    period = est.get("pricing_period", "off-peak")
    budget = float(est.get("budget_usd", 0.0))
    total = float(costs.get("total", 0.0))
    kb = int(round(total_bytes / 1000.0))
    plural = "transcript" if n == 1 else "transcripts"
    lines = [f"{n} {plural}, {kb:,} KB in all (about {approx:,} tokens)."]
    if est.get("basis") == "projected_export":
        lines.append(
            "Estimate basis: projected exported transcripts (rendered in memory with the "
            "export adapter/renderer; no files written)."
        )
    lines.append(f"Estimated cost (DeepSeek list price, {period}): ${total:.2f} total")
    most = est.get("most_expensive_file") or {}
    most_suffix = ""
    if most.get("name"):
        most_suffix = (
            f" (most expensive file: {most['name']} ${float(most.get('cost_usd', 0.0)):.2f})"
        )
    lines.append(
        f"  analyzers ({models.get('analyzer', est.get('analyzer_model', 'deepseek-flash'))}): "
        f"${float(costs.get('analyzers', 0.0)):.2f}{most_suffix}"
    )
    lines.append(
        f"  organizer ({models.get('organizer', est.get('organizer_model', 'deepseek-flash'))}): "
        f"${float(costs.get('organizer', 0.0)):.2f}"
    )
    lines.append(
        f"  lead ({models.get('lead', est.get('lead_model', 'deepseek-v4-pro'))}): "
        f"${float(costs.get('lead', 0.0)):.2f}"
    )
    if budget > 0 and total > budget:
        over = total - budget
        lines.append(
            "Estimate is approximate (computed from transcript sizes at cache-miss input "
            "prices); actual usage may differ."
        )
        lines.append(f"Budget: ${budget:.2f} — EXCEEDS budget by ${over:.2f}.")
    else:
        lines.append(f"Budget: ${budget:.2f} — within budget.")
    for note in est.get("notes", []) or []:
        lines.append(f"  note: {note}")
    return lines


def print_estimate(est: dict[str, Any], out: TextIO | None = None) -> None:
    out = out or sys.stdout
    for line in format_estimate_lines(est):
        print(line, file=out)


def run_estimate(
    config: Config,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    now_fn=None,
    from_source: str | None = None,
    source_path: str | None = None,
    since_text: str | None = None,
    settle_seconds: int | None = None,
    transcripts_explicit: bool = False,
) -> int:
    """``estimate`` subcommand: validate inputs and print the estimate (no side effects).

    With no ``--from``/``--source`` it estimates the ``--transcripts`` directory exactly
    as before.  With ``--from SOURCE --source PATH`` it projects the sessions the
    built-in export would write (same adapter + renderer, rendered only in memory) and
    estimates those transcript sizes, using the same window resolution as ``nightly``.
    """
    from .orchestrator import InputError, discover_transcripts
    from .fsutil import iso_utc, parse_iso_utc

    out = out or sys.stdout
    err = err or sys.stderr
    has_from = from_source is not None
    has_source = source_path is not None
    if has_from != has_source:
        print("Error: --from and --source must be given together.", file=err)
        return EXIT_CONFIG
    if has_from and transcripts_explicit:
        print(
            "Error: use either --from/--source or --transcripts, not both.",
            file=err,
        )
        return EXIT_CONFIG
    now = now_fn() if now_fn is not None else datetime.now(UTC)

    if has_from:
        assert from_source is not None and source_path is not None
        settle = 0 if settle_seconds is None else settle_seconds
        if isinstance(settle, bool) or not isinstance(settle, int) or settle < 0:
            print("Error: --settle-seconds must be an integer >= 0.", file=err)
            return EXIT_CONFIG
        from .nightly import DEFAULT_WINDOW_HOURS, NightlyStateError, load_state

        if since_text is not None:
            try:
                since = parse_iso_utc(since_text)
            except (ValueError, TypeError):
                print(
                    f"Error: invalid --since timestamp {since_text!r}; use ISO-8601 "
                    "(for example 2026-12-19T00:00:00Z).",
                    file=err,
                )
                return EXIT_CONFIG
            since_source = "cli"
        else:
            prev_state = None
            try:
                prev_state = load_state(config.nightly_state_file)
            except (NightlyStateError, OSError, ValueError):
                prev_state = None
            if prev_state is not None and prev_state.get("last_run"):
                since = parse_iso_utc(prev_state["last_run"])
                since_source = "state"
            else:
                since = now - timedelta(hours=DEFAULT_WINDOW_HOURS)
                since_source = "default_24h"

        from .exporters import UnknownSourceError, get_adapter
        from .exporters.base import SourceError
        from .exporters.command import project_export_sessions

        try:
            get_adapter(from_source)
            projected = project_export_sessions(
                source_name=from_source,
                source_path=source_path,
                since=since,
                settle_seconds=settle,
                now=now,
                secret_redaction=(config.export_secret_redaction == "enabled"),
            )
        except UnknownSourceError as exc:
            print(f"Error: {exc.args[0] if exc.args else exc}", file=err)
            return EXIT_CONFIG
        except SourceError as exc:
            print(f"Error: {exc}", file=err)
            return EXIT_INPUT
        files = [(item["output_name"], item["size"]) for item in projected]
        est = estimate_files(files, config, now, basis="projected_export")
        print(f"Source: {from_source} ({Path(source_path).expanduser().resolve()})", file=out)
        print(f"Nightly window since: {iso_utc(since)} (source: {since_source})", file=out)
        print_estimate(est, out)
        if not est["within_budget"]:
            print(
                f"Error: estimated cost ${est['cost_usd']['total']:.4f} exceeds budget "
                f"${config.budget_usd:.2f} (exit {EXIT_BUDGET}).",
                file=err,
            )
            return EXIT_BUDGET
        return EXIT_OK

    try:
        files, _skipped = discover_transcripts(config.transcripts)
    except InputError as exc:
        print(f"Error: {exc}", file=err)
        return EXIT_INPUT
    est = estimate_files(files, config, now)
    print_estimate(est, out)
    if not est["within_budget"]:
        print(
            f"Error: estimated cost ${est['cost_usd']['total']:.4f} exceeds budget "
            f"${config.budget_usd:.2f} (exit {EXIT_BUDGET}).",
            file=err,
        )
        return EXIT_BUDGET
    return EXIT_OK
