"""Rolling-window health stats for one provider/model target.

Fed passively by real traffic and, optionally, by active probes.
Status: down (circuit open) / degraded (circuit testing, high error rate or slow P99)
        / healthy / unknown (no data yet).
"""
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class Sample:
    ts: float
    ok: bool
    latency_ms: float | None
    source: str  # "traffic" | "probe"


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct / 100 * len(ordered)) - 1))
    return ordered[idx]


class HealthTracker:
    def __init__(self, target: str, window_s: float = 60, degraded_error_rate: float = 0.2,
                 degraded_p99_ms: float = 20_000, min_samples: int = 5,
                 clock: Callable[[], float] = time.monotonic):
        self.target = target
        self.window_s = window_s
        self.degraded_error_rate = degraded_error_rate
        self.degraded_p99_ms = degraded_p99_ms
        self.min_samples = min_samples
        self.clock = clock
        self._samples: deque[Sample] = deque()
        self.last_error: str | None = None
        self.last_probe: dict | None = None

    def record(self, ok: bool, latency_ms: float | None, source: str = "traffic", error: str | None = None) -> None:
        now = self.clock()
        self._samples.append(Sample(now, ok, latency_ms, source))
        self._prune(now)
        if not ok and error:
            self.last_error = error
        if source == "probe":
            self.last_probe = {"ok": ok, "latency_ms": latency_ms, "error": error}

    def _prune(self, now: float) -> None:
        while self._samples and self._samples[0].ts <= now - self.window_s:
            self._samples.popleft()

    def stats(self) -> dict:
        self._prune(self.clock())
        n = len(self._samples)
        errors = sum(not s.ok for s in self._samples)
        latencies = [s.latency_ms for s in self._samples if s.ok and s.latency_ms is not None]
        return {
            "samples": n,
            "error_rate": round(errors / n, 3) if n else None,
            "p50_ms": percentile(latencies, 50),
            "p99_ms": percentile(latencies, 99),
        }

    def status(self, circuit_state: str) -> str:
        if circuit_state == "open":
            return "down"
        if circuit_state == "half_open":
            return "degraded"
        s = self.stats()
        if s["samples"] == 0:
            return "unknown"
        if s["samples"] >= self.min_samples and s["error_rate"] >= self.degraded_error_rate:
            return "degraded"
        if s["p99_ms"] is not None and s["p99_ms"] >= self.degraded_p99_ms:
            return "degraded"
        return "healthy"
