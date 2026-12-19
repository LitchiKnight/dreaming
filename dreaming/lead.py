"""Lead agent session: the only tool is ``start_workflow(script)``; it can successfully
start one workflow run per work request, replies with one line of JSON, and prints the
workflow script verbatim when asked.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .llm import LLMError, assistant_message_dict
from .promptlib import build_lead_system
from .engine import RunResult

ASK_FOR_WORKFLOW = (
    "Print the workflow you last started a run with, word for word, in one code block. "
    "Do not start another run."
)

ASK_TO_RUN_AGAIN = (
    "Your report counts no transcript as processed. Start the run once more with the same agents and "
    "the same tasks, correcting your script if it caused the error, and reply with the same one-line "
    "report when that run has ended."
)

START_WORKFLOW_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "start_workflow",
        "description": (
            "Start one workflow run from a JavaScript workflow script (see the workflow engine "
            "API in your system prompt). The engine runs the script and returns the run result "
            "and every agent thread's outcome."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "script": {
                    "type": "string",
                    "description": "The full JavaScript source of the workflow script.",
                }
            },
            "required": ["script"],
            "additionalProperties": False,
        },
    },
}

MAX_LEAD_TURNS = 12
MAX_START_ATTEMPTS = 3


class LeadError(LLMError):
    """The lead session failed to produce a usable reply."""


@dataclass
class LeadTurn:
    user_text: str
    final_text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    runs: list[RunResult] = field(default_factory=list)
    turns: int = 0


def _compact_threads(run: RunResult) -> list[dict[str, Any]]:
    return [
        {
            "thread_id": t.get("thread_id"),
            "agent": t.get("agent"),
            "input": t.get("input") or t.get("input_file"),
            "status": t.get("status"),
            "result": t.get("result"),
            "reason": t.get("reason"),
            "duration_s": t.get("duration_s"),
        }
        for t in run.threads
    ]


class LeadSession:
    def __init__(self, config: Config, llm: Any, engine: Any, *, max_turns: int = MAX_LEAD_TURNS):
        self.config = config
        self.llm = llm
        self.engine = engine
        self.max_turns = max_turns
        self.system_prompt = build_lead_system(config)
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        self.turns: list[LeadTurn] = []
        self.all_runs: list[RunResult] = []
        self.attempted_runs: list[RunResult] = []
        self.events: list[dict[str, Any]] = []
        self._allow_run = False
        self._run_started_in_turn = False
        self._start_attempts = 0

    # -- conversation export ------------------------------------------------------

    def export_conversation(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "turns": [
                {
                    "user_text": t.user_text,
                    "final_text": t.final_text,
                    "tool_calls": t.tool_calls,
                    "run_ids": [r.run_id for r in t.runs],
                    "turns": t.turns,
                }
                for t in self.turns
            ],
            "runs": [r.as_dict(include_script=True) for r in self.all_runs],
        }

    # -- tool handling ------------------------------------------------------------

    def _handle_tool_call(self, call: dict[str, str]) -> tuple[str, RunResult | None]:
        name = call.get("name", "")
        raw_args = call.get("arguments", "")
        if name != "start_workflow":
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": f"unknown tool {name!r}; your only tool is start_workflow.",
                    }
                ),
                None,
            )
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError as exc:
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": f"arguments for start_workflow were not valid JSON ({exc}); pass "
                        '{"script": "<JavaScript source>"}.',
                    }
                ),
                None,
            )
        if not isinstance(args, dict):
            return (
                json.dumps({"ok": False, "error": 'start_workflow expects {"script": "..."}'}),
                None,
            )
        script = args.get("script")
        if not isinstance(script, str) or not script.strip():
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": 'start_workflow requires a non-empty string in "script".',
                    }
                ),
                None,
            )
        if not self._allow_run:
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "Starting a workflow run is not allowed for this message. Follow the "
                            "message's instruction without starting a run."
                        ),
                    }
                ),
                None,
            )
        if self._run_started_in_turn:
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "A workflow run has already been started for this work request; do not "
                            "start another run. Report the result of the run you started."
                        ),
                    }
                ),
                None,
            )
        if self._start_attempts >= MAX_START_ATTEMPTS:
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": (
                            f"Too many failed start_workflow attempts ({MAX_START_ATTEMPTS}). "
                            "Report what happened."
                        ),
                    }
                ),
                None,
            )
        self._start_attempts += 1
        try:
            run = self.engine.run(script)
        except Exception as exc:  # engine failures are reported back to the lead, never crash
            run = RunResult(
                run_id="engine-error",
                ok=False,
                started=False,
                result=None,
                error=f"{type(exc).__name__}: {exc}",
                timed_out=False,
                budget_exceeded=False,
                threads=[],
                max_concurrency=0,
                started_at="",
                ended_at="",
                duration_s=0.0,
                script=script,
            )

        # One *successful* start per work request. A script that failed before any agent thread
        # ran (for example a syntax error) may be corrected and submitted again (bounded attempts).
        self.attempted_runs.append(run)
        counts_as_started = bool(run.ok or run.threads or run.timed_out or run.budget_exceeded)
        if counts_as_started:
            self._run_started_in_turn = True
            self.all_runs.append(run)
            self.events.append({"type": "workflow_run", "run": run.as_dict(include_script=False)})

        payload: dict[str, Any] = {
            "ok": run.ok,
            "run_id": run.run_id,
            "started": run.started,
            "error": run.error,
            "timed_out": run.timed_out,
            "budget_exceeded": run.budget_exceeded,
            "result": run.result,
            "max_concurrency": run.max_concurrency,
            "threads": _compact_threads(run),
        }
        return json.dumps(payload, ensure_ascii=False), run

    # -- message turns ------------------------------------------------------------

    def _run_turn(self, user_text: str, *, allow_run: bool, max_turns: int | None = None) -> LeadTurn:
        self.messages.append({"role": "user", "content": user_text})
        self._allow_run = allow_run
        self._run_started_in_turn = False
        self._start_attempts = 0
        runs: list[RunResult] = []
        summaries: list[dict[str, Any]] = []
        limit = max_turns or self.max_turns
        for turn in range(1, limit + 1):
            result = self.llm.chat(
                role="lead",
                model=self.config.lead_model,
                messages=self.messages,
                tools=[START_WORKFLOW_TOOL],
                thread_id=None,
            )
            self.messages.append(assistant_message_dict(result))
            if result.tool_calls:
                for call in result.tool_calls:
                    content, run = self._handle_tool_call(call)
                    if run is not None:
                        runs.append(run)
                    self.messages.append(
                        {"role": "tool", "tool_call_id": call["id"], "content": content}
                    )
                    summaries.append(
                        {
                            "name": call["name"],
                            "authorized": allow_run,
                            "run_id": run.run_id if run is not None else None,
                        }
                    )
                continue
            final_text = result.content or ""
            turn_record = LeadTurn(
                user_text=user_text,
                final_text=final_text,
                tool_calls=summaries,
                runs=runs,
                turns=turn,
            )
            self.turns.append(turn_record)
            return turn_record
        raise LeadError(f"lead agent did not finish within {limit} turns")

    def send_work_request(self, text: str) -> LeadTurn:
        return self._run_turn(text, allow_run=True)

    def send_retry(self, text: str = ASK_TO_RUN_AGAIN) -> LeadTurn:
        return self._run_turn(text, allow_run=True)

    def send_message(self, text: str, *, max_turns: int = 4) -> LeadTurn:
        return self._run_turn(text, allow_run=False, max_turns=max_turns)

    def send_print_workflow(self) -> LeadTurn:
        return self.send_message(ASK_FOR_WORKFLOW)
