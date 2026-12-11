"""Router: retries, fallback, circuit breakers, streaming fallback, probes, history."""
import random
from collections.abc import AsyncIterator

import pytest

from gateway.errors import GatewayError
from gateway.providers.base import Provider, ProviderError
from gateway.resilience.router import Router
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage
from tests.conftest import MonoClock, SleepLog, new_redis

REQ = ChatRequest(model="tier", messages=[{"role": "user", "content": "hi"}])


class Scripted(Provider):
    """Per model, a list of outcomes consumed in order: "ok", "fail" (retryable) or "bad" (400).
    When a list runs out, the call succeeds."""

    def __init__(self, name: str, script: dict[str, list[str]] | None = None):
        self.name = name
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls: list[str] = []

    def _next(self, model: str) -> None:
        self.calls.append(model)
        outcome = self.script.get(model, []).pop(0) if self.script.get(model) else "ok"
        if outcome == "fail":
            raise ProviderError(self.name, f"{model} unavailable", 503, retryable=True)
        if outcome == "bad":
            raise ProviderError(self.name, "bad request", 400, retryable=False)

    async def complete(self, req, model):
        self._next(model)
        return Completion(content=f"{self.name}/{model}", usage=Usage(input_tokens=1, output_tokens=1))

    async def stream(self, req, model) -> AsyncIterator[StreamChunk]:
        self._next(model)
        yield StreamChunk(delta=f"{self.name}/{model}")
        yield StreamChunk(finish_reason="stop", usage=Usage(input_tokens=1, output_tokens=1))


def make_router(providers, chains=None, redis=None, **cfg):
    mono = MonoClock()
    sleeps = SleepLog(mono)
    r = Router(chains or {"tier": ["a/primary", "b/backup"]}, providers,
               circuit_cfg=cfg.get("circuit", {"failure_threshold": 5, "window_seconds": 30, "cooldown_seconds": 60}),
               retry_cfg=cfg.get("retry", {"max_attempts": 3, "base_delay_ms": 200, "max_delay_ms": 2000}),
               health_cfg=cfg.get("health", {}), redis=redis, clock=mono, sleep=sleeps.fn, rng=random.Random(0))
    return r, mono, sleeps


async def test_first_try_success():
    a = Scripted("a")
    r, _, sleeps = make_router({"a": a, "b": Scripted("b")})
    result, cand, attempts = await r.complete(r.candidates("tier"), REQ)
    assert cand.target == "a/primary" and len(attempts) == 1 and sleeps == []


async def test_transient_failure_is_retried_with_backoff():
    a = Scripted("a", {"primary": ["fail", "fail"]})
    r, _, sleeps = make_router({"a": a, "b": Scripted("b")})
    _, cand, attempts = await r.complete(r.candidates("tier"), REQ)
    assert cand.target == "a/primary"
    assert [x.ok for x in attempts] == [False, False, True]
    assert len(sleeps) == 2 and sleeps[0] <= 0.2 and sleeps[1] <= 0.4


async def test_falls_back_when_retries_are_used_up():
    a, b = Scripted("a", {"primary": ["fail"] * 3}), Scripted("b")
    r, _, _ = make_router({"a": a, "b": b})
    result, cand, attempts = await r.complete(r.candidates("tier"), REQ)
    assert cand.target == "b/backup" and result.content == "b/backup"
    assert [x.target for x in attempts] == ["a/primary"] * 3 + ["b/backup"]


async def test_non_retryable_error_is_not_retried_or_fallen_back():
    a, b = Scripted("a", {"primary": ["bad"]}), Scripted("b")
    r, _, _ = make_router({"a": a, "b": b})
    with pytest.raises(ProviderError) as e:
        await r.complete(r.candidates("tier"), REQ)
    assert e.value.status_code == 400
    assert a.calls == ["primary"] and b.calls == []


async def test_all_failed_is_503_with_attempt_details():
    a, b = Scripted("a", {"primary": ["fail"] * 9}), Scripted("b", {"backup": ["fail"] * 9})
    r, _, _ = make_router({"a": a, "b": b})
    with pytest.raises(GatewayError) as e:
        await r.complete(r.candidates("tier"), REQ)
    assert e.value.status_code == 503 and e.value.type == "all_providers_failed"
    assert len(e.value.extra["attempts"]) == 6


async def test_open_circuit_skips_provider_without_calling_it():
    a, b = Scripted("a", {"primary": ["fail"] * 5}), Scripted("b")
    r, _, _ = make_router({"a": a, "b": b}, retry={"max_attempts": 1})
    for _ in range(5):                                   # 5 failures -> circuit opens
        await r.complete(r.candidates("tier"), REQ)
    assert r.breaker("a/primary").state.value == "open"

    calls_before = len(a.calls)
    _, cand, attempts = await r.complete(r.candidates("tier"), REQ)
    assert cand.target == "b/backup"
    assert attempts[0].skipped == "circuit_open"
    assert len(a.calls) == calls_before                  # primary was not touched


async def test_circuit_opening_stops_retries_early():
    a = Scripted("a", {"primary": ["fail"] * 10})
    r, _, sleeps = make_router({"a": a, "b": Scripted("b")}, circuit={"failure_threshold": 2})
    _, cand, attempts = await r.complete(r.candidates("tier"), REQ)
    assert a.calls == ["primary", "primary"]             # 3rd retry skipped: circuit opened
    assert len(sleeps) == 1 and cand.target == "b/backup"


async def test_recovery_through_half_open_trial():
    a = Scripted("a", {"primary": ["fail"] * 5})
    r, mono, _ = make_router({"a": a, "b": Scripted("b")}, retry={"max_attempts": 1})
    for _ in range(5):
        await r.complete(r.candidates("tier"), REQ)
    mono.t += 60                                         # cooldown over; primary has recovered
    _, cand, _ = await r.complete(r.candidates("tier"), REQ)
    assert cand.target == "a/primary"
    assert r.breaker("a/primary").state.value == "closed"


async def test_deadline_limits_retrying():
    a = Scripted("a", {"primary": ["fail"] * 3})
    r, _, sleeps = make_router({"a": a, "b": Scripted("b")},
                               retry={"max_attempts": 3, "base_delay_ms": 10_000, "max_delay_ms": 10_000,
                                      "deadline_s": 0.001})
    _, cand, _ = await r.complete(r.candidates("tier"), REQ)
    assert sleeps == [] and a.calls == ["primary"] and cand.target == "b/backup"


async def test_stream_falls_back_before_first_chunk():
    a, b = Scripted("a", {"primary": ["fail"] * 3}), Scripted("b")
    r, _, _ = make_router({"a": a, "b": b})
    s = await r.open_stream(r.candidates("tier"), REQ)
    assert s.candidate.target == "b/backup"
    assert s.first.delta == "b/backup"
    rest = [c async for c in s.rest]
    assert rest[-1].finish_reason == "stop"


async def test_status_and_history():
    redis = new_redis()
    a = Scripted("a", {"primary": ["fail"] * 5})
    r, mono, _ = make_router({"a": a, "b": Scripted("b")}, redis=redis, retry={"max_attempts": 1})
    for _ in range(5):
        await r.complete(r.candidates("tier"), REQ)

    st = r.status()
    assert st["a/primary"]["status"] == "down"
    assert st["a/primary"]["circuit"]["state"] == "open"
    assert st["b/backup"]["status"] == "healthy"

    history = await r.history()
    kinds = [(h["kind"], h["target"], h["to"]) for h in history]
    assert ("circuit", "a/primary", "open") in kinds
    assert ("health", "a/primary", "down") in kinds

    await r.reset("a/primary", "ops")
    assert r.breaker("a/primary").state.value == "closed"


async def test_probes_feed_health_but_not_circuits():
    a = Scripted("a", {"primary": ["fail"] * 10})
    r, _, _ = make_router({"a": a, "b": Scripted("b")},
                          health={"probe_providers": ["a", "b"], "degraded_error_rate": 0.2})
    for _ in range(6):
        await r.probe_all()
    st = r.status()
    assert st["a/primary"]["health"]["error_rate"] == 1.0
    assert st["a/primary"]["last_probe"]["ok"] is False
    assert st["a/primary"]["circuit"]["state"] == "closed"
    assert st["b/backup"]["last_probe"]["ok"] is True


async def test_probes_skip_unlisted_providers():
    a = Scripted("a")
    r, _, _ = make_router({"a": a, "b": Scripted("b")}, health={"probe_providers": ["b"]})
    await r.probe_all()
    assert a.calls == []
