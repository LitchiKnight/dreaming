import io
import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dreaming.agents import ThreadOutcome
from dreaming.config import PROJECT_ROOT
from dreaming.filedb import MemoryStore
from dreaming.llm import BudgetExceededError, UsageLedger
from dreaming.orchestrator import (
    EXIT_BUDGET,
    EXIT_FAILURE,
    EXIT_INPUT,
    EXIT_OK,
    Orchestrator,
    discover_transcripts,
    extract_code_block,
    parse_lead_report,
    reconcile,
    as_count,
)
from helpers import TEST_API_KEY, TEST_MODEL_ENV, ScriptedLLM, chat_result, make_config


def write_transcripts(tmp_path, names=None):
    names = names or ["01-alpha.txt", "02-beta.txt"]
    d = tmp_path / "transcripts"
    d.mkdir(exist_ok=True)
    paths = []
    for name in names:
        p = d / name
        p.write_text(f"SESSION {name}\nUSER:\nPlease work on {name}.\n", encoding="utf-8")
        paths.append(str(p.resolve()))
    return paths


def build_script(paths, memory_dir, *, group_size=20, reject_option=False, throw_after_analyze=False, skip_organizer=False):
    paths_js = json.dumps(paths)
    mem_js = json.dumps(str(memory_dir))
    reject = ", timeout: 5" if reject_option else ""
    throw = '\n      throw new Error("phase failed after analyzers");' if throw_after_analyze else ""
    organize = (
        f"""
    {{
      title: "Organize",
      detail: "One memory-organizer after all analyzers",
      run: async (step) =>
        step.agent({{
          agent: "memory-organizer",
          brief: "Tidy the memory directory at " + {mem_js},
          schema: {{
            type: "object",
            properties: {{
              index_entries: {{ type: "integer" }},
              changes: {{ type: "array", items: {{ type: "string" }} }},
            }},
            required: ["index_entries", "changes"],
          }},
        }}),
    }},"""
        if not skip_organizer
        else ""
    )
    return f"""
const inputs = {paths_js};
const memDir = {mem_js};
return await step.workflow({{
  name: "dream",
  description: "test workflow",
  phases: [
    {{
      title: "Analyze",
      detail: "One analyzer per transcript in groups",
      run: async (step) => {{
        const all = [];
        for (let i = 0; i < inputs.length; i += {group_size}) {{
          const group = inputs.slice(i, i + {group_size});
          const results = await step.parallel(group, (path) =>
            step.agent({{
              agent: "transcript-analyzer",
              brief: "Read the transcript at " + path + " and add its facts to " + memDir{reject},
            }})
          );
          all.push(...results);
        }}{throw}
        return all;
      }},
    }},{organize}
  ],
}});
"""


class MemoryRunner:
    """Fake agent thread runner that writes memory files like a tiny analyzer/organizer."""

    def __init__(
        self,
        memory_dir,
        names,
        *,
        fail_inputs=(),
        organizer_fail=False,
        stubs=None,
        delay=0.0,
        organizer_index_override=None,
        organizer_changes=None,
        per_input_fail_reason="simulated analyzer failure",
        extra_files=None,
        extra_index_lines=None,
    ):
        self.store = MemoryStore(memory_dir)
        self.names = list(names)
        self.fail_inputs = set(fail_inputs)
        self.organizer_fail = organizer_fail
        self.stubs = dict(stubs or {})
        self.delay = delay
        self.organizer_index_override = organizer_index_override
        self.organizer_changes = organizer_changes or ["organized memory"]
        self.per_input_fail_reason = per_input_fail_reason
        self.extra_files = dict(extra_files or {})
        self.extra_index_lines = list(extra_index_lines or [])
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def __call__(self, *, agent, brief, thread_id, cancel_event=None, deadline=None):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if agent == "transcript-analyzer":
                name = next((n for n in self.names if n in brief), None)
                if name in self.fail_inputs:
                    return ThreadOutcome(ok=False, reason=f"{self.per_input_fail_reason}: {name}", model="fake", turns=1)
                slug = Path(name).stem if name else "unknown"
                with self.store.lock:
                    (self.store.root / f"{slug}.md").write_text(
                        f"---\nname: {slug}\ndescription: Topic from {name}\n---\n\nFact from {name}\n",
                        encoding="utf-8",
                    )
                    idx = self.store.root / "_index.md"
                    text = idx.read_text(encoding="utf-8") if idx.exists() else "# Memory index\n\n## Topics\n"
                    entry = f"[[{slug}]] — topic from {name}"
                    if entry not in text:
                        if not text.endswith("\n"):
                            text += "\n"
                        text += entry + "\n"
                    idx.write_text(text, encoding="utf-8")
                return ThreadOutcome(ok=True, result={"summary": f"Analyzed {name}; wrote {slug}.md"}, model="fake", turns=1)
            if agent == "memory-organizer":
                with self.store.lock:
                    for fname, text in self.stubs.items():
                        (self.store.root / fname).write_text(text, encoding="utf-8")
                    for fname, text in self.extra_files.items():
                        (self.store.root / fname).write_text(text, encoding="utf-8")
                    if self.extra_index_lines:
                        idx = self.store.root / "_index.md"
                        text = idx.read_text(encoding="utf-8") if idx.exists() else "# Memory index\n"
                        if not text.endswith("\n"):
                            text += "\n"
                        text += "\n".join(self.extra_index_lines) + "\n"
                        idx.write_text(text, encoding="utf-8")
                    actual = self.store.index_entries() or 0
                if self.organizer_fail:
                    return ThreadOutcome(ok=False, reason="simulated organizer failure", model="fake", turns=1)
                index_entries = self.organizer_index_override if self.organizer_index_override is not None else actual
                return ThreadOutcome(
                    ok=True,
                    result={"index_entries": index_entries, "changes": list(self.organizer_changes)},
                    model="fake",
                    turns=1,
                )
            return ThreadOutcome(ok=False, reason="unknown agent in fake runner")
        finally:
            with self.lock:
                self.active -= 1


def happy_lead_responses(script, *, expected, processed, index_entries, failures=None, organized=True, changes=None):
    summary = {
        "inputs_expected": expected,
        "inputs_processed": processed,
        "failures": failures or [],
        "organized": organized,
        "index_entries": index_entries,
        "changes": changes if changes is not None else ["organized memory"],
    }
    return [
        chat_result(tool_calls=[("start_workflow", {"script": script})], reasoning="Write and start the workflow."),
        chat_result(content=json.dumps(summary), reasoning="Summarize the run."),
        chat_result(content=f"```js\n{script}\n```", reasoning="Print the script."),
    ]


def run_orch(cfg, responses, runner, ledger=None, out=None, err=None):
    ledger = ledger or UsageLedger(cfg.budget_usd)
    llm = ScriptedLLM(responses, ledger=ledger)
    stdout, stderr = io.StringIO(), io.StringIO()
    orch = Orchestrator(cfg, llm=llm, ledger=ledger, thread_runner=runner, out=out or stdout, err=err or stderr)
    code = orch.run()
    return code, llm, stdout.getvalue() or (out.getvalue() if out else ""), stderr.getvalue() or (err.getvalue() if err else "")


def find_record_dir(tmp_path):
    records = tmp_path / "records"
    dirs = sorted(p for p in records.iterdir() if p.is_dir())
    assert len(dirs) == 1
    return dirs[0]


def test_happy_path_end_to_end_records_report_and_memory(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    assert err == ""

    # memory contents
    mem = cfg.memory_dir
    assert (mem / "01-alpha.md").read_text().startswith("---\nname: 01-alpha\n")
    assert (mem / "02-beta.md").exists()
    index = (mem / "_index.md").read_text()
    assert "[[01-alpha]] — topic from 01-alpha.txt" in index
    assert "[[02-beta]] — topic from 02-beta.txt" in index
    assert MemoryStore(mem).index_entries() == 2

    rec = find_record_dir(tmp_path)
    for expected_file in [
        "run_config.json",
        "transcripts.json",
        "work_request.txt",
        "lead_conversation.json",
        "lead_final_reply.txt",
        "workflow_script.js",
        "workflow_scripts.json",
        "lead_printed_workflow.txt",
        "threads.json",
        "report.json",
        "report.md",
        "memory_after/_index.md",
        "memory_after/01-alpha.md",
        "transcripts/01-alpha.txt",
    ]:
        assert (rec / expected_file).exists(), expected_file
    assert (rec / "memory_before").is_dir()
    report = json.loads((rec / "report.json").read_text())
    assert report["status"] == "success"
    assert report["exit_code"] == 0
    assert report["lead"]["report"]["inputs_processed"] == 2
    assert report["lead"]["report"]["index_entries"] == 2
    assert report["engine"]["ok"] is True
    assert report["engine"]["max_concurrency_limit"] == 8
    assert report["engine"]["max_concurrency_observed"] == 2
    assert report["reconciliation"]["consistent"] is True
    assert report["reconciliation"]["analyzed_count"] == 2
    assert report["reconciliation"]["mismatches"] == []
    assert report["organizer"]["ok"] is True
    assert report["organizer"]["index_entries"] == 2
    assert report["organizer"]["changes"] == ["organized memory"]
    assert report["memory"]["index_entries_actual"] == 2
    assert report["memory"]["memory_files"] == 2
    assert report["memory"]["files_after"] == 3
    assert report["memory"]["missing_from_index"] == []
    assert report["workflow"]["script"] == script
    assert report["workflow"]["printed"] == script.strip()
    assert report["workflow"]["printed_matches_script"] is True
    assert report["placeholders"] == {"deleted": [], "left": []}
    assert report["problems"] == []
    # config in report is redacted
    assert report["config"]["api_key"] == "<redacted>"
    assert TEST_API_KEY not in (rec / "report.json").read_text()
    assert TEST_API_KEY not in (rec / "report.md").read_text()
    # records contents
    work_request = (rec / "work_request.txt").read_text()
    assert "groups of about 20" in work_request
    assert str(cfg.memory_dir) in work_request
    assert "transcript-analyzer" in work_request and "memory-organizer" in work_request
    for p in paths:
        assert p in work_request
    assert (rec / "workflow_script.js").read_text() == script
    assert (rec / "lead_printed_workflow.txt").read_text() == script.strip()
    threads = json.loads((rec / "threads.json").read_text())
    assert [t["agent"] for t in threads] == ["transcript-analyzer", "transcript-analyzer", "memory-organizer"]
    assert [t["status"] for t in threads] == ["ok", "ok", "ok"]
    assert threads[0]["input_file"] == "01-alpha.txt"
    lead_conv = json.loads((rec / "lead_conversation.json").read_text())
    assert lead_conv["messages"][0]["role"] == "system"
    assert "step.workflow" in lead_conv["runs"][0]["script"]
    # terminal output
    assert "Effective configuration:" in out
    assert "api_key" in out and "<redacted>" in out
    assert TEST_API_KEY not in out
    assert "Transcripts: 2 file(s)" in out
    assert "Organizer: ok=True index_entries=2" in out
    assert "Token usage and estimated cost" in out
    assert "Total duration:" in out
    assert f"Records: {rec}" in out
    # report.md
    md = (rec / "report.md").read_text()
    assert md.startswith(f"# Dreaming run report: {rec.name}")
    assert "## Effective configuration" in md
    assert "## Workflow script (received by the engine)" in md
    assert "## Token usage and estimated cost" in md
    # lead got 3 calls, all with only the start_workflow tool
    assert len(llm.calls) == 3
    assert all(c["role"] == "lead" for c in llm.calls)
    assert all(len(c["tools"]) == 1 and c["tools"][0]["function"]["name"] == "start_workflow" for c in llm.calls)
    # input transcripts were not modified
    assert (tmp_path / "transcripts" / "01-alpha.txt").read_text().startswith("SESSION 01-alpha.txt")


def test_group_size_is_written_into_work_request(tmp_path):
    paths = write_transcripts(tmp_path, [f"0{i}-t.txt" for i in range(1, 8)])
    cfg = make_config(tmp_path, group_size=5)
    script = build_script(paths, cfg.memory_dir, group_size=5)
    runner = MemoryRunner(cfg.memory_dir, [Path(p).name for p in paths])
    responses = happy_lead_responses(script, expected=7, processed=7, index_entries=7)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    rec = find_record_dir(tmp_path)
    work_request = (rec / "work_request.txt").read_text()
    assert "Work through the transcripts in groups of about 5, finishing each group before you start the next." in work_request
    assert "groups of about 20" not in work_request
    assert (rec / "workflow_script.js").read_text().count("i += 5") == 1
    report = json.loads((rec / "report.json").read_text())
    assert report["config"]["group_size"] == 5
    assert report["reconciliation"]["analyzed_count"] == 7


def test_retry_once_on_zero_processed_then_succeeds(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    bad_script = build_script(paths, cfg.memory_dir, reject_option=True)
    good_script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    first_report = {
        "inputs_expected": 2,
        "inputs_processed": 0,
        "failures": [
            {"input": paths[0], "reason": "step.agent does not accept option 'timeout'"},
            {"input": paths[1], "reason": "step.agent does not accept option 'timeout'"},
        ],
        "organized": False,
        "index_entries": None,
        "changes": [],
    }
    second_report = {
        "inputs_expected": 2,
        "inputs_processed": 2,
        "failures": [],
        "organized": True,
        "index_entries": 2,
        "changes": ["organized memory"],
    }
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": bad_script})]),
        chat_result(content=json.dumps(first_report)),
        # answer to the retry message
        chat_result(tool_calls=[("start_workflow", {"script": good_script})]),
        chat_result(content=json.dumps(second_report)),
        # print workflow request
        chat_result(content=f"```js\n{good_script}\n```"),
    ]
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    assert "counts no transcript as processed" in out
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["lead"]["retry"]["performed"] is True
    assert report["lead"]["retry"]["second_processed"] == 2
    assert "timeout" in report["lead"]["retry"]["reason"]
    assert report["engine"]["started_runs"] == 2
    assert report["engine"]["counted_run_id"] == "run-2"
    assert report["reconciliation"]["consistent"] is True
    assert report["reconciliation"]["analyzed_count"] == 2
    assert report["workflow"]["script"] == good_script
    assert report["exit_code"] == 0
    # retry message text was the cookbook sentence, sent once
    user_texts = [m["content"] for m in llm.calls[2]["messages"] if m["role"] == "user"]
    retry_texts = [t for t in user_texts if t.startswith("Your report counts no transcript as processed.")]
    assert len(retry_texts) == 1
    assert "Start the run once more with the same agents and the same tasks" in retry_texts[0]
    # all threads from both runs recorded, but reconciliation uses run-2 only
    threads = json.loads((rec / "threads.json").read_text())
    # run-1: 2 rejected analyzers + 1 organizer; run-2: 2 analyzers + 1 organizer
    assert len(threads) == 6
    assert len([t for t in threads if t["run_id"] == "run-1" and t["status"] == "rejected"]) == 2
    run_ids = {t["run_id"] for t in threads}
    assert run_ids == {"run-1", "run-2"}
    scripts = json.loads((rec / "workflow_scripts.json").read_text())
    assert [s["run_id"] for s in scripts] == ["run-1", "run-2"]
    assert scripts[0]["script"] == bad_script


def test_retry_still_zero_processed_is_sent_only_once_and_fails(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    bad_script = build_script(paths, cfg.memory_dir, reject_option=True)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    zero = {
        "inputs_expected": 2,
        "inputs_processed": 0,
        "failures": [{"input": paths[0], "reason": "rejected"}],
        "organized": False,
        "index_entries": None,
        "changes": [],
    }
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": bad_script})]),
        chat_result(content=json.dumps(zero)),
        chat_result(tool_calls=[("start_workflow", {"script": bad_script})]),
        chat_result(content=json.dumps(zero)),
        chat_result(content=f"```js\n{bad_script}\n```"),
    ]
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["lead"]["retry"]["performed"] is True
    assert report["lead"]["retry"]["second_processed"] == 0
    assert any("0 transcripts processed" in p for p in report["problems"])
    user_texts = [m["content"] for m in llm.calls[3]["messages"] if m["role"] == "user"]
    assert sum(1 for t in user_texts if t.startswith("Your report counts no transcript")) == 1


def test_reconciliation_mismatch_is_reported_and_fails(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    # lead claims 1 processed though engine shows 2, and index_entries wrong
    responses = happy_lead_responses(script, expected=2, processed=1, index_entries=5)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["consistent"] is False
    assert rec_info["analyzed_count"] == 2
    joined = " | ".join(rec_info["mismatches"])
    assert "inputs_processed=1" in joined and "2 analyzed" in joined
    assert "index_entries=5" in joined
    assert any("reconciliation mismatches" in p for p in report["problems"])
    assert "INCONSISTENT" in (rec / "report.md").read_text()


def test_unparseable_lead_json_keeps_raw_reply_and_fails(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        chat_result(content="I finished the whole dream successfully! No JSON here."),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["lead"]["report"] is None
    assert report["lead"]["report_parsed"] is False
    assert "No JSON here" in report["lead"]["raw_final_reply"]
    assert "No JSON here" in (rec / "lead_final_reply.txt").read_text()
    assert any("JSON" in p for p in report["problems"])


def test_no_workflow_run_started_fails(tmp_path):
    write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    zero = '{"inputs_expected": 2, "inputs_processed": 0, "failures": [], "organized": false, "index_entries": null, "changes": []}'
    responses = [chat_result(content=zero), chat_result(content=zero)]
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert any("did not start a workflow run" in p for p in report["problems"])
    assert report["lead"]["retry"]["performed"] is True
    assert len(llm.calls) == 2  # one work request + one retry; no print request when nothing ran


def test_single_analyzer_failure_does_not_stop_others_and_exits_nonzero(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"], fail_inputs=["01-alpha.txt"])
    failure_reason = "simulated analyzer failure: 01-alpha.txt"
    responses = happy_lead_responses(
        script,
        expected=2,
        processed=1,
        index_entries=1,
        failures=[{"input": paths[0], "reason": failure_reason}],
        organized=True,
    )
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["reconciliation"]["analyzed_count"] == 1
    assert report["reconciliation"]["missing_inputs"] == ["01-alpha.txt"]
    assert len(report["reconciliation"]["engine_failures"]) == 1
    failure = report["reconciliation"]["engine_failures"][0]
    assert failure["input_file"] == "01-alpha.txt"
    assert failure_reason in failure["reason"]
    # reconciliation is consistent with an accurate lead report
    assert report["reconciliation"]["consistent"] is True
    assert report["organizer"]["ok"] is True
    # F2: a fatal failure (exit 1) rolls memory_store back to its pre-run state.
    assert report["rollback"]["performed"] is True
    assert "analyzer failure" in report["rollback"]["reason"]
    assert not (cfg.memory_dir / "02-beta.md").exists()
    assert not (cfg.memory_dir / "01-alpha.md").exists()
    assert any("analyzer failure" in p for p in report["problems"])
    assert "01-alpha.txt" in (rec / "report.md").read_text()


def test_lead_underreporting_a_failure_is_a_mismatch(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"], fail_inputs=["01-alpha.txt"])
    # lead falsely claims everything succeeded
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=1)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["reconciliation"]["consistent"] is False
    joined = " | ".join(report["reconciliation"]["mismatches"])
    assert "01-alpha.txt" in joined
    assert "inputs_processed=2" in joined


def test_organizer_failure_is_reported(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"], organizer_fail=True)
    responses = happy_lead_responses(
        script,
        expected=2,
        processed=2,
        index_entries=None,
        organized=False,
        changes=[],
    )
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["organizer"]["ok"] is False
    assert "simulated organizer failure" in report["organizer"]["reason"]
    assert any("memory-organizer did not complete" in p for p in report["problems"])
    # reconciliation: lead organized=false matches engine organizer failure
    assert report["reconciliation"]["consistent"] is True


def test_engine_run_error_exits_nonzero(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir, throw_after_analyze=True)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2, organized=True)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["engine"]["ok"] is False
    assert "phase failed after analyzers" in report["engine"]["error"]
    assert any("workflow run failed" in p for p in report["problems"])
    # organizer never ran
    assert report["organizer"]["ok"] is False


def test_placeholder_cleanup_in_orchestrator(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(
        cfg.memory_dir,
        ["01-alpha.txt", "02-beta.txt"],
        stubs={
            "old-alpha.md": "MOVED TO [[01-alpha]]\n",
            "dangling.md": "MOVED TO [[missing-target]]\n",
            "padded.md": "extra text\nMOVED TO [[01-alpha]]\n",
        },
    )
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    mem = cfg.memory_dir
    assert not (mem / "old-alpha.md").exists()
    assert (mem / "dangling.md").exists()
    assert (mem / "padded.md").exists()
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["placeholders"]["deleted"] == [{"file": "old-alpha.md", "target": "01-alpha"}]
    assert report["placeholders"]["left"] == [{"file": "dangling.md", "target": "missing-target", "reason": "missing target"}]
    assert not (rec / "memory_after" / "old-alpha.md").exists()
    assert (rec / "memory_after" / "dangling.md").exists()
    assert (rec / "memory_before").is_dir()


@pytest.mark.parametrize("reported", [1, 9])
def test_healthy_structure_self_reported_index_count_is_only_a_warning(tmp_path, reported):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"], organizer_index_override=reported)
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=reported)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    assert err == ""
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["status"] == "success"
    assert report["exit_code"] == 0
    assert report["problems"] == []
    # warnings recorded at top level and in reconciliation, with reported and actual values
    warnings = report["warnings"]
    assert warnings and warnings == report["reconciliation"]["warnings"]
    joined = " | ".join(warnings)
    assert f"organizer self-reported index_entries={reported} but _index.md lists 2 entries" in joined
    assert "structure checks passed, using actual 2" in joined
    assert f"lead self-reported index_entries={reported} but _index.md lists 2 entries" in joined
    # reconciliation keeps the raw differences transparently, separated from fatal ones
    rec_info = report["reconciliation"]
    assert rec_info["consistent"] is True
    assert rec_info["structure_ok"] is True
    assert all(rec_info["structure"].values())
    assert rec_info["fatal_mismatches"] == []
    assert f"organizer returned index_entries={reported} but _index.md currently lists 2 entries" in rec_info["mismatches"]
    assert f"lead reported index_entries={reported} but _index.md currently lists 2 entries" in rec_info["mismatches"]
    assert rec_info["index_entries_actual"] == 2
    assert report["memory"]["index_entries_actual"] == 2
    assert report["memory"]["memory_files"] == 2
    assert report["memory"]["missing_from_index"] == []
    assert report["memory"]["dangling_index_entries"] == []
    assert report["organizer"]["index_entries"] == reported  # self-reported value is still shown
    # memory directory was not altered by the warning handling
    index_text = (cfg.memory_dir / "_index.md").read_text()
    assert index_text.count("[[01-alpha]]") == 1 and index_text.count("[[02-beta]]") == 1
    assert sorted(p.name for p in cfg.memory_dir.glob("*.md")) == ["01-alpha.md", "02-beta.md", "_index.md"]
    # terminal summary and Markdown report show the non-fatal warning clearly
    assert "Reconciliation: consistent (with warnings)" in out
    assert "Warnings (" in out and "warning: organizer self-reported index_entries=" in out
    assert "INCONSISTENT" not in out
    md = (rec / "report.md").read_text()
    assert "Consistent: **True** (with warnings)" in md
    assert "## Warnings (non-fatal)" in md
    assert f"organizer self-reported index_entries={reported} but _index.md lists 2 entries" in md
    assert "INCONSISTENT" not in md


def test_missing_from_index_keeps_index_count_mismatch_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(
        cfg.memory_dir,
        ["01-alpha.txt", "02-beta.txt"],
        organizer_index_override=5,
        extra_files={"unindexed.md": "---\nname: unindexed\ndescription: not in index\n---\n\nFact\n"},
    )
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=5)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is False
    assert rec_info["structure"]["index_matches_memory_files"] is False
    assert report["memory"]["missing_from_index"] == ["unindexed.md"]
    assert rec_info["warnings"] == []
    assert report["warnings"] == []
    assert rec_info["consistent"] is False
    assert any("organizer returned index_entries=5 but _index.md currently lists 2" in m for m in rec_info["fatal_mismatches"])
    assert any("reconciliation mismatches" in p for p in report["problems"])
    assert "INCONSISTENT" in (find_record_dir(tmp_path) / "report.md").read_text()


def test_dangling_index_entry_keeps_index_count_mismatch_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(
        cfg.memory_dir,
        ["01-alpha.txt", "02-beta.txt"],
        organizer_index_override=5,
        extra_index_lines=["[[ghost-topic]] — entry with no file"],
    )
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=5)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is False
    assert report["memory"]["dangling_index_entries"] == ["ghost-topic"]
    assert rec_info["warnings"] == []
    assert rec_info["consistent"] is False
    assert any("organizer returned index_entries=5" in m for m in rec_info["fatal_mismatches"])
    assert rec_info["index_entries_actual"] == 3


def test_healthy_structure_lead_index_entries_differs_from_organizer_is_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    # organizer is right (2 == actual), but the lead reports 1 instead of the organizer's 2
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=1)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is True  # all structural checks pass
    assert rec_info["consistent"] is False
    assert any(
        "lead reported index_entries=1 but the organizer returned 2" in m
        for m in rec_info["fatal_mismatches"]
    )
    # the lead-vs-actual difference is still visible as a non-fatal warning
    assert any("lead self-reported index_entries=1 but _index.md lists 2" in w for w in rec_info["warnings"])
    assert any("reconciliation mismatches" in p for p in report["problems"])
    assert "INCONSISTENT" in (find_record_dir(tmp_path) / "report.md").read_text()


def test_healthy_structure_organized_mismatch_is_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(
        script, expected=2, processed=2, index_entries=2, organized=False, changes=[]
    )
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is False
    assert any("organized=false" in m for m in rec_info["fatal_mismatches"])
    assert rec_info["warnings"] == []
    assert rec_info["consistent"] is False


def test_healthy_structure_failures_mismatch_is_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(
        script,
        expected=2,
        processed=2,
        index_entries=2,
        failures=[{"input": paths[0], "reason": "lead invented a failure"}],
    )
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is False
    assert rec_info["consistent"] is False
    assert any("differ from lead-reported failures" in m for m in rec_info["fatal_mismatches"])
    assert rec_info["warnings"] == []


def test_healthy_structure_processed_mismatch_is_fatal(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=1, index_entries=2)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["consistent"] is False
    assert any("inputs_processed=1" in m for m in rec_info["fatal_mismatches"])
    assert rec_info["warnings"] == []


def test_analyzer_failure_prevents_index_count_downgrade(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    failure_reason = "simulated analyzer failure: 01-alpha.txt"
    runner = MemoryRunner(
        cfg.memory_dir,
        ["01-alpha.txt", "02-beta.txt"],
        fail_inputs=["01-alpha.txt"],
        organizer_index_override=5,
    )
    responses = happy_lead_responses(
        script,
        expected=2,
        processed=1,
        index_entries=5,
        failures=[{"input": paths[0], "reason": failure_reason}],
        organized=True,
    )
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    rec_info = report["reconciliation"]
    assert rec_info["structure_ok"] is False
    assert rec_info["structure"]["analyzers_ok"] is False
    assert rec_info["warnings"] == []
    assert rec_info["consistent"] is False
    assert any("organizer returned index_entries=5" in m for m in rec_info["fatal_mismatches"])
    assert any("analyzer failure" in p for p in report["problems"])
    assert "INCONSISTENT" in (find_record_dir(tmp_path) / "report.md").read_text()


def test_reconcile_memory_files_count_mismatch_blocks_downgrade():
    from dreaming.engine import RunResult

    inputs = [{"path": "/t/a.txt", "name": "a.txt"}]
    run = RunResult(
        run_id="run-1",
        ok=True,
        started=True,
        result=None,
        error=None,
        timed_out=False,
        budget_exceeded=False,
        threads=[
            {"thread_id": "t1", "agent": "transcript-analyzer", "status": "ok", "input": "/t/a.txt", "input_file": "a.txt", "result": {"summary": "s"}},
            {"thread_id": "t2", "agent": "memory-organizer", "status": "ok", "input": None, "input_file": None, "result": {"index_entries": 4, "changes": ["c"]}},
        ],
        max_concurrency=1,
        started_at="",
        ended_at="",
        duration_s=0.1,
        script="",
    )
    report = {
        "inputs_expected": 1,
        "inputs_processed": 1,
        "failures": [],
        "organized": True,
        "index_entries": 4,
        "changes": ["c"],
    }
    # missing_from_index/dangling empty but memory_files (1) != index_entries_actual (3)
    rec = reconcile(
        expected_inputs=inputs,
        counted_run=run,
        report=report,
        index_entries_actual=3,
        index_present=True,
        missing_from_index=[],
        dangling_index_entries=[],
        memory_files=1,
    )
    assert rec["structure_ok"] is False
    assert rec["warnings"] == []
    assert rec["consistent"] is False
    assert len(rec["fatal_mismatches"]) == 2

    healthy = reconcile(
        expected_inputs=inputs,
        counted_run=run,
        report=report,
        index_entries_actual=3,
        index_present=True,
        missing_from_index=[],
        dangling_index_entries=[],
        memory_files=3,
    )
    assert healthy["structure_ok"] is True
    assert healthy["consistent"] is True
    assert healthy["fatal_mismatches"] == []
    assert len(healthy["warnings"]) == 2
    assert len(healthy["mismatches"]) == 2


def test_budget_exceeded_from_lead_exits_4_and_keeps_records(tmp_path):
    write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = [BudgetExceededError("estimated cost reached the budget")]
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_BUDGET
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["status"] == "budget_exceeded"
    assert report["usage"]["budget_exceeded"] is True
    assert any("budget" in p.lower() for p in report["problems"])
    assert (rec / "memory_after").is_dir()
    assert (rec / "report.md").exists()


def test_budget_exceeded_during_workflow_exits_4(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = build_script(paths, cfg.memory_dir)
    ledger = UsageLedger(0.10)
    base_runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    calls = []

    def budget_runner(**kwargs):
        calls.append(kwargs["agent"])
        if len(calls) == 1:
            # First analyzer spends over the budget and reports budget exhaustion.
            ledger.add(
                role="analyzer",
                model="deepseek-flash",
                usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
                at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
            )
            raise BudgetExceededError("estimated cost reached the budget")
        return base_runner(**kwargs)

    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        chat_result(content='{"inputs_expected": 2, "inputs_processed": 2, "failures": [], "organized": true, "index_entries": 2, "changes": []}'),
    ]
    code, llm, out, err = run_orch(cfg, responses, budget_runner, ledger=ledger)
    assert code == EXIT_BUDGET
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["engine"]["budget_exceeded"] is True
    assert report["usage"]["budget_exceeded"] is True
    assert len(calls) == 1  # no new agent thread ran after the budget was reached
    assert all(t["status"] == "failed" for t in report["engine"]["threads"])
    assert all("budget" in (t["reason"] or "").lower() for t in report["engine"]["threads"])
    assert any("budget" in p.lower() for p in report["problems"])
    assert report["lead"]["error"] and "budget" in report["lead"]["error"].lower()
    assert report["status"] == "budget_exceeded"


def test_input_validation_errors_create_no_records_or_memory(tmp_path):
    d = tmp_path / "transcripts"
    d.mkdir()
    (d / "bad name.txt").write_text("x")
    cfg = make_config(tmp_path)
    runner = MemoryRunner(cfg.memory_dir, [])
    llm = ScriptedLLM([])
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=UsageLedger(5), thread_runner=runner, out=out, err=err).run()
    assert code == EXIT_INPUT
    assert "bad name.txt" in err.getvalue()
    assert "Rename" in err.getvalue()
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "memory_store").exists()
    assert llm.calls == []
    assert runner.max_active == 0


def test_missing_transcripts_dir_is_exit_3(tmp_path):
    cfg = make_config(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=ScriptedLLM([]), thread_runner=MemoryRunner(cfg.memory_dir, []), out=out, err=err).run()
    assert code == EXIT_INPUT
    assert "does not exist" in err.getvalue()
    assert not (tmp_path / "records").exists()


def test_empty_and_wrong_extension_files_are_skipped_and_reported(tmp_path):
    d = tmp_path / "transcripts"
    d.mkdir()
    (d / "01-alpha.txt").write_text("SESSION alpha\nUSER:\nhi\n")
    (d / "02-beta.md").write_text("notes\n")
    (d / "empty.txt").write_text("")
    (d / "notes.csv").write_text("a,b\n")
    (d / "folder").mkdir()
    cfg = make_config(tmp_path)
    paths = [str((d / "01-alpha.txt").resolve()), str((d / "02-beta.md").resolve())]
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.md"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    assert "skipped empty.txt: empty" in out
    assert "skipped notes.csv: not one of" in out
    assert "skipped folder: a folder" in out
    rec = find_record_dir(tmp_path)
    transcripts = json.loads((rec / "transcripts.json").read_text())
    assert transcripts["count"] == 2
    skipped = {item["name"]: item["reason"] for item in transcripts["skipped"]}
    assert skipped["empty.txt"] == "empty"
    assert "not one of" in skipped["notes.csv"]
    assert skipped["folder"] == "a folder"


def test_more_than_500_transcripts_is_rejected(tmp_path):
    d = tmp_path / "transcripts"
    d.mkdir()
    for i in range(501):
        (d / f"t{i:03d}.txt").write_text("x")
    cfg = make_config(tmp_path)
    with pytest.raises(Exception) as info:
        discover_transcripts(d)
    assert "500" in str(info.value)
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=ScriptedLLM([]), thread_runner=MemoryRunner(cfg.memory_dir, []), out=out, err=err).run()
    assert code == EXIT_INPUT
    assert "500" in err.getvalue()


def test_concurrency_limit_recorded_in_report(tmp_path):
    names = [f"0{i}-t.txt" for i in range(1, 5)]
    paths = write_transcripts(tmp_path, names)
    cfg = make_config(tmp_path, max_concurrency=2)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, names, delay=0.1)
    responses = happy_lead_responses(script, expected=4, processed=4, index_entries=4)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["engine"]["max_concurrency_limit"] == 2
    assert report["engine"]["max_concurrency_observed"] == 2
    assert runner.max_active == 2


def test_high_concurrency_limit_produces_parallel_threads(tmp_path):
    names = [f"0{i}-t.txt" for i in range(1, 5)]
    paths = write_transcripts(tmp_path, names)
    cfg = make_config(tmp_path, max_concurrency=64)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, names, delay=0.15)
    responses = happy_lead_responses(script, expected=4, processed=4, index_entries=4)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert 2 <= report["engine"]["max_concurrency_observed"] <= 4
    assert runner.max_active >= 2


def test_existing_memory_is_updated_incrementally_and_snapshot_before(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    cfg.memory_dir.mkdir(parents=True)
    (cfg.memory_dir / "existing.md").write_text("---\nname: existing\n---\n\nOld fact\n")
    (cfg.memory_dir / "_index.md").write_text("# Memory index\n\n## Core\n[[existing]] — old\n")
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=3)
    code, *_ = run_orch(cfg, responses, runner)
    assert code == EXIT_OK
    assert (cfg.memory_dir / "existing.md").read_text().endswith("Old fact\n")
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["memory"]["files_before"] == 2
    assert report["memory"]["files_after"] == 4
    assert (rec / "memory_before" / "existing.md").exists()
    assert not (rec / "memory_before" / "01-alpha.md").exists()
    assert (rec / "memory_after" / "existing.md").exists()
    assert (rec / "memory_after" / "01-alpha.md").exists()


def test_parse_helpers():
    assert as_count(3) == 3 and as_count(" 12 ") == 12 and as_count(True) is None and as_count("x") is None
    obj, err = parse_lead_report('prefix {"inputs_processed": 2, "inputs_expected": 2}')
    assert err is None and obj["inputs_processed"] == 2
    assert parse_lead_report("no json")[0] is None
    assert parse_lead_report('{"inputs_expected": 2}')[0] is None  # missing inputs_processed
    assert extract_code_block("```js\nreturn 1;\n```") == "return 1;"
    assert extract_code_block("no fence") == ""


def test_reconcile_pure_function():
    from dreaming.engine import RunResult

    inputs = [{"path": "/t/a.txt", "name": "a.txt"}, {"path": "/t/b.txt", "name": "b.txt"}]
    run = RunResult(
        run_id="run-1",
        ok=True,
        started=True,
        result=None,
        error=None,
        timed_out=False,
        budget_exceeded=False,
        threads=[
            {"thread_id": "t1", "agent": "transcript-analyzer", "status": "ok", "input": "/t/a.txt", "input_file": "a.txt", "result": {"summary": "s"}},
            {"thread_id": "t2", "agent": "transcript-analyzer", "status": "failed", "input": "/t/b.txt", "input_file": "b.txt", "reason": "bad", "result": None},
            {"thread_id": "t3", "agent": "memory-organizer", "status": "ok", "input": None, "input_file": None, "result": {"index_entries": 1, "changes": ["c"]}},
        ],
        max_concurrency=2,
        started_at="",
        ended_at="",
        duration_s=0.1,
        script="",
    )
    report = {
        "inputs_expected": 2,
        "inputs_processed": 1,
        "failures": [{"input": "/t/b.txt", "reason": "bad"}],
        "organized": True,
        "index_entries": 1,
        "changes": ["c"],
    }
    rec = reconcile(expected_inputs=inputs, counted_run=run, report=report, index_entries_actual=1)
    assert rec["consistent"] is True
    assert rec["analyzed_count"] == 1
    assert rec["missing_inputs"] == ["b.txt"]
    assert rec["lead"]["failures"][0]["input_file"] == "b.txt"
    rec2 = reconcile(expected_inputs=inputs, counted_run=run, report=None, index_entries_actual=1)
    assert rec2["consistent"] is False
    assert reconcile(expected_inputs=inputs, counted_run=None, report=report)["analyzed_count"] == 0


def test_configured_node_bin_from_env_is_used_by_orchestrator(tmp_path):
    from dreaming.config import resolve_config
    from dreaming.script_sandbox import resolve_node_bin

    paths = write_transcripts(tmp_path)
    real = resolve_node_bin()
    wrapper = tmp_path / "configured-node"
    marker = tmp_path / "node-called.txt"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" != "--version" ]; then printf "%s\\n" "$@" > "{marker}"; fi\nexec "{real}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    cfg = resolve_config(
        cli={
            "transcripts": str(tmp_path / "transcripts"),
            "memory_dir": str(tmp_path / "memory_store"),
            "records_dir": str(tmp_path / "records"),
            "versions_dir": str(tmp_path / "memory_versions"),
            "nightly_state_file": str(tmp_path / "cache" / "nightly.json"),
            "nightly_log_dir": str(tmp_path / "cache" / "nightly"),
            "nightly_history_file": str(tmp_path / "cache" / "nightly_history.jsonl"),
            "dashboard_html": str(tmp_path / "dashboard.html"),
            "max_concurrency": "8",
            "budget_usd": "5",
        },
        environ={
            **TEST_MODEL_ENV,
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            "DREAMING_NODE_BIN": str(wrapper),
        },
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg.node_bin == str(wrapper) and cfg.sources["node_bin"] == "env"
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    assert marker.exists()
    assert "--permission" in marker.read_text(encoding="utf-8")
    report = json.loads((find_record_dir(tmp_path) / "report.json").read_text())
    assert report["config"]["node_bin"] == str(wrapper)
    assert report["config_sources"]["node_bin"] == "env"
