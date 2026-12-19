from datetime import UTC, datetime, timedelta, timezone

import pytest

from dreaming.pricing import (
    Usage,
    estimate_cost_usd,
    is_peak,
    model_prices,
    period_name,
    usage_from_api,
)


def utc(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=UTC)


# 2026-12-21 is a Monday.
@pytest.mark.parametrize(
    "dt, peak",
    [
        (utc(2026, 12, 21, 0, 59), False),
        (utc(2026, 12, 21, 1, 0), True),
        (utc(2026, 12, 21, 3, 59), True),
        (utc(2026, 12, 21, 4, 0), False),
        (utc(2026, 12, 21, 5, 59), False),
        (utc(2026, 12, 21, 6, 0), True),
        (utc(2026, 12, 21, 9, 59), True),
        (utc(2026, 12, 21, 10, 0), False),
        (utc(2026, 12, 21, 23, 59), False),
        (utc(2026, 12, 25, 2, 0), True),  # Friday
        (utc(2026, 12, 26, 2, 0), False),  # Saturday
        (utc(2026, 12, 27, 7, 0), False),  # Sunday
    ],
)
def test_peak_windows_utc_weekdays(dt, peak):
    assert is_peak(dt) is peak
    assert period_name(dt) == ("peak" if peak else "off_peak")


def test_peak_converts_other_timezones_to_utc():
    # 10:00 at UTC+8 is 02:00 UTC on Monday -> peak
    dt = datetime(2026, 12, 21, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    assert is_peak(dt) is True
    # 09:00 at UTC+8 is 01:00 UTC -> peak; 08:00 is 00:00 UTC -> off-peak
    assert is_peak(datetime(2026, 12, 21, 8, 0, tzinfo=timezone(timedelta(hours=8)))) is False


def test_model_prices_and_fallback():
    off = utc(2026, 12, 21, 12, 0)
    peak = utc(2026, 12, 21, 2, 0)
    prices, name, note = model_prices("deepseek-flash", off)
    assert name == "deepseek-flash" and note is None
    assert prices == {"input_miss": 0.15, "input_hit": 0.003, "output": 0.60}
    prices, name, note = model_prices("deepseek-flash", peak)
    assert prices == {"input_miss": 0.30, "input_hit": 0.006, "output": 1.20}
    prices, name, note = model_prices("deepseek-v4-pro", off)
    assert prices == {"input_miss": 0.66, "input_hit": 0.022, "output": 1.98}
    prices, name, note = model_prices("deepseek-v4-pro", peak)
    assert prices == {"input_miss": 1.32, "input_hit": 0.044, "output": 3.96}
    # suffix forms are matched by prefix
    prices, name, note = model_prices("deepseek-flash[1m]", off)
    assert name == "deepseek-flash" and note is None
    # unknown models fall back to flash with a note
    prices, name, note = model_prices("some-other-model", off)
    assert name == "deepseek-flash"
    assert "some-other-model" in note


def test_estimate_cost_flash_and_pro():
    off = utc(2026, 12, 21, 12, 0)
    peak = utc(2026, 12, 21, 2, 0)
    tokens = {"prompt_tokens": 1_000_000, "cache_hit_tokens": 400_000, "cache_miss_tokens": 600_000, "completion_tokens": 100_000}
    cost, note = estimate_cost_usd("deepseek-flash", tokens, off)
    assert note is None
    expected = (600_000 * 0.15 + 400_000 * 0.003 + 100_000 * 0.60) / 1e6
    assert cost == pytest.approx(expected)
    cost_peak, _ = estimate_cost_usd("deepseek-flash", tokens, peak)
    expected_peak = (600_000 * 0.30 + 400_000 * 0.006 + 100_000 * 1.20) / 1e6
    assert cost_peak == pytest.approx(expected_peak)
    assert cost_peak == pytest.approx(cost * 2)
    cost_pro, _ = estimate_cost_usd("deepseek-v4-pro", tokens, off)
    assert cost_pro == pytest.approx((600_000 * 0.66 + 400_000 * 0.022 + 100_000 * 1.98) / 1e6)


def test_estimate_cost_without_hit_fields_uses_prompt_tokens_as_miss():
    off = utc(2026, 12, 21, 12, 0)
    cost, _ = estimate_cost_usd("deepseek-flash", {"prompt_tokens": 1_000_000, "completion_tokens": 0}, off)
    assert cost == pytest.approx(0.15)


def test_usage_from_api_variants():
    raw = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "prompt_cache_hit_tokens": 30,
        "prompt_cache_miss_tokens": 70,
        "completion_tokens_details": {"reasoning_tokens": 12},
    }
    assert usage_from_api(raw) == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "cache_hit_tokens": 30,
        "cache_miss_tokens": 70,
        "reasoning_tokens": 12,
    }
    assert usage_from_api({"prompt_tokens": 100, "completion_tokens": 5})["cache_miss_tokens"] == 100
    assert usage_from_api(None)["prompt_tokens"] == 0


def test_usage_accumulates():
    a = Usage(requests=1, prompt_tokens=10, completion_tokens=5, cache_hit_tokens=2, cache_miss_tokens=8, cost_usd=0.01)
    b = Usage(requests=2, prompt_tokens=20, completion_tokens=7, cache_hit_tokens=4, cache_miss_tokens=16, cost_usd=0.02)
    a.add(b)
    assert a.requests == 3
    assert a.prompt_tokens == 30
    assert a.cache_miss_tokens == 24
    assert a.cost_usd == pytest.approx(0.03)
    assert a.as_dict()["estimated_cost_usd"] == 0.03
