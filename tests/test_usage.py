"""Tests for per-request cost estimation."""

from __future__ import annotations

import pytest

from mycode.usage import Usage, estimate_cost

_SONNET_PRICING = {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}


def test_estimate_cost_bills_a_cached_reasoning_request() -> None:
    usage: Usage = {
        "total_tokens": 12_100,
        "input_tokens": 11_200,
        "cache_read_tokens": 10_000,
        "cache_write_tokens": 200,
        "output_tokens": 900,
        "reasoning_tokens": 600,
    }

    # uncached 1000×3 + read 10000×0.3 + write 200×3.75 + output 900×15
    assert estimate_cost(usage, _SONNET_PRICING) == pytest.approx(
        {
            "input": 0.003,
            "cache_read": 0.003,
            "cache_write": 0.00075,
            "output": 0.0045,
            "reasoning": 0.009,
            "total": 0.02025,
        }
    )


def test_estimate_cost_keeps_required_zero_components() -> None:
    assert estimate_cost({"input_tokens": 0, "output_tokens": 0}, _SONNET_PRICING) == {
        "input": 0.0,
        "output": 0.0,
        "total": 0.0,
    }


def test_estimate_cost_applies_long_context_tiers_per_request() -> None:
    cost = {
        "input": 1.25,
        "output": 10.0,
        "tiers": [{"size": 200_000, "input": 2.5, "output": 15.0}],
    }

    at_boundary = estimate_cost({"input_tokens": 200_000, "output_tokens": 10}, cost)
    over_boundary = estimate_cost({"input_tokens": 200_001, "output_tokens": 10}, cost)

    assert at_boundary == pytest.approx({"input": 0.25, "output": 0.0001, "total": 0.2501})
    assert over_boundary == pytest.approx({"input": 0.5000025, "output": 0.00015, "total": 0.5001525})


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        # No prices at all.
        pytest.param({"input_tokens": 10, "output_tokens": 5}, None, id="no-prices"),
        # Token totals unknown.
        pytest.param({"output_tokens": 5}, _SONNET_PRICING, id="input-unknown"),
        # Inconsistent subsets.
        pytest.param(
            {"input_tokens": 10, "cache_read_tokens": 8, "cache_write_tokens": 8, "output_tokens": 5},
            {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write": 1.25},
            id="cache-exceeds-input",
        ),
        pytest.param(
            {"input_tokens": 10, "output_tokens": 5, "reasoning_tokens": 9},
            {"input": 1.0, "output": 2.0, "reasoning": 4.0},
            id="reasoning-exceeds-output",
        ),
        pytest.param(
            {"input_tokens": -1, "output_tokens": 5},
            {"input": 1.0, "output": 2.0},
            id="negative-tokens",
        ),
    ],
)
def test_estimate_cost_returns_none_instead_of_a_wrong_figure(usage, cost) -> None:
    assert estimate_cost(usage, cost) is None


def test_estimate_cost_uses_base_prices_for_missing_splits_and_special_prices() -> None:
    cost = {"input": 1.0, "output": 10.0, "cache_read": 0.25, "reasoning": 4.0}

    assert estimate_cost({"input_tokens": 100, "output_tokens": 10}, cost) == pytest.approx(
        {"input": 0.0001, "output": 0.0001, "total": 0.0002}
    )
    assert estimate_cost(
        {
            "input_tokens": 100,
            "cache_read_tokens": 40,
            "cache_write_tokens": 10,
            "output_tokens": 10,
            "reasoning_tokens": 4,
        },
        cost,
    ) == pytest.approx(
        {
            "input": 0.00005,
            "cache_read": 0.00001,
            "cache_write": 0.00001,
            "output": 0.00006,
            "reasoning": 0.000016,
            "total": 0.000146,
        }
    )
