"""Command line entry point: ``python run_dream.py`` or ``python -m dreaming run``."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from . import __version__
from .config import CONFIG_SPECS, ConfigError, resolve_config
from .orchestrator import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, Orchestrator


def build_run_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreaming run",
        description=(
            "Dream over transcripts with DeepSeek: a lead agent writes and starts a workflow, "
            "analyzer threads distill transcripts into a wiki-style memory directory, then one "
            "organizer tidies it. All LLM calls go to the DeepSeek OpenAI-compatible API."
        ),
    )
    for spec in CONFIG_SPECS:
        if not spec.cli:
            continue
        flag = spec.cli
        default_text = f"default: {spec.default}; range: {spec.range_text}"
        parser.add_argument(
            flag,
            dest=spec.key,
            default=None,
            metavar=spec.key.upper(),
            help=(
                f"{spec.description} Environment: {spec.env}. "
                f"[{default_text}]"
            ),
        )
    return parser


def _top_help() -> str:
    run_help = build_run_parser().format_help()
    return (
        "usage: dreaming run [options]\n"
        "       python run_dream.py [options]\n\n"
        "Commands:\n"
        "  run    Dream over transcripts into a memory directory (the only command).\n\n"
        "Configuration precedence: CLI flag > environment variable > project .env > default.\n"
        "See docs/configuration.md for every option and scenario examples.\n\n"
        + run_help
    )


def parse_cli(argv: Sequence[str]) -> dict[str, str | None]:
    args = list(argv)
    if args and args[0] == "run":
        args = args[1:]
    parser = build_run_parser()
    namespace = parser.parse_args(args)
    return {spec.key: getattr(namespace, spec.key, None) for spec in CONFIG_SPECS if spec.cli}


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(_top_help())
        return EXIT_OK
    if args and args[0] == "--version":
        print(f"dreaming {__version__}")
        return EXIT_OK
    if args and args[0] == "help":
        print(_top_help())
        return EXIT_OK
    try:
        cli_values = parse_cli(args)
    except SystemExit as exc:  # argparse already printed a usage error
        code = exc.code if isinstance(exc.code, int) else EXIT_CONFIG
        return code

    try:
        config = resolve_config(cli=cli_values)
    except ConfigError as exc:
        print("Configuration error:", file=sys.stderr)
        for error in exc.errors:
            print(f"  - {error}", file=sys.stderr)
        return EXIT_CONFIG

    try:
        return Orchestrator(config).run()
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # last-resort guard; all expected failures are handled above
        print(f"Unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE
