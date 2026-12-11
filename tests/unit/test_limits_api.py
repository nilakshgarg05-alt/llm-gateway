"""End-to-end Phase 2 behaviour through the HTTP API."""
from tests.conftest import (ADMIN_KEY, BATCH_KEY, admin, auth, chat_body, client_for, make_config,
                            parse_sse)

CHAT = "/v1/chat"


# ---------------------------------------------------------------- rate limits

async def test_requests_per_minute_limit(client, clock):
    remaining = []
    for _ in range(5):
        r = await client.post(CHAT, json=chat_body(), headers=auth())
        assert r.status_code == 200
        remaining.append(int(r.headers["x-ratelimit-remaining-requests"]))
    assert remaining == [4, 3, 2, 1, 0]

    r = await client.post(CHAT, json=chat_body(), headers=auth())
    assert r.status_code == 429
    assert r.headers["retry-after"] == "12"
    assert r.json()["error"]["limit"] == "team_requests_per_min"

    clock.advance(12)
    assert (await client.post(CHAT, json=chat_body(), headers=auth())).status_code == 200


async def test_limits_are_per_team(client):
    for _ in range(5):
        await client.post(CHAT, json=chat_body(), headers=auth())
    assert (await client.post(CHAT, json=chat_body(), headers=auth())).status_code == 429
    assert (await client.post(CHAT, json=chat_body(), headers=auth(BATCH_KEY))).status_code == 200


async def test_request_bigger_than_token_limit_is_400(client):
    r = await client.post(CHAT, json=chat_body(max_tokens=100_001), headers=auth())
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "request_too_large"


async def test_unused_tokens_are_given_back(app, client):
    r = await client.post(CHAT, json=chat_body(max_tokens=50_000), headers=auth())
    assert int(r.headers["x-ratelimit-remaining-tokens"]) < 60_000   # reserved ~50k up front
    usage = r.json()["usage"]
    level = await app.state.limiter.peek(app.state.enforcer.buckets("search-team", _limits(app), 0)[1])
    assert level == 100_000 - usage["input_tokens"] - usage["output_tokens"]


def _limits(app):
    from gateway.limits.policy import merge
    return merge(app.state.gateway_config["teams"]["search-team"], {})


async def test_low_priority_is_held_back_first(app_factory):
    cfg = make_config(global_limits={"requests_per_min": 10, "priority_reserve": {"low": 0.5}})
    c = client_for(app_factory(cfg))
    codes = [(await c.post(CHAT, json=chat_body(), headers=auth(BATCH_KEY))).status_code for _ in range(7)]
    assert codes == [200] * 5 + [429] * 2                  # low priority must leave half free
    r = await c.post(CHAT, json=chat_body(), headers=auth(BATCH_KEY))
    assert r.json()["error"]["limit"] == "global_capacity"
    assert (await c.post(CHAT, json=chat_body(), headers=auth())).status_code == 200   # high priority


# ---------------------------------------------------------------- budgets

async def test_spend_is_tracked_and_reported(app, client):
    r = await client.post(CHAT, json=chat_body(max_tokens=100), headers=auth())
    u = r.json()["usage"]
    expected = (u["input_tokens"] + u["output_tokens"]) * 100 / 1_000_000
    status = await app.state.budgets.status("search-team", {"monthly_usd": 10.0})
    assert status["spent_usd"] == expected
    assert r.headers["x-budget-limit-usd"] == "10.00"


async def test_budget_cap_blocks_with_402(client):
    await client.put("/admin/teams/search-team/limits", json={"daily_usd": 0.01}, headers=admin())
    r = await client.post(CHAT, json=chat_body(max_tokens=200), headers=auth())
    assert r.status_code == 402
    err = r.json()["error"]
    assert err["type"] == "budget_exceeded" and err["limit_usd"] == 0.01


async def test_budget_warning_header(client):
    await client.put("/admin/teams/search-team/limits",
                     json={"daily_usd": 0.05, "warn_at": 0.1}, headers=admin())
    r = await client.post(CHAT, json=chat_body(max_tokens=100), headers=auth())
    assert r.status_code == 200
    assert "daily budget used" in r.headers["x-budget-warning"]


async def test_failed_call_costs_nothing(app, client, mock_provider):
    mock_provider.fail_rate = 1.0
    assert (await client.post(CHAT, json=chat_body(), headers=auth())).status_code == 503
    status = await app.state.budgets.status("search-team", {"monthly_usd": 10.0})
    assert status["spent_usd"] == 0


async def test_streaming_is_billed(app, client):
    r = await client.post(CHAT, json=chat_body(stream=True, max_tokens=100), headers=auth())
    done = parse_sse(r.text)[-1]
    spent = (await app.state.budgets.status("search-team", {"monthly_usd": 10.0}))["spent_usd"]
    assert spent == (done["usage"]["input_tokens"] + done["usage"]["output_tokens"]) * 100 / 1_000_000


# ---------------------------------------------------------------- admin API

async def test_admin_requires_key(client):
    assert (await client.get("/admin/teams")).status_code == 401
    assert (await client.get("/admin/teams", headers={"X-Admin-Key": "nope"})).status_code == 401


async def test_admin_disabled_with_default_key(app_factory):
    c = client_for(app_factory(admin_key="change-me"))
    r = await c.get("/admin/teams", headers={"X-Admin-Key": "change-me"})
    assert r.status_code == 503 and r.json()["error"]["type"] == "admin_disabled"


async def test_limit_change_applies_immediately_and_is_audited(client):
    for _ in range(5):
        await client.post(CHAT, json=chat_body(), headers=auth())
    assert (await client.post(CHAT, json=chat_body(), headers=auth())).status_code == 429

    r = await client.put("/admin/teams/search-team/limits", json={"requests_per_min": 600}, headers=admin("bob"))
    assert r.status_code == 200 and r.json()["effective_limits"]["requests_per_min"] == 600
    assert (await client.post(CHAT, json=chat_body(), headers=auth())).status_code == 200

    entry = (await client.get("/admin/audit", headers=admin())).json()["entries"][0]
    assert entry["actor"] == "bob" and entry["action"] == "set_limits"
    assert entry["before"]["requests_per_min"] == 5 and entry["after"]["requests_per_min"] == 600


async def test_reset_limits(client):
    await client.put("/admin/teams/search-team/limits", json={"priority": "low"}, headers=admin())
    r = await client.delete("/admin/teams/search-team/limits", headers=admin())
    assert r.json()["effective_limits"]["priority"] == "high"


async def test_reset_spend_unblocks_team(client):
    await client.put("/admin/teams/search-team/limits", json={"daily_usd": 0.012}, headers=admin())
    codes = [(await client.post(CHAT, json=chat_body(max_tokens=100), headers=auth())).status_code
             for _ in range(4)]
    assert 402 in codes
    r = await client.delete("/admin/teams/search-team/spend", headers=admin())
    assert r.status_code == 200 and r.json()["previous_spend_usd"]["daily"] > 0
    u = (await client.get("/admin/teams/search-team/usage", headers=admin())).json()
    assert u["budget"]["spent_usd"] == 0
    await client.put("/admin/teams/search-team/limits", json={"requests_per_min": 100}, headers=admin())
    assert (await client.post(CHAT, json=chat_body(max_tokens=100), headers=auth())).status_code == 200
    audit = (await client.get("/admin/audit", headers=admin())).json()["entries"]
    assert any(e["action"] == "reset_spend" for e in audit)
    assert (await client.delete("/admin/teams/ghost/spend", headers=admin())).status_code == 404


async def test_usage_endpoint(client):
    await client.post(CHAT, json=chat_body(max_tokens=100), headers=auth())
    u = (await client.get("/admin/teams/search-team/usage", headers=admin())).json()
    assert u["rate_limits"]["team_requests_per_min"] == {"limit": 5, "available_now": 4}
    assert u["budget"]["period"] == "monthly" and u["budget"]["spent_usd"] > 0


async def test_admin_validation(client):
    assert (await client.get("/admin/teams/ghost/usage", headers=admin())).status_code == 404
    assert (await client.put("/admin/teams/search-team/limits", json={"bogus": 1},
                             headers=admin())).status_code == 422
    assert (await client.put("/admin/teams/search-team/limits", json={"requests_per_min": 0},
                             headers=admin())).status_code == 422
    assert (await client.put("/admin/teams/search-team/limits", json={},
                             headers=admin())).status_code == 400


async def test_admin_key_is_not_a_team_key(client):
    r = await client.post(CHAT, json=chat_body(), headers=auth(ADMIN_KEY))
    assert r.status_code == 401
