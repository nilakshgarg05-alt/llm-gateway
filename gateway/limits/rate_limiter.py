"""Distributed token-bucket rate limiting on Redis (atomic Lua scripts)."""
from collections.abc import Callable
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path

LUA_DIR = Path(__file__).parent / "lua"


def _lua(name: str) -> str:
    return (LUA_DIR / name).read_text(encoding="utf-8")


@dataclass
class Bucket:
    name: str          # e.g. "team_requests_per_min" (reported back on 429)
    key: str           # Redis key
    per_min: float     # capacity; refills fully over one minute
    cost: float        # tokens this request takes
    floor: float = 0   # tokens that must remain afterwards (priority reserve)

    @property
    def refill_per_ms(self) -> float:
        return self.per_min / 60_000


@dataclass
class RateDecision:
    allowed: bool
    retry_after_s: int = 0
    denied_by: str | None = None
    remaining: dict[str, int] = field(default_factory=dict)


class RateLimiter:
    def __init__(self, redis, clock_ms: Callable[[], int] | None = None):
        """`clock_ms` is for tests. In production it is None and the Redis server clock is used,
        so every gateway replica agrees on time."""
        self.redis = redis
        self.clock_ms = clock_ms
        self._acquire = redis.register_script(_lua("token_bucket.lua"))
        self._adjust = redis.register_script(_lua("bucket_adjust.lua"))

    def _now(self) -> int:
        return int(self.clock_ms()) if self.clock_ms else 0

    async def acquire(self, buckets: list[Bucket]) -> RateDecision:
        if not buckets:
            return RateDecision(allowed=True)
        args: list = [self._now()]
        for b in buckets:
            args += [b.per_min, b.refill_per_ms, b.cost, b.floor]
        allowed, denied_idx, retry_ms, *levels = await self._acquire(keys=[b.key for b in buckets], args=args)

        remaining = {b.name: int(level) for b, level in zip(buckets, levels)}
        if allowed:
            return RateDecision(allowed=True, remaining=remaining)
        return RateDecision(
            allowed=False,
            retry_after_s=max(1, ceil(int(retry_ms) / 1000)),
            denied_by=buckets[int(denied_idx) - 1].name,
            remaining=remaining,
        )

    async def adjust(self, bucket: Bucket, amount: float) -> int:
        """Give tokens back (positive) or take extra (negative)."""
        return int(await self._adjust(keys=[bucket.key],
                                      args=[self._now(), bucket.per_min, bucket.refill_per_ms, amount]))

    async def peek(self, bucket: Bucket) -> int:
        """Current level without consuming anything (for the admin API)."""
        tokens, ts, old_cap = await self.redis.hmget(bucket.key, "tokens", "ts", "cap")
        if tokens is None:
            return int(bucket.per_min)
        tokens = float(tokens)
        if old_cap is not None and bucket.per_min > float(old_cap):
            tokens += bucket.per_min - float(old_cap)
        if self.clock_ms:
            now = self._now()
        else:
            sec, usec = await self.redis.time()
            now = int(sec) * 1000 + int(usec) // 1000
        level = tokens + max(0, now - float(ts)) * bucket.refill_per_ms
        return int(min(bucket.per_min, level))
