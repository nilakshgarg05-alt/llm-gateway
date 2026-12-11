"""Phase 3 behaviour through the HTTP API, using the mock provider."""
from tests.conftest import admin, auth, chat_body, parse_sse

CHAT = "/v1/chat"


def pair(**kw):
    return chat_body("tier-pair", **kw)


async def test_fallback_to_backup_model(client, mock_provider):
    mock_provider.model_fail_rates["primary"] = 1.0
    r = await client.post(CHAT, json=pair(), headers=auth())
    assert r.status_code == 200
    assert r.json()["model_served"] == "backup"
    assert r.headers["x-gateway-fallback"] == "true"
    assert r.headers["x-gateway-attempts"] == "4"          # 3 on primary + 1 on backup


async def test_no_fallback_header_on_primary(client):
    r = await client.post(CHAT, json=pair(), headers=auth())
    assert r.headers["x-gateway-fallback"] == "false" and r.headers["x-gateway-attempts"] == "1"


async def test_fallback_is_billed_at_the_serving_model(app, client, mock_provider):
    mock_provider.model_fail_rates["primary"] = 1.0
    u = (await client.post(CHAT, json=pair(max_tokens=100), headers=auth())).json()["usage"]
    spent = (await app.state.budgets.status("search-team", {"monthly_usd": 10.0}))["spent_usd"]
    assert spent == (u["input_tokens"] + u["output_tokens"]) * 100 / 1_000_000


async def test_streaming_fallback(client, mock_provider):
    mock_provider.model_fail_rates["primary"] = 1.0
    r = await client.post(CHAT, json=pair(stream=True), headers=auth())
    assert r.status_code == 200 and r.headers["x-gateway-model"] == "backup"
    events = parse_sse(r.text)
    assert events[-1]["type"] == "done" and events[-1]["model_served"] == "backup"


async def test_mid_stream_failure_is_reported_in_band(app, client, mock_provider):
    mock_provider.stream_fail_after = 2
    r = await client.post(CHAT, json=pair(stream=True), headers=auth())
    assert r.status_code == 200
    events = parse_sse(r.text)
    assert [e["type"] for e in events] == ["delta", "delta", "error"]
    assert app.state.router.status()["mock/primary"]["last_error"] == "simulated mid-stream disconnect"
    spent = (await app.state.budgets.status("search-team", {"monthly_usd": 10.0}))["spent_usd"]
    assert spent > 0                                      # partial output is still billed


async def test_circuit_opens_then_traffic_skips_primary(app_factory, mock_provider):
    from tests.conftest import client_for, make_config
    cfg = make_config(circuit_breaker={"failure_threshold": 3, "window_seconds": 30, "cooldown_seconds": 60})
    app = app_factory(cfg)
    c = client_for(app)
    await c.put("/admin/teams/search-team/limits", json={"requests_per_min": 1000}, headers=admin())
    mock_provider.model_fail_rates["primary"] = 1.0

    await c.post(CHAT, json=pair(), headers=auth())        # 3 failures -> circuit opens
    calls = mock_provider.calls
    r = await c.post(CHAT, json=pair(), headers=auth())
    assert r.json()["model_served"] == "backup"
    assert mock_provider.calls == calls + 1                # only the backup was called

    st = (await c.get("/admin/providers", headers=admin())).json()
    assert st["mock/primary"]["status"] == "down"
    assert st["mock/primary"]["circuit"]["state"] == "open"

    hist = (await c.get("/admin/providers/history", headers=admin())).json()["entries"]
    assert any(h["kind"] == "circuit" and h["to"] == "open" for h in hist)

    r = await c.post("/admin/providers/mock/primary/reset", headers=admin("ops"))
    assert r.json()["mock/primary"]["circuit"]["state"] == "closed"
    audit = (await c.get("/admin/audit", headers=admin())).json()["entries"][0]
    assert audit["action"] == "reset_circuit" and audit["provider"] == "mock/primary"


async def test_simulate_endpoint(client, mock_provider):
    r = await client.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"},
                         headers=admin())
    assert r.json()["model_fail_rates"] == {"primary": 1.0}
    assert (await client.post(CHAT, json=pair(), headers=auth())).json()["model_served"] == "backup"

    await client.put("/admin/providers/mock/simulate", json={"fail_rate": 0.0}, headers=admin())
    assert mock_provider.model_fail_rates == {} and mock_provider.fail_rate == 0.0
    assert (await client.post(CHAT, json=pair(), headers=auth())).json()["model_served"] == "primary"


async def test_admin_provider_endpoints_need_auth(client):
    assert (await client.get("/admin/providers")).status_code == 401
    assert (await client.put("/admin/providers/mock/simulate", json={"fail_rate": 1})).status_code == 401
    assert (await client.post("/admin/providers/nope/x/reset", headers=admin())).status_code == 404


async def test_health_lists_provider_status(client):
    await client.post(CHAT, json=pair(), headers=auth())
    h = (await client.get("/health")).json()
    assert h["providers"]["mock/primary"] == "healthy"
