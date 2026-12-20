# Adding a transcript source adapter (dreaming exporters)

`dreaming export` (and `nightly --from <source> --source <path>`) turns agent session
logs into canonical plain-text transcripts. The canonical format is defined once in
[`docs/transcript_format.md`](transcript_format.md) and rendered by one shared renderer;
each source is a small **adapter** that only parses its own log format into the shared
intermediate representation (IR).

You can add a new source without touching the lead/engine/analyzer/organizer prompts,
the memory workflow, the renderer or the export command. If you hand an AI assistant
`docs/transcript_format.md` + this file + a few sample logs of the target agent, it can
write the adapter following the protocol below.

## 1. Architecture

```text
source logs ──► adapter.discover() ──► [Candidate] ──► adapter.parse() ──► ParseResult(ExportedSession IR)
                                                                                     │
                                                       shared render.py: render_session() / safe_output_filename()
                                                                                     │
                                                                        out/<safe-id>.txt + export_manifest.json
```

- **Adapter (`dreaming/exporters/<source>.py`)**: reads its source files; produces
  candidates (including skip reasons before parsing), parses logs into IR dataclasses,
  records non-fatal line warnings and skip reasons. It must **never** build transcript
  strings, choose labels, escape lines, sanitize titles or name output files.
- **Shared renderer (`dreaming/exporters/render.py`)**: owns every formatting rule —
  labels, spacing, multi-line tool input layout, label-collision escaping, title
  sanitization, deterministic `EVENT` JSON, output file names and their collisions.
- **Command (`dreaming/exporters/command.py`)**: discovers, parses, renders, applies the
  shared high-confidence secret redaction (`dreaming/redaction.py`, controlled by
  `export_secret_redaction`, default enabled: matched secret values become `[REDACTED]`
  before the file is written; adapters do not need to handle secrets), writes files
  atomically (0600 in a 0700 directory), keeps unchanged outputs untouched (mtime
  preserved), and writes `export_manifest.json` (including per-file `redactions` and
  `redacted_total`).
- **Registry (`dreaming/exporters/__init__.py`)**: maps `--from <name>` to a module.

## 2. IR (`dreaming/exporters/base.py`)

```python
@dataclass
class ExportedSession:
    session_id: str
    title: str
    agent_name: str
    created_at: str                 # ISO 8601 UTC
    notes: list[str] = []           # rendered as "NOTE ABOUT THIS FILE: <note>"
    threads: list[ExportedThread] = []
    last_activity: str | None = None

@dataclass
class ExportedThread:
    id: str
    kind: Literal["primary", "sub"]
    agent_name: str
    events: list[ExportedEvent] = []

@dataclass
class Candidate:
    source_path: Path
    session_id_hint: str | None
    last_activity: datetime | None  # UTC; used for --since filtering and the manifest
    skip_reason: str | None = None  # empty | still-active | before-since | ...

@dataclass
class ParseResult:
    session: ExportedSession | None
    warnings: list[str] = []
    skip_reason: str | None = None  # e.g. empty | no-events
```

Event types (union `ExportedEvent`):

| IR class | Constructor | Renders as |
| --- | --- | --- |
| `UserMessage` | `UserMessage(text)` | `USER:` |
| `AgentMessage` | `AgentMessage(text)` | `AGENT:` |
| `ToolCall` | `ToolCall(tool_name, fields: list[tuple[str, Any]])` | `TOOL CALL <tool>:` with ordered `field: value` lines |
| `ToolResult` | `ToolResult(tool_name, text, is_error=False)` | `TOOL RESULT (<tool>):` or `TOOL RESULT (<tool>) [error]:` |
| `ThreadMessage` | `ThreadMessage(direction="sent"\|"received", peer_agent, text)` | `THREAD MESSAGE SENT to <agent>:` / `THREAD MESSAGE RECEIVED from <agent>:` |
| `Event` | `Event(type: str, payload: dict)` | `EVENT <type>: <compact sorted JSON>` |

Only these IR objects are rendered; never emit raw label lines from an adapter. The
renderer escapes label-like content lines automatically (§3 of `transcript_format.md`).

## 3. Adapter protocol

A source adapter is a module `dreaming/exporters/<source>.py` with:

```python
SOURCE = "my-source"   # value used with --from and rendered as the agent name

def discover(
    source: Path, *, since: datetime | None, settle_seconds: int, now: datetime
) -> list[Candidate]:
    """Find source files and classify each as candidate or skipped.

    - source may be a single file or a directory (adapters decide recursion/extension).
    - raise SourceError when source is missing or not usable (CLI exit 3).
    - set Candidate.skip_reason (e.g. "empty", "still-active", "before-since",
      "unsupported-extension") for files that must not be parsed; file-specific
      i/o reasons are allowed too.
    - last_activity is the session's last activity time (UTC) used for --since.
    - discover must not write anything.
    """

def parse(candidate: Candidate) -> ParseResult:
    """Parse one file into an ExportedSession IR (or skip it with a reason).

    - be tolerant: skip malformed lines and collect messages in warnings;
    - return ParseResult(session=None, skip_reason="empty"|"no-events", ...) when
      there is nothing usable;
    - never format strings; return IR events only.
    """
```

Registration is one line in `dreaming/exporters/__init__.py`:

```python
from . import my_source
ADAPTERS = {"claude-code": claude_code, "my-source": my_source}
```

`get_adapter(name)` resolves `--from` case-insensitively and raises
`UnknownSourceError` for unknown sources (CLI exit 2). `list_sources()` lists registered
sources. `register(name, module)` can be used by tests to add a fake adapter.

## 4. Adding a new source — steps and checklist

1. Copy `dreaming/exporters/_template.py` to `dreaming/exporters/<source>.py` and set
   `SOURCE`.
2. Implement `discover` (source file discovery, `--since` filtering by last activity,
   `--settle-seconds` via mtime, empty/extension skips) and `parse` (log → IR, tolerant
   of bad lines, skip reasons, warnings).
3. Register the module in `dreaming/exporters/__init__.py` (`ADAPTERS`).
4. Add a small fixture under `tests/fixtures/` and a golden test in
   `tests/test_exporters.py` that covers:
   - user/assistant text, tool calls and results (including error results), multi-line
     tool inputs, side threads / thread messages if the source has them, meta events;
   - label-collision lines (a content line starting with `USER:`, `SESSION `,
     `NOTE ABOUT THIS FILE:`, a thread header, etc.) are indented by one space;
   - `--since` selection, `--settle-seconds`, empty files, unsupported extensions, bad
     lines (warnings, no crash);
   - unchanged outputs keep their mtime and manifest status `unchanged`;
   - output directory can be fed to `python run_dream.py --transcripts <out>` (the
     filenames must be safe: ASCII letters/digits/`. _ -`, first char letter/digit/`_`).
5. Add the source to the table below ("Supported sources") with its status.
6. Run `python3 -m pytest -q` (all offline tests must pass).
7. Acceptance checklist:
   - [ ] no formatting code in the adapter (only IR);
   - [ ] tool calls and results are all present and in chronological order;
   - [ ] tool result tool names are paired from tool-call ids; errors use `is_error`;
   - [ ] multi-line tool input values use the renderer (start on the line below);
   - [ ] label collisions escape with one leading space;
   - [ ] `discover`/`parse` are deterministic and never modify source files;
   - [ ] manifest fields and totals are correct; output directory 0700, files 0600;
   - [ ] source registered, fixture + golden test added, documented here.

## 5. Common pitfalls

- **`tool_use` ↔ `tool_result` pairing**: collect tool-call ids and names in a first
  pass before building events; a result may appear in a later line (or, in some logs,
  before the call in file order). An unmatched result should use a placeholder tool name
  (`unknown`) rather than crashing.
- **`[error]` detection**: map the source's explicit error flag (Claude Code
  `tool_result.is_error`) to `ToolResult(is_error=True)`. Some failed commands do not set
  it and only show failure text; that is fine — the analyzer reads the result text.
- **Multi-line tool input**: pass the full string value in `ToolCall.fields`; the renderer
  puts multi-line values below `field:`. Do not split or escape them yourself.
- **Label collisions**: never pre-escape content yourself; the shared renderer adds the
  leading space to any content line that looks like a label/header/`SESSION`/`NOTE`.
- **Meta events**: decide deliberately. A session title/summary entry may be used for the
  title and omitted from events; system events can be `Event("system", payload)`;
  unknown/internal log rows (API request dumps, cost snapshots, attachments, etc.) are
  usually skipped. Never dump huge internal blobs as events.
- **Ordering/time**: emit events in chronological order; when timestamps are missing keep
  source order. `created_at` is the earliest timestamp (or file mtime); per-session
  `last_activity` is the latest timestamp (or mtime) and drives `--since`.
- **Session id / title**: prefer an explicit session id in the log, else the file stem;
  derive the title from a summary/custom title or the first user message, and let the
  renderer sanitize it (whitespace collapsed, `|` → `/`, 120-char cap).
- **Sub-threads**: group non-primary events by a stable thread id (`agentId`
  if present, otherwise a constant like `sidechain`). Primary thread comes first.
- **`--since`**: filter on the session's **last activity**, and export the whole session
  (never truncate the events to the window).
- **Bad lines / empty files**: skip bad JSON lines with a warning; skip empty files with
  `empty`; return `no-events` when nothing usable was parsed.
- **Unchanged outputs**: write only when rendered content differs; the command keeps mtime
  and marks `unchanged` so a two-step cron (`export` then `nightly --transcripts`) does
  not reprocess unchanged sessions.

## 6. Reference implementation: `claude-code`

- File: `dreaming/exporters/claude_code.py` (`SOURCE = "claude-code"`).
- Source: Claude Code session `.jsonl` files (for example `~/.claude/projects/**/*.jsonl`);
  `--source` can be one file or a directory searched recursively for `.jsonl`.
- Mapping:
  - `user` message text / text blocks → `UserMessage`; `tool_result` blocks →
    `ToolResult` (paired by `tool_use_id`, `is_error` preserved; content string or list
    of text blocks joined).
  - `assistant` text blocks → `AgentMessage`; `tool_use` blocks → `ToolCall` (input dict
    fields in order); `thinking` blocks are skipped.
  - `isSidechain` entries go into a `sub-thread` (id from `agentId` if present, else
    `sidechain`); other entries go into the `primary thread`.
  - `summary` entries supply the title; `system` entries become `EVENT system: {...}`;
    other non-user/assistant row types are ignored.
  - `sessionId` (falling back to the file stem) is the session id; timestamps give
    `created_at`, `last_activity` and event order.
- Registered in `dreaming/exporters/__init__.py`; tests in `tests/test_exporters.py`
  with fixtures in `tests/fixtures/` and a golden transcript.
- `nightly --from claude-code --source <path>` reuses the same adapter and renderer and
  writes exports to `records/<timestamp>/transcripts_exported/`.

## 7. Skeleton

`dreaming/exporters/_template.py` is a copy-ready skeleton (not registered). It shows
the imports, a minimal `discover` and `parse`, and comments for every rule above.

## 8. Supported sources

| `--from` | Status | Adapter module | Notes |
| --- | --- | --- | --- |
| `claude-code` | supported (MVP) | `dreaming/exporters/claude_code.py` | Claude Code session `.jsonl` logs. |
| `_template` | skeleton (not registered) | `dreaming/exporters/_template.py` | Copy to start a new adapter. |

## 9. Using an AI to write a new adapter

Give the assistant:

1. this file (`docs/exporters.md`);
2. the format contract (`docs/transcript_format.md`);
3. two or three small sample log files from the target agent (redact secrets);
4. the reference `dreaming/exporters/claude_code.py` and `_template.py`.

Ask it to add `dreaming/exporters/<source>.py` implementing `SOURCE`, `discover` and
`parse` against the IR, register it, and add fixture + golden tests; the renderer and
core workflow stay untouched.
