import pytest

from gateway.enrichment import enrich
from gateway.errors import GatewayError
from gateway.providers.mock import MockProvider
from gateway.resilience.router import Router, parse_target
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
    assert parse_target("ollama/llama3.1:8b") == ("ollama", "llama3.1:8b")


def test_parse_target_rejects_bad_value():
    with pytest.raises(ValueError):
        parse_target("no-slash")


def test_candidates_skip_unregistered_providers():
    r = Router({"t": ["openai/gpt-4o", "mock/m1", "mock/m2"]}, {"mock": MockProvider()})
    assert [c.target for c in r.candidates("t")] == ["mock/m1", "mock/m2"]


def test_unknown_tier_is_400():
    with pytest.raises(GatewayError) as e:
        Router({}, {}).candidates("nope")
    assert e.value.status_code == 400


def test_no_registered_provider_is_503():
    with pytest.raises(GatewayError) as e:
        Router({"t": ["openai/gpt-4o"]}, {}).candidates("t")
    assert e.value.status_code == 503
