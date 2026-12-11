"""Integration tests run against a live gateway (real Redis, real HTTP), not in-process fakes.

    docker compose --profile full up -d --build
    python scripts/setup_demo.py
    pytest tests/integration -v                  # GATEWAY_URL=http://localhost:8000 by default

They are skipped when no gateway answers. Each test restores limits, spend, the mock's
simulation settings and the circuits it touched.
"""
import os

import httpx
import pytest

from scripts.setup_demo import ENV, env_name, parse_env, read_text

URL = os.environ.get("GATEWAY_URL", "http://localhost:8000")
TEAMS = ["search-team", "batch-jobs", "chat-app"]


def _env() -> dict:
    try:
        return parse_env(read_text(ENV)[0])
    except FileNotFoundError:
        return {}


ENVV = _env()


def _gateway_up() -> bool:
    try:
        return httpx.get(f"{URL}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def pytest_collection_modifyitems(config, items):
    if _gateway_up() and "ADMIN_API_KEY" in ENVV:
        return
    skip = pytest.mark.skip(reason=f"no live gateway at {URL} (or no .env keys): see tests/integration/conftest.py")
    for item in items:
        if "integration" in str(item.fspath):
            item.add_marker(skip)


def key(team: str) -> str:
    return ENVV[env_name(team)]


def team_headers(team: str) -> dict:
    return {"Authorization": f"Bearer {key(team)}"}


def body(text: str = "hello", model: str = "tier-mock", **kw) -> dict:
    return {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": text}], **kw}


async def _restore(admin: httpx.AsyncClient) -> None:
    for team in TEAMS:
        await admin.delete(f"/admin/teams/{team}/limits")
        await admin.delete(f"/admin/teams/{team}/spend")
    await admin.put("/admin/providers/mock/simulate",
                    json={"fail_rate": 0, "latency_ms": 50, "stream_fail_after": -1})
    for target in (await admin.get("/admin/providers")).json():
        await admin.post(f"/admin/providers/{target}/reset")


@pytest.fixture
async def admin():
    async with httpx.AsyncClient(base_url=URL, timeout=30, headers={
            "X-Admin-Key": ENVV.get("ADMIN_API_KEY", ""), "X-Admin-User": "integration-tests"}) as c:
        await _restore(c)
        yield c
        await _restore(c)


@pytest.fixture
async def gw():
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=500)
    async with httpx.AsyncClient(base_url=URL, timeout=60, limits=limits) as c:
        yield c


async def generous(admin: httpx.AsyncClient, team: str, **overrides) -> None:
    """Lift a team's limits so only the one under test can bite."""
    limits = {"requests_per_min": 1_000_000, "tokens_per_min": 100_000_000, **overrides}
    if "daily_usd" not in limits and "monthly_usd" not in limits:
        limits["daily_usd"] = 100_000
    (await admin.put(f"/admin/teams/{team}/limits", json=limits)).raise_for_status()


def metric(text: str, name: str, **labels) -> float:
    from prometheus_client.parser import text_string_to_metric_families
    return sum(s.value for fam in text_string_to_metric_families(text) for s in fam.samples
               if s.name == name and all(s.labels.get(k) == v for k, v in labels.items()))
