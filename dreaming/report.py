"""Terminal summary and Markdown/JSON report rendering for a dreaming run."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from .config import Config
from .estimate import format_estimate_lines


def format_usd(amount: float) -> str:
    if amount == 0:
        return "$0.0000"
    if amount < 0.01:
        return f"${amount:.4f}"
    return f"${amount:.2f}"


def format_seconds(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}m {secs:02d}s"


def print_effective_config(config: Config, out: TextIO | None = None) -> None:
    out = out or sys.stdout
    print("Effective configuration:", file=out)
    rows = config.display_items()
    width = max(len(name) for name, _value, _source in rows)
    for name, value, source in rows:
        print(f"  {name:<{width}} = {value}  (source: {source})", file=out)


def _usage_row(label: str, usage: dict[str, Any] | None) -> str:
    usage = usage or {}
    return (
        f"  {label:<10} requests={usage.get('requests', 0):<3} "
        f"input={usage.get('prompt_tokens', 0):>7} "
        f"(cache hit {usage.get('cache_hit_tokens', 0)}, miss {usage.get('cache_miss_tokens', 0)}) "
        f"output={usage.get('completion_tokens', 0):>7} "
        f"(reasoning {usage.get('reasoning_tokens', 0)}) "
        f"cost={format_usd(float(usage.get('estimated_cost_usd', 0.0) or 0.0))}"
    )


def print_estimate_vs_actual(report: dict[str, Any], out: TextIO | None = None) -> None:
    """Print the pre-run estimate next to the actual usage/cost by role."""
    out = out or sys.stdout
    est = report.get("estimate")
    if not est:
        return
    costs = est.get("cost_usd") or {}
    usage = report.get("usage") or {}
    by_role = usage.get("by_role") or {}
    total_usage = usage.get("total") or {}
    rows = [
        ("analyzers", float(costs.get("analyzers", 0.0) or 0.0), by_role.get("analyzer", {})),
        ("organizer", float(costs.get("organizer", 0.0) or 0.0), by_role.get("organizer", {})),
        ("lead", float(costs.get("lead", 0.0) or 0.0), by_role.get("lead", {})),
        ("total", float(costs.get("total", 0.0) or 0.0), total_usage),
    ]
    print("Estimated cost vs actual usage (DeepSeek list prices):", file=out)
    for label, estimated, actual_usage in rows:
        actual = float((actual_usage or {}).get("estimated_cost_usd", 0.0) or 0.0)
        print(
            f"  {label:<10} estimated={format_usd(estimated)} actual={format_usd(actual)} "
            f"(actual tokens: input={(actual_usage or {}).get('prompt_tokens', 0)} "
            f"output={(actual_usage or {}).get('completion_tokens', 0)})",
            file=out,
        )
    print(
        f"Estimate details: {est.get('files', 0)} transcript(s), "
        f"{est.get('total_bytes', 0):,} bytes, pricing period={est.get('pricing_period')}, "
        f"budget=${float(est.get('budget_usd', 0.0)):.2f}, within_budget={est.get('within_budget')}",
        file=out,
    )


def print_summary(report: dict[str, Any], out: TextIO | None = None) -> None:
    out = out or sys.stdout
    print("", file=out)
    print(f"=== dreaming run {report.get('run_id')}: {report.get('status')} (exit {report.get('exit_code')}) ===", file=out)
    rollback = report.get("rollback") or {}
    if rollback.get("performed"):
        print(
            "Rollback: performed — memory_store restored to pre-run state "
            f"(restored_from: {rollback.get('restored_from')}; reason: {rollback.get('reason')})",
            file=out,
        )
    git_info = report.get("git") or {}
    if git_info.get("head"):
        dirty = git_info.get("dirty")
        dirty_text = "unknown" if dirty is None else ("dirty" if dirty else "clean")
        print(f"Code version (git): {git_info['head']} ({dirty_text})", file=out)
    else:
        print("Code version (git): not available (not a git repository or git failed)", file=out)
    config = report.get("config") or {}
    sources = report.get("config_sources") or {}
    if config:
        print("Effective configuration:", file=out)
        width = max(len(str(key)) for key in config)
        for key, value in config.items():
            print(f"  {str(key):<{width}} = {value}  (source: {sources.get(key, '')})", file=out)
    transcripts = report.get("transcripts", {})
    print(
        f"Transcripts: {transcripts.get('count', 0)} file(s), {transcripts.get('total_bytes', 0):,} bytes "
        f"from {transcripts.get('dir')}",
        file=out,
    )
    for skipped in transcripts.get("skipped", []):
        print(f"  skipped {skipped.get('name')}: {skipped.get('reason')}", file=out)
    rec = report.get("reconciliation", {})
    print(
        f"Analyzed: {rec.get('analyzed_count', 0)} of {rec.get('expected_inputs', 0)} transcript(s) "
        f"(engine thread records); unattributed ok threads: {rec.get('unattributed_ok_threads', 0)}",
        file=out,
    )
    failures = rec.get("engine_failures", [])
    if failures:
        print(f"Failures ({len(failures)}):", file=out)
        for failure in failures:
            print(f"  - {failure.get('input')}: {failure.get('reason')}", file=out)
    else:
        print("Failures: none", file=out)
    lead = report.get("lead", {})
    print(f"Lead report JSON: {json.dumps(lead.get('report'), ensure_ascii=False)}", file=out)
    if not lead.get("report_parsed", True):
        print(f"Lead final reply (unparseable, kept in records): {lead.get('raw_final_reply', '')[:300]}", file=out)
    retry = lead.get("retry", {})
    print(
        f"0-processed retry: {'sent once' if retry.get('performed') else 'not needed'}"
        + (f" (first report reason: {retry.get('reason')})" if retry.get("performed") and retry.get("reason") else ""),
        file=out,
    )
    warnings = report.get("warnings") or rec.get("warnings") or []
    fatal_mismatches = rec.get("fatal_mismatches", rec.get("mismatches", []))
    if rec.get("consistent"):
        recon_state = "consistent (with warnings)" if warnings else "consistent"
    else:
        recon_state = "INCONSISTENT"
    print(
        f"Reconciliation: {recon_state}"
        + ("" if rec.get("consistent") else " -> " + "; ".join(fatal_mismatches)),
        file=out,
    )
    if warnings:
        print(f"Warnings ({len(warnings)}) [non-fatal]:", file=out)
        for warning in warnings:
            print(f"  - warning: {warning}", file=out)
    organizer = report.get("organizer", {})
    print(
        f"Organizer: ok={organizer.get('ok')} index_entries={organizer.get('index_entries')} "
        f"changes={len(organizer.get('changes', []) or [])}",
        file=out,
    )
    for change in organizer.get("changes", []) or []:
        print(f"  - {change}", file=out)
    placeholders = report.get("placeholders", {})
    print(
        f"Placeholders: deleted={len(placeholders.get('deleted', []))} left={len(placeholders.get('left', []))}",
        file=out,
    )
    for item in placeholders.get("deleted", []):
        print(f"  deleted {item.get('file')} -> [[{item.get('target')}]]", file=out)
    for item in placeholders.get("left", []):
        print(f"  left {item.get('file')} -> [[{item.get('target')}]] ({item.get('reason')})", file=out)
    memory = report.get("memory", {})
    print(
        f"Memory: {memory.get('files_after', 0)} file(s) in {memory.get('dir')}; "
        f"_index.md entries={memory.get('index_entries_actual')} "
        f"(memory files excluding _index.md: {memory.get('memory_files', 0)})",
        file=out,
    )
    if memory.get("missing_from_index") or memory.get("dangling_index_entries"):
        print(
            f"  index warnings: missing_from_index={memory.get('missing_from_index')} "
            f"dangling_index_entries={memory.get('dangling_index_entries')}",
            file=out,
        )
    engine = report.get("engine", {})
    print(
        f"Workflow runs started: {engine.get('started_runs', 0)}; "
        f"max concurrency observed={engine.get('max_concurrency_observed', 0)} "
        f"(limit {engine.get('max_concurrency_limit')})",
        file=out,
    )
    if engine.get("error"):
        print(f"Engine error: {engine.get('error')}", file=out)
    workflow = report.get("workflow", {})
    print(
        f"Workflow script: saved ({len(workflow.get('script') or '')} chars); "
        f"lead printed copy: {'yes' if workflow.get('printed') else 'no'}"
        + (
            f" (matches engine copy: {workflow.get('printed_matches_script')})"
            if workflow.get("printed")
            else ""
        ),
        file=out,
    )
    usage = report.get("usage", {})
    print("Token usage and estimated cost (DeepSeek list prices):", file=out)
    by_role = usage.get("by_role", {})
    for role in ("lead", "analyzer", "organizer"):
        print(_usage_row(role, by_role.get(role, {})), file=out)
    for role, row in by_role.items():
        if role not in ("lead", "analyzer", "organizer"):
            print(_usage_row(role, row), file=out)
    print(_usage_row("total", usage.get("total", {})), file=out)
    pricing = report.get("pricing", {})
    print(
        f"Pricing period at run start: {'peak' if pricing.get('peak_at_start') else 'off-peak'} "
        f"(peak = 01:00-04:00 and 06:00-10:00 UTC Mon-Fri; budget ${usage.get('budget_usd', 0):g})",
        file=out,
    )
    for note in usage.get("notes", []) or []:
        print(f"  note: {note}", file=out)
    print_estimate_vs_actual(report, out)
    versions = report.get("versions")
    if versions is not None:
        print(
            f"Memory versions: captured={versions.get('captured', 0)} "
            f"pruned_versions={versions.get('pruned_versions', 0)} "
            f"pruned_blobs={versions.get('pruned_blobs', 0)} "
            f"first_id={versions.get('first_id') or '-'} "
            f"last_id={versions.get('last_id') or '-'}",
            file=out,
        )
    redaction = report.get("redaction")
    if isinstance(redaction, dict):
        print(
            f"Secret redaction (LLM input): "
            f"{'enabled' if redaction.get('enabled') else 'disabled'}; "
            f"{redaction.get('occurrences', 0)} occurrence(s) replaced with [REDACTED] "
            f"in {len(redaction.get('files', []) or [])} transcript file(s)",
            file=out,
        )
    print(f"Total duration: {format_seconds(report.get('duration_s', 0.0))}", file=out)
    problems = report.get("problems", [])
    if problems:
        print("Problems:", file=out)
        for problem in problems:
            print(f"  - {problem}", file=out)
    print(f"Records: {report.get('records_dir')}", file=out)


def _md_table(rows: list[tuple[str, ...]], headers: tuple[str, ...]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("|", "\\|").replace("\n", " ") for cell in row) + " |")
    return "\n".join(lines)


def render_markdown(report: dict[str, Any]) -> str:
    sections: list[str] = []
    rollback = report.get("rollback") or {}
    header = (
        f"# Dreaming run report: {report.get('run_id')}\n\n"
        f"- Status: **{report.get('status')}** (exit code {report.get('exit_code')})\n"
        f"- Started: {report.get('started_at')}\n"
        f"- Ended: {report.get('ended_at')}\n"
        f"- Duration: {format_seconds(report.get('duration_s', 0.0))}\n"
        f"- Records: `{report.get('records_dir')}`\n"
    )
    if rollback.get("performed"):
        header += (
            "- Rollback: **performed** — memory_store restored to pre-run state "
            f"(restored_from: `{rollback.get('restored_from')}`; reason: {rollback.get('reason')})\n"
        )
    git_info = report.get("git") or {}
    if git_info.get("head"):
        dirty = git_info.get("dirty")
        dirty_text = "unknown" if dirty is None else ("dirty" if dirty else "clean")
        header += f"- Code version (git): `{git_info['head']}` (working tree: {dirty_text})\n"
    else:
        header += "- Code version (git): not available (not a git repository or git failed)\n"
    sections.append(header)
    if rollback:
        rb_lines = [
            "## Rollback\n",
            f"- Performed: **{bool(rollback.get('performed'))}**",
            f"- Reason: {rollback.get('reason')}",
            f"- Restored from: `{rollback.get('restored_from')}`",
        ]
        if rollback.get("performed"):
            rb_lines.append(
                f"- Files restored: {rollback.get('files_restored', 0)}; "
                f"files removed: {rollback.get('files_removed', 0)}"
            )
            rb_lines.append(
                f"- Version records: pre-rollback={rollback.get('pre_rollback_version_id') or '—'}, "
                f"rollback={rollback.get('version_id') or '—'}"
            )
        if rollback.get("error"):
            rb_lines.append(f"- Error: {rollback.get('error')}")
        sections.append("\n".join(rb_lines))

    config = report.get("config", {})
    sources = report.get("config_sources", {})
    config_rows = [(key, json.dumps(value) if not isinstance(value, str) else value, sources.get(key, "")) for key, value in config.items()]
    sections.append("## Effective configuration\n\n" + _md_table(config_rows, ("Setting", "Value", "Source")))

    transcripts = report.get("transcripts", {})
    t_rows = [(f["name"], f"{f['size']:,}", f["path"]) for f in transcripts.get("files", [])]
    skipped = transcripts.get("skipped", [])
    skipped_text = "\n".join(f"- Skipped `{s['name']}`: {s['reason']}" for s in skipped) or "- None"
    sections.append(
        "## Inputs\n\n"
        f"- Directory: `{transcripts.get('dir')}`\n"
        f"- Transcripts: {transcripts.get('count', 0)} ({transcripts.get('total_bytes', 0):,} bytes)\n\n"
        + (_md_table(t_rows, ("File", "Bytes", "Path")) if t_rows else "_No transcripts._")
        + "\n\n" + skipped_text
    )

    lead = report.get("lead", {})
    retry = lead.get("retry", {})
    lead_lines = [
        "## Lead agent\n",
        f"- Final reply parsed as JSON: {lead.get('report_parsed')}",
        f"- Summary JSON: `{json.dumps(lead.get('report'), ensure_ascii=False)}`",
        f"- 0-processed retry: {'yes' if retry.get('performed') else 'no'}"
        + (f" (first-report reason: {retry.get('reason')})" if retry.get("performed") else ""),
    ]
    if not lead.get("report_parsed", True):
        lead_lines.append("\nLead final reply (raw):\n\n```text\n" + (lead.get("raw_final_reply") or "") + "\n```")
    sections.append("\n".join(lead_lines))

    rec = report.get("reconciliation", {})
    warnings = report.get("warnings") or rec.get("warnings") or []
    fatal_mismatches = rec.get("fatal_mismatches", rec.get("mismatches", []))
    consistent_text = f"**{rec.get('consistent')}**"
    if not rec.get("consistent"):
        consistent_text += " (INCONSISTENT)"
    elif warnings:
        consistent_text += " (with warnings)"
    rec_lines = [
        "## Reconciliation: engine thread records vs lead JSON\n",
        f"- Expected transcripts: {rec.get('expected_inputs', 0)}",
        f"- Analyzed by engine analyzer threads: {rec.get('analyzed_count', 0)}",
        f"- Missing inputs: {rec.get('missing_inputs', [])}",
        f"- Organizer completed: {rec.get('organizer_ok')}"
        + (f" ({rec.get('organizer_reason')})" if rec.get("organizer_reason") else ""),
        f"- Structure checks passed: **{rec.get('structure_ok')}**"
        + (f" ({json.dumps(rec.get('structure'))})" if rec.get("structure") is not None else ""),
        f"- Lead JSON: inputs_expected={rec.get('lead', {}).get('inputs_expected')}, "
        f"inputs_processed={rec.get('lead', {}).get('inputs_processed')}, "
        f"organized={rec.get('lead', {}).get('organized')}, "
        f"index_entries={rec.get('lead', {}).get('index_entries')}",
        f"- Consistent: {consistent_text}",
    ]
    if fatal_mismatches:
        rec_lines += ["- Fatal mismatches:"] + [f"  - {m}" for m in fatal_mismatches]
    if warnings:
        rec_lines += ["- Warnings (non-fatal):"] + [f"  - {w}" for w in warnings]
    if rec.get("engine_failures"):
        rec_lines += ["- Engine analyzer failures:"] + [
            f"  - {f.get('input')}: {f.get('reason')}" for f in rec["engine_failures"]
        ]
    sections.append("\n".join(rec_lines))

    engine = report.get("engine", {})
    thread_rows = [
        (
            t.get("thread_id", ""),
            t.get("run_id", ""),
            t.get("agent") or "",
            t.get("input_file") or (t.get("input") or "—"),
            t.get("status", ""),
            t.get("duration_s", 0.0),
            (t.get("tokens") or {}).get("prompt_tokens", 0),
            (t.get("tokens") or {}).get("completion_tokens", 0),
            t.get("reason") or (json.dumps(t.get("result"), ensure_ascii=False) if t.get("result") is not None else ""),
        )
        for t in engine.get("threads", [])
    ]
    sections.append(
        "## Workflow runs and threads\n\n"
        f"- Runs started: {engine.get('started_runs', 0)}\n"
        f"- Counted run: {engine.get('counted_run_id')}\n"
        f"- Max concurrency observed: {engine.get('max_concurrency_observed', 0)} "
        f"(limit {engine.get('max_concurrency_limit')})\n"
        f"- Engine error: {engine.get('error') or 'none'}\n\n"
        + (_md_table(thread_rows, ("Thread", "Run", "Agent", "Input", "Status", "Seconds", "In tokens", "Out tokens", "Result / reason")) if thread_rows else "_No threads._")
    )

    workflow = report.get("workflow", {})
    sections.append(
        "## Workflow script (received by the engine)\n\n```js\n"
        + (workflow.get("script") or "")
        + "\n```\n\n### Lead-printed workflow (as printed by the lead agent)\n\n"
        + (
            "```js\n" + (workflow.get("printed") or "") + "\n```\n"
            if workflow.get("printed")
            else "_The lead agent did not print a fenced code block._\n"
            + (("\nLead reply:\n\n```text\n" + workflow.get("print_reply") + "\n```\n") if workflow.get("print_reply") else "")
        )
        + f"\nPrinted copy matches engine copy: {workflow.get('printed_matches_script')}\n"
    )

    organizer = report.get("organizer", {})
    sections.append(
        "## Organizer result\n\n"
        f"- ok: {organizer.get('ok')}\n"
        f"- index_entries: {organizer.get('index_entries')}\n"
        f"- changes:\n" + ("\n".join(f"  - {c}" for c in organizer.get("changes", []) or []) or "  - (none)")
    )

    placeholders = report.get("placeholders", {})
    sections.append(
        "## Placeholder cleanup\n\n"
        f"- Deleted: {json.dumps(placeholders.get('deleted', []), ensure_ascii=False)}\n"
        f"- Left: {json.dumps(placeholders.get('left', []), ensure_ascii=False)}"
    )

    memory = report.get("memory", {})
    sections.append(
        "## Memory directory\n\n"
        f"- Directory: `{memory.get('dir')}`\n"
        f"- Files before run: {memory.get('files_before', 0)}\n"
        f"- Files after run: {memory.get('files_after', 0)}\n"
        f"- Memory files excluding `_index.md`: {memory.get('memory_files', 0)}\n"
        f"- `_index.md` entries: {memory.get('index_entries_actual')}\n"
        f"- Missing from index: {memory.get('missing_from_index')}\n"
        f"- Dangling index entries: {memory.get('dangling_index_entries')}"
    )

    usage = report.get("usage", {})
    usage_rows = []
    for role, row in usage.get("by_role", {}).items():
        usage_rows.append(
            (
                role,
                row.get("requests", 0),
                row.get("prompt_tokens", 0),
                row.get("cache_hit_tokens", 0),
                row.get("cache_miss_tokens", 0),
                row.get("completion_tokens", 0),
                row.get("reasoning_tokens", 0),
                format_usd(float(row.get("estimated_cost_usd", 0.0) or 0.0)),
            )
        )
    total = usage.get("total", {})
    usage_rows.append(
        (
            "total",
            total.get("requests", 0),
            total.get("prompt_tokens", 0),
            total.get("cache_hit_tokens", 0),
            total.get("cache_miss_tokens", 0),
            total.get("completion_tokens", 0),
            total.get("reasoning_tokens", 0),
            format_usd(float(total.get("estimated_cost_usd", 0.0) or 0.0)),
        )
    )
    pricing = report.get("pricing", {})
    sections.append(
        "## Token usage and estimated cost\n\n"
        + _md_table(
            usage_rows,
            ("Role", "Requests", "Input", "Cache hit", "Cache miss", "Output", "Reasoning", "Estimated cost"),
        )
        + f"\n\n- Pricing period at run start: {'peak' if pricing.get('peak_at_start') else 'off-peak'}\n"
        + f"- Budget: ${usage.get('budget_usd', 0):g}; budget exceeded: {usage.get('budget_exceeded')}\n"
        + "- Peak hours: 01:00-04:00 and 06:00-10:00 UTC, Monday-Friday (DeepSeek list prices).\n"
    )

    est = report.get("estimate")
    if est:
        est_costs = est.get("cost_usd") or {}
        by_role = usage.get("by_role") or {}
        est_rows = []
        for label, role_key, cost_key in (
            ("analyzers", "analyzer", "analyzers"),
            ("organizer", "organizer", "organizer"),
            ("lead", "lead", "lead"),
        ):
            actual_row = by_role.get(role_key) or {}
            est_rows.append(
                (
                    label,
                    format_usd(float(est_costs.get(cost_key, 0.0) or 0.0)),
                    format_usd(float(actual_row.get("estimated_cost_usd", 0.0) or 0.0)),
                    actual_row.get("prompt_tokens", 0),
                    actual_row.get("completion_tokens", 0),
                )
            )
        est_rows.append(
            (
                "total",
                format_usd(float(est_costs.get("total", 0.0) or 0.0)),
                format_usd(float(total.get("estimated_cost_usd", 0.0) or 0.0)),
                total.get("prompt_tokens", 0),
                total.get("completion_tokens", 0),
            )
        )
        most = est.get("most_expensive_file") or {}
        pages = [
            "## Pre-run cost estimate vs actual usage\n",
            f"- Pricing period: **{est.get('pricing_period')}** (at {est.get('pricing_time')})\n"
            f"- Files: {est.get('files', 0)} ({est.get('total_bytes', 0):,} bytes); "
            f"approximate tokens: {int(est.get('approx_tokens', 0) or 0):,}\n"
            f"- Most expensive file: {most.get('name') or '—'} "
            f"({format_usd(float(most.get('cost_usd', 0.0) or 0.0))})\n"
            f"- Budget: ${float(est.get('budget_usd', 0.0)):.2f}; within budget: **{est.get('within_budget')}**\n"
            "\n"
            + _md_table(est_rows, ("Role", "Estimated cost", "Actual cost", "Actual input", "Actual output")),
            "\nEstimate text:\n\n```text\n" + "\n".join(format_estimate_lines(est)) + "\n```",
        ]
        sections.append("".join(pages))

    versions = report.get("versions")
    if versions is not None:
        sections.append(
            "## Memory versions\n\n"
            f"- Captured in this run: {versions.get('captured', 0)}\n"
            f"- First / last version id: {versions.get('first_id') or '—'} / {versions.get('last_id') or '—'}\n"
            f"- Pruned versions (retention): {versions.get('pruned_versions', 0)}\n"
            f"- Pruned orphan blobs: {versions.get('pruned_blobs', 0)}"
        )

    redaction = report.get("redaction")
    if isinstance(redaction, dict):
        files = redaction.get("files", []) or []
        sections.append(
            "## Secret redaction\n\n"
            f"- Mode: **{'enabled' if redaction.get('enabled') else 'disabled'}**\n"
            f"- In-memory LLM input: {redaction.get('occurrences', 0)} occurrence(s) "
            f"replaced with `[REDACTED]` in {len(files)} transcript file(s)"
            + (f" ({', '.join(str(f) for f in files)})" if files else "")
        )

    problems = report.get("problems", [])
    warnings = report.get("warnings") or rec.get("warnings") or []
    sections.append(
        "## Warnings (non-fatal)\n\n" + ("\n".join(f"- {w}" for w in warnings) if warnings else "- None")
    )
    sections.append(
        "## Problems\n\n" + ("\n".join(f"- {p}" for p in problems) if problems else "- None")
    )
    return "\n\n".join(sections).rstrip() + "\n"
