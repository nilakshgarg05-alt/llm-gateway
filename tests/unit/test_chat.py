from tests.conftest import BATCH_KEY, auth, parse_sse

CHAT = "/v1/chat"


def body(model="tier-fast", text="hello gateway", **kw):
    return {"model": model, "messages": [{"role": "user", "content": text}], **kw}


# ---------------------------------------------------------------- auth / policy

async def test_missing_key_is_401(client):
    r = await client.post(CHAT, json=body())
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"
    assert r.headers["www-authenticate"] == "Bearer"


async def test_invalid_key_is_401(client):
    r = await client.post(CHAT, json=body(), headers=auth("wrong-key"))
    assert r.status_code == 401


async def test_model_not_allowed_is_403(client):
    r = await client.post(CHAT, json=body("tier-smart"), headers=auth(BATCH_KEY))
    assert r.status_code == 403
    assert r.json()["error"]["type"] == "model_not_allowed"


async def test_blocked_term_is_400(client):
    r = await client.post(CHAT, json=body(text="my PASSWORD is 1234"), headers=auth())
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "policy_violation"


async def test_no_provider_available_is_503(client):
    r = await client.post(CHAT, json=body("tier-dead"), headers=auth())
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "no_provider_available"


async def test_empty_messages_is_422(client):
    r = await client.post(CHAT, json={"model": "tier-fast", "messages": []}, headers=auth())
    assert r.status_code == 422


# ---------------------------------------------------------------- non-streaming

async def test_chat_returns_unified_response(client):
    r = await client.post(CHAT, json=body(), headers=auth())
    assert r.status_code == 200
    d = r.json()
    assert d["provider"] == "mock"
    assert d["model_requested"] == "tier-fast"
    assert d["model_served"] == "fast"
    assert "hello gateway" in d["content"]
    assert d["usage"]["input_tokens"] > 0 and d["usage"]["output_tokens"] > 0
    assert r.headers["x-gateway-provider"] == "mock"
    assert r.headers["x-request-id"] == d["id"]


async def test_chain_skips_unregistered_provider(client):
    r = await client.post(CHAT, json=body("tier-smart"), headers=auth())
    assert r.status_code == 200
    assert r.json()["model_served"] == "smart"


async def test_provider_failure_returns_503(client, mock_provider):
    mock_provider.fail_rate = 1.0
    r = await client.post(CHAT, json=body(), headers=auth())
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["type"] == "provider_error" and err["provider"] == "mock" and err["retryable"] is True


# ---------------------------------------------------------------- streaming

async def test_streaming_passthrough(client):
    plain = (await client.post(CHAT, json=body(), headers=auth())).json()

    r = await client.post(CHAT, json=body(stream=True), headers=auth())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")

    events = parse_sse(r.text)
    deltas = [e["content"] for e in events if e["type"] == "delta"]
    assert len(deltas) > 1, "should arrive in several chunks"
    assert "".join(deltas) == plain["content"]

    done = events[-1]
    assert done["type"] == "done"
    assert done["usage"] == plain["usage"]
    assert done["finish_reason"] == "stop"


async def test_streaming_failure_before_first_token_is_http_error(client, mock_provider):
    mock_provider.fail_rate = 1.0
    r = await client.post(CHAT, json=body(stream=True), headers=auth())
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "provider_error"
