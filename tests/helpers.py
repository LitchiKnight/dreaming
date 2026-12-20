"""Shared test helpers: config builder, fake LLM clients and scripted responses."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from dreaming.agents import ThreadOutcome
from dreaming.config import Config, resolve_config
from dreaming.llm import ChatResult, UsageLedger

TEST_API_KEY = "sk-test-secret-value-DO-NOT-LEAK"
TEST_MODEL_ENV = {
    "DREAMING_LEAD_MODEL": "deepseek-v4-pro",
    "DREAMING_ANALYZER_MODEL": "deepseek-flash",
    "DREAMING_ORGANIZER_MODEL": "deepseek-flash",
    "DREAMING_READER_MODEL": "deepseek-flash",
}


def make_config(tmp_path: Path, **overrides: Any) -> Config:
    """Build a Config rooted in tmp_path using CLI-level raw values."""
    tmp_path = Path(tmp_path)
    cli: dict[str, Any] = {
        "base_url": "https://api.deepseek.com",
        "transcripts": str(tmp_path / "transcripts"),
        "memory_dir": str(tmp_path / "memory_store"),
        "records_dir": str(tmp_path / "records"),
        "versions_dir": str(tmp_path / "memory_versions"),
        "nightly_state_file": str(tmp_path / "cache" / "nightly.json"),
        "nightly_log_dir": str(tmp_path / "cache" / "nightly"),
        "nightly_history_file": str(tmp_path / "cache" / "nightly_history.jsonl"),
        "usage_stats_file": str(tmp_path / "cache" / "memory_usage.json"),
        "context_state_file": str(tmp_path / "cache" / "context_refresh.json"),
        "dashboard_html": str(tmp_path / "dashboard.html"),
        "max_concurrency": "8",
        "budget_usd": "5",
    }
    for key, value in overrides.items():
        cli[key] = None if value is None else str(value)
    return resolve_config(
        cli=cli,
        environ={"DREAMING_API_KEY": TEST_API_KEY, **TEST_MODEL_ENV},
        dotenv={},
        project_root=tmp_path,
    )


def chat_result(
    content: str | None = None,
    tool_calls: list[tuple[str, Any]] | None = None,
    reasoning: str | None = None,
    usage: dict[str, int] | None = None,
    model: str = "fake-model",
    role: str = "analyzer",
) -> ChatResult:
    calls = []
    for idx, (name, args) in enumerate(tool_calls or []):
        if isinstance(args, str):
            arguments = args
        else:
            arguments = json.dumps(args)
        calls.append({"id": f"call_{idx}", "name": name, "arguments": arguments})
    return ChatResult(
        content=content,
        reasoning_content=reasoning,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        usage=usage
        or {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cache_hit_tokens": 2,
            "cache_miss_tokens": 8,
            "reasoning_tokens": 1,
        },
        model=model,
        role=role,
    )


class ScriptedLLM:
    """Fake LLM: pops scripted responses (ChatResult, Exception, or callable(kwargs))."""

    def __init__(self, responses: list[Any] | None = None, ledger: UsageLedger | None = None):
        self.responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []
        self.ledger = ledger or UsageLedger(100.0)
        self._lock = threading.Lock()

    def chat(self, *, role, model, messages, tools=None, thread_id=None):
        self.ledger.ensure_budget()
        with self._lock:
            self.calls.append(
                {
                    "role": role,
                    "model": model,
                    "messages": json.loads(json.dumps(messages, default=str)),
                    "tools": tools,
                    "thread_id": thread_id,
                }
            )
            if not self.responses:
                raise AssertionError("unexpected LLM call (no scripted response left)")
            item = self.responses.pop(0)
        if callable(item):
            item = item(role=role, model=model, messages=messages, tools=tools, thread_id=thread_id)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, ChatResult):
            self.ledger.add(
                role=role,
                model=model,
                usage=item.usage,
                at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                thread_id=thread_id,
            )
        return item


def fake_openai_message(content=None, tool_calls=None, reasoning=None):
    msg = SimpleNamespace(content=content, tool_calls=[])
    if reasoning is not None:
        msg.reasoning_content = reasoning
        msg.model_extra = {"reasoning_content": reasoning}
    else:
        msg.model_extra = {}
    for tc in tool_calls or []:
        msg.tool_calls.append(
            SimpleNamespace(
                id=tc.get("id", "call_x"),
                function=SimpleNamespace(name=tc["name"], arguments=tc.get("arguments", "{}")),
            )
        )
    return msg


def fake_openai_response(
    content=None,
    tool_calls=None,
    reasoning=None,
    usage=None,
    finish_reason="stop",
):
    message = fake_openai_message(content=content, tool_calls=tool_calls, reasoning=reasoning)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=usage
        if usage is not None
        else {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_cache_hit_tokens": 30,
            "prompt_cache_miss_tokens": 70,
        },
    )


class FakeCompletions:
    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def create(self, **params):
        with self.lock:
            self.requests.append(params)
            if not self.script:
                raise AssertionError("unexpected OpenAI request (script exhausted)")
            item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeOpenAI:
    def __init__(self, script):
        self.chat = SimpleNamespace(completions=FakeCompletions(script))


class SleepRecorder:
    def __init__(self):
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


class FakeThreadRunner:
    """Thread runner with configurable per-call behaviour and concurrency tracking."""

    def __init__(self, behavior=None, delay: float = 0.0):
        self.behavior = behavior
        self.delay = delay
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def __call__(self, *, agent, brief, thread_id, cancel_event=None, deadline=None):
        with self.lock:
            self.calls.append({"agent": agent, "brief": brief, "thread_id": thread_id})
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.behavior is not None:
                outcome = self.behavior(
                    agent=agent,
                    brief=brief,
                    thread_id=thread_id,
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                if outcome is not None:
                    return outcome
            if self.delay:
                time.sleep(self.delay)
            if agent == "memory-organizer":
                return ThreadOutcome(
                    ok=True,
                    result={"index_entries": 1, "changes": ["test change"]},
                    model="fake",
                    turns=1,
                    input=None,
                    input_file=None,
                )
            return ThreadOutcome(
                ok=True,
                result={"summary": f"analyzed {brief[:40]}"},
                model="fake",
                turns=1,
            )
        finally:
            with self.lock:
                self.active -= 1
