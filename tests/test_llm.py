import json
from datetime import UTC, datetime

import pytest

from dreaming.config import ConfigError, resolve_config
from dreaming.llm import (
    BudgetExceededError,
    LLMClient,
    LLMError,
    UsageLedger,
    assistant_message_dict,
)
from helpers import (
    TEST_API_KEY,
    FakeOpenAI,
    SleepRecorder,
    fake_openai_response,
    make_config,
)


class FakeHTTPError(Exception):
    def __init__(self, status_code, message="boom", retry_after=None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after


def make_client(tmp_path, script, **kwargs):
    cfg = make_config(tmp_path, **kwargs.pop("config_overrides", {}))
    ledger = kwargs.pop("ledger", None) or UsageLedger(100.0)
    fake = FakeOpenAI(script)
    sleep = kwargs.pop("sleep_fn", SleepRecorder())
    client = LLMClient(cfg, ledger, client=fake, sleep_fn=sleep, **kwargs)
    return client, fake, ledger, cfg, sleep


def test_thinking_enabled_and_disabled(tmp_path):
    client, fake, ledger, cfg, _ = make_client(
        tmp_path, [fake_openai_response(content="hi"), fake_openai_response(content="hi2")]
    )
    client.chat(role="lead", model="deepseek-v4-pro", messages=[{"role": "user", "content": "yo"}])
    assert fake.chat.completions.requests[0]["extra_body"] == {"thinking": {"type": "enabled"}}
    assert fake.chat.completions.requests[0]["model"] == "deepseek-v4-pro"
    assert "tools" not in fake.chat.completions.requests[0]

    client2, fake2, *_ = make_client(
        tmp_path, [fake_openai_response(content="hi")], config_overrides={"thinking": "disabled"}
    )
    client2.chat(role="lead", model="lead-model", messages=[{"role": "user", "content": "yo"}], tools=[])
    assert fake2.chat.completions.requests[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_default_client_uses_deepseek_openai_endpoint(tmp_path, monkeypatch):
    captured = {}

    class DummyOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import openai

    monkeypatch.setattr(openai, "OpenAI", DummyOpenAI)
    cfg = make_config(tmp_path)
    client = LLMClient(cfg, UsageLedger(10.0))
    client._get_client()
    assert captured["api_key"] == TEST_API_KEY
    assert captured["base_url"] == "https://api.deepseek.com"
    assert captured["max_retries"] == 0
    assert "anthropic" not in captured["base_url"].lower()


def test_reasoning_content_round_trip(tmp_path):
    resp1 = fake_openai_response(
        content="",
        reasoning="I should call the tool now",
        tool_calls=[{"id": "call_1", "name": "read", "arguments": '{"path": "a.md"}'}],
        finish_reason="tool_calls",
    )
    resp2 = fake_openai_response(content='{"summary": "ok"}', reasoning="final thoughts")
    client, fake, *_ = make_client(tmp_path, [resp1, resp2])
    messages = [{"role": "user", "content": "go"}]
    first = client.chat(
        role="analyzer",
        model="deepseek-flash",
        messages=messages,
        tools=[{"type": "function", "function": {"name": "read", "parameters": {}}}],
        thread_id="t1",
    )
    assert first.reasoning_content == "I should call the tool now"
    assert first.tool_calls == [{"id": "call_1", "name": "read", "arguments": '{"path": "a.md"}'}]
    assert first.content == ""

    assistant = assistant_message_dict(first)
    assert assistant["reasoning_content"] == "I should call the tool now"
    assert assistant["tool_calls"][0]["function"]["name"] == "read"
    messages.append(assistant)
    messages.append({"role": "tool", "tool_call_id": "call_1", "content": "file text"})
    second = client.chat(role="analyzer", model="deepseek-flash", messages=messages, tools=[], thread_id="t1")
    sent = fake.chat.completions.requests[1]["messages"]
    assert sent[1]["reasoning_content"] == "I should call the tool now"
    assert sent[1]["tool_calls"][0]["id"] == "call_1"
    assert second.content == '{"summary": "ok"}'
    assert second.reasoning_content == "final thoughts"
    # no reasoning content when the model did not return it
    from dreaming.llm import ChatResult

    no_reasoning = ChatResult(content="x", reasoning_content=None)
    assert "reasoning_content" not in assistant_message_dict(no_reasoning)


def test_usage_accounting_by_role_and_thread(tmp_path):
    usage = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        "prompt_cache_hit_tokens": 400_000,
        "prompt_cache_miss_tokens": 600_000,
        "completion_tokens_details": {"reasoning_tokens": 5000},
    }
    client, fake, ledger, *_ = make_client(
        tmp_path,
        [fake_openai_response(content="a", usage=usage), fake_openai_response(content="b", usage=usage)],
        now_fn=lambda: datetime(2026, 12, 21, 12, 0, tzinfo=UTC),  # off-peak Monday
    )
    client.chat(role="analyzer", model="deepseek-flash", messages=[], thread_id="t1")
    client.chat(role="lead", model="deepseek-flash", messages=[])
    roles = ledger.role_usage()
    assert roles["analyzer"]["requests"] == 1
    assert roles["analyzer"]["prompt_tokens"] == 1_000_000
    assert roles["analyzer"]["cache_hit_tokens"] == 400_000
    assert roles["analyzer"]["cache_miss_tokens"] == 600_000
    assert roles["analyzer"]["completion_tokens"] == 100_000
    assert roles["analyzer"]["reasoning_tokens"] == 5000
    expected_one = (600_000 * 0.15 + 400_000 * 0.003 + 100_000 * 0.60) / 1e6
    assert roles["analyzer"]["estimated_cost_usd"] == pytest.approx(expected_one, rel=1e-6)
    assert roles["lead"]["estimated_cost_usd"] == pytest.approx(expected_one, rel=1e-6)
    assert ledger.thread_usage("t1")["requests"] == 1
    assert ledger.thread_usage("missing") is None
    snap = ledger.snapshot()
    assert snap["total"]["requests"] == 2
    assert snap["total"]["estimated_cost_usd"] == pytest.approx(expected_one * 2, rel=1e-6)
    assert snap["budget_exceeded"] is False


def test_retry_on_429_5xx_and_timeout_with_exponential_backoff(tmp_path):
    script = [
        FakeHTTPError(429, "rate limited"),
        FakeHTTPError(503, "unavailable"),
        TimeoutError("read timeout"),
        fake_openai_response(content="finally"),
    ]
    client, fake, ledger, _, sleep = make_client(tmp_path, script)
    result = client.chat(role="lead", model="lead", messages=[])
    assert result.content == "finally"
    assert len(fake.chat.completions.requests) == 4
    assert sleep.delays == [1.0, 2.0, 4.0]
    assert ledger.role_usage()["lead"]["requests"] == 1


def test_retry_honors_retry_after_header(tmp_path):
    err = FakeHTTPError(429, "slow down", retry_after=3)
    client, fake, *_ , sleep = make_client(tmp_path, [err, fake_openai_response(content="ok")])
    client.chat(role="lead", model="lead", messages=[])
    assert sleep.delays == [3.0]


def test_retry_exhaustion_raises_llm_error(tmp_path):
    script = [FakeHTTPError(500, "s1"), FakeHTTPError(500, "s2"), FakeHTTPError(500, "s3"), FakeHTTPError(500, "s4")]
    client, fake, _, _, sleep = make_client(tmp_path, script)
    with pytest.raises(LLMError) as info:
        client.chat(role="lead", model="lead", messages=[])
    assert "after 4 attempts" in str(info.value)
    assert "HTTP 500" in str(info.value)
    assert sleep.delays == [1.0, 2.0, 4.0]


def test_non_retryable_status_not_retried(tmp_path):
    client, fake, _, _, sleep = make_client(tmp_path, [FakeHTTPError(400, "bad request")])
    with pytest.raises(LLMError) as info:
        client.chat(role="lead", model="lead", messages=[])
    assert "HTTP 400" in str(info.value)
    assert len(fake.chat.completions.requests) == 1
    assert sleep.delays == []


def test_error_message_redacts_api_key(tmp_path):
    client, *_ = make_client(tmp_path, [FakeHTTPError(400, f"invalid key {TEST_API_KEY}")])
    with pytest.raises(LLMError) as info:
        client.chat(role="lead", model="lead", messages=[])
    assert TEST_API_KEY not in str(info.value)
    assert "<redacted>" in str(info.value)


def test_budget_gate_blocks_new_requests(tmp_path):
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1_000_000}
    ledger = UsageLedger(0.10)  # $0.15 off-peak flash per 1M miss tokens > $0.10
    client, fake, *_ = make_client(
        tmp_path,
        [fake_openai_response(content="first", usage=usage), fake_openai_response(content="never")],
        ledger=ledger,
        now_fn=lambda: datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
    )
    assert client.chat(role="lead", model="deepseek-flash", messages=[]).content == "first"
    assert ledger.budget_hit is False
    with pytest.raises(BudgetExceededError):
        client.chat(role="lead", model="deepseek-flash", messages=[])
    assert len(fake.chat.completions.requests) == 1
    assert ledger.budget_hit is True
    assert ledger.snapshot()["budget_exceeded"] is True


def test_budget_zero_blocks_everything(tmp_path):
    client, fake, *_ = make_client(tmp_path, [fake_openai_response(content="never")], ledger=UsageLedger(0.0))
    with pytest.raises(BudgetExceededError):
        client.chat(role="lead", model="lead", messages=[])
    assert fake.chat.completions.requests == []


def test_unknown_tool_call_shape_is_normalized(tmp_path):
    resp = fake_openai_response(
        content=None,
        tool_calls=[{"id": "abc", "name": "glob", "arguments": "{\"pattern\": \"*.md\"}"}],
        finish_reason="tool_calls",
    )
    client, *_ = make_client(tmp_path, [resp])
    result = client.chat(role="analyzer", model="deepseek-flash", messages=[], tools=[{"x": 1}])
    assert result.tool_calls == [{"id": "abc", "name": "glob", "arguments": "{\"pattern\": \"*.md\"}"}]
    assert result.finish_reason == "tool_calls"
    msg = assistant_message_dict(result)
    assert msg["content"] == ""
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"pattern": "*.md"}
