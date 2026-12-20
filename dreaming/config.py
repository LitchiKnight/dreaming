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
INSTRUCTIONS_MAX_CHARS = 4000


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
    # Maximum length in characters for string values (after trimming).
    max_length: int | None = None
    # Override for how the default value is shown in docs (optional/unset options).
    default_display: str | None = None

    def default_doc(self) -> str:
        """Default value cell for docs/help."""
        if self.default_display is not None:
            return self.default_display
        if self.default is None:
            return "— (required)" if self.sensitive else "— (auto-detect)"
        if isinstance(self.default, float) and self.default.is_integer():
            return str(int(self.default))
        return str(self.default)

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
        env="DREAMING_API_KEY",
        kind="secret",
        default=None,
        range_text="required (non-empty)",
        description=(
            "API key for the configured OpenAI-compatible LLM API. "
            "Read from the environment or the project .env file only; "
            "it is redacted in terminal output and reports and must never be committed."
        ),
        example="your-deepseek-api-key",
        sensitive=True,
    ),
    ConfigSpec(
        key="base_url",
        cli="--base-url",
        env="DREAMING_BASE_URL",
        kind="str",
        default=None,
        range_text="http:// or https:// URL (required for commands that call the LLM)",
        description=(
            "Base URL of the OpenAI-compatible LLM API. Required for commands that call "
            "the LLM (`run`, `reader`, non-dry-run `nightly`); no default — set it, for "
            "example https://api.deepseek.com. Use the root, without any "
            "protocol-compatibility sub-path."
        ),
        example="https://api.deepseek.com",
        default_display="— (required)",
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
        commands=("run", "nightly", "context", "reader", "versions", "status"),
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
        commands=("run", "nightly", "versions", "status"),
    ),
    ConfigSpec(
        key="lead_model",
        cli=None,
        env="DREAMING_LEAD_MODEL",
        kind="str",
        default=None,
        range_text="non-empty model name",
        description=(
            "Model for the lead agent that writes and starts the workflow. Required for "
            "commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for "
            "`estimate`; no default."
        ),
        example="deepseek-v4-pro",
        default_display="— (required)",
    ),
    ConfigSpec(
        key="analyzer_model",
        cli=None,
        env="DREAMING_ANALYZER_MODEL",
        kind="str",
        default=None,
        range_text="non-empty model name",
        description=(
            "Model for transcript-analyzer agent threads (one per transcript). Required for "
            "commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for "
            "`estimate`; no default."
        ),
        example="deepseek-flash",
        default_display="— (required)",
    ),
    ConfigSpec(
        key="organizer_model",
        cli=None,
        env="DREAMING_ORGANIZER_MODEL",
        kind="str",
        default=None,
        range_text="non-empty model name",
        description=(
            "Model for the single memory-organizer thread run after all analyzers. Required "
            "for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and "
            "for `estimate`; no default."
        ),
        example="deepseek-flash",
        default_display="— (required)",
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
            "Thinking mode for every request (DeepSeek-style thinking parameter). With tools, "
            "reasoning_content is sent back with the assistant history; disabled lowers cost."
        ),
        example="enabled",
        choices=("enabled", "disabled"),
        commands=("run", "nightly", "reader"),
    ),
    ConfigSpec(
        key="context_max_entries",
        cli=None,
        env="DREAMING_CONTEXT_MAX_ENTRIES",
        kind="int",
        default=5,
        range_text="1–500",
        description=(
            "Maximum number of memory entries in `context` output and `reader` default "
            "injection, counted by `_index.md` `[[slug]] — description` entry lines; each "
            "entry is output in full without truncating its description."
        ),
        example="5",
        min_value=1,
        max_value=500,
        cli_by_command={"context": "--max-entries", "reader": "--inject-max-entries"},
    ),
    ConfigSpec(
        key="context_ranking",
        cli=None,
        env="DREAMING_CONTEXT_RANKING",
        kind="enum",
        default="enabled",
        range_text="enabled | disabled",
        description=(
            "Rank memory index entries in `context` output and `reader` injection by "
            "usage frequency plus structural importance (enabled), or keep the original "
            "`_index.md` order and grouping limited to the first `context_max_entries` "
            "entries (disabled; byte-for-byte when the index fits). `usage` still works "
            "when disabled."
        ),
        example="enabled",
        choices=("enabled", "disabled"),
        cli_by_command={"context": "--context-ranking", "reader": "--context-ranking"},
    ),
    ConfigSpec(
        key="usage_stats_file",
        cli=None,
        env="DREAMING_USAGE_STATS_FILE",
        kind="path",
        default="~/.cache/dreaming/memory_usage.json",
        range_text="file path (written 0600, atomic)",
        description=(
            "Aggregated memory usage statistics written by `usage` and read by "
            "`context`/`reader` for usage-based ranking (only slugs, counts, weighted "
            "scores and timestamps; never transcript text)."
        ),
        example="~/.cache/dreaming/memory_usage.json",
    ),
    ConfigSpec(
        key="context_state_file",
        cli=None,
        env="DREAMING_CONTEXT_STATE_FILE",
        kind="path",
        default="~/.cache/dreaming/context_refresh.json",
        range_text="file path (written 0600, atomic)",
        description=(
            "State file written by `context --out FILE` for every success/failure exit "
            "(schema `dreaming.context_refresh/v1`) and read read-only by `status` / the "
            "dashboard to surface the latest context refresh. Not written by plain "
            "stdout `context`."
        ),
        example="~/.cache/dreaming/context_refresh.json",
    ),
    ConfigSpec(
        key="reader_model",
        cli="--reader-model",
        env="DREAMING_READER_MODEL",
        kind="str",
        default=None,
        range_text="non-empty model name",
        description=(
            "Model for the read-only `reader` project-assistant session. Required for "
            "commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for "
            "`estimate`; no default."
        ),
        example="deepseek-flash",
        default_display="— (required)",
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
        commands=("nightly", "status"),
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
        commands=("nightly", "status"),
    ),
    ConfigSpec(
        key="nightly_history_file",
        cli="--nightly-history-file",
        env="DREAMING_NIGHTLY_HISTORY_FILE",
        kind="path",
        default="~/.cache/dreaming/nightly_history.jsonl",
        range_text="file path (append-only JSONL; written 0600, directory 0700)",
        description=(
            "Nightly run history (one JSON line per non-dry-run nightly, schema "
            "dreaming.nightly_history/v1: ok/nothing/failed, window, counts, duration, "
            "reason). Append-only, never pruned; dry-run writes nothing."
        ),
        example="~/.cache/dreaming/nightly_history.jsonl",
        commands=("nightly", "status"),
    ),
    ConfigSpec(
        key="dashboard_html",
        cli="--dashboard-html",
        env="DREAMING_DASHBOARD_HTML",
        kind="path",
        default="records/dashboard.html",
        range_text="file path (relative paths resolve against the project root; written 0600, atomic)",
        description=(
            "Self-contained HTML monitoring dashboard rebuilt after every non-dry-run "
            "nightly and by `status --html` (inline CSS/JS/SVG, no external resources)."
        ),
        example="records/dashboard.html",
        commands=("nightly", "status"),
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
        commands=("run", "nightly", "versions", "status"),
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
    ConfigSpec(
        key="instructions",
        cli="--instructions",
        env="DREAMING_INSTRUCTIONS",
        kind="str",
        default=None,
        range_text="≤ 4,000 characters after trimming; blank = unset",
        description=(
            "Optional memory-owner run preferences (what to keep or emphasize and how to "
            "organize memory). Injected only into the analyzer and organizer system "
            "prompts; does not override the safety and quality rules. Surrounding "
            "whitespace is trimmed; cannot be combined with non-empty instructions_file."
        ),
        example=(
            "This memory helps an assistant work with one person. Organize it around "
            "that person's goals, preferences and standing requests."
        ),
        max_length=INSTRUCTIONS_MAX_CHARS,
        default_display="— (unset)",
        commands=("run", "nightly"),
    ),
    ConfigSpec(
        key="instructions_file",
        cli="--instructions-file",
        env="DREAMING_INSTRUCTIONS_FILE",
        kind="path",
        default=None,
        range_text=(
            "file path (UTF-8; blank file = unset; missing, unreadable or non-UTF-8 = "
            "configuration error)"
        ),
        description=(
            "Path to a UTF-8 file holding the run preferences text (trimmed; a blank file "
            "is treated as unset and recorded as no instructions_file; ≤ 4,000 "
            "characters). Cannot be combined with non-empty instructions."
        ),
        example="instructions.txt",
        default_display="— (unset)",
        commands=("run", "nightly"),
    ),
    ConfigSpec(
        key="export_secret_redaction",
        cli=None,
        env="DREAMING_EXPORT_SECRET_REDACTION",
        kind="enum",
        default="enabled",
        range_text="enabled | disabled",
        description=(
            "High-confidence secret redaction for exported transcripts (`export` / "
            "`nightly --from`) and transcript text sent to the LLM (`run` / `nightly`): "
            "matching values are replaced with `[REDACTED]`; source files are never "
            "modified. `disabled` restores the old behavior (no redaction). Only "
            "high-confidence patterns are matched, so narrowing the source and never "
            "printing secrets in sessions is still required."
        ),
        example="enabled",
        choices=("enabled", "disabled"),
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
    base_url: str | None
    transcripts: Path
    memory_dir: Path
    records_dir: Path
    lead_model: str | None
    analyzer_model: str | None
    organizer_model: str | None
    max_concurrency: int
    group_size: int
    run_timeout_minutes: int
    budget_usd: float
    thinking: str
    context_max_entries: int = 5
    context_ranking: str = "enabled"
    usage_stats_file: Path = field(
        default_factory=lambda: Path.home() / ".cache" / "dreaming" / "memory_usage.json"
    )
    reader_model: str | None = None
    context_state_file: Path = field(
        default_factory=lambda: Path.home() / ".cache" / "dreaming" / "context_refresh.json"
    )
    reader_max_turns: int = 12
    nightly_state_file: Path = field(default_factory=lambda: Path.home() / ".cache" / "dreaming" / "nightly.json")
    nightly_log_dir: Path = field(default_factory=lambda: Path.home() / ".cache" / "dreaming" / "nightly")
    nightly_history_file: Path = field(
        default_factory=lambda: Path.home() / ".cache" / "dreaming" / "nightly_history.jsonl"
    )
    dashboard_html: Path = field(default_factory=lambda: PROJECT_ROOT / "records" / "dashboard.html")
    versions_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "memory_versions")
    version_retention_days: int = 30
    node_bin: str | None = None
    instructions: str = ""
    instructions_file: Path | None = None
    export_secret_redaction: str = "enabled"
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
        """Effective configuration safe for terminal output and reports (secrets masked).

        Long free-form values such as ``instructions`` are summarized rather than dumped;
        ``record_dict()`` keeps the full resolved instructions for ``run_config.json``.
        """
        out: dict[str, Any] = {}
        for spec in CONFIG_SPECS:
            out[spec.key] = _display_value(spec, getattr(self, spec.key))
        return out

    def display_items(self) -> list[tuple[str, Any, str]]:
        """(name, masked value, source) rows in spec order for printing."""
        rows = []
        for spec in CONFIG_SPECS:
            value = getattr(self, spec.key)
            rows.append(
                (spec.key, _display_value(spec, value), self.sources.get(spec.key, "default"))
            )
        return rows

    def record_dict(self) -> dict[str, Any]:
        """Configuration recorded in ``run_config.json`` (full resolved instructions)."""
        out = self.display_dict()
        out["instructions"] = self.instructions or ""
        out["instructions_file"] = str(self.instructions_file) if self.instructions_file else ""
        return out


def _display_value(spec: ConfigSpec, value: Any) -> Any:
    if spec.sensitive:
        return "<redacted>" if value else "<missing>"
    if spec.key == "instructions":
        return f"<set: {len(value)} chars>" if value else "<unset>"
    if spec.key == "instructions_file":
        return str(value) if value else "<unset>"
    if spec.key in ("base_url", "lead_model", "analyzer_model", "organizer_model", "reader_model"):
        return str(value) if value else "<unset>"
    if value is None:
        return "<auto>"
    if isinstance(value, Path):
        return str(value)
    return value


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
        if spec.max_length is not None and len(text) > spec.max_length:
            errors.append(
                f"{label}: value is {len(text):,} characters; must be at most "
                f"{spec.max_length:,} characters."
            )
            return None
        return text

    if spec.kind == "path":
        if not text:
            if spec.default is None:
                return None  # optional path left blank -> unset
            errors.append(f"{label}: path must not be empty.")
            return None
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = project_root / p
        return p.resolve()

    if spec.kind == "int":
        if not re.fullmatch(r"[+-]?\d+", text):
            errors.append(f"{label}: {raw!r} is not an integer; must be {spec.range_text}.")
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
    require_models: bool | None = None,
) -> Config:
    """Resolve and validate the effective configuration.

    ``cli`` is keyed by spec key; values are raw strings (or None when the flag was
    not passed). Raises ConfigError collecting every invalid option. When
    ``require_api_key`` is False (offline commands), a missing/blank API key is
    allowed and resolved to None. ``require_models`` (default: same as
    ``require_api_key``) requires the four model settings (lead, analyzer,
    organizer, reader); there are no built-in model defaults.
    """
    cli = cli or {}
    environ = os.environ if environ is None else environ
    project_root = PROJECT_ROOT if project_root is None else Path(project_root)
    if dotenv is None:
        dotenv = load_dotenv(project_root / ".env")

    if require_models is None:
        require_models = require_api_key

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

    instructions_text = values.get("instructions")
    instructions_file = values.get("instructions_file")
    file_text: str | None = None
    if instructions_file is not None:
        file_label = (
            f"instructions_file: {_source_names(SPECS_BY_KEY['instructions_file'])} "
            f"(from {sources.get('instructions_file', 'default')})"
        )
        try:
            raw_file_text = instructions_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            errors.append(f"{file_label}: file not found: {instructions_file}.")
        except UnicodeDecodeError as exc:
            errors.append(
                f"{file_label}: file is not valid UTF-8 ({instructions_file}): {exc}."
            )
        except OSError as exc:
            errors.append(
                f"{file_label}: could not read file {instructions_file}: {exc}."
            )
        else:
            stripped_file_text = raw_file_text.strip()
            if len(stripped_file_text) > INSTRUCTIONS_MAX_CHARS:
                errors.append(
                    f"{file_label}: file content is {len(stripped_file_text):,} characters; "
                    f"must be at most {INSTRUCTIONS_MAX_CHARS:,} characters."
                )
            elif stripped_file_text:
                file_text = stripped_file_text
            else:
                # A blank/whitespace-only file is treated as unset, including as an
                # instructions_file value: it is not recorded and never conflicts.
                values.pop("instructions_file", None)

    # Mutual exclusion is decided after parsing both sources: only two non-empty
    # effective values conflict (a blank instructions_file is unset).
    if instructions_text is not None and file_text is not None:
        errors.append(
            "instructions / instructions_file: --instructions (DREAMING_INSTRUCTIONS) "
            "and --instructions-file (DREAMING_INSTRUCTIONS_FILE) cannot both be set; "
            "choose one of the two."
        )
    elif file_text is not None:
        values["instructions"] = file_text
        sources["instructions"] = sources.get("instructions_file", "default")

    base_url = values.get("base_url")
    if isinstance(base_url, str) and base_url:
        if not re.match(r"^https?://[^\s/]+", base_url):
            errors.append(
                f"base_url ({base_url!r}): must be an http:// or https:// URL "
                f"(for example https://api.example.com)."
            )
            values.pop("base_url", None)
    elif require_api_key:
        errors.append(
            "base_url is required but is not set. Pass --base-url, or set "
            f"{SPECS_BY_KEY['base_url'].env} in the environment or in "
            f"{project_root / '.env'} (see docs/configuration.md)."
        )

    if require_models:
        for model_key in ("lead_model", "analyzer_model", "organizer_model", "reader_model"):
            if not values.get(model_key):
                spec = SPECS_BY_KEY[model_key]
                errors.append(
                    f"{model_key} is required but is not set. Set {spec.env} in the "
                    f"environment or in {project_root / '.env'} (see docs/configuration.md)."
                )

    if errors:
        raise ConfigError(errors)

    return Config(
        api_key=values.get("api_key"),
        base_url=values.get("base_url"),
        transcripts=values["transcripts"],
        memory_dir=values["memory_dir"],
        records_dir=values["records_dir"],
        lead_model=values.get("lead_model"),
        analyzer_model=values.get("analyzer_model"),
        organizer_model=values.get("organizer_model"),
        max_concurrency=values["max_concurrency"],
        group_size=values["group_size"],
        run_timeout_minutes=values["run_timeout_minutes"],
        budget_usd=values["budget_usd"],
        thinking=values["thinking"],
        context_max_entries=values["context_max_entries"],
        context_ranking=values["context_ranking"],
        usage_stats_file=values["usage_stats_file"],
        reader_model=values.get("reader_model"),
        context_state_file=values["context_state_file"],
        reader_max_turns=values["reader_max_turns"],
        nightly_state_file=values["nightly_state_file"],
        nightly_log_dir=values["nightly_log_dir"],
        nightly_history_file=values["nightly_history_file"],
        dashboard_html=values["dashboard_html"],
        versions_dir=values["versions_dir"],
        version_retention_days=values["version_retention_days"],
        node_bin=values.get("node_bin"),
        instructions=values.get("instructions") or "",
        instructions_file=values.get("instructions_file"),
        export_secret_redaction=values["export_secret_redaction"],
        sources=sources,
        project_root=project_root,
    )


def redact_secret(text: str, secret: str | None) -> str:
    """Remove any occurrence of ``secret`` from ``text`` before it is logged or raised."""
    if not secret or not text:
        return text
    return text.replace(secret, "<redacted>")
