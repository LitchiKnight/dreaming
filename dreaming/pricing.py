"""DeepSeek list-price estimation and peak/off-peak windows.

Prices are USD per 1M tokens (PRD v1.2 FR-8, checked 2026-12-19). Peak hours are
01:00-04:00 and 06:00-10:00 UTC, Monday to Friday; all other times are off-peak.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping

# Off-peak / peak price per 1M tokens.
PRICES: dict[str, dict[str, dict[str, float]]] = {
    "deepseek-flash": {
        "off_peak": {"input_miss": 0.15, "input_hit": 0.003, "output": 0.60},
        "peak": {"input_miss": 0.30, "input_hit": 0.006, "output": 1.20},
    },
    "deepseek-v4-pro": {
        "off_peak": {"input_miss": 0.66, "input_hit": 0.022, "output": 1.98},
        "peak": {"input_miss": 1.32, "input_hit": 0.044, "output": 3.96},
    },
}
FALLBACK_MODEL = "deepseek-flash"

# (start_hour, end_hour) UTC, start inclusive, end exclusive, Monday-Friday.
PEAK_WINDOWS_UTC: tuple[tuple[int, int], ...] = ((1, 4), (6, 10))


def as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def is_peak(dt: datetime) -> bool:
    """True when ``dt`` falls in a DeepSeek peak pricing window (UTC, Mon-Fri)."""
    utc = as_utc(dt)
    if utc.weekday() >= 5:  # Saturday / Sunday
        return False
    hour = utc.hour
    return any(start <= hour < end for start, end in PEAK_WINDOWS_UTC)


def period_name(dt: datetime) -> str:
    return "peak" if is_peak(dt) else "off_peak"


def model_prices(model: str, dt: datetime) -> tuple[dict[str, float], str, str | None]:
    """(prices, priced_as, note) for ``model`` at ``dt``. Unknown models fall back to
    flash prices and carry a note saying the estimate may be off."""
    period = period_name(dt)
    family = (model or "").strip().lower()
    for name in PRICES:
        if family == name or family.startswith(name + "[") or family.startswith(name + "-"):
            return PRICES[name][period], name, None
    return (
        PRICES[FALLBACK_MODEL][period],
        FALLBACK_MODEL,
        f"Model {model!r} has no entry in the price table; its cost is estimated with "
        f"{FALLBACK_MODEL} prices and may be off.",
    )


@dataclass
class Usage:
    """Token usage for one response / thread / role."""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "Usage") -> None:
        self.requests += other.requests
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.cache_hit_tokens += other.cache_hit_tokens
        self.cache_miss_tokens += other.cache_miss_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cost_usd += other.cost_usd

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "estimated_cost_usd": round(self.cost_usd, 6),
        }


def usage_from_api(raw: Mapping[str, Any] | Any) -> dict[str, int]:
    """Normalize a DeepSeek/OpenAI usage object or dict into token counters."""
    if raw is None:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "reasoning_tokens": 0,
        }
    if hasattr(raw, "model_dump"):
        data: dict[str, Any] = raw.model_dump()
    elif isinstance(raw, Mapping):
        data = dict(raw)
    else:
        data = {k: getattr(raw, k, None) for k in ("prompt_tokens", "completion_tokens")}
    prompt = int(data.get("prompt_tokens") or 0)
    completion = int(data.get("completion_tokens") or 0)
    hit = data.get("prompt_cache_hit_tokens")
    miss = data.get("prompt_cache_miss_tokens")
    hit = int(hit) if hit is not None else 0
    if miss is None:
        miss = max(prompt - hit, 0)
    else:
        miss = int(miss)
    reasoning = 0
    details = data.get("completion_tokens_details") or {}
    if isinstance(details, Mapping):
        reasoning = int(details.get("reasoning_tokens") or 0)
    elif details is not None:
        reasoning = int(getattr(details, "reasoning_tokens", 0) or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "reasoning_tokens": reasoning,
    }


def estimate_cost_usd(model: str, tokens: Mapping[str, int], dt: datetime | None = None) -> tuple[float, str | None]:
    """Estimate USD cost for one response's tokens at ``model``'s price for ``dt``."""
    dt = datetime.now(UTC) if dt is None else dt
    prices, _priced_as, note = model_prices(model, dt)
    hit = int(tokens.get("cache_hit_tokens", 0) or 0)
    miss = tokens.get("cache_miss_tokens")
    if miss is None:
        miss = max(int(tokens.get("prompt_tokens", 0) or 0) - hit, 0)
    miss = int(miss)
    out = int(tokens.get("completion_tokens", 0) or 0)
    cost = (miss * prices["input_miss"] + hit * prices["input_hit"] + out * prices["output"]) / 1_000_000.0
    return cost, note
