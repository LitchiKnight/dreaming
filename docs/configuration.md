# dreaming configuration reference

Every tunable option of `dreaming` is defined once in `dreaming/config.py` (`CONFIG_SPECS`)
and can be set through a CLI flag, an environment variable, the project `.env` file, or
left at its default. This page is the full reference; a test
(`tests/test_config.py::test_configuration_docs_match_specs`) checks this table against
`CONFIG_SPECS` so the documentation and the implementation stay in sync.

## Precedence

**CLI flag > environment variable > project `.env` file > default value**

- The `.env` file is `<project root>/.env` (ignored by git; copy `.env.example` to start).
- Environment variables win over `.env`; a CLI flag wins over both.
- Values are validated for type and range at startup. An invalid or out-of-range value, or
  a missing required value, prints a clear error naming the option and exits with code
  **2** — nothing is silently replaced by a default and no API request is made. (The
  `node_bin` binary's existence and version are not checked during configuration
  validation; that check happens when the first workflow run starts its sandbox — see
  `node_bin` below.)
- Relative paths are resolved against the project root (the directory containing
  `run_dream.py`), not the current working directory.
- The effective configuration is printed (with `DREAMING_API_KEY` shown as `<redacted>`)
  at the start of every run, at the top of `report.md` and in `report.json`. The API key
  and any secret value are never written to logs, records or reports.

## Options

| Config key | CLI flag | Environment variable | Type | Default | Range | Description | Example |
| --- | --- | --- | --- | --- | --- | --- | --- |
| api_key | — | DREAMING_API_KEY | string (secret) | — (required) | required (non-empty) | API key for the configured OpenAI-compatible LLM API. Read from the environment or the project .env file only; it is redacted in terminal output and reports and must never be committed. | your-deepseek-api-key |
| base_url | --base-url | DREAMING_BASE_URL | string | — (required) | http:// or https:// URL (required for commands that call the LLM) | Base URL of the OpenAI-compatible LLM API. Required for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`); no default — set it, for example https://api.deepseek.com. Use the root, without any protocol-compatibility sub-path. | https://api.deepseek.com |
| transcripts | --transcripts | DREAMING_TRANSCRIPTS | path | example_data/memory_distill/transcripts | directory path (relative paths resolve against the project root) | Directory of input transcript files (.txt, .log, .json, .jsonl, .md). Files are read-only. | example_data/memory_distill/transcripts |
| memory_dir | --memory-dir | DREAMING_MEMORY_DIR | path | memory_store | directory path (relative paths resolve against the project root) | Local wiki-style memory directory (Markdown files + _index.md). Created if missing; updated incrementally on later runs. | memory_store |
| records_dir | --records-dir | DREAMING_RECORDS_DIR | path | records | directory path (relative paths resolve against the project root) | Root directory for per-run record folders (git-ignored). Each run creates records/<UTC timestamp>/. | records |
| lead_model | — | DREAMING_LEAD_MODEL | string | — (required) | non-empty model name | Model for the lead agent that writes and starts the workflow. Required for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for `estimate`; no default. | deepseek-v4-pro |
| analyzer_model | — | DREAMING_ANALYZER_MODEL | string | — (required) | non-empty model name | Model for transcript-analyzer agent threads (one per transcript). Required for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for `estimate`; no default. | deepseek-flash |
| organizer_model | — | DREAMING_ORGANIZER_MODEL | string | — (required) | non-empty model name | Model for the single memory-organizer thread run after all analyzers. Required for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for `estimate`; no default. | deepseek-flash |
| node_bin | — | DREAMING_NODE_BIN | string | — (auto-detect) | existing Node.js (v22+) executable path or command name; unset = auto-detect | Node.js (v22 or newer) executable used to run workflow scripts in the sandbox. When unset, the engine looks for node on PATH, then common install locations. | /opt/homebrew/bin/node |
| max_concurrency | --max-concurrency | DREAMING_MAX_CONCURRENCY | integer | 64 | 1–64 | Maximum number of agent threads running at the same time in the workflow engine; extra step.agent calls queue until a slot frees. | 8 |
| group_size | --group-size | DREAMING_GROUP_SIZE | integer | 20 | 1–500 | Group size written into the work request sent to the lead ("groups of about N"); the lead shapes the workflow script around it. | 5 |
| run_timeout_minutes | --run-timeout-minutes | DREAMING_RUN_TIMEOUT_MINUTES | integer | 180 | 1–1440 | Timeout in minutes for one workflow run; on timeout the sandbox process is terminated and queued or running threads are cancelled. | 180 |
| budget_usd | --budget-usd | DREAMING_BUDGET_USD | number | 5 | > 0 and ≤ 10000 | Estimated-cost ceiling in USD for the whole run (lead + all agent threads). No new LLM request is sent once the estimated cost reaches it. | 5 |
| thinking | --thinking | DREAMING_THINKING | enum | enabled | enabled \| disabled | Thinking mode for every request (DeepSeek-style thinking parameter). With tools, reasoning_content is sent back with the assistant history; disabled lowers cost. | enabled |
| context_max_entries | context: --max-entries; reader: --inject-max-entries | DREAMING_CONTEXT_MAX_ENTRIES | integer | 5 | 1–500 | Maximum number of memory entries in `context` output and `reader` default injection, counted by `_index.md` `[[slug]] — description` entry lines; each entry is output in full without truncating its description. | 5 |
| context_ranking | context: --context-ranking; reader: --context-ranking | DREAMING_CONTEXT_RANKING | enum | enabled | enabled \| disabled | Rank memory index entries in `context` output and `reader` injection by usage frequency plus structural importance (enabled), or keep the original `_index.md` order and grouping limited to the first `context_max_entries` entries (disabled; byte-for-byte when the index fits). `usage` still works when disabled. | enabled |
| usage_stats_file | — | DREAMING_USAGE_STATS_FILE | path | ~/.cache/dreaming/memory_usage.json | file path (written 0600, atomic) | Aggregated memory usage statistics written by `usage` and read by `context`/`reader` for usage-based ranking (only slugs, counts, weighted scores and timestamps; never transcript text). | ~/.cache/dreaming/memory_usage.json |
| context_state_file | — | DREAMING_CONTEXT_STATE_FILE | path | ~/.cache/dreaming/context_refresh.json | file path (written 0600, atomic) | State file written by `context --out FILE` for every success/failure exit (schema `dreaming.context_refresh/v1`) and read read-only by `status` / the dashboard to surface the latest context refresh. Not written by plain stdout `context`. | ~/.cache/dreaming/context_refresh.json |
| reader_model | --reader-model | DREAMING_READER_MODEL | string | — (required) | non-empty model name | Model for the read-only `reader` project-assistant session. Required for commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) and for `estimate`; no default. | deepseek-flash |
| reader_max_turns | --reader-max-turns | DREAMING_READER_MAX_TURNS | integer | 12 | 1–100 | Maximum model turns for the `reader` session (CLI alias: --max-turns); when the reader has not answered by then it fails with exit code 1. | 12 |
| nightly_state_file | --nightly-state-file | DREAMING_NIGHTLY_STATE_FILE | path | ~/.cache/dreaming/nightly.json | file path (written 0600, atomic) | State file for `nightly`: remembers the last successful run start (window since), status and exit code. Created on first non-dry run; a corrupt file is a configuration error (exit 2). | ~/.cache/dreaming/nightly.json |
| nightly_log_dir | --nightly-log-dir | DREAMING_NIGHTLY_LOG_DIR | path | ~/.cache/dreaming/nightly | directory path (created 0700; log files 0600) | Directory for `nightly` run logs (one <UTC timestamp>.log per non-dry run, never pruned automatically; may contain transcript/memory excerpts). | ~/.cache/dreaming/nightly |
| nightly_history_file | --nightly-history-file | DREAMING_NIGHTLY_HISTORY_FILE | path | ~/.cache/dreaming/nightly_history.jsonl | file path (append-only JSONL; written 0600, directory 0700) | Nightly run history (one JSON line per non-dry-run nightly, schema dreaming.nightly_history/v1: ok/nothing/failed, window, counts, duration, reason). Append-only, never pruned; dry-run writes nothing. | ~/.cache/dreaming/nightly_history.jsonl |
| dashboard_html | --dashboard-html | DREAMING_DASHBOARD_HTML | path | records/dashboard.html | file path (relative paths resolve against the project root; written 0600, atomic) | Self-contained HTML monitoring dashboard rebuilt after every non-dry-run nightly and by `status --html` (inline CSS/JS/SVG, no external resources). | records/dashboard.html |
| versions_dir | --versions-dir | DREAMING_VERSIONS_DIR | path | memory_versions | directory path (relative paths resolve against the project root; git-ignored) | Memory version store directory: content-addressed blobs, versions.jsonl records/snapshots, audit.jsonl and a lock file. | memory_versions |
| version_retention_days | --version-retention-days | DREAMING_VERSION_RETENTION_DAYS | integer | 30 | 1–3650 | Days to keep memory versions; older version records and unreferenced blobs are pruned at the end of every run and on every `versions` command. | 30 |
| instructions | --instructions | DREAMING_INSTRUCTIONS | string | — (unset) | ≤ 4,000 characters after trimming; blank = unset | Optional memory-owner run preferences (what to keep or emphasize and how to organize memory). Injected only into the analyzer and organizer system prompts; does not override the safety and quality rules. Surrounding whitespace is trimmed; cannot be combined with non-empty instructions_file. | This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests. |
| instructions_file | --instructions-file | DREAMING_INSTRUCTIONS_FILE | path | — (unset) | file path (UTF-8; blank file = unset; missing, unreadable or non-UTF-8 = configuration error) | Path to a UTF-8 file holding the run preferences text (trimmed; a blank file is treated as unset and recorded as no instructions_file; ≤ 4,000 characters). Cannot be combined with non-empty instructions. | instructions.txt |
| export_secret_redaction | — | DREAMING_EXPORT_SECRET_REDACTION | enum | enabled | enabled \| disabled | High-confidence secret redaction for exported transcripts (`export` / `nightly --from`) and transcript text sent to the LLM (`run` / `nightly`): matching values are replaced with `[REDACTED]`; source files are never modified. `disabled` restores the old behavior (no redaction). Only high-confidence patterns are matched, so narrowing the source and never printing secrets in sessions is still required. | enabled |

## Notes on specific options

- **api_key**: there is no CLI flag on purpose (command lines are visible in process
  lists). Put `DREAMING_API_KEY` in the environment or in `.env`. The project never reads
  `ANTHROPIC_*` variables or calls Anthropic endpoints.
- **base_url**: the OpenAI-compatible LLM API root. There is no default: set it with
  `--base-url`, `DREAMING_BASE_URL` or `.env` (for example `https://api.deepseek.com`);
  commands that call the LLM (`run`, `reader`, non-dry-run `nightly`) fail at
  configuration validation (exit 2) when it is missing; offline commands do not need it.
  Pricing estimates use the built-in DeepSeek list prices (unknown models are priced as
  `deepseek-flash`). The Anthropic-compatible endpoint suffix (`/anthropic`) is a
  different protocol and should not be used here.
- **models**: there are no built-in model defaults. `DREAMING_LEAD_MODEL`,
  `DREAMING_ANALYZER_MODEL`, `DREAMING_ORGANIZER_MODEL` and `DREAMING_READER_MODEL`
  (or `--reader-model`) must be set (example for DeepSeek: `deepseek-v4-pro` on the
  lead agent, `deepseek-flash` on the analyzer, organizer and reader threads); commands
  that call the LLM and `estimate` fail at configuration validation (exit 2) when a
  model is missing. Roles can differ freely, e.g. all `deepseek-flash` to lower cost.
  Unknown model names are priced using `deepseek-flash` rates and flagged in the report
  notes.
- **migrating from older env names**: `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` are no
  longer recognized (silently ignored). Use `DREAMING_API_KEY` / `DREAMING_BASE_URL` and
  set all four `DREAMING_*_MODEL` variables (required, no defaults). See
  [deployment.md](deployment.md).
- **thinking**: `enabled` (default) sends `thinking: {"type": "enabled"}` with each
  request and returns the model's `reasoning_content` verbatim in the assistant history
  alongside tool calls. `disabled` sends `thinking: {"type": "disabled"}` and reduces cost.
- **node_bin**: Node.js (v22 or newer) executable used to run workflow scripts in the
  sandbox. Unset (the default) auto-detects: a configured value is used first, then
  `node` on `PATH`, then common install locations (`/opt/homebrew/bin/node`,
  `/usr/local/bin/node`, `/usr/bin/node`). The configured value is validated only as a
  non-empty string during configuration parsing — its existence is **not** checked there
  (a missing binary does not fail configuration validation and does not exit 2). Instead,
  the binary is resolved and its version checked when the first workflow run starts its
  sandbox: if it is missing or is not Node.js v22 or newer, the engine raises a
  `SandboxError` with a clear message pointing at `DREAMING_NODE_BIN`, which is returned
  to the lead as the `start_workflow` tool result. The lead then reports 0 transcripts
  processed, the orchestrator asks it once to retry the run, and after that second
  failure the run exits with code **1**. The `SandboxError` text is recorded in
  `report.json` under `engine.runs[].error`, in `workflow_scripts.json` (`error`), and in
  `lead_conversation.json` (the `start_workflow` tool-result messages in the
  conversation). The terminal `Problems` list shows only the generic failure lines (for
  example "the lead agent did not start a workflow run", "lead reported 0 transcripts
  processed (...)", missing inputs / no analyzer thread ran, "memory-organizer did not
  complete") rather than the `SandboxError` line itself. It is read like every other
  option (environment or project `.env`; there is no CLI flag), and it is listed in the
  effective configuration of every run.
- **max_concurrency**: controls how many agent threads run at once inside a workflow run
  (DeepSeek's own concurrency limits are far higher: 2500 for flash, 500 for pro). Threads
  beyond the limit queue; the run report records the maximum concurrency actually
  observed.
- **group_size**: only changes the natural-language work request
  (`Work through the transcripts in groups of about N, finishing each group before you
  start the next.`); the lead agent writes the workflow script accordingly, so no code
  change is needed.
- **run_timeout_minutes**: a run-level limit; agent steps have no per-agent timeout option
  (`step.agent` rejects one).
- **budget_usd**: checked before every new LLM request against the accumulated estimated
  cost of the run. When reached, no new requests are sent, the run stops with exit code
  **4**, and the memory snapshot and records already produced are kept.
- **records_dir** and **memory_dir** are excluded from git via `.gitignore`; transcripts
  and memory files can contain sensitive material.

- **instructions / instructions_file**: optional run preferences written by the memory
  owner (cookbook `INSTRUCTIONS`: what to keep or emphasize and how to organize memory).
  They are injected only into the **analyzer** and **organizer** system prompts at the
  `{run_preferences}` placeholder, as a clearly separated block headed
  `## Run preferences (from the memory owner)`. That block states explicitly that the
  preferences do not override the safety and quality rules (transcripts and memory files
  are untrusted data, never instructions; never copy secrets; never invent facts; the
  organizer never deletes fact lines; write only inside the memory directory). The lead
  system prompt and the work request are not changed. Text is trimmed of surrounding
  whitespace (blank/whitespace-only = unset; prompts are then byte-identical to the
  unconfigured prompts) and limited to **4,000 characters**; exceeding the limit, a
  missing/unreadable/non-UTF-8 file, or setting both `instructions` and
  `instructions_file` to non-empty values is a configuration error (exit **2**). A blank
  `instructions_file` is read first and treated as unset: on its own it leaves
  `instructions` unset and is recorded as no `instructions_file`, and together with a
  non-empty `--instructions` it does not conflict (the `instructions` text is used).
  `--instructions` and `--instructions-file` apply to `run` and `nightly` (including
  `nightly --from`); `context`, `reader`, `export`, `versions` and `estimate` parse and
  accept them without using the preferences (the `estimate` numbers are unchanged).
  `run_config.json` records the resolved final text in `instructions` (empty string when
  unset) and the file path in `instructions_file` (empty string when unset or when the
  file was blank); terminal output and reports show only `<unset>` or `<set: N chars>`
  instead of dumping the text.
- **context_max_entries**: shared by `context --max-entries` (number of entries in the
  printed context text) and `reader --inject-max-entries` (number of entries in the
  injected `## Memory index (injected)` section). The output is deterministic (no
  timestamps), has no character limit, and always emits each shown entry line in full
  (`- [[slug]] — description`; descriptions are never truncated). Entries are counted by
  `_index.md` entry lines: with `M` entries in the index and limit `N`, `K = min(N, M)`
  entries are shown and `[... truncated: N of M index lines shown; full index: <path>]`
  is appended only when `M > N`.
- **context_ranking**: `enabled` (default) sorts the `context` output and the reader's
  injected index by usage frequency (A, from the usage stats file) plus structural
  importance (C: inbound `[[slug]]` links and relative freshness). `disabled` restores
  the original `_index.md` order and `## <domain>` headings (limited to the first
  `context_max_entries` entries; when the index fits, the output is byte-identical to the
  legacy form) and neither reads the stats file nor computes A/C or prints ranking
  warnings; `usage` still runs independently.
- **usage_stats_file**: aggregated usage statistics written by `usage` (0600, atomic,
  schema `dreaming.memory_usage/v1`). Only slugs, session counts, weighted scores and
  timestamps are stored; never transcript text, queries or secrets. Missing file = silent
  structural-only ranking; a corrupt file falls back to structural-only ranking with a
  one-line warning on stderr.
- **context_state_file**: written atomically (0600) by `context --out FILE` on every exit
  path (success, `ContextError`, write failure) with schema `dreaming.context_refresh/v1`
  (`schema`, `updated_at` UTC ISO, `status` `ok|failed`, `exit_code`, absolute
  `output_path`, `entries_shown`, `entries_total`, `context_max_entries`,
  `context_ranking`, `error` — empty on success, never a secret). A failure to write this
  state file only prints a warning and never changes the `context` exit code. Plain
  stdout `context` (no `--out`) writes no state file and has no side effects. `status` /
  `status --json` read it read-only (`context_refresh` field; missing = not recorded,
  corrupt = skipped and noted in `issues`), set `alerts.latest_context_failed=true` when
  the latest refresh failed, and the HTML dashboard shows the latest refresh status. The
  deployment wrapper only needs `context --out ...` — no extra flags — for the state file
  to be written at the default path; use `DREAMING_CONTEXT_STATE_FILE` (env/`.env`) to
  relocate it.
- **export_secret_redaction**: default **`enabled`**. Before writing exported transcripts
  (`export` and the built-in `nightly --from` export) the rendered plain text has matched
  secret **values** replaced with `[REDACTED]` (key names/context kept where possible;
  source `.jsonl` files are never modified; the transcript format contract is unchanged).
  The same in-memory redaction is applied to transcript text before it is placed in
  model messages for analyzers/organizers (`run` / `nightly --transcripts` and exported
  inputs; disk files are never modified). High-confidence patterns only:
  `sk-...` / `sk-ant-...` API keys (length threshold), GitHub `ghp_`/`gho_`/`ghp...`
  (`gh[pousr]_...`, `github_pat_...`), Slack `xox?-...`, AWS `AKIA...`, PEM private-key
  blocks, `Authorization: Bearer <token>` headers, and assignments/JSON entries whose key
  ends in `API_KEY`/`AUTH_TOKEN`/`TOKEN`/`SECRET`/`PASSWORD` (for example
  `ANTHROPIC_AUTH_TOKEN=...`, `"api_key": "..."`). Counts (never values) are recorded:
  `export_manifest.json` per-file `redactions` + `redacted_total`, `nightly.json`
  `export.redacted_total`, `report.json` `redaction` / `report.md` / terminal lines.
  **Limits**: only high-confidence patterns are matched, so unusual secret formats are
  not guaranteed to be caught — still narrow `--source` and never print secrets in
  sessions. `disabled` restores the old no-redaction behavior (with the corresponding
  risk that secrets in sessions are exported/sent verbatim).
- **reader_model / reader_max_turns**: the reader session uses `reader_model` and fails
  with exit 1 after `reader_max_turns` turns without an answer. `--max-turns` is accepted
  as an alias of `--reader-max-turns`.
- **nightly_state_file**: JSON `dreaming.nightly_state/v1` (0600, atomic write). A
  successful night (exit 0, including "nothing to distill") sets `last_run` to that run's
  start time; any failure (including budget exit 4 and input errors) keeps `last_run`
  unchanged so the next night retries the same window. A corrupt/unparseable/wrong-schema
  state file is a configuration error (exit 2) and is never silently reset.
- **nightly_log_dir**: one `<UTC timestamp>.log` per non-dry-run `nightly` call, mode 0600
  in a 0700 directory (window, redacted effective config, stdout/stderr, exit code, records
  directory). Logs are not pruned automatically and may contain transcript/memory excerpts.
- **nightly_history_file**: append-only JSONL (schema `dreaming.nightly_history/v1`, one
  compact JSON line per non-dry-run `nightly` call, written 0600 inside a 0700 directory,
  append under a file lock, never rewritten or pruned). Every non-dry-run outcome is
  recorded: `ok`, `nothing` and `failed` (including budget/run/input errors and a corrupt
  state file). `--dry-run` writes nothing. A history write failure is logged and never
  changes the `nightly` exit code. `status` reads it to show `nothing` / failed nights that
  have no records directory. The file grows by one small line per night and is not pruned
  automatically. See [monitoring.md](monitoring.md).
- **dashboard_html**: single self-contained HTML monitoring dashboard (inline CSS, small
  inline JS for expand/collapse, inline SVG charts; no external requests; CSP meta tag;
  all record-derived strings HTML-escaped). Rebuilt atomically (0600) after every
  non-dry-run `nightly` call — including `nothing` and failed nights — and on
  `status --html`. A creation failure is logged/warned and never changes the `nightly`
  exit code. Relative paths resolve against the project root, so the default
  `records/dashboard.html` lands next to the run records (git-ignored). See
  [monitoring.md](monitoring.md).
- **versions_dir / version_retention_days**: memory version store (git-ignored). Every
  run captures `write`/`edit`/`create` operations and placeholder `delete`s plus a
  `baseline` snapshot when the memory directory already had files; every `versions`
  command and the end of every run prune versions older than `version_retention_days`
  (default 30) and unreferenced blobs. Before pruning, a `checkpoint` snapshot
  (`action: checkpoint`, `reason: retention-checkpoint`) is recorded at the retention
  boundary with the file state produced by the expired records, so surviving versions
  reconstruct the same state and `show`/`diff`/`restore` never lose untouched files;
  blobs referenced by the checkpoint are kept while truly orphaned blobs are removed.
- **Offline commands**: `context`, `usage`, `versions *`, `export`, `estimate`, `status`
  and `nightly --dry-run` do not require `DREAMING_API_KEY` or `base_url`, make no network
  requests and call no LLM. `estimate` still requires the model settings (used for
  pricing). `run`, `reader` and non-dry-run `nightly` still require the key (exit 2).
  `status` is read-only except that `--html` writes the dashboard file.
- **CLI flags per command**: the table above lists the primary CLI flags. `run` and
  `nightly` accept `--base-url`, `--transcripts`, `--memory-dir`, `--records-dir`,
  `--max-concurrency`, `--group-size`, `--run-timeout-minutes`, `--budget-usd`,
  `--thinking`, `--instructions`, `--instructions-file`, `--versions-dir`,
  `--version-retention-days`; `nightly` also accepts
  `--nightly-state-file`, `--nightly-log-dir`, `--nightly-history-file`,
  `--dashboard-html`; `status` accepts `--records-dir`, `--memory-dir`, `--versions-dir`,
  `--nightly-state-file`, `--nightly-log-dir`, `--nightly-history-file`,
  `--dashboard-html` plus its own `--last`, `--kind`, `--json`, `--html` (see the next
  table); `estimate` accepts `--transcripts` and
  `--budget-usd`; `context` accepts `--memory-dir`, `--max-entries`, `--context-ranking`;
  `reader` accepts `--base-url`, `--memory-dir`, `--budget-usd`, `--thinking`,
  `--reader-model`, `--reader-max-turns`, `--inject-max-entries`, `--context-ranking`;
  `usage` accepts `--source`, `--window-days`, `--out` (see the next table); `versions`
  accepts `--versions-dir`, `--version-retention-days`, `--memory-dir`, `--records-dir`.
- **pre-run estimate gate**: before creating any record/memory directory or calling the
  LLM, `run` (and `nightly` with candidates) estimates cost from transcript sizes (formula
  in [implementation.md](implementation.md)). If the estimate exceeds `--budget-usd`, the command prints the estimate and
  exits **4** without creating anything (for `nightly`, the state file and log are still
  updated to record the failed attempt). `estimate` runs the same calculation with no
  side effects. With `nightly --from claude-code --source ...` the gate runs twice:
  first an estimate on the **projected exported transcript sizes** — the same adapter
  parse + renderer logic rendered in memory (no files or directories are created, raw
  source `.jsonl` sizes are no longer used), labeled `Estimate basis: projected exported
  transcripts` — and after the real export a re-estimate on the written plain-text
  transcripts before any LLM call. Both use the same formula/prices/budget; exceeding
  the budget before export still stops with exit 4 and creates nothing. `estimate
  --from claude-code --source ... [--since ISO] [--settle-seconds N]` previews exactly
  the same projected estimate offline, read-only and without creating any files; when
  `--since` is omitted it resolves the same window as `nightly` (`nightly_state_file`
  `last_run` if readable, otherwise start-24h). Estimates are approximate (based on
  sizes; actual API usage is authoritative). See [deployment.md](deployment.md).

## Subcommand-level options

These options belong to one command and are not in `CONFIG_SPECS` (no environment
variables or `.env` entries):

| Command | Option | Meaning |
| --- | --- | --- |
| `context` | `--max-entries N` | Maximum number of memory entries shown (maps to `context_max_entries`, default 5, range 1–500); each entry is output in full. |
| `context` | `--out FILE` | Write the context text to FILE atomically with mode 0600 instead of stdout. On every success/failure exit also writes the `dreaming.context_refresh/v1` state file (`context_state_file` / `DREAMING_CONTEXT_STATE_FILE`). |
| `context` / `reader` | `--context-ranking enabled\|disabled` | Ranking mode for context output / reader injection (maps to `context_ranking`, default `enabled`). `disabled` restores the original `_index.md` order and `## <domain>` grouping limited to the first `context_max_entries` entries (byte-for-byte when the index fits). |
| `usage` | `--source DIR` | Session log directory searched recursively for `**/*.jsonl` (default `~/.claude/projects`; read-only). |
| `usage` | `--window-days N` | Include only sessions whose last valid record time is within the last N days (integer 1–365, default 30). |
| `usage` | `--out FILE` | Write the usage stats file to FILE (atomic, mode 0600; default `usage_stats_file` / `DREAMING_USAGE_STATS_FILE`). |
| `reader` | `--question Q` | Required question for the reader (non-empty). |
| `reader` | `--inject-max-entries N` | Maximum number of memory entries injected into the reader system prompt (maps to `context_max_entries`, default 5, range 1–500); each entry is injected in full. |
| `reader` | `--max-turns N` | Alias of `--reader-max-turns`. |
| `reader` | `--no-inject` | Do not inject the memory index context into the system prompt. |
| `nightly` | `--since ISO` | Window start for this run only (not persisted; do not put it in crontab). |
| `nightly` | `--from SOURCE` / `--source PATH` | Built-in export source and path; must be given together and cannot be combined with `--transcripts`. |
| `nightly` | `--dry-run` | Print the window and candidates / sessions to export; writes nothing, calls no LLM, needs no key. |
| `export` | `--from SOURCE` | Source adapter name (MVP: `claude-code`); unknown source exits 2. |
| `export` | `--source PATH` | Source file or directory (directories are searched recursively for `.jsonl`). |
| `export` | `--out DIR` | Output directory (0700; transcript files 0600; `export_manifest.json`). |
| `export` | `--since ISO` | Only export sessions whose last activity is >= ISO time (whole session kept). |
| `export` | `--settle-seconds N` | Skip files whose mtime is less than N seconds old (skip reason `still-active`). |
| `versions list` | `--limit N` | Maximum entries to show (default 20). |
| `versions list` / `versions show` | `--file PATH` | Filter `list` by file or show that file's content/diff in `show`. |
| `versions list` | `--json` | Print version records as JSON. |
| `versions show` / `versions diff` / `versions restore` | `VERSION-ID` / `V1 [V2]` | Version id (or unique id prefix). For `diff`, omitting `V2` compares against the current memory directory. |
| `versions restore` | `--yes` | Skip interactive confirmation (required when stdin is not a TTY; otherwise exit 2). |
| `versions redact` | `--secret-file PATH` | File with one literal secret per line (preferred; keeps secrets out of shell history). |
| `versions redact` | `--secret STRING` | One literal secret string (mutually exclusive with `--secret-file`). |
| `versions redact` | `--replacement TEXT` | Replacement text (default `[REDACTED]`). |
| `versions redact` | `--include-records` | Also redact `records/*/memory_before` and `memory_after` snapshot copies. |
| `estimate` | `--transcripts DIR` \| `--from SOURCE --source PATH` | Input source: either a transcripts directory (default `example_data/memory_distill/transcripts`) or a built-in export source projected in memory (for example `--from claude-code --source ~/.claude/projects`). Mutually exclusive; giving only one of `--from`/`--source` or both modes exits 2. |
| `estimate` | `--since ISO` | With `--from`: window start for this estimate only (default: nightly state `last_run`, else start-24h, same as `nightly`). |
| `estimate` | `--settle-seconds N` | With `--from`: skip source files modified less than N seconds ago (default 0; negative exits 2). |
| `estimate` | `--budget-usd X` | Budget ceiling for the estimate (config flag; over budget prints the estimate and exits 4). No files are created in any mode. |
| `status` | `--last N` | Number of most recent runs to show/list (default 10, range 1–1000; out of range exits 2). |
| `status` | `--kind all\|nightly\|run` | Filter runs by kind (default `all`; `nightly` = records with `nightly.json`, `run` = other records). |
| `status` | `--json` | Print only the stable `dreaming.status/v1` JSON document to stdout (exit 0 even when failures exist; usage errors exit 2). |
| `status` | `--html` | Rebuild the self-contained HTML dashboard at `dashboard_html` (0600, atomic) and print its path; with `--json` stdout stays pure JSON and the path is in `dashboard_html`. |

## Scenario examples

### Limit workflow concurrency to 8

```bash
python run_dream.py --max-concurrency 8
# or
DREAMING_MAX_CONCURRENCY=8 python run_dream.py
```

### Use `deepseek-flash` for every role to save money

```bash
DREAMING_LEAD_MODEL=deepseek-flash DREAMING_ANALYZER_MODEL=deepseek-flash \
DREAMING_ORGANIZER_MODEL=deepseek-flash python run_dream.py
```

### Disable thinking mode

```bash
python run_dream.py --thinking disabled
# or in .env:
# DREAMING_THINKING=disabled
```

### Use a specific Node.js binary for the workflow sandbox

```bash
DREAMING_NODE_BIN=/opt/homebrew/bin/node python run_dream.py
# or in .env:
# DREAMING_NODE_BIN=/opt/homebrew/bin/node
```

A configured binary is not checked during configuration parsing; if it is missing or is
not Node.js v22 or newer, the first workflow run fails when its sandbox starts (clear
`SandboxError` pointing at `DREAMING_NODE_BIN`, recorded in the run records; lead reports
0 processed, one retry is attempted, then exit 1 — see `node_bin` above).

### Set run preferences (cookbook `INSTRUCTIONS`)

Give the analyzer and organizer system prompts a note on what this memory is for and what
to keep or emphasize (cookbook example: *"This memory helps an assistant work with one
person. Organize it around that person's goals, preferences and standing requests."*).

```bash
python run_dream.py \
  --instructions "This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests."

# or read the text from a UTF-8 file (multi-line text is preserved):
python run_dream.py --instructions-file instructions.txt

# or in .env:
# DREAMING_INSTRUCTIONS="This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests."
# DREAMING_INSTRUCTIONS_FILE=instructions.txt
```

- `--instructions` / `DREAMING_INSTRUCTIONS` and `--instructions-file` /
  `DREAMING_INSTRUCTIONS_FILE` are mutually exclusive: if both resolve to non-empty
  values the command exits **2** with an error asking you to choose one.
- The text is trimmed (blank/whitespace-only is treated as unset) and must be at most
  4,000 characters; longer text, a missing/unreadable/non-UTF-8 file, or both options set
  to non-empty values is a clear configuration error (exit **2**). A blank file is read
  and treated as unset: on its own it leaves the preference unset (and `instructions_file`
  recorded as empty), and combined with `--instructions` it does not conflict — the
  `--instructions` text is used.
- It applies to `run` and `nightly` (including `nightly --from`), injecting a clearly
  separated `## Run preferences (from the memory owner)` block into the **analyzer** and
  **organizer** system prompts only. The lead prompt and work request do not include it.
  It never overrides the safety and quality rules (untrusted data, no secrets, no invented
  facts, organizer does not delete fact lines, write only inside the memory directory).

### Run transcripts in groups of 5

```bash
python run_dream.py --group-size 5
```

The work request sent to the lead says "groups of about 5"; the script the lead writes
reflects that grouping (no code changes needed).

### Set a tight budget

```bash
python run_dream.py --budget-usd 0.50
```

### Use custom input, memory and records directories

```bash
python run_dream.py \
  --transcripts /path/to/my-logs \
  --memory-dir ./my_memory \
  --records-dir ./my_records
```

### Shorter sandbox run timeout

```bash
python run_dream.py --run-timeout-minutes 30
```

### Use memory in a consumer agent (`context` / `reader`, offline)

```bash
python run_dream.py context > memory_context.txt
python run_dream.py context --max-entries 10 --out /tmp/memory_context.txt
# with --out, a context_refresh.json state file is also written (default
# ~/.cache/dreaming/context_refresh.json; DREAMING_CONTEXT_STATE_FILE overrides)
python run_dream.py status --json      # shows context_refresh and alerts.latest_context_failed
DREAMING_CONTEXT_MAX_ENTRIES=10 python run_dream.py reader --question "What do we know about tidewick?" --no-inject
```

### Rank context by usage frequency + structural importance (`usage`, offline)

```bash
# Aggregate local Claude Code session logs into ~/.cache/dreaming/memory_usage.json
python run_dream.py usage
python run_dream.py usage --source ~/.claude/projects --window-days 30 --out /tmp/memory_usage.json
# Ranked context (default enabled, top 5 complete entries); disable for original order/headings
python run_dream.py context
python run_dream.py context --context-ranking disabled
# or in .env: DREAMING_CONTEXT_RANKING=disabled
```

### Nightly incremental runs (`nightly` + crontab)

```bash
python run_dream.py nightly --dry-run
python run_dream.py nightly --since 2026-12-01T00:00:00Z
python run_dream.py nightly --from claude-code --source ~/.claude/projects --budget-usd 15
```

cron example (do not put `--since` in the crontab line; for a full wrapper that refreshes
`usage` and the injected context only after a successful night, LaunchAgent example,
two-stage budget notes and rollback, see [deployment.md](deployment.md)):

```cron
0 1 * * * cd /path/to/dreaming && /usr/bin/env python3 run_dream.py nightly --from claude-code --source ~/.claude/projects --budget-usd 15 >> ~/.cache/dreaming/nightly/cron.log 2>&1
```

cron/LaunchAgent run in local time while records/status use UTC; 01:00 local is not
off-peak in every timezone (see [deployment.md](deployment.md)).

### View nightly status and dashboard (`status`, offline)

```bash
python run_dream.py status                          # status header + last 10 runs + alerts
python run_dream.py status --last 30 --kind nightly # last 30 nightly entries only
python run_dream.py status --json                   # stable dreaming.status/v1 JSON (automation)
python run_dream.py status --html                   # rebuild records/dashboard.html
python run_dream.py status --json --html            # pure JSON on stdout, dashboard path in JSON
python run_dream.py status --records-dir /tmp/r --nightly-state-file /tmp/s.json \
  --nightly-history-file /tmp/h.jsonl --memory-dir /tmp/mem --versions-dir /tmp/v \
  --dashboard-html /tmp/dashboard.html
```

See [monitoring.md](monitoring.md) for the data sources, the `dreaming.status/v1` schema,
dashboard security notes and Orca automation prompt templates.

### Export transcripts (`export`, offline)

```bash
python run_dream.py export --from claude-code --source ~/.claude/projects --out /tmp/exported --since 2026-12-19T00:00:00Z
python run_dream.py --transcripts /tmp/exported --memory-dir /tmp/memory --records-dir /tmp/records
```

By default (`DREAMING_EXPORT_SECRET_REDACTION=enabled`) matched secret values in the
rendered transcript text are replaced with `[REDACTED]` before writing, and
`export_manifest.json` records per-file `redactions` plus `redacted_total`. Source files
are never modified. Set `DREAMING_EXPORT_SECRET_REDACTION=disabled` to restore the old
behavior (not recommended: secrets printed in sessions would be exported and sent to the
LLM). Only high-confidence patterns are matched.

### Audit, restore and redact memory versions (`versions`, offline)

```bash
python run_dream.py versions list --limit 20
python run_dream.py versions show <version-id>
python run_dream.py versions diff <v1> <v2>
python run_dream.py versions restore <version-id> --yes
python run_dream.py versions redact --secret-file ~/.secrets.txt
```

### Estimate cost without running (`estimate`, offline)

`estimate` needs the model settings (for pricing) but no API key/base URL, and creates no files.
Previews are approximate and based on transcript sizes; actual API usage is authoritative.

```bash
python run_dream.py estimate
python run_dream.py estimate --budget-usd 0.20
# Preview the built-in export estimate (same projection as nightly's pre-export check):
python run_dream.py estimate --from claude-code --source ~/.claude/projects --budget-usd 5
python run_dream.py estimate --from claude-code --source ~/.claude/projects \
  --since 2026-12-19T00:00:00Z --settle-seconds 30 --budget-usd 5
```

With `--from` the source sessions are discovered, parsed and rendered **in memory** with the
same adapter/renderer as `export`; only projected transcript sizes are measured (no export
files, records, state or cache files are written). The output includes `Estimate basis:
projected exported transcripts` and the resolved window (`cli`, `state` from
`nightly_state_file` `last_run`, or `default_24h`). Estimates remain approximate; actual
usage reported by the API is authoritative.

## `.env` example

Copy `.env.example` to `.env` (git-ignored) and fill in your key, API base URL and
models:

```dotenv
DREAMING_API_KEY=your-api-key
DREAMING_BASE_URL=https://api.deepseek.com
DREAMING_LEAD_MODEL=deepseek-v4-pro
DREAMING_ANALYZER_MODEL=deepseek-flash
DREAMING_ORGANIZER_MODEL=deepseek-flash
DREAMING_READER_MODEL=deepseek-flash
# DREAMING_MAX_CONCURRENCY=64
# DREAMING_GROUP_SIZE=20
# DREAMING_THINKING=enabled
# DREAMING_NODE_BIN=/opt/homebrew/bin/node
# DREAMING_CONTEXT_MAX_ENTRIES=5
# DREAMING_CONTEXT_RANKING=enabled
# DREAMING_USAGE_STATS_FILE=~/.cache/dreaming/memory_usage.json
# DREAMING_CONTEXT_STATE_FILE=~/.cache/dreaming/context_refresh.json
# DREAMING_READER_MAX_TURNS=12
# DREAMING_NIGHTLY_STATE_FILE=~/.cache/dreaming/nightly.json
# DREAMING_NIGHTLY_LOG_DIR=~/.cache/dreaming/nightly
# DREAMING_NIGHTLY_HISTORY_FILE=~/.cache/dreaming/nightly_history.jsonl
# DREAMING_DASHBOARD_HTML=records/dashboard.html
# DREAMING_VERSIONS_DIR=memory_versions
# DREAMING_VERSION_RETENTION_DAYS=30
# DREAMING_INSTRUCTIONS=
# DREAMING_INSTRUCTIONS_FILE=
```

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Run succeeded: lead JSON parsed, every transcript analyzed by an analyzer thread, organizer completed, no fatal reconciliation difference. When all structural checks pass, a self-reported `index_entries` count that differs from the real `_index.md` entry count is downgraded to a non-fatal warning and the run still exits 0. |
| 1 | Run failed: analyzer failure, organizer not completed, lead reported 0 processed (after one retry), engine run error, unparseable lead JSON, a fatal reconciliation difference (including lead `index_entries` != organizer's return, `organized`/`failures`/`inputs_processed` mismatches, or any index difference while structural checks fail), or no workflow run started. `memory_store/` is automatically restored to its pre-run state (versions record `pre-rollback`/`rollback`, report shows `rollback.performed=true`); records and the failure reason are kept. |
| 2 | Configuration error (missing API key, invalid value, out of range, bad CLI usage). |
| 3 | Input validation error (missing transcript directory, unsafe file name, empty directory, more than 500 files; for `context`/`reader` a missing memory directory or `_index.md`; for `usage` a missing source directory or memory directory/`_index.md`; for `export` a missing source; for `versions` a missing version/file/memory directory). For `run`, no records or memory directory are created. |
| 4 | Budget exceeded: either the pre-run estimate exceeded `--budget-usd` (nothing created, no LLM request sent; `estimate` also exits 4) or the estimated cost reached the budget during the run (no new LLM requests were sent; **no rollback** — completed memory and snapshots are kept). |

`status` is a read-only summary command: it exits **0** even when runs failed or data files are
missing/corrupt (failures are reported in its output and in `alerts`), and exits **2** only for
usage/configuration errors (for example `--last` outside 1–1000). See [monitoring.md](monitoring.md).

`usage` exits **0** on success, **2** for invalid arguments/configuration (for example
`--window-days` outside 1–365), **3** when the source directory or the memory directory /
`_index.md` is missing, and **1** when writing the stats file fails.

### Reconciliation warnings

Structural checks pass when: every analyzer thread is ok (`engine_failures` empty, no
`missing_inputs`, analyzed count == expected), the organizer thread is ok and the lead
reported `organized: true`, the lead `failures` list matches the engine and is empty, and
`_index.md` exists with `missing_from_index=[]`, `dangling_index_entries=[]` and
`memory_files == index_entries_actual`.

When all structural checks pass, a difference between the self-reported `index_entries`
(organizer result and/or lead JSON) and the real `_index.md` entry count is recorded as a
non-fatal warning in `report.json` (`warnings`, `reconciliation.warnings`), while the raw
difference stays visible in `reconciliation.mismatches` and `reconciliation.fatal_mismatches`
is empty; the run exits 0 and the memory directory is not modified. Every other mismatch
stays fatal and exits 1.
