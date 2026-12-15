import json
import os
import random
from datetime import datetime, timezone

import fakeredis
import httpx
import pytest

# Importing gateway.main constructs the default app. Keep pytest isolated
# from any real trace collector configured in the developer's .env.
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""

from gateway.auth import hash_key
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.mock import MockProvider

SEARCH_KEY = "test-search-key"
BATCH_KEY = "test-batch-key"
ADMIN_KEY = "test-admin-key"

# $100 per 1M tokens == 100 micro-dollars per token: easy arithmetic in tests
PRICING = {"models": {"mock/*": {"input": 100.0, "output": 100.0}}}


class FakeClock:
    """Millisecond clock the tests move forward by hand."""

    def __init__(self, ms: int = 1_000_000_000):
        self.ms = ms

    def __call__(self) -> int:
        return self.ms

    def advance(self, seconds: float) -> None:
        self.ms += int(seconds * 1000)


def make_config(**overrides) -> dict:
    cfg = {
        "teams": {
            "search-team": {
                "api_key_hash": hash_key(SEARCH_KEY),
                "allowed_models": ["tier-fast", "tier-smart", "tier-dead", "tier-pair"],
                "enrichment": {"system_prompt": "Be concise.", "blocked_terms": ["password"]},
                "rate_limit": {"requests_per_min": 5, "tokens_per_min": 100_000},
                "budget": {"monthly_usd": 10.0, "warn_at": 0.8},
                "priority": "high",
            },
            "batch-jobs": {
                "api_key_hash": hash_key(BATCH_KEY),
                "allowed_models": ["tier-fast"],
                "rate_limit": {"requests_per_min": 100},
                "priority": "low",
            },
        },
        "fallback_chains": {
            "tier-fast": ["mock/fast"],
            "tier-smart": ["openai/gpt-4o", "mock/smart"],  # openai not registered -> mock
            "tier-dead": ["openai/gpt-4o"],                 # nothing registered -> 503
            "tier-pair": ["mock/primary", "mock/backup"],   # fallback demo
        },
    }
    cfg.update(overrides)
    return cfg


def new_redis():
    return fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())


@pytest.fixture
def clock():
    return FakeClock()


class MonoClock:
    """Monotonic seconds clock for circuit breakers and health windows."""

    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class SleepLog(list):
    """Records backoff sleeps and moves the monotonic clock instead of waiting."""

    def __init__(self, mono: MonoClock):
        super().__init__()
        self.mono = mono

    async def fn(self, seconds: float) -> None:
        self.append(seconds)
        self.mono.t += seconds


@pytest.fixture
def mono():
    return MonoClock()


@pytest.fixture
def sleeps(mono):
    return SleepLog(mono)


@pytest.fixture
def mock_provider():
    return MockProvider(latency_ms=0)


@pytest.fixture
def spans():
    """In-memory span exporter: every finished span of the test app lands here."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    return InMemorySpanExporter()


@pytest.fixture
def app_factory(clock, mono, sleeps, mock_provider, spans):
    def factory(config=None, admin_key=ADMIN_KEY):
        return create_app(
            redis_client=new_redis(),
            gateway_config=config or make_config(),
            providers={"mock": mock_provider},
            settings=Settings(_env_file=None, admin_api_key=admin_key),
            pricing=PRICING,
            clock_ms=clock,
            now=lambda: datetime(2026, 12, 11, tzinfo=timezone.utc),
            router_opts={"clock": mono, "sleep": sleeps.fn, "rng": random.Random(0)},
            span_exporter=spans,
        )
    return factory


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def app(app_factory):
    return app_factory()


@pytest.fixture
def client(app):
    return client_for(app)


def auth(key: str = SEARCH_KEY) -> dict:
    return {"Authorization": f"Bearer {key}"}


def admin(user: str = "alice") -> dict:
    return {"X-Admin-Key": ADMIN_KEY, "X-Admin-User": user}


def chat_body(model="tier-fast", text="hello gateway", **kw) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": text}], **kw}


def parse_sse(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
