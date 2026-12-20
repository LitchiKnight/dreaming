"""Local workflow engine: executes a lead-written JavaScript workflow script in the
Node sandbox and runs registered agent threads with a configurable concurrency limit,
queueing, run timeout and per-thread records.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from .agents import REGISTERED_AGENTS, ThreadOutcome, validate_schema
from .llm import BudgetExceededError
from .script_sandbox import ScriptSandbox, SandboxError

AGENT_OPTIONS = frozenset({"agent", "brief", "schema"})
# A thread whose final result fails parsing/format validation gets one automatic retry
# in a fresh session within the same workflow run (other threads are not re-run).
THREAD_FORMAT_RETRIES = 1


def _merge_usage(acc: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(item, dict):
        return acc
    for key, value in item.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            acc[key] = acc.get(key, 0) + value
        elif key not in acc:
            acc[key] = value
    return acc


def _usage_delta(previous: dict[str, Any] | None, current: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(current, dict):
        return None
    if not isinstance(previous, dict):
        return dict(current)
    out: dict[str, Any] = {}
    for key, value in current.items():
        prev_value = previous.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and isinstance(prev_value, (int, float))
            and not isinstance(prev_value, bool)
        ):
            out[key] = value - prev_value
        else:
            out[key] = value
    return out


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class ConcurrencyLimiter:
    """Counting limiter with cancellable waiting (one instance per run)."""

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self._cond = threading.Condition()
        self._active = 0

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    def acquire(self, cancel_event: threading.Event, deadline: float | None) -> bool:
        with self._cond:
            while self._active >= self.limit:
                if cancel_event.is_set() or (deadline is not None and time.monotonic() > deadline):
                    return False
                self._cond.wait(timeout=0.05)
            if cancel_event.is_set() or (deadline is not None and time.monotonic() > deadline):
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify()


@dataclass
class RunResult:
    run_id: str
    ok: bool
    started: bool
    result: Any
    error: str | None
    timed_out: bool
    budget_exceeded: bool
    threads: list[dict[str, Any]]
    max_concurrency: int
    started_at: str
    ended_at: str
    duration_s: float
    script: str
    stderr: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self, *, include_script: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "run_id": self.run_id,
            "ok": self.ok,
            "started": self.started,
            "result": self.result,
            "error": self.error,
            "timed_out": self.timed_out,
            "budget_exceeded": self.budget_exceeded,
            "threads": self.threads,
            "max_concurrency": self.max_concurrency,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": round(self.duration_s, 3),
            "stderr": self.stderr,
            "events": self.events,
        }
        if include_script:
            data["script"] = self.script
        return data


class _RunState:
    def __init__(self, run_id: str, max_concurrency: int, timeout_s: float):
        self.run_id = run_id
        self.limiter = ConcurrencyLimiter(max_concurrency)
        self.timeout_s = timeout_s
        self.started_mono = time.monotonic()
        self.deadline = self.started_mono + timeout_s
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.threads: list[dict[str, Any]] = []
        self.workers: list[threading.Thread] = []
        self.active = 0
        self.max_active = 0
        self.budget_exceeded = False
        self.sandbox: ScriptSandbox | None = None


ThreadRunner = Callable[..., ThreadOutcome]


class WorkflowEngine:
    def __init__(
        self,
        *,
        thread_runner: ThreadRunner,
        max_concurrency: int = 64,
        timeout_s: float = 180 * 60.0,
        registered_agents: tuple[str, ...] | list[str] = REGISTERED_AGENTS,
        node_bin: str | None = None,
        bridge_path: Path | str | None = None,
        usage_provider: Callable[[str], dict[str, Any] | None] | None = None,
        ledger: Any | None = None,
        inputs: list[dict[str, Any]] | None = None,
        now_fn: Callable[[], datetime] = _utc_now,
    ):
        self.thread_runner = thread_runner
        self.max_concurrency = int(max_concurrency)
        self.timeout_s = float(timeout_s)
        self.registered_agents = tuple(registered_agents)
        self.node_bin = node_bin
        self.bridge_path = bridge_path
        self.usage_provider = usage_provider
        self.ledger = ledger
        self.inputs = list(inputs or [])
        self._now = now_fn
        self._run_lock = threading.Lock()
        self._id_lock = threading.Lock()
        self._run_seq = 0
        self._thread_seq = 0

    # -- helpers ------------------------------------------------------------------

    def _next_run_id(self) -> str:
        with self._id_lock:
            self._run_seq += 1
            return f"run-{self._run_seq}"

    def _next_thread_id(self) -> str:
        with self._id_lock:
            self._thread_seq += 1
            return f"t{self._thread_seq}"

    def _match_input(self, text: str | None) -> tuple[str | None, str | None]:
        if not text:
            return None, None
        candidates: list[tuple[int, str, str]] = []
        for item in self.inputs:
            path = item.get("path")
            name = item.get("name")
            if path and path in text:
                candidates.append((len(path), path, name or ""))
            elif name and name in text:
                candidates.append((len(name), path or "", name))
        if not candidates:
            return None, None
        candidates.sort(key=lambda entry: entry[0], reverse=True)
        _length, path, name = candidates[0]
        return path or None, name or None

    @staticmethod
    def _validate_params(params: Any) -> str | None:
        if not isinstance(params, dict):
            return "step.agent expects one object argument { agent, brief, schema? }"
        extras = sorted(set(params) - AGENT_OPTIONS)
        if extras:
            listed = ", ".join(repr(e) for e in extras)
            return (
                f"step.agent does not accept option(s) {listed}; only agent, brief and "
                "schema are allowed (there is no timeout option on step.agent)."
            )
        agent = params.get("agent")
        if not isinstance(agent, str):
            if isinstance(agent, dict):
                return "inline agent definitions are not accepted; use a registered agent name."
            return "step.agent requires 'agent' to be a registered agent name string."
        if agent not in REGISTERED_AGENTS:
            return (
                f"agent {agent!r} is not registered; the engine only registers: "
                f"{', '.join(REGISTERED_AGENTS)}."
            )
        brief = params.get("brief")
        if not isinstance(brief, str) or not brief.strip():
            return "step.agent requires 'brief' to be a non-empty string."
        if "schema" in params:
            schema = params["schema"]
            if not isinstance(schema, (dict, bool)):
                return "step.agent 'schema' must be a JSON Schema object."
        return None

    def _record_rejection(
        self,
        state: _RunState,
        *,
        agent: Any,
        brief: Any,
        reason: str,
        status: str = "rejected",
    ) -> dict[str, Any]:
        now = _iso(self._now())
        text = brief if isinstance(brief, str) else None
        input_path, input_name = self._match_input(text)
        rec: dict[str, Any] = {
            "thread_id": self._next_thread_id(),
            "run_id": state.run_id,
            "agent": agent if isinstance(agent, str) else (json.dumps(agent) if isinstance(agent, dict) else None),
            "brief": text,
            "input": input_path,
            "input_file": input_name,
            "requested_at": now,
            "started_at": None,
            "ended_at": now,
            "duration_s": 0.0,
            "status": status,
            "result": None,
            "reason": reason,
            "model": None,
            "turns": 0,
            "tool_calls": 0,
            "tokens": None,
            "cost_usd": 0.0,
            "attempts": 0,
            "retries": 0,
            "attempt_history": [],
        }
        with state.lock:
            state.threads.append(rec)
        return rec

    # -- request handling ---------------------------------------------------------

    def _handle_request(self, state: _RunState, req_id: int, method: str, params_json: str) -> None:
        sandbox = state.sandbox
        if sandbox is None:
            return
        if method != "agent":
            sandbox.send_error(req_id, f"unknown workflow bridge method {method!r}")
            return
        try:
            params = json.loads(params_json) if params_json else None
        except json.JSONDecodeError as exc:
            reason = f"step.agent options were not valid JSON: {exc}"
            self._record_rejection(state, agent=None, brief=None, reason=reason)
            sandbox.send_response(req_id, {"ok": False, "reason": reason})
            return
        reject_reason = self._validate_params(params)
        if reject_reason is not None:
            agent = params.get("agent") if isinstance(params, dict) else None
            brief = params.get("brief") if isinstance(params, dict) else None
            self._record_rejection(state, agent=agent, brief=brief, reason=reject_reason)
            sandbox.send_response(req_id, {"ok": False, "reason": reject_reason})
            return

        agent = params["agent"]
        brief = params["brief"]
        thread_id = self._next_thread_id()
        now = _iso(self._now())
        input_path, input_name = self._match_input(brief)
        rec: dict[str, Any] = {
            "thread_id": thread_id,
            "run_id": state.run_id,
            "agent": agent,
            "brief": brief,
            "input": input_path,
            "input_file": input_name,
            "requested_at": now,
            "started_at": None,
            "ended_at": None,
            "duration_s": 0.0,
            "status": "queued",
            "result": None,
            "reason": None,
            "model": None,
            "turns": 0,
            "tool_calls": 0,
            "tokens": None,
            "cost_usd": 0.0,
            "attempts": 0,
            "retries": 0,
            "attempt_history": [],
        }
        with state.lock:
            state.threads.append(rec)

        if state.cancel_event.is_set():
            reason = "run timed out before the thread started"
            self._mark_cancelled(state, rec, reason)
            sandbox.send_response(req_id, {"ok": False, "reason": reason})
            return
        if self.ledger is not None:
            try:
                self.ledger.ensure_budget()
            except BudgetExceededError as exc:
                state.budget_exceeded = True
                reason = f"budget exceeded: {exc}"
                self._finalize(state, rec, status="failed", reason=reason)
                sandbox.send_response(req_id, {"ok": False, "reason": reason})
                return

        worker = threading.Thread(
            target=self._run_worker,
            args=(state, req_id, rec, params, thread_id),
            name=f"agent-thread-{thread_id}",
            daemon=True,
        )
        with state.lock:
            state.workers.append(worker)
        worker.start()

    def _finalize(
        self,
        state: _RunState,
        rec: dict[str, Any],
        *,
        status: str,
        reason: str | None = None,
        result: Any = None,
        outcome: ThreadOutcome | None = None,
        usage: dict[str, Any] | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        duration_s: float | None = None,
    ) -> None:
        with state.lock:
            rec["status"] = status
            rec["reason"] = reason
            rec["result"] = result
            rec["ended_at"] = ended_at or _iso(self._now())
            if started_at is not None:
                rec["started_at"] = started_at
            if duration_s is not None:
                rec["duration_s"] = round(duration_s, 3)
            if outcome is not None:
                rec["model"] = outcome.model
                rec["turns"] = outcome.turns
                rec["tool_calls"] = outcome.tool_calls
                if outcome.input is not None and rec.get("input") is None:
                    rec["input"] = outcome.input
                if outcome.input_file is not None and rec.get("input_file") is None:
                    rec["input_file"] = outcome.input_file
            if usage:
                rec["tokens"] = usage
                rec["cost_usd"] = float(usage.get("estimated_cost_usd", 0.0) or 0.0)
            elif outcome is not None and outcome.usage:
                rec["tokens"] = outcome.usage
                rec["cost_usd"] = float(outcome.usage.get("estimated_cost_usd", 0.0) or 0.0)

    def _mark_cancelled(self, state: _RunState, rec: dict[str, Any], reason: str) -> None:
        with state.lock:
            if rec["status"] in ("queued", "running"):
                rec["status"] = "cancelled"
                rec["reason"] = reason
                rec["ended_at"] = _iso(self._now())
                if rec.get("started_at") is None:
                    rec["duration_s"] = 0.0

    def _run_worker(
        self,
        state: _RunState,
        req_id: int,
        rec: dict[str, Any],
        params: dict[str, Any],
        thread_id: str,
    ) -> None:
        sandbox = state.sandbox
        if sandbox is None:
            return
        if not state.limiter.acquire(state.cancel_event, state.deadline):
            reason = (
                "run timed out before the thread started"
                if state.cancel_event.is_set() or time.monotonic() > state.deadline
                else "run cancelled before the thread started"
            )
            self._mark_cancelled(state, rec, reason)
            sandbox.send_response(req_id, {"ok": False, "reason": reason})
            return

        started_iso = _iso(self._now())
        started_mono = time.monotonic()
        cancelled_before_start = False
        with state.lock:
            if state.cancel_event.is_set() or time.monotonic() > state.deadline:
                cancelled_before_start = True
            else:
                rec["status"] = "running"
                rec["started_at"] = started_iso
                state.active += 1
                if state.active > state.max_active:
                    state.max_active = state.active
        if cancelled_before_start:
            state.limiter.release()
            reason = "run timed out before the thread started"
            self._mark_cancelled(state, rec, reason)
            sandbox.send_response(req_id, {"ok": False, "reason": reason})
            return

        status = "failed"
        ok = False
        reason: str | None = "agent failed without a reason"
        result: Any = None
        failure_type: str | None = None
        attempt_history: list[dict[str, Any]] = []
        usage_total: dict[str, Any] = {}
        previous_provider_usage: dict[str, Any] | None = None
        model_used: str | None = None
        turns_total = 0
        tool_calls_total = 0
        last_ended_iso: str | None = None
        max_attempts = 1 + max(0, int(THREAD_FORMAT_RETRIES))
        try:
            for attempt in range(1, max_attempts + 1):
                attempt_started_wall = self._now()
                attempt_started_iso = _iso(attempt_started_wall)
                attempt_started_mono = time.monotonic()
                try:
                    outcome = self.thread_runner(
                        agent=params["agent"],
                        brief=params["brief"],
                        thread_id=thread_id,
                        cancel_event=state.cancel_event,
                        deadline=state.deadline,
                    )
                except BudgetExceededError as exc:
                    state.budget_exceeded = True
                    outcome = ThreadOutcome(ok=False, reason=f"budget exceeded: {exc}")
                except Exception as exc:  # a thread failure must never abort the run
                    outcome = ThreadOutcome(ok=False, reason=f"{type(exc).__name__}: {exc}")
                if not isinstance(outcome, ThreadOutcome):
                    outcome = ThreadOutcome(ok=False, reason="thread runner returned an invalid outcome")

                provider_usage = None
                if self.usage_provider is not None:
                    try:
                        provider_usage = self.usage_provider(thread_id)
                    except Exception:
                        provider_usage = None
                if provider_usage is not None:
                    attempt_usage = _usage_delta(previous_provider_usage, provider_usage)
                    previous_provider_usage = provider_usage
                    usage_total = dict(provider_usage)
                else:
                    attempt_usage = outcome.usage
                    usage_total = _merge_usage(usage_total, outcome.usage)

                result = outcome.result
                ok = bool(outcome.ok)
                reason = outcome.reason
                failure_type = outcome.failure_type
                schema = params.get("schema")
                if ok and schema is not None:
                    schema_error = validate_schema(result, schema)
                    if schema_error is not None:
                        ok = False
                        reason = f"output does not match schema: {schema_error}"
                        failure_type = "result_format"

                cancelled = state.cancel_event.is_set() or time.monotonic() > state.deadline
                ended_wall = self._now()
                last_ended_iso = _iso(ended_wall)
                attempt_duration = time.monotonic() - attempt_started_mono
                if ok:
                    status = "ok"
                elif cancelled:
                    status = "cancelled"
                    reason = reason or "run timed out or was cancelled"
                else:
                    status = "failed"
                    reason = reason or "agent failed without a reason"

                attempt_rec: dict[str, Any] = {
                    "attempt": attempt,
                    "thread_id": thread_id,
                    "started_at": attempt_started_iso,
                    "ended_at": last_ended_iso,
                    "duration_s": round(attempt_duration, 3),
                    "status": status,
                    "result": result,
                    "reason": None if ok else reason,
                    "failure_type": None if ok else failure_type,
                    "model": outcome.model,
                    "turns": outcome.turns,
                    "tool_calls": outcome.tool_calls,
                    "tokens": attempt_usage,
                    "cost_usd": float((attempt_usage or {}).get("estimated_cost_usd", 0.0) or 0.0),
                }
                if outcome.input is not None:
                    attempt_rec["input"] = outcome.input
                if outcome.input_file is not None:
                    attempt_rec["input_file"] = outcome.input_file
                attempt_history.append(attempt_rec)

                model_used = outcome.model
                turns_total += int(outcome.turns or 0)
                tool_calls_total += int(outcome.tool_calls or 0)
                if outcome.input is not None and rec.get("input") is None:
                    rec["input"] = outcome.input
                if outcome.input_file is not None and rec.get("input_file") is None:
                    rec["input_file"] = outcome.input_file

                budget_hit = state.budget_exceeded or bool(getattr(self.ledger, "budget_hit", False))
                retryable = (not ok) and failure_type == "result_format"
                if ok or not retryable or cancelled or budget_hit or attempt >= max_attempts:
                    break
                # Retry this thread once in a fresh agent session (same agent/brief/input).

            duration = time.monotonic() - started_mono
            with state.lock:
                rec["status"] = status
                rec["result"] = result
                rec["attempts"] = len(attempt_history)
                rec["retries"] = max(0, len(attempt_history) - 1)
                rec["attempt_history"] = attempt_history
                if status == "cancelled":
                    # If the engine already marked this record cancelled, keep its timestamp.
                    if rec.get("ended_at") is None:
                        rec["ended_at"] = last_ended_iso or _iso(self._now())
                        rec["duration_s"] = round(duration, 3)
                    rec["reason"] = reason
                else:
                    rec["reason"] = None if ok else reason
                    rec["ended_at"] = last_ended_iso or _iso(self._now())
                    rec["duration_s"] = round(duration, 3)
                rec["model"] = model_used
                rec["turns"] = turns_total
                rec["tool_calls"] = tool_calls_total
                rec["failure_type"] = None if ok else failure_type
                if usage_total:
                    rec["tokens"] = usage_total
                    rec["cost_usd"] = float(usage_total.get("estimated_cost_usd", 0.0) or 0.0)
        except Exception as exc:  # engine-side bug: still answer the script with a failure
            status = "failed"
            ok = False
            reason = f"engine error while running thread: {type(exc).__name__}: {exc}"
            with state.lock:
                rec["status"] = "failed"
                rec["reason"] = reason
                rec["ended_at"] = _iso(self._now())
        finally:
            with state.lock:
                state.active = max(0, state.active - 1)
            state.limiter.release()

        if status == "ok":
            payload: dict[str, Any] = dict(result) if isinstance(result, dict) else {}
            payload["ok"] = True
        else:
            payload = {"ok": False, "reason": reason or "agent failed"}
        sandbox.send_response(req_id, payload)

    # -- run ----------------------------------------------------------------------

    def run(self, script: str) -> RunResult:
        with self._run_lock:
            return self._run_locked(script)

    def _run_locked(self, script: str) -> RunResult:
        run_id = self._next_run_id()
        state = _RunState(run_id, self.max_concurrency, self.timeout_s)
        started_wall = self._now()
        started_iso = _iso(started_wall)
        started_mono = time.monotonic()

        try:
            sandbox = ScriptSandbox(
                script,
                node_bin=self.node_bin,
                bridge_path=self.bridge_path,
                on_request=lambda req_id, method, params: self._handle_request(
                    state, req_id, method, params
                ),
            )
        except SandboxError as exc:
            ended_wall = self._now()
            return RunResult(
                run_id=run_id,
                ok=False,
                started=False,
                result=None,
                error=str(exc),
                timed_out=False,
                budget_exceeded=bool(getattr(self.ledger, "budget_hit", False)),
                threads=[],
                max_concurrency=0,
                started_at=started_iso,
                ended_at=_iso(ended_wall),
                duration_s=time.monotonic() - started_mono,
                script=script,
            )
        state.sandbox = sandbox
        try:
            sandbox.start()
        except SandboxError as exc:
            sandbox.close()
            ended_wall = self._now()
            return RunResult(
                run_id=run_id,
                ok=False,
                started=False,
                result=None,
                error=str(exc),
                timed_out=False,
                budget_exceeded=bool(getattr(self.ledger, "budget_hit", False)),
                threads=[],
                max_concurrency=0,
                started_at=started_iso,
                ended_at=_iso(ended_wall),
                duration_s=time.monotonic() - started_mono,
                script=script,
            )

        outcome = sandbox.wait(self.timeout_s)
        timed_out = outcome.kind == "timeout"
        ok = False
        result = None
        error: str | None = None
        started = bool(outcome.started or sandbox.started)
        events = list(outcome.events)

        if outcome.kind == "done" and outcome.done is not None:
            payload = outcome.done
            started = bool(payload.get("started", started))
            ok = bool(payload.get("ok"))
            if ok:
                result = payload.get("result")
            else:
                error = str(payload.get("error") or "workflow script failed")
        elif timed_out:
            error = f"workflow run timed out after {self.timeout_s:g} seconds"
        else:
            stderr = outcome.stderr or sandbox.stderr_text
            detail = f": {stderr[:500]}" if stderr else ""
            error = f"workflow sandbox exited unexpectedly (returncode={outcome.returncode}){detail}"

        # Stop anything still running (fire-and-forget threads after done, or a timed-out run).
        cancel_reason = (
            f"run timed out after {self.timeout_s:g} seconds" if timed_out else "run ended before the thread finished"
        )
        state.cancel_event.set()
        with state.lock:
            workers = list(state.workers)
        for worker in workers:
            worker.join(timeout=0.05 if timed_out else 0.5)
        with state.lock:
            for rec in state.threads:
                if rec["status"] in ("queued", "running"):
                    rec["status"] = "cancelled"
                    rec["reason"] = cancel_reason
                    if rec.get("ended_at") is None:
                        rec["ended_at"] = _iso(self._now())
                    if rec.get("started_at") is None:
                        rec["duration_s"] = 0.0
            threads_snapshot = copy.deepcopy(state.threads)
            max_active = state.max_active
            budget_exceeded = state.budget_exceeded or bool(getattr(self.ledger, "budget_hit", False))
        sandbox.close()

        ended_wall = self._now()
        return RunResult(
            run_id=run_id,
            ok=ok,
            started=started,
            result=result,
            error=error,
            timed_out=timed_out,
            budget_exceeded=budget_exceeded,
            threads=threads_snapshot,
            max_concurrency=max_active,
            started_at=started_iso,
            ended_at=_iso(ended_wall),
            duration_s=time.monotonic() - started_mono,
            script=script,
            stderr=outcome.stderr or sandbox.stderr_text,
            events=events,
        )
