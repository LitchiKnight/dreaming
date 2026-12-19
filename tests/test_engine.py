import time

import pytest

from dreaming.agents import ThreadOutcome, validate_schema
from dreaming.engine import ConcurrencyLimiter, WorkflowEngine
from dreaming.llm import UsageLedger
from helpers import FakeThreadRunner

INPUTS = [
    {"path": "/inputs/01-one.txt", "name": "01-one.txt"},
    {"path": "/inputs/02-two.txt", "name": "02-two.txt"},
    {"path": "/inputs/03-three.txt", "name": "03-three.txt"},
]


def make_engine(runner, **kwargs):
    kwargs.setdefault("timeout_s", 15)
    kwargs.setdefault("inputs", INPUTS)
    return WorkflowEngine(thread_runner=runner, **kwargs)


def test_phases_run_in_order_and_receive_prev_results():
    events = []

    def runner(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        events.append((agent, brief))
        if agent == "memory-organizer":
            return ThreadOutcome(ok=True, result={"index_entries": 1, "changes": ["c"]}, model="m", turns=1)
        return ThreadOutcome(ok=True, result={"summary": brief}, model="m", turns=1)

    runner = FakeThreadRunner(runner)
    eng = make_engine(runner)
    script = """
return await step.workflow({
  name: "ordered",
  description: "phases",
  phases: [
    { title: "Analyze", run: async (step) => {
        const r = await step.agent({ agent: "transcript-analyzer", brief: "analyze /inputs/01-one.txt" });
        return { first: r, value: 40 };
    } },
    { title: "Organize", run: async (step, prev) => {
        const r = await step.agent({ agent: "memory-organizer", brief: "organize; saw " + JSON.stringify(prev.value) });
        return { prev: prev, org: r };
    } },
  ],
});
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert res.result["prev"]["value"] == 40
    assert res.result["prev"]["first"]["ok"] is True
    assert res.result["prev"]["first"]["summary"] == "analyze /inputs/01-one.txt"
    assert res.result["org"]["ok"] is True
    assert res.result["org"]["index_entries"] == 1
    assert events[0][0] == "transcript-analyzer"
    assert events[1] == ("memory-organizer", "organize; saw 40")
    assert [t["agent"] for t in res.threads] == ["transcript-analyzer", "memory-organizer"]
    assert res.threads[0]["input"] == "/inputs/01-one.txt"
    assert res.threads[0]["input_file"] == "01-one.txt"


def test_parallel_preserves_input_order_despite_finish_order():
    def behavior(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        idx = int(brief.split()[-1])
        time.sleep({0: 0.18, 1: 0.01, 2: 0.09, 3: 0.03}[idx])
        return ThreadOutcome(ok=True, result={"summary": f"done-{idx}"}, model="m", turns=1)

    runner = FakeThreadRunner(behavior)
    eng = make_engine(runner, max_concurrency=4)
    script = """
return await step.workflow({
  name: "par", description: "par",
  phases: [{ title: "A", run: async (step) => {
    return await step.parallel([0, 1, 2, 3], (i) => step.agent({ agent: "transcript-analyzer", brief: "item " + i }));
  } }],
});
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert [r["summary"] for r in res.result] == ["done-0", "done-1", "done-2", "done-3"]
    assert runner.max_active > 1


def test_max_concurrency_is_enforced_and_queues_the_rest():
    runner = FakeThreadRunner(delay=0.12)
    eng = make_engine(runner, max_concurrency=3)
    script = """
const items = [0, 1, 2, 3, 4, 5, 6, 7];
const results = await step.parallel(items, (i) =>
  step.agent({ agent: "transcript-analyzer", brief: "item " + i })
);
return { count: results.length, allOk: results.every((r) => r.ok) };
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert res.result == {"count": 8, "allOk": True}
    assert res.max_concurrency == 3
    assert runner.max_active == 3
    assert len(res.threads) == 8
    assert all(t["status"] == "ok" for t in res.threads)


def test_max_concurrency_one_is_serial():
    runner = FakeThreadRunner(delay=0.03)
    eng = make_engine(runner, max_concurrency=1)
    script = """
const r = await step.parallel([0, 1, 2], (i) => step.agent({ agent: "transcript-analyzer", brief: "item " + i }));
return r.length;
"""
    res = eng.run(script)
    assert res.ok
    assert res.max_concurrency == 1
    assert runner.max_active == 1


def test_large_concurrency_limit_actually_runs_in_parallel():
    runner = FakeThreadRunner(delay=0.15)
    eng = make_engine(runner, max_concurrency=64)
    script = """
const items = [0, 1, 2, 3, 4, 5];
return await step.parallel(items, (i) => step.agent({ agent: "transcript-analyzer", brief: "item " + i }));
"""
    res = eng.run(script)
    assert res.ok
    assert runner.max_active >= 2
    assert res.max_concurrency == runner.max_active
    assert res.max_concurrency <= 6


def test_unregistered_agent_and_options_are_rejected_without_stopping_run():
    runner = FakeThreadRunner()
    eng = make_engine(runner, max_concurrency=4)
    script = """
const out = {};
out.unknown = await step.agent({ agent: "inline-coder", brief: "do things" });
out.inline = await step.agent({ agent: { name: "sub", prompt: "x" }, brief: "do things" });
out.timeout = await step.agent({ agent: "transcript-analyzer", brief: "b", timeout: 30 });
out.extra = await step.agent({ agent: "transcript-analyzer", brief: "b", foo: 1 });
out.noBrief = await step.agent({ agent: "transcript-analyzer" });
out.badSchema = await step.agent({ agent: "memory-organizer", brief: "b", schema: "nope" });
out.good = await step.agent({ agent: "transcript-analyzer", brief: "analyze /inputs/01-one.txt" });
return out;
"""
    res = eng.run(script)
    assert res.ok, res.error
    for key in ("unknown", "inline", "timeout", "extra", "noBrief", "badSchema"):
        assert res.result[key]["ok"] is False, key
        assert res.result[key]["reason"], key
    assert "not registered" in res.result["unknown"]["reason"]
    assert "inline" in res.result["inline"]["reason"]
    assert "timeout" in res.result["timeout"]["reason"]
    assert "foo" in res.result["extra"]["reason"]
    assert res.result["good"]["ok"] is True
    rejected = [t for t in res.threads if t["status"] == "rejected"]
    assert len(rejected) == 6
    assert all(t["reason"] for t in rejected)
    # only the valid call reached the runner
    assert len(runner.calls) == 1


def test_single_thread_failure_does_not_stop_run():
    def behavior(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        if "bad" in brief:
            return ThreadOutcome(ok=False, reason="model exploded", model="m", turns=2)
        return ThreadOutcome(ok=True, result={"summary": "fine"}, model="m", turns=1)

    runner = FakeThreadRunner(behavior)
    eng = make_engine(runner, max_concurrency=3)
    script = """
return await step.parallel(["good", "bad", "good2"], (name) =>
  step.agent({ agent: "transcript-analyzer", brief: "item " + name })
);
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert [r["ok"] for r in res.result] == [True, False, True]
    assert res.result[1] == {"ok": False, "reason": "model exploded"}
    bad_threads = [t for t in res.threads if t["status"] == "failed"]
    assert len(bad_threads) == 1
    assert bad_threads[0]["reason"] == "model exploded"
    assert bad_threads[0]["turns"] == 2
    assert len([t for t in res.threads if t["status"] == "ok"]) == 2


def test_thread_runner_exception_becomes_failed_thread():
    def behavior(**kwargs):
        raise RuntimeError("runner crashed")

    runner = FakeThreadRunner(behavior)
    eng = make_engine(runner)
    script = 'return await step.agent({ agent: "transcript-analyzer", brief: "x" });'
    res = eng.run(script)
    assert res.ok
    assert res.result["ok"] is False
    assert "runner crashed" in res.result["reason"]
    assert res.threads[0]["status"] == "failed"


def test_schema_validation_success_and_failure():
    def behavior(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        if "bad" in brief:
            return ThreadOutcome(ok=True, result={"summary": "wrong shape"}, model="m", turns=1)
        return ThreadOutcome(ok=True, result={"index_entries": 4, "changes": ["merged a into b"]}, model="m", turns=1)

    runner = FakeThreadRunner(behavior)
    eng = make_engine(runner)
    script = """
const schema = {
  type: "object",
  properties: {
    index_entries: { type: "integer" },
    changes: { type: "array", items: { type: "string" } },
  },
  required: ["index_entries", "changes"],
  additionalProperties: false,
};
const good = await step.agent({ agent: "memory-organizer", brief: "good", schema });
const bad = await step.agent({ agent: "memory-organizer", brief: "bad", schema });
return { good, bad };
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert res.result["good"] == {"ok": True, "index_entries": 4, "changes": ["merged a into b"]}
    assert res.result["bad"]["ok"] is False
    assert "schema" in res.result["bad"]["reason"]
    statuses = {t["brief"]: t["status"] for t in res.threads}
    assert statuses == {"good": "ok", "bad": "failed"}
    bad_thread = [t for t in res.threads if t["brief"] == "bad"][0]
    assert bad_thread["result"] == {"summary": "wrong shape"}
    assert "missing required property" in bad_thread["reason"]


def test_validate_schema_subset():
    assert validate_schema({"a": 1}, {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}) is None
    assert validate_schema({"a": True}, {"type": "object", "properties": {"a": {"type": "integer"}}}) is not None
    assert validate_schema({"a": 1.5}, {"type": "object", "properties": {"a": {"type": "number"}}}) is None
    assert validate_schema([1, "x"], {"type": "array", "items": {"type": "string"}}).startswith("$[0]")
    assert validate_schema([], {"type": "array", "minItems": 1}) is not None
    assert validate_schema("ab", {"type": "string", "minLength": 3}) is not None
    assert validate_schema(5, {"type": "integer", "maximum": 3}) is not None
    assert validate_schema("x", {"enum": ["a", "b"]}) is not None
    assert validate_schema("a", {"anyOf": [{"type": "integer"}, {"type": "string"}]}) is None
    assert validate_schema({"a": 1, "b": 2}, {"type": "object", "properties": {"a": {}}, "additionalProperties": False}) is not None
    assert validate_schema("anything", True) is None
    assert validate_schema("anything", False) is not None
    assert validate_schema(None, {"type": "null"}) is None


def test_thread_records_and_usage_provider():
    def behavior(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        return ThreadOutcome(
            ok=True,
            result={"summary": "s"},
            model="deepseek-flash",
            turns=3,
            tool_calls=7,
            input="/inputs/02-two.txt",
            input_file="02-two.txt",
            usage={"prompt_tokens": 1, "estimated_cost_usd": 0.001},
        )

    ledger = UsageLedger(10.0)
    from datetime import UTC, datetime

    ledger.add(
        role="analyzer",
        model="deepseek-flash",
        usage={"prompt_tokens": 100, "completion_tokens": 20, "cache_hit_tokens": 40, "cache_miss_tokens": 60},
        at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        thread_id="t1",
    )
    runner = FakeThreadRunner(behavior)
    eng = make_engine(runner, usage_provider=ledger.thread_usage, ledger=ledger)
    res = eng.run(
        'return await step.agent({ agent: "transcript-analyzer", brief: "please analyze /inputs/02-two.txt" });'
    )
    assert res.ok
    t = res.threads[0]
    assert t["agent"] == "transcript-analyzer"
    assert t["brief"] == "please analyze /inputs/02-two.txt"
    assert t["input"] == "/inputs/02-two.txt"
    assert t["input_file"] == "02-two.txt"
    assert t["started_at"] and t["ended_at"]
    assert t["duration_s"] >= 0
    assert t["status"] == "ok"
    assert t["result"] == {"summary": "s"}
    assert t["reason"] is None
    assert t["model"] == "deepseek-flash"
    assert t["turns"] == 3
    assert t["tool_calls"] == 7
    assert t["tokens"]["prompt_tokens"] == 100
    assert t["tokens"]["cache_hit_tokens"] == 40
    assert t["cost_usd"] > 0
    assert t["run_id"] == res.run_id
    assert t["thread_id"] == "t1"


def test_budget_gate_stops_new_threads():
    ledger = UsageLedger(0.0001)
    from datetime import UTC, datetime

    ledger.add(
        role="lead",
        model="deepseek-flash",
        usage={"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000},
        at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
    )
    runner = FakeThreadRunner()
    eng = make_engine(runner, ledger=ledger, usage_provider=ledger.thread_usage)
    script = """
const a = await step.agent({ agent: "transcript-analyzer", brief: "one" });
const b = await step.agent({ agent: "memory-organizer", brief: "two" });
return [a, b];
"""
    res = eng.run(script)
    assert res.ok
    assert res.budget_exceeded is True
    assert all(r["ok"] is False for r in res.result)
    assert "budget" in res.result[0]["reason"].lower()
    assert len(runner.calls) == 0
    assert all(t["status"] == "failed" for t in res.threads)
    assert all("budget" in (t["reason"] or "").lower() for t in res.threads)


def test_engine_reuses_sequential_runs_with_unique_ids():
    runner = FakeThreadRunner()
    eng = make_engine(runner)
    script = 'return await step.agent({ agent: "transcript-analyzer", brief: "item" });'
    r1 = eng.run(script)
    r2 = eng.run("return 42;")
    assert r1.ok and r2.ok
    assert r1.run_id == "run-1" and r2.run_id == "run-2"
    assert r1.threads[0]["thread_id"] == "t1"
    assert r2.result == 42 and r2.threads == []


def test_workflow_errors_and_invalid_phase():
    eng = make_engine(FakeThreadRunner())
    res = eng.run(
        """
return await step.workflow({ name: "x", description: "y", phases: [
  { title: "A", run: async (step) => { return "a"; } },
  { title: "B", run: async (step, prev) => { throw new Error("phase B failed after " + prev); } },
] });
"""
    )
    assert res.ok is False
    assert res.started is True
    assert "phase B failed after a" in (res.error or "")

    res2 = eng.run('return await step.workflow({ name: "x", phases: "not-a-list" });')
    assert res2.ok is False
    assert "phases" in (res2.error or "")

    res3 = eng.run('const r = await step.parallel("not-array", (x) => x); return r;')
    assert res3.ok is False
    assert "array" in (res3.error or "")


def test_limiter_cancel_while_waiting():
    limiter = ConcurrencyLimiter(1)
    import threading

    cancel = threading.Event()
    assert limiter.acquire(cancel, None) is True
    cancel.set()
    assert limiter.acquire(cancel, None) is False
    limiter.release()
    assert limiter.active == 0
    assert limiter.acquire(threading.Event(), None) is True
    limiter.release()
