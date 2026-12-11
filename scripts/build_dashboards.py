"""Generate the Grafana dashboards (dashboards as code).

Usage:  python scripts/build_dashboards.py
Writes infra/grafana/dashboards/{operations,business,performance}.json.
Grafana loads them automatically (see infra/grafana/provisioning/dashboards).
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "infra" / "grafana" / "dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}

STATUS_MAP = {"-1": ("unknown", "gray"), "0": ("healthy", "green"), "1": ("degraded", "orange"), "2": ("down", "red")}
CIRCUIT_MAP = {"0": ("closed", "green"), "1": ("half-open", "orange"), "2": ("open", "red")}


def _targets(queries):
    return [{"refId": chr(65 + i), "expr": expr, "legendFormat": legend, "datasource": DS}
            for i, (expr, legend) in enumerate(queries)]


def timeseries(title, queries, unit, pos, description="", stack=False, bars=False):
    custom = {"lineWidth": 2, "fillOpacity": 15, "showPoints": "never"}
    if stack:
        custom["stacking"] = {"mode": "normal"}
    if bars:
        custom["drawStyle"] = "bars"
        custom["fillOpacity"] = 80
    return {"type": "timeseries", "title": title, "description": description, "datasource": DS,
            "gridPos": pos, "targets": _targets(queries),
            "fieldConfig": {"defaults": {"unit": unit, "custom": custom}, "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def stat(title, queries, pos, mapping=None, unit="none", description="", thresholds=None):
    mappings = []
    if mapping:
        mappings = [{"type": "value", "options": {k: {"text": t, "color": c, "index": i}
                                                   for i, (k, (t, c)) in enumerate(mapping.items())}}]
    steps = thresholds or [{"color": "green", "value": None}]
    return {"type": "stat", "title": title, "description": description, "datasource": DS, "gridPos": pos,
            "targets": _targets(queries),
            "fieldConfig": {"defaults": {"unit": unit, "mappings": mappings,
                                         "thresholds": {"mode": "absolute", "steps": steps}},
                            "overrides": []},
            "options": {"colorMode": "background", "graphMode": "none", "textMode": "value_and_name",
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "orientation": "auto"}}


def bargauge(title, queries, pos, unit, thresholds, description=""):
    return {"type": "bargauge", "title": title, "description": description, "datasource": DS, "gridPos": pos,
            "targets": _targets(queries),
            "fieldConfig": {"defaults": {"unit": unit, "min": 0, "max": 1,
                                         "thresholds": {"mode": "absolute", "steps": thresholds}},
                            "overrides": []},
            "options": {"displayMode": "gradient", "orientation": "horizontal",
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}


def pos(x, y, w, h):
    return {"x": x, "y": y, "w": w, "h": h}


def dashboard(uid, title, description, panels):
    for i, p in enumerate(panels, start=1):
        p["id"] = i
    return {"uid": uid, "title": title, "description": description, "tags": ["llm-gateway"],
            "timezone": "browser", "schemaVersion": 39, "version": 1, "editable": True,
            "time": {"from": "now-1h", "to": "now"}, "refresh": "10s", "panels": panels}


TARGET = "{{provider}}/{{model}}"
ATTEMPT_ERRORS = 'outcome=~"retryable_error|non_retryable_error|stream_interrupted"'


def operations():
    return dashboard("llm-gw-ops", "LLM Gateway / Operations",
                     "Provider health, error rates, fallbacks and circuit breakers", [
        stat("Provider health", [("max by (provider, model) (gateway_provider_status)", TARGET)],
             pos(0, 0, 12, 5), STATUS_MAP, description="From real traffic and active probes"),
        stat("Circuit breakers", [("max by (provider, model) (gateway_circuit_state)", TARGET)],
             pos(12, 0, 12, 5), CIRCUIT_MAP, description="Open = traffic is skipping this target"),
        timeseries("Provider error rate",
                   [(f"sum by (provider, model) (rate(gateway_provider_attempts_total{{{ATTEMPT_ERRORS}}}[5m]))"
                     ' / sum by (provider, model) (rate(gateway_provider_attempts_total{outcome!="skipped_circuit_open"}[5m]))',
                     TARGET)], "percentunit", pos(0, 5, 12, 8)),
        timeseries("Fallbacks per second",
                   [("sum by (tier, served_provider, served_model) (rate(gateway_fallbacks_total[5m]))",
                     "{{tier}} -> {{served_provider}}/{{served_model}}")], "reqps", pos(12, 5, 12, 8),
                   description="Requests served by a target other than the first in their chain"),
        timeseries("Circuit breaker state changes",
                   [("sum by (provider, model, to_state) (increase(gateway_circuit_transitions_total[5m]))",
                     TARGET + " -> {{to_state}}")], "short", pos(0, 13, 8, 8), bars=True),
        timeseries("Attempts by outcome",
                   [("sum by (outcome) (rate(gateway_provider_attempts_total[5m]))", "{{outcome}}")],
                   "reqps", pos(8, 13, 8, 8), stack=True),
        timeseries("Gateway errors by type",
                   [("sum by (status, type) (rate(gateway_errors_total[5m]))", "{{status}} {{type}}")],
                   "reqps", pos(16, 13, 8, 8), stack=True),
        timeseries("Requests by status",
                   [("sum by (status) (rate(gateway_requests_total[5m]))", "{{status}}")],
                   "reqps", pos(0, 21, 24, 7), stack=True),
    ])


def business():
    return dashboard("llm-gw-business", "LLM Gateway / Business", "Spend, budgets and usage per team", [
        bargauge("Budget used",
                 [("max by (team, period) (gateway_budget_spent_usd) / max by (team, period) (gateway_budget_limit_usd)",
                   "{{team}} ({{period}})")], pos(0, 0, 12, 7), "percentunit",
                 [{"color": "green", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 1}],
                 description="Warning at 80%, requests blocked with 402 at 100%"),
        stat("Spend this period", [("max by (team, period) (gateway_budget_spent_usd)", "{{team}} ({{period}})")],
             pos(12, 0, 12, 7), unit="currencyUSD",
             thresholds=[{"color": "blue", "value": None}]),
        timeseries("Spend rate by team ($/hour)",
                   [("sum by (team) (rate(gateway_cost_usd_total[5m])) * 3600", "{{team}}")],
                   "currencyUSD", pos(0, 7, 12, 8), stack=True),
        timeseries("Spend rate by model ($/hour)",
                   [("sum by (provider, model) (rate(gateway_cost_usd_total[5m])) * 3600", TARGET)],
                   "currencyUSD", pos(12, 7, 12, 8), stack=True),
        timeseries("Requests by team",
                   [("sum by (team) (rate(gateway_requests_total[5m]))", "{{team}}")], "reqps", pos(0, 15, 8, 8)),
        timeseries("Tokens by team",
                   [("sum by (team, direction) (rate(gateway_tokens_total[5m]))", "{{team}} {{direction}}")],
                   "short", pos(8, 15, 8, 8), description="Tokens per second"),
        timeseries("Rate-limited requests by team",
                   [("sum by (team, limit) (rate(gateway_rate_limited_total[5m]))", "{{team}}: {{limit}}")],
                   "reqps", pos(16, 15, 8, 8)),
    ])


def quantile(q, metric, by="le", selector=""):
    return f"histogram_quantile({q}, sum by ({by}) (rate({metric}_bucket{selector}[5m])))"


def performance():
    return dashboard("llm-gw-perf", "LLM Gateway / Performance", "Latency, time to first token, overhead, throughput", [
        timeseries("Request latency (non-streaming)",
                   [(quantile(q, "gateway_request_duration_seconds", selector='{stream="false"}'), f"p{int(q * 100)}")
                    for q in (0.5, 0.95, 0.99)], "s", pos(0, 0, 12, 8)),
        timeseries("Gateway overhead",
                   [(quantile(q, "gateway_overhead_seconds"), f"p{int(q * 100)}") for q in (0.5, 0.99)],
                   "s", pos(12, 0, 12, 8), description="Time the gateway adds on top of the provider call"),
        timeseries("Provider latency p99",
                   [(quantile(0.99, "gateway_provider_latency_seconds", "le, provider, model"), TARGET)],
                   "s", pos(0, 8, 12, 8)),
        timeseries("Time to first token (streaming)",
                   [(quantile(q, "gateway_time_to_first_token_seconds"), f"p{int(q * 100)}") for q in (0.5, 0.99)],
                   "s", pos(12, 8, 12, 8)),
        timeseries("Token throughput",
                   [("sum by (direction) (rate(gateway_tokens_total[1m]))", "{{direction}}")],
                   "short", pos(0, 16, 8, 8), stack=True, description="Tokens per second"),
        timeseries("In-flight requests", [("sum(gateway_inflight_requests)", "in flight")],
                   "short", pos(8, 16, 8, 8)),
        timeseries("Retries per second",
                   [("sum by (provider, model) (rate(gateway_retries_total[5m]))", TARGET)],
                   "reqps", pos(16, 16, 8, 8)),
    ])


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, build in (("operations", operations), ("business", business), ("performance", performance)):
        path = OUT / f"{name}.json"
        path.write_text(json.dumps(build(), indent=2) + "\n", encoding="utf-8")
        print("wrote", path.relative_to(OUT.parents[2]))


if __name__ == "__main__":
    main()
