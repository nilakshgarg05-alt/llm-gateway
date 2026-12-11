"""Prometheus metrics.

Label rule: only bounded values (team, tier, provider, model, status). Never request ids,
user ids or prompts: each distinct label value is a new time series, and unbounded labels
("high cardinality") can take Prometheus down.
"""
from prometheus_client import Counter, Gauge, Histogram

# LLM calls range from milliseconds (mock, cache) to minutes (long generations).
LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300)
# Time the gateway itself adds: should stay in the low milliseconds.
OVERHEAD_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.0075, 0.01, 0.015, 0.025, 0.05, 0.1, 0.25)

# ---------------------------------------------------------------- traffic
REQUESTS = Counter("gateway_requests_total", "Chat requests by outcome",
                   ["team", "tier", "provider", "model", "status"])
REQUEST_DURATION = Histogram("gateway_request_duration_seconds", "End-to-end request time",
                             ["team", "tier", "stream"], buckets=LATENCY_BUCKETS)
TIME_TO_FIRST_TOKEN = Histogram("gateway_time_to_first_token_seconds", "Streaming: time until the first chunk",
                                ["provider", "model"], buckets=LATENCY_BUCKETS)
GATEWAY_OVERHEAD = Histogram("gateway_overhead_seconds",
                             "Time spent in the gateway itself, excluding provider calls (non-streaming)",
                             buckets=OVERHEAD_BUCKETS)
INFLIGHT = Gauge("gateway_inflight_requests", "Chat requests being processed now")
ERRORS = Counter("gateway_errors_total", "Error responses by HTTP status and error type", ["status", "type"])
EVENT_LOOP_LAG = Gauge("gateway_event_loop_lag_seconds",
                       "How late the event loop runs scheduled work; high = CPU-saturated, requests are shed")

# ---------------------------------------------------------------- tokens & money
TOKENS = Counter("gateway_tokens_total", "Tokens processed", ["team", "provider", "model", "direction"])
COST = Counter("gateway_cost_usd_total", "Spend in USD", ["team", "provider", "model"])
BUDGET_SPENT = Gauge("gateway_budget_spent_usd", "Spend in the current budget period", ["team", "period"])
BUDGET_LIMIT = Gauge("gateway_budget_limit_usd", "Budget for the current period", ["team", "period"])
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected by a rate limit", ["team", "limit"])

# ---------------------------------------------------------------- providers & resilience
PROVIDER_ATTEMPTS = Counter("gateway_provider_attempts_total", "Calls to providers by outcome",
                            ["provider", "model", "outcome"])
PROVIDER_LATENCY = Histogram("gateway_provider_latency_seconds", "Latency of successful provider calls",
                             ["provider", "model"], buckets=LATENCY_BUCKETS)
RETRIES = Counter("gateway_retries_total", "Retries after a retryable provider error", ["provider", "model"])
FALLBACKS = Counter("gateway_fallbacks_total", "Requests served by a fallback target",
                    ["tier", "served_provider", "served_model"])
CIRCUIT_STATE = Gauge("gateway_circuit_state", "Circuit breaker: 0 closed, 1 half-open, 2 open",
                      ["provider", "model"])
CIRCUIT_TRANSITIONS = Counter("gateway_circuit_transitions_total", "Circuit breaker state changes",
                              ["provider", "model", "to_state"])
PROVIDER_STATUS = Gauge("gateway_provider_status", "Health: -1 unknown, 0 healthy, 1 degraded, 2 down",
                        ["provider", "model"])

CIRCUIT_VALUES = {"closed": 0, "half_open": 1, "open": 2}
STATUS_VALUES = {"unknown": -1, "healthy": 0, "degraded": 1, "down": 2}

ALL_METRICS = [REQUESTS, REQUEST_DURATION, TIME_TO_FIRST_TOKEN, GATEWAY_OVERHEAD, INFLIGHT, ERRORS, TOKENS,
               COST, BUDGET_SPENT, BUDGET_LIMIT, RATE_LIMITED, PROVIDER_ATTEMPTS, PROVIDER_LATENCY, RETRIES,
               FALLBACKS, CIRCUIT_STATE, CIRCUIT_TRANSITIONS, PROVIDER_STATUS, EVENT_LOOP_LAG]


def split_target(target: str) -> tuple[str, str]:
    provider, _, model = target.partition("/")
    return provider, model


def record_usage(team: str, provider: str, model: str, input_tokens: int, output_tokens: int,
                 cost_usd: float) -> None:
    TOKENS.labels(team, provider, model, "input").inc(input_tokens)
    TOKENS.labels(team, provider, model, "output").inc(output_tokens)
    if cost_usd:
        COST.labels(team, provider, model).inc(cost_usd)
