"""DeepSeek LLM client (OpenAI-compatible Chat Completions) with retries, thinking
round-trip, usage accounting and a budget gate.

No Anthropic SDK or Anthropic endpoint is used anywhere in this project.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable, Mapping

from .config import Config, redact_secret
from .pricing import Usage, estimate_cost_usd, usage_from_api

DEFAULT_TIMEOUT_S = 300.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_S = 1.0
DEFAULT_RETRY_CAP_S = 8.0


class LLMError(RuntimeError):
    """A failed LLM call (after retries, or a non-retryable error)."""


class BudgetExceededError(LLMError):
    """Raised before starting a new request once estimated cost reached the budget."""


class UsageLedger:
    """Thread-safe accumulator of token usage and estimated cost by role and thread."""

    def __init__(self, budget_usd: float = 5.0):
        self.budget_usd = float(budget_usd)
        self._lock = threading.Lock()
        self._by_role: dict[str, Usage] = {}
        self._by_thread: dict[str, Usage] = {}
        self._total = Usage()
        self.notes: set[str] = set()
        self.budget_hit = False

    def cost_so_far(self) -> float:
        with self._lock:
            return self._total.cost_usd

    def ensure_budget(self) -> None:
        with self._lock:
            if self._total.cost_usd >= self.budget_usd:
                self.budget_hit = True
                raise BudgetExceededError(
                    f"estimated cost ${self._total.cost_usd:.4f} reached the budget of "
                    f"${self.budget_usd:.4f}; no new LLM requests will be sent."
                )

    def add(
        self,
        *,
        role: str,
        model: str,
        usage: Mapping[str, int],
        at: datetime,
        thread_id: str | None = None,
    ) -> float:
        cost, note = estimate_cost_usd(model, usage, at)
        entry = Usage(
            requests=1,
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            cache_hit_tokens=int(usage.get("cache_hit_tokens", 0) or 0),
            cache_miss_tokens=int(usage.get("cache_miss_tokens", 0) or 0),
            reasoning_tokens=int(usage.get("reasoning_tokens", 0) or 0),
            cost_usd=cost,
        )
        with self._lock:
            self._total.add(entry)
            self._by_role.setdefault(role, Usage()).add(entry)
            if thread_id:
                self._by_thread.setdefault(thread_id, Usage()).add(entry)
            if note:
                self.notes.add(note)
        return cost

    def role_usage(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {role: u.as_dict() for role, u in self._by_role.items()}

    def thread_usage(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            usage = self._by_thread.get(thread_id)
            return usage.as_dict() if usage is not None else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "budget_usd": self.budget_usd,
                "budget_exceeded": self.budget_hit or self._total.cost_usd >= self.budget_usd,
                "by_role": {role: u.as_dict() for role, u in self._by_role.items()},
                "total": self._total.as_dict(),
                "notes": sorted(self.notes),
            }


@dataclass
class ChatResult:
    content: str | None
    reasoning_content: str | None
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    model: str = ""
    role: str = ""


def assistant_message_dict(result: ChatResult) -> dict[str, Any]:
    """Build the assistant history message, keeping reasoning_content verbatim.

    DeepSeek requires the reasoning_content returned alongside tool calls to be sent
    back with the assistant message on the next request in thinking mode.
    """
    message: dict[str, Any] = {
        "role": "assistant",
        "content": result.content if result.content is not None else "",
    }
    if result.reasoning_content is not None:
        message["reasoning_content"] = result.reasoning_content
    if result.tool_calls:
        message["tool_calls"] = [
            {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments"]},
            }
            for tc in result.tool_calls
        ]
    return message


def _retry_after_seconds(exc: BaseException) -> float | None:
    explicit = getattr(exc, "retry_after", None)
    if isinstance(explicit, (int, float)) and explicit >= 0:
        return float(explicit)
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            value = headers.get("retry-after") or headers.get("Retry-After")
        except Exception:
            value = None
        if value is not None:
            try:
                seconds = float(value)
                if seconds >= 0:
                    return seconds
            except (TypeError, ValueError):
                return None
    return None


def _classify_error(exc: BaseException) -> tuple[bool, str]:
    """(retryable, human detail) for an exception raised by the API call."""
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    message = str(exc) or name
    if isinstance(status, int):
        detail = f"HTTP {status}: {getattr(exc, 'message', None) or message}"
        return (status == 429 or status >= 500), detail
    retryable_flag = getattr(exc, "retryable", None)
    if isinstance(retryable_flag, bool):
        return retryable_flag, message
    if isinstance(exc, (TimeoutError, ConnectionError)) or name in (
        "APITimeoutError",
        "APIConnectionError",
        "ConnectError",
        "ReadTimeout",
        "ConnectTimeout",
    ):
        return True, f"{name}: {message}"
    return False, f"{name}: {message}"


class LLMClient:
    """Thin wrapper around the OpenAI-compatible DeepSeek endpoint."""

    def __init__(
        self,
        config: Config,
        ledger: UsageLedger,
        *,
        client: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_s: float = DEFAULT_RETRY_BASE_S,
        retry_cap_s: float = DEFAULT_RETRY_CAP_S,
    ):
        self.config = config
        self.ledger = ledger
        self._client = client
        self._sleep = sleep_fn
        self._now = now_fn or (lambda: datetime.now(UTC))
        self.max_retries = max_retries
        self.retry_base_s = retry_base_s
        self.retry_cap_s = retry_cap_s
        self._client_lock = threading.Lock()

    def _get_client(self) -> Any:
        with self._client_lock:
            if self._client is None:
                from openai import OpenAI

                self._client = OpenAI(
                    api_key=self.config.api_key,
                    base_url=self.config.base_url,
                    timeout=DEFAULT_TIMEOUT_S,
                    max_retries=0,  # retries are handled here
                )
            return self._client

    def _chat_params(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "extra_body": {"thinking": {"type": self.config.thinking}},
        }
        if tools:
            params["tools"] = tools
        return params

    def chat(
        self,
        *,
        role: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        thread_id: str | None = None,
    ) -> ChatResult:
        client = self._get_client()
        params = self._chat_params(model, messages, tools)
        attempt = 0
        while True:
            self.ledger.ensure_budget()
            started_at = self._now()
            try:
                response = client.chat.completions.create(**params)
                break
            except BudgetExceededError:
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                retryable, detail = _classify_error(exc)
                detail = redact_secret(detail, self.config.api_key)
                if not retryable or attempt >= self.max_retries:
                    suffix = (
                        f" (after {attempt + 1} attempts)"
                        if retryable and attempt >= self.max_retries
                        else ""
                    )
                    raise LLMError(f"DeepSeek request failed{suffix}: {detail}") from None
                delay = _retry_after_seconds(exc)
                if delay is None:
                    delay = min(self.retry_cap_s, self.retry_base_s * (2 ** attempt))
                else:
                    delay = min(delay, 30.0)
                self._sleep(delay)
                attempt += 1
                continue

        choice = response.choices[0]
        message = choice.message
        content = getattr(message, "content", None)
        reasoning = getattr(message, "reasoning_content", None)
        if reasoning is None:
            extra = getattr(message, "model_extra", None) or {}
            if isinstance(extra, Mapping):
                reasoning = extra.get("reasoning_content")
        tool_calls: list[dict[str, str]] = []
        for tc in getattr(message, "tool_calls", None) or []:
            fn = getattr(tc, "function", None)
            tool_calls.append(
                {
                    "id": getattr(tc, "id", None) or f"call_{len(tool_calls)}",
                    "name": getattr(fn, "name", "") if fn is not None else "",
                    "arguments": getattr(fn, "arguments", "") if fn is not None else "",
                }
            )
        usage = usage_from_api(getattr(response, "usage", None))
        cost = self.ledger.add(role=role, model=model, usage=usage, at=started_at, thread_id=thread_id)
        return ChatResult(
            content=content,
            reasoning_content=reasoning,
            tool_calls=tool_calls,
            finish_reason=getattr(choice, "finish_reason", None),
            usage=usage,
            cost_usd=cost,
            model=model,
            role=role,
        )
