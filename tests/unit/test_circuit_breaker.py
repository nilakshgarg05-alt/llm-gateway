import random

from gateway.resilience.circuit_breaker import CircuitBreaker, State
from gateway.resilience.health import HealthTracker, percentile
from gateway.resilience.retry import backoff_delay_s
from tests.conftest import MonoClock


def breaker(**kw):
    clock = MonoClock()
    changes = []
    b = CircuitBreaker("p/m", failure_threshold=3, window_s=10, cooldown_s=30, clock=clock,
                       on_change=lambda t, old, new, reason: changes.append((old.value, new.value)), **kw)
    return b, clock, changes


# ---------------------------------------------------------------- circuit breaker

def test_opens_after_threshold_failures_in_window():
    b, _, changes = breaker()
    b.record_failure()
    b.record_failure()
    assert b.state == State.CLOSED and b.allow()
    b.record_failure()
    assert b.state == State.OPEN and not b.allow()
    assert changes == [("closed", "open")]


def test_failures_outside_window_do_not_count():
    b, clock, _ = breaker()
    b.record_failure()
    b.record_failure()
    clock.t += 11
    b.record_failure()
    assert b.state == State.CLOSED


def test_half_open_allows_exactly_one_trial():
    b, clock, _ = breaker()
    for _ in range(3):
        b.record_failure()
    clock.t += 29
    assert not b.allow()
    clock.t += 1
    assert b.allow()                     # the trial
    assert b.state == State.HALF_OPEN
    assert not b.allow()                 # everyone else waits for the verdict


def test_trial_success_closes():
    b, clock, changes = breaker()
    for _ in range(3):
        b.record_failure()
    clock.t += 30
    b.allow()
    b.record_success()
    assert b.state == State.CLOSED and b.allow()
    assert changes == [("closed", "open"), ("open", "half_open"), ("half_open", "closed")]


def test_trial_failure_reopens_for_another_cooldown():
    b, clock, _ = breaker()
    for _ in range(3):
        b.record_failure()
    clock.t += 30
    b.allow()
    b.record_failure("still down")
    assert b.state == State.OPEN
    assert b.retry_in_s() == 30


def test_released_trial_lets_the_next_request_try():
    b, clock, _ = breaker()
    for _ in range(3):
        b.record_failure()
    clock.t += 30
    assert b.allow()
    b.release_trial()
    assert b.allow()


def test_manual_reset():
    b, _, _ = breaker()
    for _ in range(3):
        b.record_failure()
    b.reset()
    assert b.state == State.CLOSED and b.failures_in_window() == 0


# ---------------------------------------------------------------- backoff

def test_backoff_grows_and_is_capped():
    rng = random.Random(1)
    for attempt, cap in [(1, 0.2), (2, 0.4), (3, 0.8), (10, 2.0)]:
        delays = [backoff_delay_s(attempt, 200, 2000, rng) for _ in range(200)]
        assert 0 <= min(delays) and max(delays) <= cap
        assert max(delays) > cap * 0.8   # full jitter spreads over the whole range


# ---------------------------------------------------------------- health

def test_percentile_nearest_rank():
    values = list(range(1, 101))
    assert percentile(values, 50) == 50
    assert percentile(values, 99) == 99
    assert percentile([], 99) is None


def test_health_status():
    clock = MonoClock()
    h = HealthTracker("p/m", window_s=60, degraded_error_rate=0.2, degraded_p99_ms=1000, clock=clock)
    assert h.status("closed") == "unknown"
    for _ in range(8):
        h.record(True, 100)
    assert h.status("closed") == "healthy"
    for _ in range(2):
        h.record(False, None, error="boom")
    assert h.status("closed") == "degraded"        # 20% errors
    assert h.status("open") == "down"
    clock.t += 61
    assert h.status("closed") == "unknown"         # window rolled over


def test_slow_p99_is_degraded():
    h = HealthTracker("p/m", degraded_p99_ms=1000, clock=MonoClock())
    for ms in [100] * 50 + [5000]:
        h.record(True, ms)
    assert h.stats()["p99_ms"] == 5000
    assert h.status("closed") == "degraded"
