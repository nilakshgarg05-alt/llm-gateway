import asyncio
from datetime import datetime, timezone

import pytest

from gateway.errors import GatewayError
from gateway.limits.budget import MICRO, BudgetManager, Pricing, budget_period
from tests.conftest import PRICING, new_redis

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def manager():
    return BudgetManager(new_redis(), Pricing(PRICING), now=lambda: NOW)


def test_cost_uses_wildcard_and_is_in_micro_dollars():
    p = Pricing({"models": {"openai/gpt-4o": {"input": 2.5, "output": 10}, "mock/*": {"input": 1, "output": 1}}})
    assert p.cost_micro("openai", "gpt-4o", 1000, 100) == 2500 + 1000   # $0.0035
    assert p.cost_micro("mock", "anything", 10, 10) == 20


def test_unknown_model_is_free():
    assert Pricing({}).cost_micro("x", "y", 1000, 1000) == 0


def test_periods():
    assert budget_period({"monthly_usd": 5}, NOW).id == "2026-12"
    assert budget_period({"daily_usd": 5}, NOW).id == "2026-12-11"
    assert budget_period({}, NOW) is None


async def test_reserve_then_settle_to_actual_cost():
    m = manager()
    res = await m.reserve("t", {"monthly_usd": 1}, [("mock", "m")], est_input_tokens=100, max_output_tokens=900)
    assert res.reserved_micro == 100_000                       # (100 + 900) tokens * 100 µ$
    assert (await m.status("t", {"monthly_usd": 1}))["spent_usd"] == 0.1

    cost = await m.settle(res, "mock", "m", input_tokens=100, output_tokens=50)
    assert cost == 15_000
    assert (await m.status("t", {"monthly_usd": 1}))["spent_usd"] == 0.015


async def test_release_on_failure():
    m = manager()
    res = await m.reserve("t", {"monthly_usd": 1}, [("mock", "m")], 100, 900)
    await m.release(res)
    assert (await m.status("t", {"monthly_usd": 1}))["spent_usd"] == 0


async def test_blocks_when_budget_used_up():
    m = manager()
    budget = {"monthly_usd": 0.05}                               # 50,000 µ$
    res = await m.reserve("t", budget, [("mock", "m")], 100, 300)    # 40,000 reserved
    with pytest.raises(GatewayError) as e:
        await m.reserve("t", budget, [("mock", "m")], 100, 300)      # would reach 80,000
    assert e.value.status_code == 402 and e.value.type == "budget_exceeded"

    await m.settle(res, "mock", "m", 100, 400)                                # real cost 50,000 = the whole budget
    with pytest.raises(GatewayError):
        await m.reserve("t", budget, [("mock", "free-request")], 0, 0)


async def test_no_overshoot_under_concurrency():
    m = manager()
    budget = {"monthly_usd": 1}                                  # room for exactly 10 x 100,000 µ$

    async def attempt():
        try:
            await m.reserve("t", budget, [("mock", "m")], 100, 900)
            return True
        except GatewayError:
            return False

    results = await asyncio.gather(*(attempt() for _ in range(40)))
    assert sum(results) == 10
    assert (await m.status("t", budget))["spent_usd"] == 1.0


async def test_warns_once_when_crossing_threshold():
    m = manager()
    budget = {"monthly_usd": 0.01, "warn_at": 0.5}               # 10,000 µ$, warn at 5,000
    for _ in range(3):
        res = await m.reserve("t", budget, [("mock", "m")], 10, 20)
        await m.settle(res, "mock", "m", 10, 20)                              # 3,000 µ$ each
    assert await m.redis.get("gw:budget_warned:t:2026-12") is not None
