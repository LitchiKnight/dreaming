"""Command line entry point: ``python run_dream.py [options]`` or
``python -m dreaming <command> [options]``."""

from __future__ import annotations

import argparse
import sys
from typing import Any, Sequence

from . import __version__
from .config import CONFIG_SPECS, ConfigError, resolve_config
from .orchestrator import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, Orchestrator

COMMANDS = ("run", "context", "reader", "usage", "nightly", "export", "versions", "estimate", "status")

COMMAND_HELP = {
    "run": "Dream over transcripts into a memory directory (default when no command is given).",
    "context": "Print the memory context text to inject into a consumer agent (offline).",
    "reader": "Ask a read-only project-assistant question about the memory (configured LLM API).",
    "usage": "Aggregate memory usage from local Claude Code session logs (offline).",
    "nightly": "Run incrementally over transcripts modified since the last successful run.",
    "export": "Export agent session logs to canonical plain-text transcripts (offline).",
    "versions": "List/show/diff/restore/redact memory versions (offline).",
    "estimate": "Estimate run cost from transcript sizes without running anything (offline).",
    "status": "Summarize recent dreaming runs, alerts and the HTML dashboard (offline, read-only).",
}


def _add_config_flags(
    parser: argparse.ArgumentParser, command: str, *, suppress_default: bool = False
) -> None:
    for spec in CONFIG_SPECS:
        flag = spec.cli_flag_for(command)
        if not flag:
            continue
        flags = [flag]
        for alias in spec.cli_aliases_for(command):
            if alias not in flags:
                flags.append(alias)
        default_shown = spec.default if spec.default is not None else "unset"
        default_text = f"default: {default_shown}; range: {spec.range_text}"
        kwargs: dict[str, Any] = {
            "dest": spec.key,
            "metavar": spec.key.upper(),
            "help": f"{spec.description} Environment: {spec.env}. [{default_text}]",
        }
        if suppress_default:
            kwargs["default"] = argparse.SUPPRESS
        else:
            kwargs["default"] = None
        parser.add_argument(*flags, **kwargs)


def build_run_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming run",
        description=(
            "Dream over transcripts: a lead agent writes and starts a workflow, "
            "analyzer threads distill transcripts into a wiki-style memory directory, then one "
            "organizer tidies it. All LLM calls go to the configured OpenAI-compatible API."
        ),
    )
    _add_config_flags(parser, "run")
    return parser


def build_context_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming context",
        description=(
            "Build the deterministic memory context text (header + top memory index "
            "entries, limited by --max-entries) for injection into a consumer agent's "
            "system prompt. Offline."
        ),
    )
    _add_config_flags(parser, "context")
    parser.add_argument(
        "--out",
        dest="out_path",
        default=None,
        metavar="FILE",
        help="Write the context text to FILE (atomic, mode 0600) instead of stdout.",
    )
    return parser


def build_reader_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming reader",
        description=(
            "Read-only project-assistant session: answers --question using only read, glob "
            "and grep inside the memory directory, with the memory context injected into its "
            "system prompt by default (--no-inject disables)."
        ),
    )
    parser.add_argument(
        "--question",
        dest="question",
        required=True,
        metavar="QUESTION",
        help="The question for the reader to answer from the memory directory.",
    )
    _add_config_flags(parser, "reader")
    parser.add_argument(
        "--no-inject",
        dest="no_inject",
        action="store_true",
        help="Do not inject the context text into the reader system prompt.",
    )
    return parser


def build_usage_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming usage",
        description=(
            "Aggregate memory usage from local Claude Code session logs (**/*.jsonl) into "
            "the usage stats file read by `context`/`reader` ranking. Offline, read-only "
            "on the source logs, no API key and no LLM calls."
        ),
    )
    parser.add_argument(
        "--source",
        dest="source_path",
        default=None,
        metavar="DIR",
        help="Session log directory searched recursively for *.jsonl (default: ~/.claude/projects).",
    )
    parser.add_argument(
        "--window-days",
        dest="window_days",
        type=int,
        default=None,
        metavar="N",
        help="Include sessions active within the last N days (integer 1-365, default 30).",
    )
    parser.add_argument(
        "--out",
        dest="out_path",
        default=None,
        metavar="FILE",
        help="Write usage stats to FILE (atomic, mode 0600; default: usage_stats_file).",
    )
    return parser


def build_nightly_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming nightly",
        description=(
            "Incremental nightly dreaming: selects transcripts modified since the last "
            "successful run (state.last_run, else --since, else start-24h), optionally "
            "exports sessions from an agent source first (--from/--source), and runs the "
            "normal dream workflow over the candidate subset."
        ),
    )
    parser.add_argument(
        "--since",
        dest="since",
        default=None,
        metavar="ISO",
        help="Window start for THIS run only (not persisted into state). Do not put this in crontab.",
    )
    parser.add_argument(
        "--from",
        dest="from_source",
        default=None,
        metavar="SOURCE",
        help="Built-in export source (for example claude-code); requires --source and cannot be combined with --transcripts.",
    )
    parser.add_argument(
        "--source",
        dest="source_path",
        default=None,
        metavar="PATH",
        help="Source file or directory for --from (sessions with last activity >= since are exported).",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print window and candidates/sessions to export; no files, state, logs or LLM calls.",
    )
    _add_config_flags(parser, "nightly")
    return parser


def build_export_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming export",
        description=(
            "Export agent session logs into canonical plain-text transcripts under --out, "
            "with an export_manifest.json. Unchanged outputs are not rewritten. Offline."
        ),
    )
    parser.add_argument(
        "--from", dest="from_source", required=True, metavar="SOURCE", help="Source adapter name (for example claude-code)."
    )
    parser.add_argument(
        "--source", dest="source_path", required=True, metavar="PATH", help="Source file or directory (directories are searched recursively for .jsonl)."
    )
    parser.add_argument(
        "--out", dest="out_dir", required=True, metavar="DIR", help="Output directory (created 0700; files 0600)."
    )
    parser.add_argument(
        "--since", dest="since_text", default=None, metavar="ISO", help="Only export sessions whose last activity is >= ISO time."
    )
    parser.add_argument(
        "--settle-seconds", dest="settle_seconds", type=int, default=0, metavar="N", help="Skip files modified less than N seconds ago (still-active)."
    )
    return parser


def _add_versions_shared_flags(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    for spec in CONFIG_SPECS:
        if spec.key not in ("versions_dir", "version_retention_days", "memory_dir", "records_dir"):
            continue
        flag = spec.cli_flag_for("versions")
        if not flag:
            continue
        kwargs: dict[str, Any] = {
            "dest": spec.key,
            "metavar": spec.key.upper(),
            "help": f"{spec.description} Environment: {spec.env}. [default: {spec.default}; range: {spec.range_text}]",
        }
        kwargs["default"] = argparse.SUPPRESS if suppress_default else None
        parser.add_argument(flag, **kwargs)


def build_versions_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming versions",
        description="Audit, inspect, diff, restore and redact memory versions (offline).",
    )
    _add_versions_shared_flags(parser)
    sub = parser.add_subparsers(dest="versions_command", required=True)

    p_list = sub.add_parser("list", help="List versions newest first (default limit 20).")
    _add_versions_shared_flags(p_list, suppress_default=True)
    p_list.add_argument("--limit", type=int, default=None, metavar="N", help="Maximum entries to show (default 20).")
    p_list.add_argument("--file", default=None, metavar="PATH", help="Only versions touching this memory file.")
    p_list.add_argument("--json", action="store_true", help="Print the version records as JSON.")

    p_show = sub.add_parser("show", help="Show a version's details and content/diff.")
    _add_versions_shared_flags(p_show, suppress_default=True)
    p_show.add_argument("version_id", metavar="VERSION-ID")
    p_show.add_argument("--file", default=None, metavar="PATH", help="Show this file's diff/content at the version.")

    p_diff = sub.add_parser("diff", help="Diff two versions (or one version against the current memory directory).")
    _add_versions_shared_flags(p_diff, suppress_default=True)
    p_diff.add_argument("version1", metavar="V1")
    p_diff.add_argument("version2", nargs="?", default=None, metavar="V2")

    p_restore = sub.add_parser("restore", help="Restore the current memory directory to a version.")
    _add_versions_shared_flags(p_restore, suppress_default=True)
    p_restore.add_argument("version_id", metavar="VERSION-ID")
    p_restore.add_argument("--yes", action="store_true", help="Skip the interactive confirmation (required when stdin is not a TTY).")

    p_redact = sub.add_parser("redact", help="Replace secret strings in versions + current memory (+ records snapshots).")
    _add_versions_shared_flags(p_redact, suppress_default=True)
    p_redact.add_argument("--secret-file", dest="secret_file", default=None, metavar="PATH", help="File with one literal secret per line.")
    p_redact.add_argument("--secret", dest="secret", default=None, metavar="STRING", help="A single literal secret (prefer --secret-file).")
    p_redact.add_argument("--replacement", dest="replacement", default=None, metavar="TEXT", help="Replacement text (default: [REDACTED]).")
    p_redact.add_argument("--include-records", dest="include_records", action="store_true", help="Also redact records/*/memory_before and memory_after snapshots.")
    return parser


def build_estimate_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming estimate",
        description=(
            "Validate transcripts (or project a built-in export source with --from/--source) "
            "and print the pre-run cost estimate (formula in README/docs). No API key, no "
            "network, no LLM calls and no files created."
        ),
    )
    parser.add_argument(
        "--from",
        dest="from_source",
        default=None,
        metavar="SOURCE",
        help="Built-in export source (for example claude-code) to project in memory; requires --source and cannot be combined with --transcripts.",
    )
    parser.add_argument(
        "--source",
        dest="source_path",
        default=None,
        metavar="PATH",
        help="Source file or directory for --from (same discovery/window as nightly --from).",
    )
    parser.add_argument(
        "--since",
        dest="since",
        default=None,
        metavar="ISO",
        help="Window start for this estimate only (default: nightly state last_run, else start-24h).",
    )
    parser.add_argument(
        "--settle-seconds",
        dest="settle_seconds",
        type=int,
        default=None,
        metavar="N",
        help="Skip source files modified less than N seconds ago (default 0).",
    )
    _add_config_flags(parser, "estimate")
    return parser


def build_status_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming status",
        description=(
            "Summarize recent dreaming runs from records, nightly state/history, memory and "
            "versions; print alerts and optionally rebuild the HTML dashboard. Offline and "
            "read-only (except --html writing the dashboard file)."
        ),
    )
    parser.add_argument(
        "--last",
        dest="last",
        type=int,
        default=None,
        metavar="N",
        help="Show the most recent N runs (default 10, range 1-1000).",
    )
    parser.add_argument(
        "--kind",
        dest="kind",
        choices=("all", "nightly", "run"),
        default="all",
        help="Filter the run table/list by kind (default all).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print only the stable dreaming.status/v1 JSON document on stdout.",
    )
    parser.add_argument(
        "--html",
        dest="html",
        action="store_true",
        help="Rebuild the self-contained HTML dashboard at dashboard_html and print its path.",
    )
    _add_config_flags(parser, "status")
    return parser


def build_parser(command: str) -> argparse.ArgumentParser:
    builders = {
        "run": build_run_parser,
        "context": build_context_parser,
        "reader": build_reader_parser,
        "usage": build_usage_parser,
        "nightly": build_nightly_parser,
        "export": build_export_parser,
        "versions": build_versions_parser,
        "estimate": build_estimate_parser,
        "status": build_status_parser,
    }
    return builders[command]()


def _top_help() -> str:
    run_help = build_run_parser().format_help()
    commands = "\n".join(f"  {name:<9} {COMMAND_HELP[name]}" for name in COMMANDS)
    return (
        "usage: dreaming run [options]\n"
        "       python run_dream.py [options]\n"
        "       python run_dream.py <command> [options]\n\n"
        "Commands:\n"
        + commands
        + "\n\n"
        "Configuration precedence: CLI flag > environment variable > project .env > default.\n"
        "Offline commands (context, usage, export, versions, status, nightly --dry-run) need no "
        "DREAMING_API_KEY and make no network requests; estimate needs the model settings "
        "(for pricing) but no API key.\n"
        "See docs/configuration.md for every option and scenario examples.\n\n"
        + run_help
    )


def parse_cli(argv: Sequence[str]) -> dict[str, str | None]:
    """Parse the ``run`` command options (backward compatible parse used by tests)."""
    args = list(argv)
    if args and args[0] == "run":
        args = args[1:]
    parser = build_run_parser()
    namespace = parser.parse_args(args)
    return {
        spec.key: getattr(namespace, spec.key, None)
        for spec in CONFIG_SPECS
        if spec.cli_flag_for("run")
    }


def _cli_values_for(command: str, namespace: argparse.Namespace) -> dict[str, Any]:
    return {
        spec.key: getattr(namespace, spec.key, None)
        for spec in CONFIG_SPECS
        if spec.cli_flag_for(command)
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(_top_help())
        return EXIT_OK
    if args and args[0] == "--version":
        print(f"dreaming {__version__}")
        return EXIT_OK
    if args and args[0] == "help":
        if len(args) > 1 and args[1] in COMMANDS:
            build_parser(args[1]).print_help()
        else:
            print(_top_help())
        return EXIT_OK

    command = args[0] if args and args[0] in COMMANDS else "run"
    command_args = args[1:] if args and args[0] in COMMANDS else args
    parser = build_parser(command)
    try:
        namespace = parser.parse_args(command_args)
    except SystemExit as exc:  # argparse already printed help/usage
        if exc.code is None:
            return EXIT_OK
        return exc.code if isinstance(exc.code, int) else EXIT_CONFIG

    try:
        if command == "export":
            from .exporters.command import run_export

            try:
                export_config = resolve_config(
                    cli={}, require_api_key=False, require_models=False
                )
            except ConfigError as exc:
                print("Configuration error:", file=sys.stderr)
                for error in exc.errors:
                    print(f"  - {error}", file=sys.stderr)
                return EXIT_CONFIG
            return run_export(
                source_name=namespace.from_source,
                source_path=namespace.source_path,
                out_dir=namespace.out_dir,
                since_text=namespace.since_text,
                settle_seconds=namespace.settle_seconds,
                secret_redaction=(export_config.export_secret_redaction == "enabled"),
            )

        cli_values = _cli_values_for(command, namespace)
        require_key = command in ("run", "reader") or (
            command == "nightly" and not bool(getattr(namespace, "dry_run", False))
        )
        require_models = require_key or command == "estimate"
        try:
            config = resolve_config(
                cli=cli_values,
                require_api_key=require_key,
                require_models=require_models,
            )
        except ConfigError as exc:
            print("Configuration error:", file=sys.stderr)
            for error in exc.errors:
                print(f"  - {error}", file=sys.stderr)
            return EXIT_CONFIG

        if command == "run":
            return Orchestrator(config).run()
        if command == "context":
            from .context import run_context

            return run_context(config, out_path=getattr(namespace, "out_path", None))
        if command == "reader":
            from .reader import run_reader

            return run_reader(
                config,
                namespace.question,
                inject=not bool(getattr(namespace, "no_inject", False)),
            )
        if command == "usage":
            from .usage import run_usage

            return run_usage(
                config,
                source=getattr(namespace, "source_path", None),
                window_days=getattr(namespace, "window_days", None),
                out_path=getattr(namespace, "out_path", None),
            )
        if command == "nightly":
            from .nightly import run_nightly

            return run_nightly(
                config,
                since_text=getattr(namespace, "since", None),
                from_source=getattr(namespace, "from_source", None),
                source_path=getattr(namespace, "source_path", None),
                dry_run=bool(getattr(namespace, "dry_run", False)),
                transcripts_explicit=getattr(namespace, "transcripts", None) is not None,
            )
        if command == "versions":
            from .versions import run_versions

            return run_versions(namespace, config)
        if command == "estimate":
            from .estimate import run_estimate

            return run_estimate(
                config,
                from_source=getattr(namespace, "from_source", None),
                source_path=getattr(namespace, "source_path", None),
                since_text=getattr(namespace, "since", None),
                settle_seconds=getattr(namespace, "settle_seconds", None),
                transcripts_explicit=getattr(namespace, "transcripts", None) is not None,
            )
        if command == "status":
            from .status import DEFAULT_LAST, run_status

            return run_status(
                config,
                last=namespace.last if getattr(namespace, "last", None) is not None else DEFAULT_LAST,
                kind=getattr(namespace, "kind", "all") or "all",
                as_json=bool(getattr(namespace, "as_json", False)),
                html=bool(getattr(namespace, "html", False)),
            )
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # last-resort guard; expected failures are handled above
        print(f"Unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"Error: unknown command {command!r}.", file=sys.stderr)
    return EXIT_CONFIG
