import fakeredis
import httpx
import pytest

from gateway.config import load_gateway_config
from gateway.main import create_app


class BrokenRedis:
    async def ping(self):
        raise ConnectionError("redis unreachable")


async def get(app, path):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def test_health_ok_when_redis_up():
    app = create_app(redis_client=fakeredis.FakeAsyncRedis())
    r = await get(app, "/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["redis"] == "up"
    assert body["teams_loaded"] == 2


async def test_health_degraded_when_redis_down():
    app = create_app(redis_client=BrokenRedis())
    r = await get(app, "/health")
    assert r.status_code == 503
    assert r.json()["redis"] == "down"


async def test_metrics_endpoint():
    app = create_app(redis_client=fakeredis.FakeAsyncRedis())
    r = await get(app, "/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")


def test_config_missing_section_raises(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("teams: {}\n")
    with pytest.raises(ValueError, match="fallback_chains"):
        load_gateway_config(bad)
