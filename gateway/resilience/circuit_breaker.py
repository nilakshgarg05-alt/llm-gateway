"""Circuit breaker for one provider/model target.

CLOSED     normal. N retryable failures within M seconds -> OPEN
OPEN       no requests sent. After the cooldown -> HALF_OPEN
HALF_OPEN  exactly one trial request. Success -> CLOSED, failure -> OPEN again

State is kept in memory per gateway replica (as in Hystrix / resilience4j):
each replica learns about a failing provider from its own traffic within seconds.
"""
import time
from collections import deque
from collections.abc import Callable
from enum import Enum


class State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


OnChange = Callable[[str, State, State, str], None]


class CircuitBreaker:
    def __init__(self, target: str, failure_threshold: int = 5, window_s: float = 30,
                 cooldown_s: float = 60, clock: Callable[[], float] = time.monotonic,
                 on_change: OnChange | None = None):
        self.target = target
        self.failure_threshold = failure_threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self.clock = clock
        self.on_change = on_change

        self.state = State.CLOSED
        self.opened_at: float | None = None
        self.trial_in_flight = False
        self._failures: deque[float] = deque()

    # -------------------------------------------------------------- queries
    def _prune(self, now: float) -> None:
        while self._failures and self._failures[0] <= now - self.window_s:
            self._failures.popleft()

    def failures_in_window(self) -> int:
        self._prune(self.clock())
        return len(self._failures)

    def retry_in_s(self) -> float:
        if self.state != State.OPEN or self.opened_at is None:
            return 0.0
        return max(0.0, self.cooldown_s - (self.clock() - self.opened_at))

    def allow(self) -> bool:
        """May a request go to this target now? In HALF_OPEN, only the first caller gets a yes."""
        if self.state == State.CLOSED:
            return True
        if self.state == State.OPEN:
            if self.retry_in_s() > 0:
                return False
            self._transition(State.HALF_OPEN, "cooldown elapsed, sending one trial request")
        if self.trial_in_flight:
            return False
        self.trial_in_flight = True
        return True

    # -------------------------------------------------------------- outcomes
    def record_success(self) -> None:
        if self.state == State.HALF_OPEN:
            self.trial_in_flight = False
            self._failures.clear()
            self._transition(State.CLOSED, "trial request succeeded")

    def record_failure(self, reason: str = "") -> None:
        now = self.clock()
        if self.state == State.HALF_OPEN:
            self.trial_in_flight = False
            self.opened_at = now
            self._transition(State.OPEN, f"trial request failed: {reason}")
            return
        self._failures.append(now)
        self._prune(now)
        if self.state == State.CLOSED and len(self._failures) >= self.failure_threshold:
            self.opened_at = now
            self._failures.clear()
            self._transition(State.OPEN, f"{self.failure_threshold} failures in {self.window_s:g}s; last: {reason}")

    def release_trial(self) -> None:
        """The trial ended without a verdict (e.g. a non-retryable error or the client left)."""
        if self.state == State.HALF_OPEN:
            self.trial_in_flight = False

    def reset(self, reason: str = "manual reset") -> None:
        self._failures.clear()
        self.trial_in_flight = False
        if self.state != State.CLOSED:
            self._transition(State.CLOSED, reason)

    def _transition(self, new: State, reason: str) -> None:
        old, self.state = self.state, new
        if self.on_change and old != new:
            self.on_change(self.target, old, new, reason)

    def snapshot(self) -> dict:
        return {
            "state": self.state.value,
            "failures_in_window": self.failures_in_window(),
            "failure_threshold": self.failure_threshold,
            "retry_in_s": round(self.retry_in_s(), 1),
        }
