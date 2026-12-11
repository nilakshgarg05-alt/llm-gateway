"""Phase 4: Prometheus metrics, OpenTelemetry traces, dashboards and alert rules."""
import json
import re
from pathlib import Path

import yaml
from opentelemetry.trace import StatusCode
from prometheus_client import REGISTRY

from gateway.observability.metrics import ALL_METRICS
from tests.conftest import BATCH_KEY, admin, auth, chat_body, client_for, make_config

ROOT = Path(__file__).resolve().parents[2]
CHAT = "/v1/chat"


def sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ================================================================ metrics

async def test_request_token_and_cost_metrics(client):
    labels = dict(team="search-team", tier="tier-fast", provider="mock", model="fast", status="ok")
    before = sample("gateway_requests_total", **labels)
    tokens_before = sample("gateway_tokens_total", team="search-team", provider="mock", model="fast",
                           direction="output")
    cost_before = sample("gateway_cost_usd_total", team="search-team", provider="mock", model="fast")
    overhead_before = sample("gateway_overhead_seconds_count")

    r = await client.post(CHAT, json=chat_body(), headers=auth())
    u = r.json()["usage"]

    assert sample("gateway_requests_total", **labels) == before + 1
    assert sample("gateway_tokens_total", team="search-team", provider="mock", model="fast",
                  direction="output") == tokens_before + u["output_tokens"]
    cost = (u["input_tokens"] + u["output_tokens"]) * 100 / 1_000_000
    assert abs(sample("gateway_cost_usd_total", team="search-team", provider="mock", model="fast")
               - cost_before - cost) < 1e-9
    assert sample("gateway_overhead_seconds_count") == overhead_before + 1
    assert sample("gateway_inflight_requests") == 0
    assert sample("gateway_budget_limit_usd", team="search-team", period="monthly") == 10.0


async def test_streaming_metrics(client):
    before = sample("gateway_time_to_first_token_seconds_count", provider="mock", model="fast")
    r = await client.post(CHAT, json=chat_body(stream=True), headers=auth())
    assert r.status_code == 200
    assert sample("gateway_time_to_first_token_seconds_count", provider="mock", model="fast") == before + 1
    assert sample("gateway_inflight_requests") == 0


async def test_rejections_are_counted(client):
    rl_before = sample("gateway_rate_limited_total", team="search-team", limit="team_requests_per_min")
    err_before = sample("gateway_errors_total", status="429", type="rate_limit_exceeded")
    for _ in range(6):
        await client.post(CHAT, json=chat_body(), headers=auth())
    assert sample("gateway_rate_limited_total", team="search-team", limit="team_requests_per_min") == rl_before + 1
    assert sample("gateway_errors_total", status="429", type="rate_limit_exceeded") == err_before + 1

    auth_before = sample("gateway_errors_total", status="401", type="authentication_error")
    await client.post(CHAT, json=chat_body())
    assert sample("gateway_errors_total", status="401", type="authentication_error") == auth_before + 1


async def test_resilience_metrics(app_factory, mock_provider):
    cfg = make_config(circuit_breaker={"failure_threshold": 3, "window_seconds": 30, "cooldown_seconds": 60})
    c = client_for(app_factory(cfg))
    mock_provider.model_fail_rates["primary"] = 1.0
    fb_before = sample("gateway_fallbacks_total", tier="tier-pair", served_provider="mock", served_model="backup")
    retries_before = sample("gateway_retries_total", provider="mock", model="primary")
    open_before = sample("gateway_circuit_transitions_total", provider="mock", model="primary", to_state="open")

    r = await c.post(CHAT, json=chat_body("tier-pair"), headers=auth())
    assert r.json()["model_served"] == "backup"

    assert sample("gateway_fallbacks_total", tier="tier-pair", served_provider="mock",
                  served_model="backup") == fb_before + 1
    assert sample("gateway_retries_total", provider="mock", model="primary") == retries_before + 2
    assert sample("gateway_circuit_transitions_total", provider="mock", model="primary",
                  to_state="open") == open_before + 1
    assert sample("gateway_circuit_state", provider="mock", model="primary") == 2
    assert sample("gateway_provider_status", provider="mock", model="primary") == 2      # down
    assert sample("gateway_provider_status", provider="mock", model="backup") == 0       # healthy


async def test_metrics_endpoint_exposes_gateway_metrics(client):
    await client.post(CHAT, json=chat_body(), headers=auth())
    text = (await client.get("/metrics")).text
    for name in ("gateway_requests_total", "gateway_request_duration_seconds_bucket",
                 "gateway_provider_attempts_total", "gateway_circuit_state", "gateway_overhead_seconds_bucket"):
        assert name in text, name
    assert "request_id" not in text   # no high-cardinality labels


# ================================================================ traces

def by_name(spans):
    out = {}
    for s in spans.get_finished_spans():
        out.setdefault(s.name, []).append(s)
    return out


async def test_trace_covers_the_whole_request(client, spans):
    r = await client.post(CHAT, json=chat_body(), headers=auth())
    assert r.status_code == 200
    s = by_name(spans)

    for name in ("gateway.authenticate", "gateway.chat", "gateway.provider_selection",
                 "gateway.rate_limit_check", "gateway.budget_check", "gateway.llm_call",
                 "gateway.response_processing"):
        assert name in s, f"missing span {name}"
    assert len({sp.context.trace_id for sp in spans.get_finished_spans()}) == 1   # one trace

    chat = s["gateway.chat"][0]
    a = chat.attributes
    assert a["gateway.team"] == "search-team" and a["gateway.tier"] == "tier-fast"
    assert a["gen_ai.response.model"] == "fast" and a["gen_ai.system"] == "mock"
    assert a["gen_ai.usage.output_tokens"] == r.json()["usage"]["output_tokens"]
    assert a["gateway.cost_usd"] > 0 and a["gateway.latency_ms"] >= 0

    server = next(sp for sp in spans.get_finished_spans() if sp.name.startswith("POST"))
    assert chat.parent.span_id == server.context.span_id          # under the HTTP server span
    llm = s["gateway.llm_call"][0]
    assert llm.parent.span_id == chat.context.span_id
    assert llm.attributes["gateway.target"] == "mock/fast"


async def test_each_attempt_gets_a_span(client, spans, mock_provider):
    mock_provider.model_fail_rates["primary"] = 1.0
    await client.post(CHAT, json=chat_body("tier-pair"), headers=auth())
    calls = by_name(spans)["gateway.llm_call"]
    assert [c.attributes["gateway.target"] for c in calls] == ["mock/primary"] * 3 + ["mock/backup"]
    assert [c.status.status_code for c in calls[:3]] == [StatusCode.ERROR] * 3
    assert calls[0].attributes["error.type"] == "retryable"
    chat = by_name(spans)["gateway.chat"][0]
    assert chat.attributes["gateway.fallback"] is True and chat.attributes["gateway.attempts"] == 4


async def test_streaming_has_delivery_span(client, spans):
    r = await client.post(CHAT, json=chat_body(stream=True), headers=auth())
    assert r.status_code == 200
    d = by_name(spans)["gateway.response_delivery"][0]
    assert d.attributes["gateway.status"] == "ok" and d.attributes["gen_ai.usage.output_tokens"] > 0
    assert d.parent.span_id == by_name(spans)["gateway.chat"][0].context.span_id


async def test_rejected_request_span_is_marked_error(client, spans):
    await client.post(CHAT, json=chat_body("tier-smart"), headers=auth(BATCH_KEY))
    chat = by_name(spans)["gateway.chat"][0]
    assert chat.status.status_code == StatusCode.ERROR
    assert chat.attributes["gateway.error_type"] == "model_not_allowed"


async def test_continues_callers_trace(client, spans):
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    await client.post(CHAT, json=chat_body(),
                      headers={**auth(), "traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"})
    assert {format(sp.context.trace_id, "032x") for sp in spans.get_finished_spans()} == {trace_id}


async def test_health_and_metrics_are_not_traced(client, spans):
    await client.get("/health")
    await client.get("/metrics")
    assert spans.get_finished_spans() == ()


# ================================================================ dashboards & alerts

def known_series() -> set[str]:
    names = set()
    for metric in ALL_METRICS:
        base = metric._name
        names |= {base, f"{base}_total", f"{base}_bucket", f"{base}_sum", f"{base}_count"}
    return names


def series_in(expr: str) -> set[str]:
    return set(re.findall(r"\bgateway_[a-z_]+\b", expr))


def test_dashboards_only_use_real_metrics():
    known = known_series()
    files = sorted((ROOT / "infra/grafana/dashboards").glob("*.json"))
    assert [f.stem for f in files] == ["business", "operations", "performance"]
    for f in files:
        dash = json.loads(f.read_text(encoding="utf-8"))
        assert dash["panels"], f.name
        for panel in dash["panels"]:
            for t in panel["targets"]:
                unknown = series_in(t["expr"]) - known
                assert not unknown, f"{f.name} / {panel['title']}: unknown metrics {unknown}"


def test_alert_rules_only_use_real_metrics():
    known = known_series()
    rules = yaml.safe_load((ROOT / "infra/alerts.yml").read_text(encoding="utf-8"))["groups"][0]["rules"]
    names = {r["alert"] for r in rules}
    assert {"ProviderHighErrorRate", "CircuitBreakerOpen", "TeamBudgetNearCap", "LatencyP99AboveSLA"} <= names
    for r in rules:
        assert not (series_in(r["expr"]) - known), r["alert"]
        assert {"summary", "description", "action"} <= set(r["annotations"]), r["alert"]


def test_dashboards_are_up_to_date():
    """The committed JSON must match what scripts/build_dashboards.py generates."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("bd", ROOT / "scripts/build_dashboards.py")
    bd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bd)
    for name in ("operations", "business", "performance"):
        committed = json.loads((ROOT / f"infra/grafana/dashboards/{name}.json").read_text(encoding="utf-8"))
        assert committed == getattr(bd, name)(), f"run python scripts/build_dashboards.py ({name})"
