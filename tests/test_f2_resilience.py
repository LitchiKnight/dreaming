"""F2: final-result tolerance, thread-level retry and failed-run rollback."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.agents import ThreadOutcome
from dreaming.filedb import MemoryStore
from dreaming.llm import BudgetExceededError, UsageLedger
from dreaming.orchestrator import EXIT_BUDGET, EXIT_FAILURE, EXIT_OK, Orchestrator
from dreaming.versions import VersionStore

from helpers import ScriptedLLM, chat_result, make_config
from test_orchestrator import (
    MemoryRunner,
    find_record_dir,
    happy_lead_responses,
    run_orch,
    write_transcripts,
)


def sequential_script(paths, memory_dir):
    paths_js = json.dumps([str(p) for p in paths])
    mem_js = json.dumps(str(memory_dir))
    return f"""
const paths = {paths_js};
const memDir = {mem_js};
const results = [];
for (const path of paths) {{
  results.push(await step.agent({{
    agent: "transcript-analyzer",
    brief: "Read the transcript at " + path + " and add its facts to " + memDir,
  }}));
}}
const organized = await step.agent({{
  agent: "memory-organizer",
  brief: "Tidy the memory directory at " + memDir,
  schema: {{
    type: "object",
    properties: {{
      index_entries: {{ type: "integer" }},
      changes: {{ type: "array", items: {{ type: "string" }} }},
    }},
    required: ["index_entries", "changes"],
  }},
}});
return {{ results, organized }};
"""


def write_tool(content_md: str, index_content: str):
    return chat_result(
        tool_calls=[
            ("write", {"path": "01-alpha.md", "content": content_md}),
            ("write", {"path": "_index.md", "content": index_content}),
        ]
    )


def test_thread_retry_succeeds_and_only_failed_thread_is_rerun(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    script = sequential_script(paths, cfg.memory_dir)
    invalid = chat_result(content='{"summary": "truncated')
    p1_brief = f"Read the transcript at {paths[0]} and add its facts to {cfg.memory_dir}"
    p2_brief = f"Read the transcript at {paths[1]} and add its facts to {cfg.memory_dir}"
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        # analyzer 01-alpha, session 1: writes memory, then fails final-format 3 times
        write_tool("Fact A\n", "# Memory index\n\n[[01-alpha]] — first\n"),
        invalid,
        invalid,
        invalid,
        # analyzer 01-alpha, automatic retry in a fresh session: succeeds
        chat_result(content='{"summary": "recovered on retry"}'),
        # analyzer 02-beta, session 1: writes memory and succeeds (never re-run)
        chat_result(
            tool_calls=[
                ("write", {"path": "02-beta.md", "content": "Fact B\n"}),
                (
                    "edit",
                    {
                        "path": "_index.md",
                        "old_string": "[[01-alpha]] — first\n",
                        "new_string": "[[01-alpha]] — first\n[[02-beta]] — second\n",
                    },
                ),
            ]
        ),
        chat_result(content='{"summary": "beta done"}'),
        # organizer
        chat_result(content='{"index_entries": 2, "changes": ["kept both topics"]}'),
        # lead report + printed workflow
        chat_result(
            content=json.dumps(
                {
                    "inputs_expected": 2,
                    "inputs_processed": 2,
                    "failures": [],
                    "organized": True,
                    "index_entries": 2,
                    "changes": ["kept both topics"],
                }
            )
        ),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    ledger = UsageLedger(cfg.budget_usd)
    llm = ScriptedLLM(responses, ledger=ledger)
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=ledger, out=out, err=err).run()
    assert code == EXIT_OK, err.getvalue() + out.getvalue()

    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["rollback"]["performed"] is False
    threads = json.loads((rec / "threads.json").read_text())
    by_agent = {t["agent"]: t for t in threads}
    a1 = next(t for t in threads if t["input_file"] == "01-alpha.txt")
    a2 = next(t for t in threads if t["input_file"] == "02-beta.txt")
    org = by_agent["memory-organizer"]
    assert a1["status"] == "ok"
    assert a1["attempts"] == 2 and a1["retries"] == 1
    assert [a["status"] for a in a1["attempt_history"]] == ["failed", "ok"]
    assert a1["attempt_history"][0]["failure_type"] == "result_format"
    assert a2["status"] == "ok" and a2["attempts"] == 1 and a2["retries"] == 0
    assert org["status"] == "ok" and org["attempts"] == 1

    # only the failed analyzer thread was rerun; the other analyzer ran once
    analyzer_calls = [c for c in llm.calls if c["role"] == "analyzer"]
    sessions_started = [c for c in analyzer_calls if len(c["messages"]) == 2]
    assert sum(1 for c in sessions_started if p1_brief in c["messages"][1]["content"]) == 2
    assert sum(1 for c in sessions_started if p2_brief in c["messages"][1]["content"]) == 1
    # the retry session is a fresh conversation (no nudges/history from the failed one)
    p1_fresh_sessions = [
        c
        for c in analyzer_calls
        if len(c["messages"]) == 2 and p1_brief in c["messages"][1]["content"]
    ]
    assert len(p1_fresh_sessions) == 2
    retry_call = p1_fresh_sessions[-1]
    assert len(retry_call["messages"]) == 2
    assert "JSON object" not in retry_call["messages"][1]["content"]

    # retry tokens/cost are counted in the ledger, report and thread usage
    analyzer_thread = next(t for t in report["engine"]["threads"] if t.get("input_file") == "01-alpha.txt")
    assert analyzer_thread["attempts"] == 2 and analyzer_thread["retries"] == 1
    # 5 analyzer calls for 01-alpha (write + 3 malformed + retry) * 10 prompt tokens
    assert analyzer_thread["tokens"]["prompt_tokens"] == 50
    assert report["usage"]["by_role"]["analyzer"]["requests"] == 7
    assert report["usage"]["by_role"]["organizer"]["requests"] == 1
    assert report["usage"]["total"]["requests"] == 11
    assert report["usage"]["total"]["estimated_cost_usd"] > 0
    assert (cfg.memory_dir / "01-alpha.md").exists()
    assert (cfg.memory_dir / "02-beta.md").exists()
    # transcript source untouched and no secret leaked
    assert (tmp_path / "transcripts" / "01-alpha.txt").read_text().startswith("SESSION")


def test_thread_retry_still_fails_exits_1_and_rolls_back_memory(tmp_path):
    paths = write_transcripts(tmp_path, ["01-alpha.txt"])
    cfg = make_config(tmp_path)
    script = sequential_script(paths, cfg.memory_dir)
    invalid = chat_result(content='{"summary": "still broken')
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        # attempt 1 writes memory then fails format 3 times
        write_tool("Partial fact\n", "# Memory index\n\n[[01-alpha]] — partial\n"),
        invalid,
        invalid,
        invalid,
        # retry attempt 2 fails format 3 times as well
        invalid,
        invalid,
        invalid,
        # organizer finishes, lead reports the failure accurately
        chat_result(content='{"index_entries": 1, "changes": []}'),
        chat_result(
            content=json.dumps(
                {
                    "inputs_expected": 1,
                    "inputs_processed": 0,
                    "failures": [{"input": paths[0], "reason": "final reply not JSON"}],
                    "organized": True,
                    "index_entries": 1,
                    "changes": [],
                }
            )
        ),
        chat_result(content=json.dumps(
            {
                "inputs_expected": 1,
                "inputs_processed": 0,
                "failures": [{"input": paths[0], "reason": "final reply not JSON"}],
                "organized": True,
                "index_entries": 1,
                "changes": [],
            }
        )),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    ledger = UsageLedger(cfg.budget_usd)
    llm = ScriptedLLM(responses, ledger=ledger)
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=ledger, out=out, err=err).run()
    assert code == EXIT_FAILURE
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    threads = json.loads((rec / "threads.json").read_text())
    analyzer = threads[0]
    assert analyzer["agent"] == "transcript-analyzer"
    assert analyzer["status"] == "failed"
    assert analyzer["attempts"] == 2 and analyzer["retries"] == 1
    assert len(analyzer["attempt_history"]) == 2
    assert all(a["failure_type"] == "result_format" for a in analyzer["attempt_history"])
    assert "final reply began:" in analyzer["reason"]
    assert len(analyzer["reason"].split("final reply began:", 1)[1]) <= 220
    # every analyzer call (write turn + 3 malformed replies per attempt = 7) is charged
    assert report["usage"]["by_role"]["analyzer"]["requests"] == 7
    assert analyzer["tokens"]["prompt_tokens"] == 70
    # memory directory did not exist before: rollback removed every file and the dir
    assert not cfg.memory_dir.exists()
    assert report["rollback"]["performed"] is True
    assert report["rollback"]["reason"]
    assert report["rollback"]["restored_from"] == str(rec / "memory_before")
    assert (rec / "memory_before").is_dir() and not any((rec / "memory_before").iterdir())
    # version store audit trail includes pre-rollback and rollback snapshots
    version_records = VersionStore(cfg.versions_dir).read_records()
    actions = [r.get("action") for r in version_records]
    assert "rollback" in actions and "pre-rollback" in actions
    rb = [r for r in version_records if r.get("action") == "rollback"][-1]
    assert rec.name in (rb.get("reason") or "")
    assert rb.get("run_id") == rec.name
    # report.md and terminal summary state the rollback clearly
    md = (rec / "report.md").read_text()
    assert "Rollback: **performed**" in md and "restored to pre-run state" in md
    assert "## Rollback" in md
    assert "Rollback: performed" in out.getvalue()
    assert "restored to pre-run state" in out.getvalue()


def test_organizer_result_format_retry_succeeds_without_rerunning_analyzer(tmp_path):
    paths = write_transcripts(tmp_path, ["01-alpha.txt"])
    cfg = make_config(tmp_path)
    script = sequential_script(paths, cfg.memory_dir)
    invalid = chat_result(content='{"index_entries": 1, "changes": [')
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        write_tool("Fact A\n", "# Memory index\n\n[[01-alpha]] — first\n"),
        chat_result(content='{"summary": "analyzed"}'),
        # organizer attempt 1: 3 malformed replies
        invalid,
        invalid,
        invalid,
        # organizer attempt 2: succeeds
        chat_result(content='{"index_entries": 1, "changes": ["organized"]}'),
        chat_result(
            content=json.dumps(
                {
                    "inputs_expected": 1,
                    "inputs_processed": 1,
                    "failures": [],
                    "organized": True,
                    "index_entries": 1,
                    "changes": ["organized"],
                }
            )
        ),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    ledger = UsageLedger(cfg.budget_usd)
    llm = ScriptedLLM(responses, ledger=ledger)
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=ledger, out=out, err=err).run()
    assert code == EXIT_OK, err.getvalue() + out.getvalue()
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    org = next(t for t in report["engine"]["threads"] if t["agent"] == "memory-organizer")
    analyzers = [t for t in report["engine"]["threads"] if t["agent"] == "transcript-analyzer"]
    assert org["status"] == "ok" and org["attempts"] == 2 and org["retries"] == 1
    assert len(analyzers) == 1 and analyzers[0]["status"] == "ok" and analyzers[0]["attempts"] == 1
    assert report["usage"]["by_role"]["analyzer"]["requests"] == 2
    assert report["usage"]["by_role"]["organizer"]["requests"] == 4
    assert report["rollback"]["performed"] is False
    assert (cfg.memory_dir / "01-alpha.md").exists()


def test_failed_run_restores_pre_existing_memory_exactly_and_versions_show_rollback(
    tmp_path, monkeypatch, capsys
):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path)
    cfg.memory_dir.mkdir(parents=True)
    (cfg.memory_dir / "existing.md").write_text("---\nname: existing\n---\n\nOld fact\n", encoding="utf-8")
    (cfg.memory_dir / "_index.md").write_text(
        "# Memory index\n\n## Core\n[[existing]] — old topic\n", encoding="utf-8"
    )
    before = {
        p.relative_to(cfg.memory_dir).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(cfg.memory_dir.rglob("*"))
        if p.is_file()
    }

    script = sequential_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"], fail_inputs=["01-alpha.txt"])
    responses = happy_lead_responses(
        script,
        expected=2,
        processed=1,
        index_entries=2,
        failures=[{"input": paths[0], "reason": "simulated analyzer failure: 01-alpha.txt"}],
        organized=True,
    )
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_FAILURE
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["rollback"]["performed"] is True
    assert "analyzer failure" in report["rollback"]["reason"]
    assert report["rollback"]["files_removed"] >= 1
    assert report["rollback"]["files_restored"] >= 1
    assert report["rollback"]["version_id"]
    # memory_store is byte-identical to the pre-run state (files added by the failed
    # run are gone and the modified _index.md is restored)
    after = {
        p.relative_to(cfg.memory_dir).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(cfg.memory_dir.rglob("*"))
        if p.is_file()
    }
    assert after == before
    assert not (cfg.memory_dir / "02-beta.md").exists()
    assert "[[02-beta]]" not in (cfg.memory_dir / "_index.md").read_text()
    # report.md / terminal / versions list all show the rollback
    md = (rec / "report.md").read_text()
    assert "Rollback: **performed**" in md
    assert str(rec / "memory_before") in md
    assert "Rollback: performed" in out
    # versions list CLI shows the rollback record with a reason
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    code = cli.main(
        [
            "versions",
            "list",
            "--versions-dir",
            str(cfg.versions_dir),
            "--memory-dir",
            str(cfg.memory_dir),
        ]
    )
    assert code == 0
    listing = capsys.readouterr().out
    assert "rollback" in listing
    assert f"reason=automatic rollback after failed run {rec.name}" in listing


def test_budget_exceeded_exit_4_does_not_roll_back_memory(tmp_path):
    paths = write_transcripts(tmp_path, ["01-alpha.txt"])
    cfg = make_config(tmp_path)
    script = sequential_script(paths, cfg.memory_dir)
    store = MemoryStore(cfg.memory_dir)

    def runner(*, agent, brief, thread_id, cancel_event=None, deadline=None):
        if agent == "transcript-analyzer":
            with store.lock:
                store.root.mkdir(parents=True, exist_ok=True)
                (store.root / "01-alpha.md").write_text("Kept fact\n", encoding="utf-8")
                (store.root / "_index.md").write_text("[[01-alpha]] — kept\n", encoding="utf-8")
            raise BudgetExceededError("estimated cost reached the budget")
        return ThreadOutcome(
            ok=True, result={"index_entries": 1, "changes": []}, model="fake", turns=1
        )

    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        chat_result(
            content=json.dumps(
                {
                    "inputs_expected": 1,
                    "inputs_processed": 1,
                    "failures": [],
                    "organized": True,
                    "index_entries": 1,
                    "changes": [],
                }
            )
        ),
    ]
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_BUDGET
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    assert report["status"] == "budget_exceeded"
    assert report["rollback"] == {"performed": False, "reason": None, "restored_from": None}
    assert (cfg.memory_dir / "01-alpha.md").read_text() == "Kept fact\n"
    assert "[[01-alpha]]" in (cfg.memory_dir / "_index.md").read_text()
    assert "Rollback: performed" not in out
