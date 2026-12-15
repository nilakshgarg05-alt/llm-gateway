from gateway.config import Settings
from gateway.main import create_app
from tests.conftest import admin, auth, chat_body, client_for, make_config, new_redis


def test_hosted_provider_and_redis_defaults(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("KV_URL", "rediss://example.test:6379")
    settings = Settings(_env_file=None)
    assert settings.redis_url == "rediss://example.test:6379"
    assert settings.ollama_base_url == ""

    monkeypatch.setenv("REDIS_URL", "rediss://priority.test:6379")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://ollama.example.test")
    settings = Settings(_env_file=None)
    assert settings.redis_url == "rediss://priority.test:6379"
    assert settings.ollama_base_url == "https://ollama.example.test"


async def test_hosted_docs_chat_and_private_metrics(spans):
    settings = Settings(_env_file=None, vercel=True, admin_api_key=admin()["X-Admin-Key"],
                        openai_api_key="", anthropic_api_key="", ollama_base_url="")
    app = create_app(settings=settings, redis_client=new_redis(), gateway_config=make_config(),
                     span_exporter=spans)
    assert set(app.state.providers) == {"mock"}
    async with client_for(app) as client:
        docs = await client.get("/", follow_redirects=True)
        assert docs.status_code == 200 and docs.url.path == "/docs"
        assert (await client.get("/metrics")).status_code == 401
        assert (await client.get("/metrics", headers=admin())).status_code == 200
        reply = await client.post("/v1/chat", headers=auth(), json=chat_body())
        assert reply.status_code == 200 and reply.json()["provider"] == "mock"


def test_browser_chat_documents_bearer_auth_and_a_valid_example(spans):
    settings = Settings(_env_file=None, vercel=True, admin_api_key="")
    schema = create_app(settings=settings, redis_client=new_redis(), span_exporter=spans).openapi()
    assert schema["components"]["securitySchemes"]["TeamKey"]["scheme"] == "bearer"
    assert schema["paths"]["/v1/chat"]["post"]["security"] == [{"TeamKey": []}]
    assert schema["components"]["schemas"]["ChatRequest"]["examples"][0]["model"] == "tier-mock"
    assert "/admin/teams" not in schema["paths"] and "/metrics" not in schema["paths"]
