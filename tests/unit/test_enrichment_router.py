import pytest

from gateway.enrichment import enrich
from gateway.errors import GatewayError
from gateway.providers.mock import MockProvider
from gateway.resilience.router import parse_target, resolve
from gateway.schemas import ChatRequest


def req(text="hi"):
    return ChatRequest(model="tier-fast", messages=[{"role": "user", "content": text}])


def test_enrich_prepends_system_prompt():
    out = enrich(req(), {"enrichment": {"system_prompt": "Be nice."}})
    assert [m.role for m in out.messages] == ["system", "user"]
    assert out.messages[0].content == "Be nice."


def test_enrich_without_policy_is_noop():
    r = req()
    assert enrich(r, {}).messages == r.messages


def test_enrich_blocks_terms_case_insensitively():
    with pytest.raises(GatewayError) as e:
        enrich(req("my Aadhaar number"), {"enrichment": {"blocked_terms": ["aadhaar"]}})
    assert e.value.status_code == 400


def test_parse_target_keeps_colons_in_model():
    assert parse_target("ollama/llama3.2:1b") == ("ollama", "llama3.2:1b")


def test_parse_target_rejects_bad_value():
    with pytest.raises(ValueError):
        parse_target("no-slash")


def test_resolve_picks_first_registered_provider():
    providers = {"mock": MockProvider()}
    p, model = resolve("t", {"t": ["openai/gpt-4o", "mock/m1", "mock/m2"]}, providers)
    assert p.name == "mock" and model == "m1"


def test_resolve_unknown_tier_is_400():
    with pytest.raises(GatewayError) as e:
        resolve("nope", {}, {})
    assert e.value.status_code == 400
