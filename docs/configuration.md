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
- The effective configuration is printed (with `DEEPSEEK_API_KEY` shown as `<redacted>`)
  at the start of every run, at the top of `report.md` and in `report.json`. The API key
  and any secret value are never written to logs, records or reports.

## Options

| Config key | CLI flag | Environment variable | Type | Default | Range | Description | Example |
| --- | --- | --- | --- | --- | --- | --- | --- |
| api_key | — | DEEPSEEK_API_KEY | string (secret) | — (required) | required (non-empty) | DeepSeek API key. Read from the environment or the project .env file only; it is redacted in terminal output and reports and must never be committed. | your-deepseek-api-key |
| base_url | --base-url | DEEPSEEK_BASE_URL | string | https://api.deepseek.com | http:// or https:// URL | DeepSeek OpenAI-compatible API base URL. Use https://api.deepseek.com (the root, without any protocol-compatibility sub-path). | https://api.deepseek.com |
| transcripts | --transcripts | DREAMING_TRANSCRIPTS | path | example_data/memory_distill/transcripts | directory path (relative paths resolve against the project root) | Directory of input transcript files (.txt, .log, .json, .jsonl, .md). Files are read-only. | example_data/memory_distill/transcripts |
| memory_dir | --memory-dir | DREAMING_MEMORY_DIR | path | memory_store | directory path (relative paths resolve against the project root) | Local wiki-style memory directory (Markdown files + _index.md). Created if missing; updated incrementally on later runs. | memory_store |
| records_dir | --records-dir | DREAMING_RECORDS_DIR | path | records | directory path (relative paths resolve against the project root) | Root directory for per-run record folders (git-ignored). Each run creates records/<UTC timestamp>/. | records |
| lead_model | — | DREAMING_LEAD_MODEL | string | deepseek-v4-pro | non-empty model name | Model for the lead agent that writes and starts the workflow. | deepseek-v4-pro |
| analyzer_model | — | DREAMING_ANALYZER_MODEL | string | deepseek-flash | non-empty model name | Model for transcript-analyzer agent threads (one per transcript). | deepseek-flash |
| organizer_model | — | DREAMING_ORGANIZER_MODEL | string | deepseek-flash | non-empty model name | Model for the single memory-organizer thread run after all analyzers. | deepseek-flash |
| node_bin | — | DREAMING_NODE_BIN | string | — (auto-detect) | existing Node.js (v22+) executable path or command name; unset = auto-detect | Node.js (v22 or newer) executable used to run workflow scripts in the sandbox. When unset, the engine looks for node on PATH, then common install locations. | /opt/homebrew/bin/node |
| max_concurrency | --max-concurrency | DREAMING_MAX_CONCURRENCY | integer | 64 | 1–64 | Maximum number of agent threads running at the same time in the workflow engine; extra step.agent calls queue until a slot frees. | 8 |
| group_size | --group-size | DREAMING_GROUP_SIZE | integer | 20 | 1–500 | Group size written into the work request sent to the lead ("groups of about N"); the lead shapes the workflow script around it. | 5 |
| run_timeout_minutes | --run-timeout-minutes | DREAMING_RUN_TIMEOUT_MINUTES | integer | 180 | 1–1440 | Timeout in minutes for one workflow run; on timeout the sandbox process is terminated and queued or running threads are cancelled. | 180 |
| budget_usd | --budget-usd | DREAMING_BUDGET_USD | number | 5 | > 0 and ≤ 10000 | Estimated-cost ceiling in USD for the whole run (lead + all agent threads). No new LLM request is sent once the estimated cost reaches it. | 5 |
| thinking | --thinking | DREAMING_THINKING | enum | enabled | enabled \| disabled | DeepSeek thinking mode for every request. With tools, reasoning_content is sent back with the assistant history; disabled lowers cost. | enabled |

## Notes on specific options

- **api_key**: there is no CLI flag on purpose (command lines are visible in process
  lists). Put `DEEPSEEK_API_KEY` in the environment or in `.env`. The project never reads
  `ANTHROPIC_*` variables or calls Anthropic endpoints.
- **base_url**: must be the DeepSeek OpenAI-compatible root (`https://api.deepseek.com`).
  The Anthropic-compatible endpoint suffix (`/anthropic`) is a different protocol and
  should not be used here.
- **models**: the defaults put the stronger model (`deepseek-v4-pro`) on the lead agent
  and the cheaper model (`deepseek-flash`) on the analyzer and organizer threads. Any
  role can be overridden independently, e.g. all `deepseek-flash` to lower cost. Unknown
  model names are priced using `deepseek-flash` rates and flagged in the report notes.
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

## `.env` example

Copy `.env.example` to `.env` (git-ignored) and fill in your key:

```dotenv
DEEPSEEK_API_KEY=your-deepseek-api-key
# DREAMING_LEAD_MODEL=deepseek-v4-pro
# DREAMING_ANALYZER_MODEL=deepseek-flash
# DREAMING_ORGANIZER_MODEL=deepseek-flash
# DREAMING_MAX_CONCURRENCY=64
# DREAMING_GROUP_SIZE=20
# DREAMING_THINKING=enabled
# DREAMING_NODE_BIN=/opt/homebrew/bin/node
```

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Run succeeded: lead JSON parsed, every transcript analyzed by an analyzer thread, organizer completed, no fatal reconciliation difference. When all structural checks pass, a self-reported `index_entries` count that differs from the real `_index.md` entry count is downgraded to a non-fatal warning and the run still exits 0. |
| 1 | Run failed: analyzer failure, organizer not completed, lead reported 0 processed (after one retry), engine run error, unparseable lead JSON, a fatal reconciliation difference (including lead `index_entries` != organizer's return, `organized`/`failures`/`inputs_processed` mismatches, or any index difference while structural checks fail), or no workflow run started. |
| 2 | Configuration error (missing API key, invalid value, out of range, bad CLI usage). |
| 3 | Input validation error (missing transcript directory, unsafe file name, empty directory, more than 500 files). No records or memory directory are created. |
| 4 | Budget exceeded: estimated cost reached `--budget-usd`; no new LLM requests were sent; completed memory and snapshots are kept. |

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
