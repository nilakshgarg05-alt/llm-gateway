"""Adaptive load shedding.

The gateway runs on one asyncio event loop. LLM calls are mostly waiting on the network,
which costs nothing, so a fixed cap on requests in flight would wrongly throttle slow but
healthy traffic. What actually hurts is CPU saturation: then every request (and every Redis
reply) waits for its turn on the loop, latency climbs for everyone, and timeouts follow.

Event-loop lag measures exactly that. A task asks to wake up every `interval_s`; how late it
wakes up is the lag. When it stays above the threshold, new requests are rejected at once with
503 + Retry-After, so the requests already admitted finish quickly instead of all timing out.
"""
import asyncio

from gateway.observability import metrics as m


class LoopLagMonitor:
    def __init__(self, threshold_ms: float, interval_s: float = 0.05, alpha: float = 0.5):
        self.threshold_s = threshold_ms / 1000
        self.alpha = alpha
        self.interval_s = interval_s
        self.lag_s = 0.0

    def overloaded(self) -> bool:
        return self.threshold_s > 0 and self.lag_s > self.threshold_s

    def observe(self, lag_s: float) -> None:
        # moving average: one slow tick (GC pause, a burst) is not an overload; a few in a row are
        self.lag_s = self.lag_s * (1 - self.alpha) + lag_s * self.alpha
        m.EVENT_LOOP_LAG.set(self.lag_s)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            start = loop.time()
            await asyncio.sleep(self.interval_s)
            self.observe(max(0.0, loop.time() - start - self.interval_s))
