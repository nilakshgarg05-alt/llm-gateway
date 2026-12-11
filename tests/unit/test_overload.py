"""Adaptive load shedding on event-loop lag."""
import asyncio
import time

from prometheus_client import REGISTRY

from gateway.resilience.overload import LoopLagMonitor
from tests.conftest import SEARCH_KEY, auth, chat_body


def _shed_count(team: str) -> float:
    return REGISTRY.get_sample_value("gateway_requests_total", {
        "team": team, "tier": "-", "provider": "none", "model": "none", "status": "overloaded"}) or 0


def test_one_slow_tick_is_not_an_overload():
    mon = LoopLagMonitor(threshold_ms=150)
    mon.observe(0.2)                       # a single GC pause / burst
    assert not mon.overloaded()


def test_sustained_lag_is_an_overload_and_it_recovers():
    mon = LoopLagMonitor(threshold_ms=150)
    for _ in range(3):
        mon.observe(0.3)
    assert mon.overloaded()
    for _ in range(3):
        mon.observe(0.0)
    assert not mon.overloaded()


def test_threshold_zero_disables_shedding():
    mon = LoopLagMonitor(threshold_ms=0)
    mon.observe(10)
    assert not mon.overloaded()


async def test_monitor_measures_a_blocked_loop():
    mon = LoopLagMonitor(threshold_ms=50, interval_s=0.01, alpha=1.0)
    task = asyncio.create_task(mon.run())
    await asyncio.sleep(0.02)
    time.sleep(0.15)                       # hog the loop like CPU-bound work would
    await asyncio.sleep(0.002)             # let the late tick run
    task.cancel()
    assert mon.lag_s > 0.1 and mon.overloaded()


async def test_overloaded_gateway_sheds_with_503(app, client):
    before = _shed_count("search-team")
    app.state.load.lag_s = 1.0
    r = await client.post("/v1/chat", json=chat_body(), headers=auth())
    assert r.status_code == 503
    assert r.headers["retry-after"] == "1"
    assert r.json()["error"]["type"] == "overloaded"
    assert _shed_count("search-team") == before + 1

    app.state.load.lag_s = 0.0             # recovered
    assert (await client.post("/v1/chat", json=chat_body(), headers=auth())).status_code == 200


async def test_shedding_is_cheap_and_uses_no_quota(app, client, mock_provider):
    app.state.load.lag_s = 1.0
    calls = mock_provider.calls
    for _ in range(10):                    # far more than the 5 req/min limit
        assert (await client.post("/v1/chat", json=chat_body(), headers=auth())).status_code == 503
    assert mock_provider.calls == calls    # never reached a provider
    before = _shed_count("unknown")
    assert (await client.post("/v1/chat", json=chat_body(), headers=auth("bad"))).status_code == 503
    assert _shed_count("unknown") == before + 1
    app.state.load.lag_s = 0.0
    assert (await client.post("/v1/chat", json=chat_body(), headers=auth(SEARCH_KEY))).status_code == 200


async def test_only_chat_is_shed(app, client):
    app.state.load.lag_s = 1.0
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/metrics")).status_code == 200
