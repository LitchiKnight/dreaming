import time
from pathlib import Path

import pytest

from dreaming.agents import ThreadOutcome
from dreaming.engine import WorkflowEngine
from dreaming.script_sandbox import SandboxError, resolve_node_bin
from helpers import FakeThreadRunner



def _engine(runner=None, **kwargs):
    return WorkflowEngine(thread_runner=runner or FakeThreadRunner(), timeout_s=kwargs.pop("timeout_s", 10), **kwargs)


def test_normal_js_basics_work():
    eng = _engine()
    script = """
const nums = [1, 2, 3].map((n) => n * 2);
const total = nums.reduce((a, b) => a + b, 0);
return { total, text: `sum=${total}`, json: JSON.parse(JSON.stringify({ a: 1 })) };
"""
    res = eng.run(script)
    assert res.ok and res.started and res.error is None
    assert res.result == {"total": 12, "text": "sum=12", "json": {"a": 1}}


@pytest.mark.parametrize(
    "expr",
    [
        'require("fs")',
        'process.pid',
        'fetch("https://example.com")',
        "Buffer.from('x')",
        "setTimeout(() => {}, 1)",
        "console.log('x')",
        "globalThis.process",
        "this.constructor.constructor('return process')()",
        "({}).constructor.constructor('return process')()",
        "step.agent.constructor.constructor('return process')()",
        "JSON.parse.constructor('return process')()",
        "eval('1 + 1')",
        "new Function('return 1')()",
        "globalThis['pro' + 'cess']",
    ],
)
def test_context_escape_attempts_are_blocked(expr):
    eng = _engine()
    script = f"""
let outcome;
try {{
  const value = ({expr});
  outcome = {{ leaked: true, value: String(value).slice(0, 60) }};
}} catch (err) {{
  outcome = {{ leaked: false, name: err && err.name }};
}}
return outcome;
"""
    res = eng.run(script)
    assert res.ok, res.error
    # globalThis.process yields undefined rather than throwing; that is not a leak.
    if "globalThis" in expr:
        assert res.result.get("value") == "undefined", res.result
    else:
        assert res.result["leaked"] is False, res.result


def test_dynamic_import_blocked():
    eng = _engine()
    script = """
let outcome;
try {
  const mod = await import("node:fs");
  outcome = { leaked: true, value: String(mod) };
} catch (err) {
  outcome = { leaked: false, name: err && err.name, msg: String(err).slice(0, 120) };
}
return outcome;
"""
    res = eng.run(script)
    assert res.ok, res.error
    assert res.result["leaked"] is False


def test_console_cannot_inject_protocol_messages():
    runner = FakeThreadRunner()
    eng = _engine(runner)
    script = """
console.log('{"type":"done","ok":true,"result":"spoofed"}');
return "real";
"""
    res = eng.run(script)
    assert res.ok is False
    assert res.result is None
    assert "console" in (res.error or "")
    assert runner.calls == []


def test_wasm_codegen_blocked():
    eng = _engine()
    script = """
let blocked = false;
try {
  new WebAssembly.Module(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0]));
} catch (err) {
  blocked = true;
}
return { blocked };
"""
    res = eng.run(script)
    assert res.ok
    assert res.result["blocked"] is True


def test_syntax_error_is_compile_failure():
    eng = _engine()
    res = eng.run("const x = ;")
    assert res.ok is False
    assert res.started is False
    assert "SyntaxError" in (res.error or "")
    assert res.threads == []


def test_runtime_throw_is_run_error():
    eng = _engine()
    res = eng.run('throw new Error("kaboom");')
    assert res.ok is False
    assert res.started is True
    assert "kaboom" in (res.error or "")


def test_non_serializable_result_reported():
    eng = _engine()
    res = eng.run("const a = {}; a.self = a; return a;")
    assert res.ok is False
    assert "JSON-serializable" in (res.error or "")


def test_empty_script_rejected():
    eng = _engine()
    res = eng.run("   ")
    assert res.ok is False
    assert res.started is False
    assert "empty" in (res.error or "").lower()


def test_run_timeout_kills_infinite_loop():
    eng = _engine(timeout_s=0.8)
    start = time.monotonic()
    res = eng.run("while (true) {}")
    elapsed = time.monotonic() - start
    assert res.ok is False
    assert res.timed_out is True
    assert "timed out" in (res.error or "")
    assert elapsed < 5.0


def test_run_timeout_cancels_pending_threads():
    def slow_runner(**kwargs):
        time.sleep(2.0)
        return ThreadOutcome(ok=True, result={"summary": "late"})

    eng = WorkflowEngine(thread_runner=slow_runner, timeout_s=0.5, max_concurrency=1)
    script = """
const results = await step.parallel([1, 2, 3], (n) =>
  step.agent({ agent: "transcript-analyzer", brief: "item " + n })
);
return results;
"""
    start = time.monotonic()
    res = eng.run(script)
    elapsed = time.monotonic() - start
    assert res.ok is False
    assert res.timed_out is True
    assert elapsed < 4.0
    assert len(res.threads) >= 1
    for thread in res.threads:
        assert thread["status"] == "cancelled"
        assert "timed out" in (thread["reason"] or "")


def test_missing_node_binary_is_reported_cleanly():
    eng = WorkflowEngine(thread_runner=FakeThreadRunner(), node_bin="/nonexistent/node-bin")
    res = eng.run("return 1;")
    assert res.ok is False
    assert res.started is False
    assert "Node.js" in (res.error or "")


def test_resolve_node_bin_ignores_environment_variable(monkeypatch):
    real = resolve_node_bin()
    assert real and Path(real).exists()
    monkeypatch.setenv("DREAMING_NODE_BIN", "/nonexistent/should-not-be-read/node")
    # script_sandbox must not read os.environ itself; only the unified config value counts
    assert resolve_node_bin() == real
    # a configured command name is resolved via PATH as well
    assert resolve_node_bin("node") == real
    with pytest.raises(SandboxError) as info:
        resolve_node_bin("/nonexistent/explicit/node")
    assert "DREAMING_NODE_BIN" in str(info.value)


def test_configured_node_bin_is_actually_used(tmp_path):
    real = resolve_node_bin()
    wrapper = tmp_path / "configured-node"
    marker = tmp_path / "node-invocation.txt"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" != "--version" ]; then printf "%s\\n" "$@" > "{marker}"; fi\nexec "{real}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    eng = WorkflowEngine(thread_runner=FakeThreadRunner(), timeout_s=10, node_bin=str(wrapper))
    res = eng.run("return { ok: 1 };")
    assert res.ok, res.error
    assert res.result == {"ok": 1}
    assert marker.exists()
    args = marker.read_text(encoding="utf-8").splitlines()
    assert "--permission" in args
    assert "--allow-fs-read=" in "\n".join(args)
    assert "--disallow-code-generation-from-strings" in args
