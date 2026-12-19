import json

import pytest

from dreaming.engine import RunResult
from dreaming.lead import ASK_FOR_WORKFLOW, ASK_TO_RUN_AGAIN, START_WORKFLOW_TOOL, LeadError, LeadSession
from dreaming.llm import LLMError
from dreaming.orchestrator import extract_code_block
from helpers import ScriptedLLM, chat_result, make_config


def make_run(
    *,
    run_id="run-1",
    ok=True,
    started=True,
    result=None,
    error=None,
    threads=None,
    timed_out=False,
    budget_exceeded=False,
    script="",
    max_concurrency=1,
):
    return RunResult(
        run_id=run_id,
        ok=ok,
        started=started,
        result=result if result is not None else {"done": True},
        error=error,
        timed_out=timed_out,
        budget_exceeded=budget_exceeded,
        threads=threads
        if threads is not None
        else [
            {
                "thread_id": "t1",
                "run_id": run_id,
                "agent": "transcript-analyzer",
                "brief": "analyze a",
                "input": "/in/a.txt",
                "input_file": "a.txt",
                "status": "ok",
                "result": {"summary": "s"},
                "reason": None,
                "duration_s": 0.1,
            },
            {
                "thread_id": "t2",
                "run_id": run_id,
                "agent": "memory-organizer",
                "brief": "tidy",
                "input": None,
                "input_file": None,
                "status": "ok",
                "result": {"index_entries": 1, "changes": ["c"]},
                "reason": None,
                "duration_s": 0.1,
            },
        ],
        max_concurrency=max_concurrency,
        started_at="2026-12-19T00:00:00Z",
        ended_at="2026-12-19T00:00:01Z",
        duration_s=1.0,
        script=script or "return await step.workflow({...});",
    )


class FakeEngine:
    def __init__(self, results=None):
        self.scripts: list[str] = []
        self.results = list(results or [])

    def run(self, script):
        self.scripts.append(script)
        if self.results:
            return self.results.pop(0)
        return make_run(script=script)


def make_lead(tmp_path, responses, engine=None):
    cfg = make_config(tmp_path)
    llm = ScriptedLLM(responses)
    eng = engine or FakeEngine()
    return LeadSession(cfg, llm, eng), llm, eng, cfg


def test_lead_system_prompt_embeds_engine_api(tmp_path):
    lead, *_ = make_lead(tmp_path, [])
    prompt = lead.system_prompt
    assert "start_workflow" in prompt
    assert "transcript-analyzer" in prompt and "memory-organizer" in prompt
    assert "step.workflow" in prompt and "step.parallel" in prompt and "step.agent" in prompt
    assert "At most 8 agent threads" in prompt  # make_config sets max_concurrency=8
    assert "times out after 180 minutes" in prompt
    assert "{max_concurrency}" not in prompt and "{run_timeout_minutes}" not in prompt
    assert '{"ok": false, "reason}' in prompt or "{ ok: false, reason }" in prompt


def test_work_request_turn_calls_start_workflow_once_and_reports(tmp_path):
    script = 'return await step.workflow({ name: "dream", phases: [] });'
    final = '{"inputs_expected": 1, "inputs_processed": 1, "failures": [], "organized": true, "index_entries": 1, "changes": ["c"]}'
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})], reasoning="Plan the workflow."),
        chat_result(content=final, reasoning="Report the result."),
    ]
    lead, llm, engine, cfg = make_lead(tmp_path, responses)
    turn = lead.send_work_request("Dream over these transcripts.")
    assert engine.scripts == [script]
    assert turn.final_text == final
    assert len(turn.runs) == 1 and turn.runs[0].ok
    assert turn.turns == 2
    # only the start_workflow tool is exposed
    assert len(llm.calls[0]["tools"]) == 1
    assert llm.calls[0]["tools"][0]["function"]["name"] == "start_workflow"
    assert llm.calls[0]["tools"] == [START_WORKFLOW_TOOL]
    assert llm.calls[0]["role"] == "lead"
    assert llm.calls[0]["model"] == "deepseek-v4-pro"
    assert llm.calls[0]["thread_id"] is None
    # the tool result returned the compact engine thread data
    tool_msg = llm.calls[1]["messages"][3]
    assert tool_msg["role"] == "tool"
    payload = json.loads(tool_msg["content"])
    assert payload["ok"] is True
    assert payload["run_id"] == "run-1"
    assert payload["max_concurrency"] == 1
    assert [t["agent"] for t in payload["threads"]] == ["transcript-analyzer", "memory-organizer"]
    assert payload["threads"][0]["input"] == "/in/a.txt"
    assert payload["result"] == {"done": True}
    # reasoning_content was kept in history for the second call
    assert llm.calls[1]["messages"][2]["reasoning_content"] == "Plan the workflow."
    assert lead.messages[2]["reasoning_content"] == "Plan the workflow."
    assert lead.all_runs and lead.all_runs[0].run_id == "run-1"
    conv = lead.export_conversation()
    assert conv["messages"][2]["reasoning_content"] == "Plan the workflow."
    assert conv["runs"][0]["script"] == script


def test_second_start_workflow_in_same_turn_is_refused(tmp_path):
    responses = [
        chat_result(
            tool_calls=[
                ("start_workflow", {"script": "return 1;"}),
                ("start_workflow", {"script": "return 2;"}),
            ]
        ),
        chat_result(content='{"inputs_expected": 0, "inputs_processed": 0, "failures": [], "organized": false, "index_entries": null, "changes": []}'),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses)
    turn = lead.send_work_request("go")
    assert len(engine.scripts) == 1
    tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 2
    first = json.loads(tool_msgs[0]["content"])
    second = json.loads(tool_msgs[1]["content"])
    assert first["ok"] is True
    assert second["ok"] is False
    assert "already been started" in second["error"]
    assert len(turn.runs) == 1


def test_compile_failure_without_threads_can_be_corrected_in_same_turn(tmp_path):
    bad = make_run(ok=False, started=False, error="SyntaxError: bad", threads=[], script="bad")
    good = make_run(ok=True, started=True, script="good")
    engine = FakeEngine([bad, good])
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": "bad"})]),
        chat_result(tool_calls=[("start_workflow", {"script": "good"})]),
        chat_result(content='{"inputs_expected": 1, "inputs_processed": 1, "failures": [], "organized": true, "index_entries": 1, "changes": []}'),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses, engine=engine)
    turn = lead.send_work_request("go")
    assert engine.scripts == ["bad", "good"]
    assert len(turn.runs) == 2
    assert [r.ok for r in lead.all_runs] == [True]
    tool_msgs = [m for m in llm.calls[2]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[0]["content"])["ok"] is False
    assert json.loads(tool_msgs[0]["content"])["error"] == "SyntaxError: bad"
    assert json.loads(tool_msgs[1]["content"])["ok"] is True


def test_run_error_with_threads_blocks_a_second_start(tmp_path):
    bad = make_run(ok=False, started=True, error="phase threw", threads=[{"thread_id": "t1", "agent": "transcript-analyzer", "status": "ok"}])
    engine = FakeEngine([bad, make_run(ok=True)])
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": "s1"})]),
        chat_result(tool_calls=[("start_workflow", {"script": "s2"})]),
        chat_result(content='{"inputs_expected": 1, "inputs_processed": 1, "failures": [], "organized": false, "index_entries": null, "changes": []}'),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses, engine=engine)
    turn = lead.send_work_request("go")
    assert engine.scripts == ["s1"]
    tool_msgs = [m for m in llm.calls[2]["messages"] if m["role"] == "tool"]
    assert "already been started" in json.loads(tool_msgs[1]["content"])["error"]
    assert len(turn.runs) == 1


def test_print_workflow_turn_refuses_to_start_another_run(tmp_path):
    printed = "return await step.workflow({ name: 'dream', phases: [] });"
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": printed})]),
        chat_result(content='{"inputs_expected": 0, "inputs_processed": 0, "failures": [], "organized": false, "index_entries": null, "changes": []}'),
        chat_result(tool_calls=[("start_workflow", {"script": "return 'evil';"})]),
        chat_result(content=f"```js\n{printed}\n```"),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses)
    lead.send_work_request("go")
    turn = lead.send_print_workflow()
    assert engine.scripts == [printed]
    assert turn.user_text == ASK_FOR_WORKFLOW
    assert "Do not start another run" in turn.user_text
    assert extract_code_block(turn.final_text) == printed
    tool_msgs = [m for m in llm.calls[3]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["ok"] is False
    assert "not allowed" in json.loads(tool_msgs[-1]["content"])["error"]


def test_retry_turn_allows_one_more_run(tmp_path):
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": "first"})]),
        chat_result(content='{"inputs_expected": 1, "inputs_processed": 0, "failures": [{"input": "a", "reason": "rejected"}], "organized": false, "index_entries": null, "changes": []}'),
        chat_result(tool_calls=[("start_workflow", {"script": "second"})]),
        chat_result(content='{"inputs_expected": 1, "inputs_processed": 1, "failures": [], "organized": true, "index_entries": 1, "changes": []}'),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses)
    lead.send_work_request("go")
    assert engine.scripts == ["first"]
    turn = lead.send_retry()
    assert turn.user_text == ASK_TO_RUN_AGAIN
    assert engine.scripts == ["first", "second"]
    assert [r.run_id for r in lead.all_runs] == ["run-1", "run-1"]


def test_invalid_tool_arguments_do_not_call_engine(tmp_path):
    responses = [
        chat_result(
            tool_calls=[
                ("start_workflow", "{not json"),
                ("start_workflow", {"nope": 1}),
                ("start_workflow", {"script": "   "}),
                ("other_tool", {"x": 1}),
            ]
        ),
        chat_result(content='{"inputs_expected": 0, "inputs_processed": 0, "failures": [], "organized": false, "index_entries": null, "changes": []}'),
    ]
    lead, llm, engine, _ = make_lead(tmp_path, responses)
    lead.send_work_request("go")
    assert engine.scripts == []
    tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 4
    for msg in tool_msgs:
        payload = json.loads(msg["content"])
        assert payload["ok"] is False and payload["error"]


def test_lead_without_runs_can_still_reply(tmp_path):
    responses = [chat_result(content='{"inputs_expected": 1, "inputs_processed": 0, "failures": [{"input": "a", "reason": "no run"}], "organized": false, "index_entries": null, "changes": []}')]
    lead, llm, engine, _ = make_lead(tmp_path, responses)
    turn = lead.send_work_request("go")
    assert turn.runs == []
    assert engine.scripts == []
    assert lead.attempted_runs == []
    assert json.loads(turn.final_text)["inputs_processed"] == 0


def test_lead_max_turns_raises(tmp_path):
    responses = [chat_result(tool_calls=[("other_tool", {})]) for _ in range(3)]
    cfg = make_config(tmp_path)
    lead = LeadSession(cfg, ScriptedLLM(responses), FakeEngine(), max_turns=2)
    with pytest.raises(LeadError):
        lead.send_work_request("go")


def test_lead_llm_error_propagates(tmp_path):
    lead, *_ = make_lead(tmp_path, [LLMError("upstream failed")])
    with pytest.raises(LLMError):
        lead.send_work_request("go")


def test_engine_exception_is_reported_to_lead(tmp_path):
    class ExplodingEngine:
        def run(self, script):
            raise RuntimeError("engine exploded")

    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": "return 1;"})]),
        chat_result(content='{"inputs_expected": 0, "inputs_processed": 0, "failures": [], "organized": false, "index_entries": null, "changes": []}'),
    ]
    lead, llm, *_ = make_lead(tmp_path, responses, engine=ExplodingEngine())
    turn = lead.send_work_request("go")
    tool_msg = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"][0]
    payload = json.loads(tool_msg["content"])
    assert payload["ok"] is False
    assert "engine exploded" in payload["error"]
    assert len(turn.runs) == 1
