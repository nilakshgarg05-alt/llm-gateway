"""Phase 5 integration suite: the guarantees that matter, under real concurrency."""
import asyncio
import json
import uuid

from tests.integration.conftest import body, generous, metric, team_headers

CHAT = "/v1/chat"


async def burst(gw, n: int, team: str, make_body=lambda i: body(f"msg {i}")):
    return await asyncio.gather(*(gw.post(CHAT, json=make_body(i), headers=team_headers(team)) for i in range(n)))


def shed(rs) -> int:
    """A big burst can briefly saturate the gateway, which then sheds load on purpose:
    503 'overloaded', before any quota is used. Anything else with 503 is a real failure."""
    out = [r for r in rs if r.status_code == 503]
    assert all(r.json()["error"]["type"] == "overloaded" for r in out)
    return len(out)


def sse(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


# ------------------------------------------------------------------ rate limiting

async def test_rate_limit_is_exact_under_concurrency(admin, gw):
    await generous(admin, "chat-app", requests_per_min=50)
    usage = (await admin.get("/admin/teams/chat-app/usage")).json()
    available = usage["rate_limits"]["team_requests_per_min"]["available_now"]

    rs = await burst(gw, 120, "chat-app")
    ok = sum(r.status_code == 200 for r in rs)
    limited = [r for r in rs if r.status_code == 429]
    dropped = shed(rs)

    # exactly what was in the bucket (+1 for refill at 50/min while the burst ran)
    assert ok <= available + 1
    assert ok >= min(available, 120 - dropped - len(limited))
    assert ok + len(limited) + dropped == 120
    assert all(int(r.headers["retry-after"]) >= 1 for r in limited)
    assert limited[0].json()["error"]["limit"] == "team_requests_per_min"


async def test_limits_are_isolated_between_teams(admin, gw):
    await generous(admin, "chat-app", requests_per_min=5)
    await generous(admin, "search-team")
    rs = await burst(gw, 20, "chat-app")
    assert sum(r.status_code == 429 for r in rs) >= 14 - shed(rs)
    others = await burst(gw, 20, "search-team")
    assert all(r.status_code == 200 for r in others)     # one noisy team does not hurt another


# ------------------------------------------------------------------ budgets

async def test_budget_cap_blocks_at_the_threshold_without_overshoot(admin, gw):
    await generous(admin, "chat-app", daily_usd=1.0)
    rs = await burst(gw, 150, "chat-app")
    codes = [r.status_code for r in rs]
    shed(rs)
    assert 200 in codes and 402 in codes
    assert set(codes) <= {200, 402, 503}

    spent = (await admin.get("/admin/teams/chat-app/usage")).json()["budget"]["spent_usd"]
    assert spent <= 1.0                                   # never over the cap, even with 150 at once
    billed = sum(float(r.json()["usage"]["input_tokens"]) * 1000 / 1e6
                 + float(r.json()["usage"]["output_tokens"]) * 2000 / 1e6 for r in rs if r.status_code == 200)
    assert abs(spent - billed) < 0.001                    # spend == sum of what was served

    err = next(r for r in rs if r.status_code == 402).json()["error"]
    assert err["type"] == "budget_exceeded" and err["limit_usd"] == 1.0


# ------------------------------------------------------------------ fallback and circuits

async def test_fallback_when_the_primary_fails(admin, gw):
    await generous(admin, "search-team")
    await admin.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"})
    rs = await burst(gw, 30, "search-team")
    assert all(r.status_code == 200 for r in rs)
    assert {r.headers["x-gateway-model"] for r in rs} == {"backup"}
    assert {r.headers["x-gateway-fallback"] for r in rs} == {"true"}
    assert all(r.json()["content"] == f"[mock:backup] You said: msg {i}" for i, r in enumerate(rs))


async def test_circuit_opens_skips_and_closes_again(admin, gw):
    await generous(admin, "search-team")
    await admin.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"})
    for _ in range(3):
        await gw.post(CHAT, json=body(), headers=team_headers("search-team"))
    status = (await admin.get("/admin/providers")).json()["mock/primary"]
    assert status["circuit"]["state"] == "open"
    assert status["status"] == "down"

    # open circuit: the primary is skipped, so requests do not wait on retries
    r = await gw.post(CHAT, json=body(), headers=team_headers("search-team"))
    assert r.headers["x-gateway-attempts"] == "2" and r.elapsed.total_seconds() < 1

    # provider recovers; an operator closes the circuit; traffic returns to the primary
    await admin.put("/admin/providers/mock/simulate", json={"fail_rate": 0.0, "model": "primary"})
    await admin.post("/admin/providers/mock/primary/reset")
    r = await gw.post(CHAT, json=body(), headers=team_headers("search-team"))
    assert r.headers["x-gateway-model"] == "primary"
    history = (await admin.get("/admin/providers/history")).json()["entries"]
    assert any(e.get("target") == "mock/primary" for e in history)


async def test_all_providers_down_gives_a_clear_503(admin, gw):
    await generous(admin, "search-team")
    await admin.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0})
    r = await gw.post(CHAT, json=body(), headers=team_headers("search-team"))
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["type"] == "all_providers_failed"
    assert {a["target"] for a in err["attempts"]} >= {"mock/primary", "mock/backup"}


# ------------------------------------------------------------------ streaming

async def test_concurrent_streams_are_not_corrupted(admin, gw):
    await generous(admin, "search-team")
    texts = [f"stream {i} {uuid.uuid4().hex}" for i in range(40)]
    rs = await burst(gw, 40, "search-team", lambda i: body(texts[i], stream=True))
    for text, r in zip(texts, rs):
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = sse(r.text)
        assert events[-1]["type"] == "done"
        got = "".join(e["content"] for e in events if e["type"] == "delta")
        assert got == f"[mock:primary] You said: {text}"


async def test_stream_falls_back_before_the_first_chunk(admin, gw):
    await generous(admin, "search-team")
    await admin.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"})
    r = await gw.post(CHAT, json=body("hi there", stream=True), headers=team_headers("search-team"))
    events = sse(r.text)
    assert r.headers["x-gateway-model"] == "backup"
    assert "".join(e["content"] for e in events if e["type"] == "delta") == "[mock:backup] You said: hi there"


async def test_mid_stream_failure_is_reported_in_band(admin, gw):
    await generous(admin, "search-team")
    await admin.put("/admin/providers/mock/simulate", json={"stream_fail_after": 2})
    r = await gw.post(CHAT, json=body("one two three four", stream=True), headers=team_headers("search-team"))
    events = sse(r.text)
    assert [e["type"] for e in events] == ["delta", "delta", "error"]


# ------------------------------------------------------------------ observability

async def test_metrics_count_every_request(admin, gw):
    await generous(admin, "batch-jobs", requests_per_min=10)
    before = (await gw.get("/metrics")).text
    rs = await burst(gw, 25, "batch-jobs")
    after = (await gw.get("/metrics")).text
    ok = sum(r.status_code == 200 for r in rs)
    limited = sum(r.status_code == 429 for r in rs)
    dropped = shed(rs)
    assert ok + limited + dropped == 25

    def delta(**labels):
        return metric(after, "gateway_requests_total", team="batch-jobs", **labels) - \
            metric(before, "gateway_requests_total", team="batch-jobs", **labels)
    assert delta(status="ok") == ok
    assert delta(status="rate_limit_exceeded") == limited
    assert delta(status="overloaded") == dropped


async def test_responses_carry_tracing_and_accounting_headers(admin, gw):
    await generous(admin, "search-team")
    r = await gw.post(CHAT, json=body(), headers={
        **team_headers("search-team"), "traceparent": "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01"})
    assert r.status_code == 200
    assert r.headers["x-request-id"].startswith("gw-")
    assert float(r.headers["x-gateway-overhead-ms"]) > 0
    assert "x-ratelimit-remaining-requests" in r.headers and "x-budget-limit-usd" in r.headers
