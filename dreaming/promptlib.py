"""Prompt templates and filling (single pass, unknown placeholders left intact)."""

from __future__ import annotations

import re
from pathlib import Path

from .config import Config

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

ANALYZER_NAME = "transcript-analyzer"
ORGANIZER_NAME = "memory-organizer"

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def load_prompt(name: str) -> str:
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")


def fill(template: str, **values: object) -> str:
    """Replace only the named ``{placeholder}`` tokens in one pass (JSON braces survive)."""

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(values[key]) if key in values else match.group(0)

    return _PLACEHOLDER.sub(repl, template)


def build_lead_system(config: Config) -> str:
    system = load_prompt("lead_system")
    api = fill(
        load_prompt("engine_api"),
        max_concurrency=config.max_concurrency,
        run_timeout_minutes=config.run_timeout_minutes,
    )
    return system.rstrip() + "\n\n" + api.strip() + "\n"


def build_analyzer_system(config: Config, memory_dir: Path, run_preferences: str = "") -> str:
    return fill(
        load_prompt("analyzer_system"),
        mem_dir=str(memory_dir),
        run_preferences=run_preferences,
    )


def build_organizer_system(config: Config, memory_dir: Path, run_preferences: str = "") -> str:
    return fill(
        load_prompt("organizer_system"),
        mem_dir=str(memory_dir),
        run_preferences=run_preferences,
    )


def build_work_request(
    config: Config, memory_dir: Path, input_paths: list[str], analyzer_name: str = ANALYZER_NAME,
    organizer_name: str = ORGANIZER_NAME,
) -> str:
    return fill(
        load_prompt("work_request"),
        mem_dir=str(memory_dir),
        input_paths="\n".join(input_paths),
        analyzer_name=analyzer_name,
        organizer_name=organizer_name,
        group_size=config.group_size,
    )
