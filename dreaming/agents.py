"""Analyzer / organizer agent sessions: tool-calling loops and result parsing."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .filedb import MemoryStore
from .llm import BudgetExceededError, LLMError, assistant_message_dict
from .promptlib import (
    ANALYZER_NAME,
    ORGANIZER_NAME,
    build_analyzer_system,
    build_organizer_system,
    build_run_preferences,
)
from .tools import TOOL_DEFINITIONS, ToolBox

REGISTERED_AGENTS = (ANALYZER_NAME, ORGANIZER_NAME)
# Analyzer sessions usually finish in ~5-15 turns; the organizer may need many targeted
# reads/edits when merging a dozen files, so it gets a larger budget.
DEFAULT_ANALYZER_MAX_TURNS = 50
DEFAULT_ORGANIZER_MAX_TURNS = 80


# ---------------------------------------------------------------------------
# Minimal JSON Schema validation (the subset used by workflow scripts)
# ---------------------------------------------------------------------------


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "any":
        return True
    return False


def validate_schema(value: Any, schema: Any, path: str = "$") -> str | None:
    """Validate ``value`` against a JSON-Schema subset. Returns None or an error text."""
    if schema is True or schema is None:
        return None
    if schema is False:
        return f"{path}: schema does not allow any value"
    if not isinstance(schema, dict):
        return f"{path}: schema must be a JSON object"
    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(value == option and type(value) is type(option) for option in schema["enum"]):
            return f"{path}: {value!r} is not one of {schema['enum']!r}"
    if "const" in schema and value != schema["const"]:
        return f"{path}: {value!r} does not equal {schema['const']!r}"

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        errors = [validate_schema(value, sub, path) for sub in schema["anyOf"]]
        if all(err is not None for err in errors):
            return f"{path}: does not match any allowed schema ({errors[0]})"
    if "allOf" in schema and isinstance(schema["allOf"], list):
        for sub in schema["allOf"]:
            err = validate_schema(value, sub, path)
            if err is not None:
                return err
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        valid = sum(1 for sub in schema["oneOf"] if validate_schema(value, sub, path) is None)
        if valid != 1:
            return f"{path}: must match exactly one schema in oneOf (matched {valid})"

    expected_type = schema.get("type")
    if expected_type is not None:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_matches_type(value, t) for t in types if isinstance(t, str)):
            return f"{path}: expected type {'/'.join(map(str, types))}, got {_json_type_name(value)}"

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    return f"{path}: missing required property {key!r}"
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, sub in properties.items():
                if key in value:
                    err = validate_schema(value[key], sub, f"{path}.{key}")
                    if err is not None:
                        return err
        additional = schema.get("additionalProperties")
        if additional is False and isinstance(properties, dict):
            extras = [k for k in value if k not in properties]
            if extras:
                return f"{path}: unexpected propert{'y' if len(extras) == 1 else 'ies'} {extras!r}"
        elif isinstance(additional, dict) and isinstance(properties, dict):
            for key, sub_value in value.items():
                if key not in properties:
                    err = validate_schema(sub_value, additional, f"{path}.{key}")
                    if err is not None:
                        return err

    if isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, (dict, bool)):
            for idx, item in enumerate(value):
                err = validate_schema(item, items_schema, f"{path}[{idx}]")
                if err is not None:
                    return err
        if isinstance(schema.get("minItems"), int) and len(value) < schema["minItems"]:
            return f"{path}: expected at least {schema['minItems']} items, got {len(value)}"
        if isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
            return f"{path}: expected at most {schema['maxItems']} items, got {len(value)}"

    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            return f"{path}: expected at least {schema['minLength']} characters"
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            return f"{path}: expected at most {schema['maxLength']} characters"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return f"{path}: {value} is less than the minimum {minimum}"
        if isinstance(maximum, (int, float)) and value > maximum:
            return f"{path}: {value} is greater than the maximum {maximum}"

    return None


# ---------------------------------------------------------------------------
# Result parsing
# ---------------------------------------------------------------------------


def _sanitize_json_fragment(text: str) -> str:
    """Repair safe, mechanically verifiable JSON syntax problems in one object span.

    - raw newline / carriage return / tab / other control characters inside strings are
      escaped (``\\n``, ``\\r``, ``\\t``, ``\\u00XX``);
    - backslash sequences that are not valid JSON escapes (for example ``\\d`` or a
      Windows path) have their backslash escaped so they become literal backslashes;
    - trailing commas before ``}`` or ``]`` are removed;
    - valid escapes, string contents and structure are left untouched.
    """
    out: list[str] = []
    index = 0
    in_string = False
    length = len(text)
    while index < length:
        ch = text[index]
        if in_string:
            if ch == "\\":
                nxt = text[index + 1] if index + 1 < length else ""
                if nxt in ('"', "\\", "/", "b", "f", "n", "r", "t"):
                    out.append(ch)
                    out.append(nxt)
                    index += 2
                    continue
                if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", text[index + 2 : index + 6]):
                    out.append(text[index : index + 6])
                    index += 6
                    continue
                # Invalid escape: keep the backslash as a literal backslash.
                out.append("\\\\")
                index += 1
                continue
            if ch == '"':
                in_string = False
                out.append(ch)
                index += 1
                continue
            if ch == "\n":
                out.append("\\n")
                index += 1
                continue
            if ch == "\r":
                out.append("\\r")
                index += 1
                continue
            if ch == "\t":
                out.append("\\t")
                index += 1
                continue
            if ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
                index += 1
                continue
            out.append(ch)
            index += 1
            continue
        if ch == '"':
            in_string = True
        out.append(ch)
        index += 1
    sanitized = "".join(out)

    # Remove trailing commas before a closing brace/bracket (outside strings).
    result: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(sanitized):
        ch = sanitized[index]
        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            index += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            index += 1
            continue
        if ch == ",":
            lookahead = index + 1
            while lookahead < len(sanitized) and sanitized[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < len(sanitized) and sanitized[lookahead] in "}]":
                index += 1
                continue
        result.append(ch)
        index += 1
    return "".join(result)


def _object_spans(text: str) -> list[tuple[int, int]]:
    """Balanced ``{...}`` spans (quote-aware) in ``text``, ordered by start position."""
    starts = [i for i, ch in enumerate(text) if ch == "{"]
    spans: list[tuple[int, int]] = []
    for start in starts:
        depth = 0
        in_string = False
        escaped = False
        end: int | None = None
        for index in range(start, len(text)):
            ch = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end is not None:
            spans.append((start, end))
    return spans


def extract_json_object(text: str | None) -> dict[str, Any] | None:
    """The last top-level JSON object in ``text``, or None.

    Tolerates Markdown code fences, prose around the object, trailing commas, raw
    newlines/control characters inside strings and invalid backslash escapes (see
    :func:`_sanitize_json_fragment`). Truncated/unbalanced JSON is not completed and
    returns None; missing required fields are rejected by the result parsers.
    """
    text = (text or "").lstrip("\ufeff")
    found: dict[str, Any] | None = None
    covered_until = -1
    for start, end in _object_spans(text):
        if start < covered_until:
            continue
        fragment = _sanitize_json_fragment(text[start:end])
        try:
            value = json.loads(fragment)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            found = value
            covered_until = end
    return found


def _parse_analyzer_result(text: str) -> tuple[dict[str, Any] | None, str | None]:
    obj = extract_json_object(text)
    if obj is None:
        return None, "final reply did not contain a JSON object with a 'summary' field"
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None, "final JSON object is missing a non-empty string 'summary' field"
    return {"summary": summary}, None


def _parse_organizer_result(text: str) -> tuple[dict[str, Any] | None, str | None]:
    obj = extract_json_object(text)
    if obj is None:
        return None, "final reply did not contain a JSON object with 'index_entries' and 'changes'"
    index_entries = obj.get("index_entries")
    changes = obj.get("changes")
    if not isinstance(index_entries, int) or isinstance(index_entries, bool) or index_entries < 0:
        return None, "final JSON object is missing an integer 'index_entries' field"
    if not isinstance(changes, list) or not all(isinstance(c, str) for c in changes):
        return None, "final JSON object is missing a 'changes' array of strings"
    return {"index_entries": index_entries, "changes": list(changes)}, None


# ---------------------------------------------------------------------------
# Agent sessions
# ---------------------------------------------------------------------------


@dataclass
class ThreadOutcome:
    ok: bool
    result: dict[str, Any] | None = None
    reason: str | None = None
    usage: dict[str, Any] | None = None
    model: str | None = None
    turns: int = 0
    tool_calls: int = 0
    input: str | None = None
    input_file: str | None = None
    # Machine-readable failure class; "result_format" means the thread finished its
    # work but its final reply could not be parsed/validated (retryable once by the
    # engine in a fresh session).
    failure_type: str | None = None


class AgentRunner:
    """Runs one analyzer or organizer session in a workflow thread."""

    def __init__(
        self,
        config: Config,
        store: MemoryStore,
        transcripts_dir: Path,
        llm: Any,
        *,
        inputs: list[dict[str, Any]] | None = None,
        max_turns: int | None = None,
        run_id: str | None = None,
        redaction_tracker: Any | None = None,
    ):
        self.config = config
        self.store = store
        self.transcripts_dir = Path(transcripts_dir)
        self.llm = llm
        self.inputs = inputs or []
        self.max_turns = max_turns
        self.run_id = run_id
        from .redaction import RedactionTracker

        redaction_enabled = config.export_secret_redaction == "enabled"
        self.redaction_tracker = (
            redaction_tracker
            if redaction_tracker is not None
            else RedactionTracker(enabled=redaction_enabled)
        )
        self.toolbox = ToolBox(
            store,
            self.transcripts_dir,
            secret_redaction=redaction_enabled,
            redaction_tracker=self.redaction_tracker,
        )

    def match_input(self, brief: str) -> tuple[str | None, str | None]:
        """Find which transcript path/name the brief refers to (longest match first)."""
        candidates: list[tuple[int, str, str]] = []
        for item in self.inputs:
            path = item["path"]
            name = item["name"]
            if path and path in brief:
                candidates.append((len(path), path, name))
            elif name and name in brief:
                candidates.append((len(name), path, name))
        if not candidates:
            return None, None
        candidates.sort(key=lambda entry: entry[0], reverse=True)
        _length, path, name = candidates[0]
        return path, name

    def _usage_for(self, thread_id: str) -> dict[str, Any] | None:
        ledger = getattr(self.llm, "ledger", None)
        if ledger is not None and hasattr(ledger, "thread_usage"):
            return ledger.thread_usage(thread_id)
        return None

    def run_thread(
        self,
        *,
        agent: str,
        brief: str,
        thread_id: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> ThreadOutcome:
        input_path, input_name = self.match_input(brief)
        base = {"input": input_path, "input_file": input_name}
        if agent not in REGISTERED_AGENTS:
            return ThreadOutcome(ok=False, reason=f"agent {agent!r} is not registered", **base)

        is_analyzer = agent == ANALYZER_NAME
        role = "analyzer" if is_analyzer else "organizer"
        model = self.config.model_for_role(role)
        run_preferences = build_run_preferences(self.config)
        system = (
            build_analyzer_system(self.config, self.store.root, run_preferences)
            if is_analyzer
            else build_organizer_system(self.config, self.store.root, run_preferences)
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": brief},
        ]
        corrections_left = 2  # up to 3 attempts total (initial reply + 2 corrections)
        tool_calls = 0
        max_turns = self.max_turns if self.max_turns is not None else (
            DEFAULT_ANALYZER_MAX_TURNS if is_analyzer else DEFAULT_ORGANIZER_MAX_TURNS
        )

        def cancelled() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return True
            if deadline is not None and time.monotonic() > deadline:
                return True
            return False

        for turn in range(1, max_turns + 1):
            if cancelled():
                return ThreadOutcome(
                    ok=False,
                    reason="run cancelled or timed out before the agent finished",
                    model=model,
                    turns=turn - 1,
                    tool_calls=tool_calls,
                    usage=self._usage_for(thread_id),
                    **base,
                )
            try:
                result = self.llm.chat(
                    role=role,
                    model=model,
                    messages=messages,
                    tools=TOOL_DEFINITIONS,
                    thread_id=thread_id,
                )
            except BudgetExceededError:
                raise
            except LLMError as exc:
                return ThreadOutcome(
                    ok=False,
                    reason=str(exc),
                    model=model,
                    turns=turn,
                    tool_calls=tool_calls,
                    usage=self._usage_for(thread_id),
                    **base,
                )
            messages.append(assistant_message_dict(result))

            if result.tool_calls:
                for call in result.tool_calls:
                    name = call["name"]
                    raw_args = call["arguments"]
                    try:
                        args = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError as exc:
                        content = (
                            f"Error: arguments for tool {name!r} were not valid JSON ({exc}). "
                            "Call the tool again with a JSON object."
                        )
                    else:
                        content = self.toolbox.execute(
                            name,
                            args,
                            context={
                                "run_id": self.run_id,
                                "agent": agent,
                                "thread_id": thread_id,
                            },
                        )
                    tool_calls += 1
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
                continue

            final_text = result.content or ""
            if is_analyzer:
                parsed, error = _parse_analyzer_result(final_text)
                nudge = (
                    'Your last reply did not contain the required JSON object. Reply with only '
                    'the JSON object on a single line and nothing else: {"summary": "<one paragraph>"}'
                )
            else:
                parsed, error = _parse_organizer_result(final_text)
                nudge = (
                    'Your last reply did not contain the required JSON object. Reply with only '
                    'the JSON object on a single line and nothing else: {"index_entries": <integer>, '
                    '"changes": ["<short change description>", ...]}'
                )
            if parsed is not None:
                return ThreadOutcome(
                    ok=True,
                    result=parsed,
                    model=model,
                    turns=turn,
                    tool_calls=tool_calls,
                    usage=self._usage_for(thread_id),
                    **base,
                )
            if corrections_left > 0:
                corrections_left -= 1
                messages.append({"role": "user", "content": nudge})
                continue
            snippet = final_text.strip().replace("\n", " ")[:200]
            return ThreadOutcome(
                ok=False,
                reason=f"{error}; final reply began: {snippet!r}",
                model=model,
                turns=turn,
                tool_calls=tool_calls,
                usage=self._usage_for(thread_id),
                failure_type="result_format",
                **base,
            )

        return ThreadOutcome(
            ok=False,
            reason=f"agent did not finish within {max_turns} turns",
            model=model,
            turns=max_turns,
            tool_calls=tool_calls,
            usage=self._usage_for(thread_id),
            **base,
        )
