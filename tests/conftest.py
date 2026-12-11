import json

import fakeredis
import httpx
import pytest

from gateway.auth import hash_key
from gateway.main import create_app
from gateway.providers.mock import MockProvider

SEARCH_KEY = "test-search-key"
BATCH_KEY = "test-batch-key"


def make_config() -> dict:
    return {
        "teams": {
            "search-team": {
                "api_key_hash": hash_key(SEARCH_KEY),
                "allowed_models": ["tier-fast", "tier-smart", "tier-dead"],
                "enrichment": {"system_prompt": "Be concise.", "blocked_terms": ["password"]},
            },
            "batch-jobs": {"api_key_hash": hash_key(BATCH_KEY), "allowed_models": ["tier-fast"]},
        },
        "fallback_chains": {
            "tier-fast": ["mock/fast"],
            "tier-smart": ["openai/gpt-4o", "mock/smart"],  # openai not registered -> mock
            "tier-dead": ["openai/gpt-4o"],                 # nothing registered -> 503
        },
    }


@pytest.fixture
def mock_provider():
    return MockProvider(latency_ms=0)


@pytest.fixture
def client(mock_provider):
    app = create_app(redis_client=fakeredis.FakeAsyncRedis(), gateway_config=make_config(),
                     providers={"mock": mock_provider})
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def auth(key: str = SEARCH_KEY) -> dict:
    return {"Authorization": f"Bearer {key}"}


def parse_sse(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
