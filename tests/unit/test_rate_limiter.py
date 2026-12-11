import asyncio

from gateway.limits.rate_limiter import Bucket, RateLimiter
from tests.conftest import FakeClock, new_redis


def limiter():
    clock = FakeClock()
    return RateLimiter(new_redis(), clock_ms=clock), clock


def rpm(n, key="gw:rl:t:rpm", floor=0, name="rpm"):
    return Bucket(name, key, per_min=n, cost=1, floor=floor)


async def test_allows_up_to_capacity_then_denies_with_retry_after():
    rl, _ = limiter()
    b = rpm(5)
    for _ in range(5):
        assert (await rl.acquire([b])).allowed
    d = await rl.acquire([b])
    assert not d.allowed and d.denied_by == "rpm"
    assert d.retry_after_s == 12  # 5/min refills one token every 12 s


async def test_refills_over_time():
    rl, clock = limiter()
    b = rpm(5)
    for _ in range(5):
        await rl.acquire([b])
    clock.advance(11.9)
    assert not (await rl.acquire([b])).allowed
    clock.advance(0.2)
    assert (await rl.acquire([b])).allowed


async def test_never_exceeds_capacity_after_idle():
    rl, clock = limiter()
    b = rpm(5)
    clock.advance(3600)
    results = [(await rl.acquire([b])).allowed for _ in range(7)]
    assert results.count(True) == 5


async def test_denied_request_takes_nothing_from_other_buckets():
    rl, _ = limiter()
    roomy, tight = rpm(100, "k1", name="roomy"), rpm(1, "k2", name="tight")
    assert (await rl.acquire([roomy, tight])).allowed
    d = await rl.acquire([roomy, tight])
    assert not d.allowed and d.denied_by == "tight"
    assert await rl.peek(roomy) == 99  # only the first, successful request counted


async def test_token_cost_and_refund():
    rl, _ = limiter()
    tpm = Bucket("tpm", "gw:rl:t:tpm", per_min=1000, cost=800)
    assert (await rl.acquire([tpm])).allowed
    assert not (await rl.acquire([tpm])).allowed  # only 200 left
    await rl.adjust(tpm, 700)                      # response used 100 of the 800 reserved
    assert await rl.peek(tpm) == 900


async def test_priority_floor_keeps_capacity_for_high_priority():
    rl, _ = limiter()
    low = rpm(10, "gw:rl:global", floor=3, name="global")
    high = rpm(10, "gw:rl:global", floor=0, name="global")
    low_ok = [(await rl.acquire([low])).allowed for _ in range(10)].count(True)
    assert low_ok == 7                              # low priority must leave 3
    assert (await rl.acquire([high])).allowed       # high priority still gets through


async def test_raising_the_limit_gives_extra_room_at_once():
    rl, _ = limiter()
    for _ in range(5):
        await rl.acquire([rpm(5)])
    assert not (await rl.acquire([rpm(5)])).allowed
    results = [(await rl.acquire([rpm(8)])).allowed for _ in range(4)]
    assert results == [True, True, True, False]          # 3 extra, available immediately


async def test_lowering_the_limit_caps_the_bucket():
    rl, _ = limiter()
    await rl.acquire([rpm(10)])                          # 9 left
    results = [(await rl.acquire([rpm(3)])).allowed for _ in range(4)]
    assert results == [True, True, True, False]


async def test_atomic_under_concurrency():
    rl, _ = limiter()
    b = rpm(20)
    results = await asyncio.gather(*(rl.acquire([b]) for _ in range(50)))
    assert sum(r.allowed for r in results) == 20


async def test_uses_redis_server_clock_when_no_clock_given():
    rl = RateLimiter(new_redis())
    b = rpm(2)
    assert (await rl.acquire([b])).allowed
    assert (await rl.acquire([b])).allowed
    assert not (await rl.acquire([b])).allowed
    assert await rl.peek(b) == 0
