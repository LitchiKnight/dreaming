# Canonical plain-text transcript format (dreaming v1)

This document is the **single contract** for the canonical plain-text transcript that
`dreaming export` produces and that `dreaming`'s analyzer reads. It matches the format
description in `dreaming/prompts/analyzer_system.md` (which is not modified by the
exporter work). Source adapters in `dreaming/exporters/` only parse their own logs into
the intermediate representation (IR); the shared renderer
(`dreaming/exporters/render.py`) is the only code that writes this format.

Version: `dreaming.transcript_format/v1` (paired with `dreaming.prompts.analyzer_system`
as delivered in Phase 1/2; if a new label is ever added, update this document **and**
`dreaming/prompts/analyzer_system.md` together and bump this version).

## 1. Grammar (BNF-style)

```bnf
transcript      ::= session-line "\n" "\n" notes "\n" "\n" thread ("\n" "\n" thread)* "\n"?
                 |  session-line "\n" "\n" notes "\n" "\n" thread ("\n" "\n" thread)*
session-line    ::= "SESSION " session-id " | title: " title " | agent: " agent " | created: " created-iso
notes           ::= note-line ("\n" note-line)*
note-line       ::= "NOTE ABOUT THIS FILE: " one-line-text
thread          ::= thread-header "\n" "\n" block ("\n" "\n" block)*
                 |  thread-header
thread-header   ::= "=== primary thread " thread-id ": " agent-name " ==="
                 |  "=== sub-thread " thread-id ": " agent-name " ==="
block           ::= user-block
                 |  agent-block
                 |  tool-call-block
                 |  tool-result-block
                 |  thread-message-block
                 |  event-block
user-block      ::= "USER:" ("\n" escaped-text)?
agent-block     ::= "AGENT:" ("\n" escaped-text)?
tool-call-block ::= "TOOL CALL " tool-name ":" ("\n" field-line)*
field-line      ::= field-name ":" (" " single-line-value)?       (* single line *)
                 |  field-name ":\n" escaped-text                   (* multi-line value *)
tool-result-block ::= "TOOL RESULT (" tool-name "):" ("\n" escaped-text)?
                    |  "TOOL RESULT (" tool-name ") [error]:" ("\n" escaped-text)?
thread-message-block ::= "THREAD MESSAGE SENT to " agent ":" ("\n" escaped-text)?
                       |  "THREAD MESSAGE RECEIVED from " agent ":" ("\n" escaped-text)?
event-block     ::= "EVENT " event-type ": " compact-json
escaped-text    ::= escaped-line ("\n" escaped-line)*
escaped-line    ::= " " line                   (* when line looks like structure; see §3 *)
                 |  line                       (* otherwise *)
```

`SESSION` fields are separated by ` | `. `agent` is the adapter's `SOURCE` name (for
example `claude-code`). `created` is an ISO-8601 UTC timestamp. Field values never
contain the ` | ` separator because titles are sanitized (§4).

## 2. Labels and blocks

- `SESSION <id> | title: <title> | agent: <agent> | created: <ISO time>` — the first line.
  `<id>` is the session id; `<title>` is a sanitized summary (summary entry, custom title
  or the first user message); `<agent>` is the source adapter name; `<created>` is the
  earliest timestamp (or the source file's mtime when no timestamp exists).
- `NOTE ABOUT THIS FILE: <text>` — one or more lines directly below the `SESSION` line.
  These describe the file itself (source path, exporter information) and are **not**
  facts about the project. The renderer always emits at least one note line.
- `=== primary thread <id>: <agent name> ===` — the session's main thread.
- `=== sub-thread <id>: <agent name> ===` — any other thread (for example a Claude Code
  sidechain/agent thread).
- `USER:` — a message to the thread's agent; in the primary thread, the user's.
- `AGENT:` — a message the thread's agent wrote.
- `TOOL CALL <tool>:` — the call's input, field by field as `name: value`; a value of
  several lines starts on the line below its name:
  ```text
  TOOL CALL bash:
  command:
  echo one
  echo two
  description: run two commands
  ```
  Non-string values (objects, arrays, numbers, booleans, null) are rendered as compact
  single-line JSON (`ensure_ascii=False, sort_keys=True, separators=(",", ":")`). String
  values are rendered verbatim (no JSON quotes), one line after `field: `, or starting on
  the next line when the string contains a newline. Field order follows the source's
  input order.
- `TOOL RESULT (<tool>):` — what the call returned. `TOOL RESULT (<tool>) [error]:` marks
  an error the tool reported (a failed command may have no such mark and show its failure
  only in the result's text). `<tool>` is paired from the originating `tool_use` id; an
  unmatched result uses `unknown`.
- `THREAD MESSAGE SENT to <agent>:` and `THREAD MESSAGE RECEIVED from <agent>:` — a
  message between threads, where `<agent>` is the other thread's agent name or thread id.
- `EVENT <type>: <JSON>` — anything else, such as a system/meta event; the JSON is on the
  same line: compact (`separators=(",", ":")`), sorted keys (`sort_keys=True`),
  `ensure_ascii=False`, so it is deterministic and single-line.

Blocks are separated by **one blank line**. A thread header is followed by one blank line
and its first block. Lines inside a block (including its own blank lines) belong to that
block until the next label or thread header line.

## 3. Label-collision escaping

Inside any block (message text, tool result text, tool-call field values, thread message
text), a line that would otherwise read as structure is prefixed with **one space**:

- a line starting with `USER:`, `AGENT:`, `TOOL CALL ` (ending with `:`),
  `TOOL RESULT (` (ending with `):` or `) [error]:`),
  `THREAD MESSAGE SENT to ...:` or `THREAD MESSAGE RECEIVED from ...:`,
  `EVENT <type>:`; or
- a line that is a thread header (`=== primary thread ... ===` /
  `=== sub-thread ... ===`); or
- a line starting with `SESSION ` or `SESSION` alone; or
- a line starting with `NOTE ABOUT THIS FILE:`.

A line already indented by one space does not match and is not escaped again. This rule
is applied uniformly by `escape_content_line` in `dreaming/exporters/render.py`.

## 4. Title and file-name rules

- **Title sanitization**: all whitespace runs (including newlines/tabs) collapse to one
  space; `|` is replaced with `/`; the result is trimmed; empty → `Untitled session`;
  longer than 120 characters → first 117 characters (trimmed) + `...`.
- **Output file name**: `<safe-session-id>.txt`, where safe characters are ASCII
  letters, digits, `.`, `_` and `-`; any other character becomes `_`; the first character
  must be a letter, a digit or `_` (otherwise it is replaced by `_`); the base is capped at
  120 characters; empty becomes `session`. Collisions get `-2`, `-3`, … before `.txt`
  (for example `foo-2.txt`). The mapping is recorded in the manifest.
- Output directories are created `0700`, output files and `export_manifest.json` are
  written `0600`. Source files are only read; an output whose rendered content is
  identical to the existing file is **not rewritten** (its mtime is preserved) and is
  recorded as `unchanged`.

## 5. `EVENT` JSON serialization

`EVENT` payloads are serialized by:

```python
json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
```

That is: single line (newlines inside strings are escaped as `\n`), object keys sorted,
no spaces after separators, non-ASCII characters kept as UTF-8. The same serializer is
used for non-string `TOOL CALL` field values.

## 6. Manifest (`export_manifest.json`)

Schema `dreaming.export_manifest/v1`:

```json
{
  "schema": "dreaming.export_manifest/v1",
  "source": "claude-code",
  "source_path": "/abs/source",
  "since": "2026-12-19T00:00:00Z" ,
  "settle_seconds": 0,
  "secret_redaction": "enabled",
  "redacted_total": 2,
  "exported": [
    {
      "source_path": "/abs/source/session.jsonl",
      "output": "/abs/out/session.txt",
      "session_id": "session",
      "events": 42,
      "created": "2026-12-19T00:00:00Z",
      "last_activity": "2026-12-19T00:05:00Z",
      "status": "written",
      "redactions": 2
    }
  ],
  "skipped": [
    {"source_path": "/abs/source/old.jsonl", "reason": "before-since"}
  ],
  "warnings": ["/abs/source/session.jsonl: line 12: skipped invalid JSON (...)"],
  "totals": {"written": 1, "unchanged": 0, "skipped": 1, "warnings": 1}
}
```

- `since` is `null` when `--since` was not given.
- `status` is `written` (new or content changed) or `unchanged` (identical content
  existed; file not rewritten).
- `secret_redaction` is `enabled` (default) or `disabled`; when enabled, secret values
  in the rendered plain-text transcript matching the high-confidence patterns
  (`docs/configuration.md`) are replaced with `[REDACTED]` **before** the file is
  written (the grammar/labels above are unchanged). `redactions` per exported file and
  the manifest-level `redacted_total` count replacements; matched values are never
  written to the manifest, logs or reports. Source `.jsonl` files are never modified.
- Standard skip reasons used by adapters: `still-active`, `empty`, `no-events`,
  `before-since`, `unsupported-extension`, `unreadable`, or a file-specific reason.
- Invalid JSON lines are skipped, collected in `warnings`, and never abort the export.

## 7. Positive example (golden shape)

```text
SESSION sess-1 | title: Fix the tidewick tests | agent: claude-code | created: 2026-12-19T09:00:00Z

NOTE ABOUT THIS FILE: Source: /home/user/.claude/projects/demo/sess-1.jsonl
NOTE ABOUT THIS FILE: Exported by dreaming's claude-code exporter; this note describes the file itself and is not a fact about the project.

=== primary thread sess-1: claude-code ===

USER:
Run the tests with FOO=1.

AGENT:
I will run them now.

TOOL CALL Bash:
command: FOO=1 python -m pytest
description: run tests

TOOL RESULT (Bash):
2 passed

EVENT system: {"subtype":"turn_duration"}

=== sub-thread sidechain: claude-code ===

AGENT:
Checking the helper.

TOOL CALL read:
path: tidewick/util.py

TOOL RESULT (read):
def helper(): ...

USER:
 USER: this line was label-like in the source and was escaped with one leading space
```

## 8. Analyzer contract correspondence

The analyzer prompt (`dreaming/prompts/analyzer_system.md`) is the reader's contract and
states verbatim:

- "A plain-text export opens with a `SESSION` line that gives the session's id and
  title, the agent's name and when the session was created."
- "Below it come any `NOTE ABOUT THIS FILE:` lines" (they describe the file itself, not
  facts to record);
- "one section per thread, each under a header line: `=== primary thread <id>: <agent name> ===`
  for the session's main thread, and `=== sub-thread <id>: <agent name> ===` for each
  other thread";
- "A section gives its thread's events in order as blocks with a blank line between
  them. Each block opens with a label line": `USER:`, `AGENT:`, `TOOL CALL <tool>:`,
  `TOOL RESULT (<tool>):`, `TOOL RESULT (<tool>) [error]:`,
  `THREAD MESSAGE SENT to <agent>:`, `THREAD MESSAGE RECEIVED from <agent>:`,
  `EVENT <type>:`;
- "A line indented by one space that would otherwise read as a label, a thread header
  or a `SESSION` or `NOTE ABOUT THIS FILE:` line is part of the text above it."

Those phrases are kept identical here so this document, the renderer output and the
analyzer prompt stay one contract. `tests/test_exporters.py` checks them together with a
golden transcript; if a new label is ever introduced, update both this document and
`dreaming/prompts/analyzer_system.md` and bump the format version in the header.
