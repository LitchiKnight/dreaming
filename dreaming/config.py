"""Single configuration table for dreaming.

Precedence: CLI flag > environment variable > project .env file > default value.
Every tunable option is defined once in ``CONFIG_SPECS``; the CLI parser, validation,
redacted display, ``.env.example`` and ``docs/configuration.md`` are all derived from
or checked against this table.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ConfigSpec:
    key: str
    cli: str | None
    env: str
    kind: str  # "secret" | "str" | "path" | "int" | "float" | "enum"
    default: Any
    range_text: str
    description: str
    example: str
    choices: tuple[str, ...] | None = None
    min_value: float | None = None
    max_value: float | None = None
    min_exclusive: bool = False
    sensitive: bool = False
    # Subcommands on which this option's CLI flag is accepted (None = no CLI flag).
    commands: tuple[str, ...] | None = None
    # Per-subcommand CLI flags when one option uses different flag names per command.
    cli_by_command: dict[str, str] | None = None
    # Extra accepted aliases for the primary CLI flag.
    cli_aliases: tuple[str, ...] = ()

    def cli_flag_for(self, command: str) -> str | None:
        """The CLI flag accepting this option for ``command`` (or None)."""
        if self.cli_by_command is not None:
            return self.cli_by_command.get(command)
        if self.cli and (self.commands is None or command in self.commands):
            return self.cli
        return None

    def cli_label(self) -> str:
        """CLI flag cell for docs/help."""
        if self.cli_by_command:
            return "; ".join(f"{cmd}: {flag}" for cmd, flag in self.cli_by_command.items())
        return self.cli or "—"

    def cli_aliases_for(self, command: str) -> tuple[str, ...]:
        flag = self.cli_flag_for(command)
        if flag == self.cli and self.cli_aliases:
            return self.cli_aliases
        return ()


CONFIG_SPECS: tuple[ConfigSpec, ...] = (
    ConfigSpec(
        key="api_key",
        cli=None,
        env="DEEPSEEK_API_KEY",
        kind="secret",
        default=None,
        range_text="required (non-empty)",
        description=(
            "DeepSeek API key. Read from the environment or the project .env file only; "
            "it is redacted in terminal output and reports and must never be committed."
        ),
        example="your-deepseek-api-key",
        sensitive=True,
    ),
    ConfigSpec(
        key="base_url",
        cli="--base-url",
        env="DEEPSEEK_BASE_URL",
        kind="str",
        default="https://api.deepseek.com",
        range_text="http:// or https:// URL",
        description=(
            "DeepSeek OpenAI-compatible API base URL. Use https://api.deepseek.com "
            "(the root, without any protocol-compatibility sub-path)."
        ),
        example="https://api.deepseek.com",
        commands=("run", "nightly", "reader"),
    ),
    ConfigSpec(
        key="transcripts",
        cli="--transcripts",
        env="DREAMING_TRANSCRIPTS",
        kind="path",
        default="example_data/memory_distill/transcripts",
        range_text="directory path (relative paths resolve against the project root)",
        description=(
            "Directory of input transcript files (.txt, .log, .json, .jsonl, .md). "
            "Files are read-only."
        ),
        example="example_data/memory_distill/transcripts",
        commands=("run", "nightly", "estimate"),
    ),
    ConfigSpec(
        key="memory_dir",
        cli="--memory-dir",
        env="DREAMING_MEMORY_DIR",
        kind="path",
        default="memory_store",
        range_text="directory path (relative paths resolve against the project root)",
        description=(
            "Local wiki-style memory directory (Markdown files + _index.md). "
            "Created if missing; updated incrementally on later runs."
        ),
        example="memory_store",
        commands=("run", "nightly", "context", "reader", "versions"),
    ),
    ConfigSpec(
        key="records_dir",
        cli="--records-dir",
        env="DREAMING_RECORDS_DIR",
        kind="path",
        default="records",
        range_text="directory path (relative paths resolve against the project root)",
        description=(
            "Root directory for per-run record folders (git-ignored). Each run creates "
            "records/<UTC timestamp>/."
        ),
        example="records",
        commands=("run", "nightly", "versions"),
    ),
    ConfigSpec(
        key="lead_model",
        cli=None,
        env="DREAMING_LEAD_MODEL",
        kind="str",
        default="deepseek-v4-pro",
        range_text="non-empty model name",
        description="Model for the lead agent that writes and starts the workflow.",
        example="deepseek-v4-pro",
    ),
    ConfigSpec(
        key="analyzer_model",
        cli=None,
        env="DREAMING_ANALYZER_MODEL",
        kind="str",
        default="deepseek-flash",
        range_text="non-empty model name",
        description="Model for transcript-analyzer agent threads (one per transcript).",
        example="deepseek-flash",
    ),
    ConfigSpec(
        key="organizer_model",
        cli=None,
        env="DREAMING_ORGANIZER_MODEL",
        kind="str",
        default="deepseek-flash",
        range_text="non-empty model name",
        description="Model for the single memory-organizer thread run after all analyzers.",
        example="deepseek-flash",
    ),
    ConfigSpec(
        key="node_bin",
        cli=None,
        env="DREAMING_NODE_BIN",
        kind="str",
        default=None,
        range_text="existing Node.js (v22+) executable path or command name; unset = auto-detect",
        description=(
            "Node.js (v22 or newer) executable used to run workflow scripts in the sandbox. "
            "When unset, the engine looks for node on PATH, then common install locations."
        ),
        example="/opt/homebrew/bin/node",
    ),
    ConfigSpec(
        key="max_concurrency",
        cli="--max-concurrency",
        env="DREAMING_MAX_CONCURRENCY",
        kind="int",
        default=64,
        range_text="1–64",
        description=(
            "Maximum number of agent threads running at the same time in the workflow "
            "engine; extra step.agent calls queue until a slot frees."
        ),
        example="8",
        min_value=1,
        max_value=64,
        commands=("run", "nightly"),
    ),
    ConfigSpec(
        key="group_size",
        cli="--group-size",
        env="DREAMING_GROUP_SIZE",
        kind="int",
        default=20,
        range_text="1–500",
        description=(
            "Group size written into the work request sent to the lead "
            '("groups of about N"); the lead shapes the workflow script around it.'
        ),
        example="5",
        min_value=1,
        max_value=500,
        commands=("run", "nightly"),
    ),
    ConfigSpec(
        key="run_timeout_minutes",
        cli="--run-timeout-minutes",
        env="DREAMING_RUN_TIMEOUT_MINUTES",
        kind="int",
        default=180,
        range_text="1–1440",
        description=(
            "Timeout in minutes for one workflow run; on timeout the sandbox process is "
            "terminated and queued or running threads are cancelled."
        ),
        example="180",
        min_value=1,
        max_value=1440,
        commands=("run", "nightly"),
    ),
    ConfigSpec(
        key="budget_usd",
        cli="--budget-usd",
        env="DREAMING_BUDGET_USD",
        kind="float",
        default=5.0,
        range_text="> 0 and ≤ 10000",
        description=(
            "Estimated-cost ceiling in USD for the whole run (lead + all agent threads). "
            "No new LLM request is sent once the estimated cost reaches it."
        ),
        example="5",
        min_value=0.0,
        max_value=10000.0,
        min_exclusive=True,
        commands=("run", "nightly", "reader", "estimate"),
    ),
    ConfigSpec(
        key="thinking",
        cli="--thinking",
        env="DREAMING_THINKING",
        kind="enum",
        default="enabled",
        range_text="enabled | disabled",
        description=(
            "DeepSeek thinking mode for every request. With tools, reasoning_content is "
            "sent back with the assistant history; disabled lowers cost."
        ),
        example="enabled",
        choices=("enabled", "disabled"),
        commands=("run", "nightly", "reader"),
    ),
    ConfigSpec(
        key="context_max_chars",
        cli=None,
        env="DREAMING_CONTEXT_MAX_CHARS",
        kind="int",
        default=4096,
        range_text="512–1,000,000",
        description=(
            "Maximum length in characters of the memory context text built by `context` "
            "(`--max-chars`) and injected into the reader system prompt "
            "(`--inject-max-chars`). The whole output always stays within the limit."
        ),
        example="4096",
        min_value=512,
        max_value=1_000_000,
        cli_by_command={"context": "--max-chars", "reader": "--inject-max-chars"},
    ),
    ConfigSpec(
        key="reader_model",
        cli="--reader-model",
        env="DREAMING_READER_MODEL",
        kind="str",
        default="deepseek-flash",
        range_text="non-empty model name",
        description="Model for the read-only `reader` project-assistant session.",
        example="deepseek-flash",
        commands=("reader",),
    ),
    ConfigSpec(
        key="reader_max_turns",
        cli="--reader-max-turns",
        env="DREAMING_READER_MAX_TURNS",
        kind="int",
        default=12,
        range_text="1–100",
        description=(
            "Maximum model turns for the `reader` session (CLI alias: --max-turns); when "
            "the reader has not answered by then it fails with exit code 1."
        ),
        example="12",
        min_value=1,
        max_value=100,
        commands=("reader",),
        cli_aliases=("--max-turns",),
    ),
    ConfigSpec(
        key="nightly_state_file",
        cli="--nightly-state-file",
        env="DREAMING_NIGHTLY_STATE_FILE",
        kind="path",
        default="~/.cache/dreaming/nightly.json",
        range_text="file path (written 0600, atomic)",
        description=(
            "State file for `nightly`: remembers the last successful run start (window "
            "since), status and exit code. Created on first non-dry run; a corrupt file "
            "is a configuration error (exit 2)."
        ),
        example="~/.cache/dreaming/nightly.json",
        commands=("nightly",),
    ),
    ConfigSpec(
        key="nightly_log_dir",
        cli="--nightly-log-dir",
        env="DREAMING_NIGHTLY_LOG_DIR",
        kind="path",
        default="~/.cache/dreaming/nightly",
        range_text="directory path (created 0700; log files 0600)",
        description=(
            "Directory for `nightly` run logs (one <UTC timestamp>.log per non-dry run, "
            "never pruned automatically; may contain transcript/memory excerpts)."
        ),
        example="~/.cache/dreaming/nightly",
        commands=("nightly",),
    ),
    ConfigSpec(
        key="versions_dir",
        cli="--versions-dir",
        env="DREAMING_VERSIONS_DIR",
        kind="path",
        default="memory_versions",
        range_text="directory path (relative paths resolve against the project root; git-ignored)",
        description=(
            "Memory version store directory: content-addressed blobs, versions.jsonl "
            "records/snapshots, audit.jsonl and a lock file."
        ),
        example="memory_versions",
        commands=("run", "nightly", "versions"),
    ),
    ConfigSpec(
        key="version_retention_days",
        cli="--version-retention-days",
        env="DREAMING_VERSION_RETENTION_DAYS",
        kind="int",
        default=30,
        range_text="1–3650",
        description=(
            "Days to keep memory versions; older version records and unreferenced blobs "
            "are pruned at the end of every run and on every `versions` command."
        ),
        example="30",
        min_value=1,
        max_value=3650,
        commands=("run", "nightly", "versions"),
    ),
)

SPECS_BY_KEY: dict[str, ConfigSpec] = {s.key: s for s in CONFIG_SPECS}


class ConfigError(ValueError):
    """Raised when configuration values are missing, malformed or out of range."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


@dataclass(frozen=True)
class Config:
    api_key: str | None = field(repr=False)
    base_url: str
    transcripts: Path
    memory_dir: Path
    records_dir: Path
    lead_model: str
    analyzer_model: str
    organizer_model: str
    max_concurrency: int
    group_size: int
    run_timeout_minutes: int
    budget_usd: float
    thinking: str
    context_max_chars: int = 4096
    reader_model: str = "deepseek-flash"
    reader_max_turns: int = 12
    nightly_state_file: Path = field(default_factory=lambda: Path.home() / ".cache" / "dreaming" / "nightly.json")
    nightly_log_dir: Path = field(default_factory=lambda: Path.home() / ".cache" / "dreaming" / "nightly")
    versions_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "memory_versions")
    version_retention_days: int = 30
    node_bin: str | None = None
    sources: dict[str, str] = field(default_factory=dict, compare=False, repr=False)
    project_root: Path = field(default=PROJECT_ROOT, compare=False, repr=False)

    @property
    def run_timeout_s(self) -> float:
        return float(self.run_timeout_minutes) * 60.0

    def model_for_role(self, role: str) -> str:
        return {
            "lead": self.lead_model,
            "analyzer": self.analyzer_model,
            "organizer": self.organizer_model,
        }[role]

    def display_dict(self) -> dict[str, Any]:
        """Effective configuration safe for terminal output and reports (secrets masked)."""
        out: dict[str, Any] = {}
        for spec in CONFIG_SPECS:
            value = getattr(self, spec.key)
            if spec.sensitive:
                out[spec.key] = "<redacted>" if value else "<missing>"
            elif value is None:
                out[spec.key] = "<auto>"
            elif isinstance(value, Path):
                out[spec.key] = str(value)
            else:
                out[spec.key] = value
        return out

    def display_items(self) -> list[tuple[str, Any, str]]:
        """(name, masked value, source) rows in spec order for printing."""
        rows = []
        for spec in CONFIG_SPECS:
            value = getattr(self, spec.key)
            if spec.sensitive:
                shown = "<redacted>" if value else "<missing>"
            elif value is None:
                shown = "<auto>"
            elif isinstance(value, Path):
                shown = str(value)
            else:
                shown = value
            rows.append((spec.key, shown, self.sources.get(spec.key, "default")))
        return rows


# ---------------------------------------------------------------------------
# .env parsing and resolution
# ---------------------------------------------------------------------------

_ENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file (comments, quotes and ``export`` supported)."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match:
            continue
        name, value = match.group(1), match.group(2).strip()
        if value and value[0] in ("'", '"'):
            quote = value[0]
            inner = value[1:]
            out_chars: list[str] = []
            escaped = False
            index = 0
            while index < len(inner):
                ch = inner[index]
                if quote == '"' and ch == "\\" and index + 1 < len(inner):
                    nxt = inner[index + 1]
                    out_chars.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, "\\" + nxt))
                    index += 2
                    continue
                if ch == quote:
                    break
                out_chars.append(ch)
                index += 1
            value = "".join(out_chars)
        else:
            # strip an unquoted trailing comment introduced by whitespace + '#'
            hash_at = value.find(" #")
            if hash_at != -1:
                value = value[:hash_at].rstrip()
        values[name] = value
    return values


def load_dotenv(path: Path) -> dict[str, str]:
    try:
        return parse_dotenv_text(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError:
        return {}


def _source_names(spec: ConfigSpec) -> str:
    names = [spec.env]
    if spec.cli:
        names.insert(0, spec.cli)
    return " / ".join(names)


def _parse_value(spec: ConfigSpec, raw: Any, source: str, project_root: Path, errors: list[str]) -> Any:
    label = f"{_source_names(spec)} (from {source})"
    if spec.kind == "secret":
        if raw is None:
            errors.append(
                f"{spec.env} is required but is not set. Set it in the environment or in "
                f"{project_root / '.env'} (see docs/configuration.md)."
            )
            return None
        value = str(raw).strip()
        if not value:
            errors.append(f"{label}: value must not be empty.")
            return None
        return value

    if raw is None:
        return None  # optional option left unset (for example node_bin)

    if not isinstance(raw, str):
        raw = str(raw)
    text = raw.strip()

    if spec.kind in ("str", "enum"):
        if not text:
            if spec.kind == "str" and spec.default is None:
                return None  # optional option left blank -> unset (auto)
            errors.append(f"{label}: value must not be empty.")
            return None
        if spec.kind == "enum":
            value = text.lower()
            if value not in (spec.choices or ()):
                allowed = " | ".join(spec.choices or ())
                errors.append(f"{label}: invalid value {raw!r}; expected one of: {allowed}.")
                return None
            return value
        return text

    if spec.kind == "path":
        if not text:
            errors.append(f"{label}: path must not be empty.")
            return None
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = project_root / p
        return p.resolve()

    if spec.kind == "int":
        if not re.fullmatch(r"[+-]?\d+", text):
            errors.append(f"{label}: {raw!r} is not an integer.")
            return None
        value = int(text)
        return _check_range(spec, value, label, errors)

    if spec.kind == "float":
        try:
            value = float(text)
        except ValueError:
            errors.append(f"{label}: {raw!r} is not a number.")
            return None
        if math.isnan(value) or math.isinf(value):
            errors.append(f"{label}: value must be a finite number.")
            return None
        return _check_range(spec, value, label, errors)

    errors.append(f"internal error: unknown config kind {spec.kind!r}")
    return None


def _check_range(spec: ConfigSpec, value: float, label: str, errors: list[str]) -> Any:
    if spec.min_value is not None:
        if spec.min_exclusive and value <= spec.min_value:
            errors.append(f"{label}: {value} is out of range; must be {spec.range_text}.")
            return None
        if not spec.min_exclusive and value < spec.min_value:
            errors.append(f"{label}: {value} is out of range; must be {spec.range_text}.")
            return None
    if spec.max_value is not None and value > spec.max_value:
        errors.append(f"{label}: {value} is out of range; must be {spec.range_text}.")
        return None
    return value


def resolve_config(
    cli: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    dotenv: Mapping[str, str] | None = None,
    project_root: Path | None = None,
    *,
    require_api_key: bool = True,
) -> Config:
    """Resolve and validate the effective configuration.

    ``cli`` is keyed by spec key; values are raw strings (or None when the flag was
    not passed). Raises ConfigError collecting every invalid option. When
    ``require_api_key`` is False (offline commands), a missing/blank API key is
    allowed and resolved to None.
    """
    cli = cli or {}
    environ = os.environ if environ is None else environ
    project_root = PROJECT_ROOT if project_root is None else Path(project_root)
    if dotenv is None:
        dotenv = load_dotenv(project_root / ".env")

    errors: list[str] = []
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}

    for spec in CONFIG_SPECS:
        cli_value = cli.get(spec.key)
        if cli_value is not None:
            raw, source = cli_value, "cli"
        elif spec.env in environ:
            raw, source = environ[spec.env], "env"
        elif spec.env in dotenv:
            raw, source = dotenv[spec.env], "dotenv"
        else:
            raw, source = spec.default, "default"
        sources[spec.key] = source
        if spec.kind == "secret" and not require_api_key:
            if raw is None or not str(raw).strip():
                values[spec.key] = None
                continue
            values[spec.key] = str(raw).strip()
            continue
        parsed = _parse_value(spec, raw, source, project_root, errors)
        if parsed is not None:
            values[spec.key] = parsed

    base_url = values.get("base_url")
    if isinstance(base_url, str) and base_url:
        if not re.match(r"^https?://[^\s/]+", base_url):
            errors.append(
                f"base_url ({base_url!r}): must be an http:// or https:// URL "
                f"(for example https://api.deepseek.com)."
            )
            values.pop("base_url", None)

    if errors:
        raise ConfigError(errors)

    return Config(
        api_key=values.get("api_key"),
        base_url=values["base_url"],
        transcripts=values["transcripts"],
        memory_dir=values["memory_dir"],
        records_dir=values["records_dir"],
        lead_model=values["lead_model"],
        analyzer_model=values["analyzer_model"],
        organizer_model=values["organizer_model"],
        max_concurrency=values["max_concurrency"],
        group_size=values["group_size"],
        run_timeout_minutes=values["run_timeout_minutes"],
        budget_usd=values["budget_usd"],
        thinking=values["thinking"],
        context_max_chars=values["context_max_chars"],
        reader_model=values["reader_model"],
        reader_max_turns=values["reader_max_turns"],
        nightly_state_file=values["nightly_state_file"],
        nightly_log_dir=values["nightly_log_dir"],
        versions_dir=values["versions_dir"],
        version_retention_days=values["version_retention_days"],
        node_bin=values.get("node_bin"),
        sources=sources,
        project_root=project_root,
    )


def redact_secret(text: str, secret: str | None) -> str:
    """Remove any occurrence of ``secret`` from ``text`` before it is logged or raised."""
    if not secret or not text:
        return text
    return text.replace(secret, "<redacted>")
