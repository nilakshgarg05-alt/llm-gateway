# LLM Gateway

A production-style API gateway that sits between a company's applications and its LLM
providers (OpenAI, Anthropic, local Ollama). Every team gets its own API key, rate limits and
budget; when a provider fails, traffic moves to the next one automatically; and every request
is traced, measured and costed.

**Python · FastAPI · Redis (Lua) · OpenTelemetry · Jaeger · Prometheus · Grafana · Alertmanager · Docker · k6**

For a walkthrough of the code and request flow, see the
[project guide (PDF)](docs/LLM_Gateway_Project_Guide.pdf).

## Why

When every team calls LLM APIs directly, nobody can say who spent what, one runaway batch job
can exhaust the company's provider quota, and a provider outage takes every product down with
it. The gateway puts one control point in front of all of them:

| Problem | What the gateway does |
|---|---|
| Runaway usage | Per-team requests/min and tokens/min, enforced atomically in Redis |
| Surprise bills | Per-team daily or monthly USD budgets; warning at 80%, blocked at 100% |
| Batch jobs starving user-facing apps | Priority tiers: low priority must leave capacity free for high |
| Provider outages | Retries with backoff, fallback chains, circuit breakers, health tracking |
| "Why was it slow / who called it?" | A trace per request, metrics, dashboards, Slack alerts |
| Vendor lock-in | Teams ask for a tier (`tier-fast`, `tier-smart`); the gateway picks the provider |

## Results (load test)

Measured with k6 against the containerised gateway (one process), mock providers with 50 ms
latency, mixed traffic from three teams. Full report: [loadtest/results/REPORT.md](loadtest/results/REPORT.md).

| Scenario | Result |
|---|---|
| Gateway overhead, no contention (500 sequential requests) | **p50 5.9 ms**, p95 10.9 ms; 94% of requests under 10 ms |
| Gateway overhead at 100 req/s (6,000 requests) | **p50 3.9 ms**, p95 24 ms; 86% under 10 ms |
| Rate-limit accuracy under load (team limited to 600/min) | 1,199 allowed vs. a theoretical ceiling of 1,227 (97.8%); never above it |
| Budget cap under concurrency ($20/day team) | Stopped at $19.85; never exceeded, even with 500 clients at once |
| Provider outage for 20 s mid-test | **0 failed requests:** 1,486 served by the fallback; circuit opened after 5 failures and skipped 1,480 calls |
| Streaming integrity | 1,239 streams under load compared word for word with what was sent: 0 corrupted |
| Dashboard accuracy | Prometheus totals identical to the gateway's own counters, per team and status |
| Spike: 5,000 requests from 500 concurrent clients | 0 errors. The single process saturates at about 200 req/s and sheds the rest with `503` + `Retry-After` |

Overhead is time spent inside the gateway (auth, limits, budget, routing, serialisation),
excluding the provider call. The p99 tail (20–145 ms) comes from event-loop pauses; measured on a
laptop (Windows, Docker Desktop) with k6 on the same machine.

## Architecture

```mermaid
flowchart LR
    C[Client apps] -->|Bearer key| G

    subgraph G[LLM Gateway - FastAPI]
        LS[Load shedder] --> A[Auth] --> E[Enrich + pick chain]
        E --> RL[Rate limits + priority] --> B[Budget reserve]
        B --> R[Router: retry, fallback] --> CB[Circuit breakers] --> P[Provider adapters]
    end

    RL <--> RD[(Redis)]
    B <--> RD
    P --> OA[OpenAI] & AN[Anthropic] & OL[Ollama] & MK[Mock]
    G -->|metrics| PR[Prometheus] --> GF[Grafana]
    PR --> AM[Alertmanager] --> SL[Slack]
    G -->|traces| J[Jaeger]
```

**Request path:** shed load if the process is saturated → authenticate the team key (SHA-256
hash lookup) → check the tier is allowed, add the team's system prompt, block banned terms →
take tokens from the team's buckets and the global priority bucket (one Lua script, all or
nothing) → reserve the worst-case cost against the budget → call the first healthy provider in
the chain, retrying with backoff and falling back → respond → settle the real cost and return
unused tokens, after the response is sent.

More detail: [WORKFLOW.md](WORKFLOW.md) (request lifecycle, circuit states, folder layout).

## Design decisions

- **Rate limits as token buckets in Redis Lua scripts.** Check-and-take is one atomic step, so
  replicas share limits exactly. Redis's clock is used, so replica clocks don't matter.
  Raising a limit takes effect immediately.
- **Budgets: reserve, then settle.** The worst-case cost (max_tokens on the priciest provider in
  the chain) is reserved before the call and corrected afterwards. Concurrent requests can't
  overspend; the price is that a busy team is blocked slightly before 100%.
- **Money as integer micro-dollars,** so Redis `INCRBY` is exact.
- **Circuit breakers per provider/model,** in process memory: closed → open after 5 failures in
  30 s → half-open after 60 s, where one trial request decides. Streams can only fall back before
  the first token is sent; a later failure is reported in-band as an SSE `error` event.
- **Load shedding on event-loop lag, not on requests in flight.** LLM calls mostly wait on the
  network, which costs nothing, so a cap on concurrent requests would throttle healthy traffic.
  CPU saturation shows up as event-loop lag; above 150 ms new requests get `503` + `Retry-After`
  before any parsing, tracing or quota is spent.
- **Accounting off the response path.** Settling cost and returning unused tokens happen after
  the body is sent (safe because the worst case is already reserved). This cut median overhead
  from 7.5 ms to about 5 ms.
- **Bounded metric labels** (team, tier, provider, model, status): never request or user ids.
- **Keys are stored only as SHA-256 hashes;** prompts are not logged unless `LOG_CONTENT=true`.

## Quick start

Needs Docker Desktop. Python 3.11+ only for the tests, load test and demo scripts.

```powershell
git clone <this repo>; cd <repo>
docker compose run --rm setup                  # creates .env: an admin key + one API key per team
docker compose --profile full up -d --build    # gateway + Redis + Prometheus + Grafana + Jaeger + Alertmanager
curl.exe http://localhost:8000/health
```

Send a request (PowerShell):

```powershell
$key = (Select-String "^DEV_KEY_SEARCH_TEAM=" .env).Line.Split("=", 2)[1]
curl.exe -s http://localhost:8000/v1/chat -H "Authorization: Bearer $key" -H "Content-Type: application/json" `
  -d '{\"model\":\"tier-mock\",\"messages\":[{\"role\":\"user\",\"content\":\"Hello\"}]}'
```

`tier-mock` needs nothing else. `tier-fast` uses Ollama on the host (`ollama pull llama3.1:8b`);
`tier-smart` uses OpenAI / Anthropic if their keys are in `.env`.

| Service | URL |
|---|---|
| Gateway API docs | http://localhost:8000/docs |
| Grafana (3 dashboards, folder *LLM Gateway*) | http://localhost:3000 (admin / admin) |
| Jaeger traces (service `llm-gateway`) | http://localhost:16686 |
| Prometheus / alerts | http://localhost:9090 / http://localhost:9090/alerts |
| Alertmanager | http://localhost:9093 |

### Demo teams

| Team | Priority | Tiers | Limits | Budget |
|---|---|---|---|---|
| `search-team` | high | fast, smart, mock | 60 req/min, 50k tokens/min | $50 / month |
| `batch-jobs` | low | fast, mock | 20 req/min, 20k tokens/min | $10 / month |
| `chat-app` | normal | fast, mock | 120 req/min, 100k tokens/min | $5 / day |

Mock prices are deliberately high, so budgets can be demonstrated in a few requests.
Teams, chains, limits and prices live in [config/gateway.yaml](config/gateway.yaml) and
[config/pricing.yaml](config/pricing.yaml).

### Try the scenarios

```powershell
pip install -r requirements.txt
python scripts/demo.py traffic        # background traffic for the dashboards (Ctrl+C to stop)
python scripts/demo.py flood          # batch-jobs gets 429s; search-team is unaffected
python scripts/demo.py outage         # primary provider down: fallback + circuit breaker
python scripts/demo.py budget         # budget warning at 80%, 402 at 100%
python scripts/demo.py reset
```

## API

`POST /v1/chat` with `Authorization: Bearer <team key>`:

```json
{"model": "tier-fast", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 256, "stream": false}
```

With `"stream": true` the answer comes as Server-Sent Events: `delta` events, then `done` with
usage (or `error` if the provider fails mid-stream).

Response headers: `X-Request-ID`, `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Attempts`,
`X-Gateway-Fallback`, `X-Gateway-Overhead-Ms`, `X-RateLimit-Limit/Remaining-Requests/Tokens`,
`X-Budget-Limit-Usd`, `X-Budget-Spent-Usd` (includes in-flight reservations), `X-Budget-Warning`.
A `traceparent` header from the caller is continued in the trace.

| Status | Meaning |
|---|---|
| 400 | Unknown tier, blocked content, or request larger than the team's tokens/min |
| 401 | Missing or invalid API key |
| 402 | Team budget used up |
| 403 | Team not allowed to use that tier |
| 429 | Rate limited: wait `Retry-After` seconds |
| 502 / 504 | Provider error / timeout (non-retryable) |
| 503 | `all_providers_failed` (every provider in the chain failed) or `overloaded` (gateway shedding load; retry after `Retry-After`) |

### Admin API

Header `X-Admin-Key: <ADMIN_API_KEY>`; optional `X-Admin-User: <name>` for the audit log.

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/teams` | Every team's effective limits |
| GET | `/admin/teams/{id}/usage` | Requests/tokens available now, budget spent |
| PUT | `/admin/teams/{id}/limits` | Change `requests_per_min`, `tokens_per_min`, `monthly_usd` / `daily_usd`, `warn_at`, `priority` live |
| DELETE | `/admin/teams/{id}/limits` | Back to `config/gateway.yaml` |
| DELETE | `/admin/teams/{id}/spend` | Zero this day's and month's spend |
| GET | `/admin/audit` | Who changed what, and when |
| GET | `/admin/providers` | Health, circuit state, error rate, P50/P99 per provider/model |
| GET | `/admin/providers/history` | Circuit and health changes, for incident review |
| POST | `/admin/providers/{provider}/{model}/reset` | Close a circuit by hand |
| PUT | `/admin/providers/mock/simulate` | Make the mock fail, slow down or break streams |

## Observability

- **Traces** (OpenTelemetry → Jaeger): spans for authentication, provider selection, rate-limit
  check, budget check, every provider attempt, response processing and stream delivery, with
  `gen_ai.*` attributes (model, tokens) and cost.
- **Metrics** (Prometheus): requests by outcome, latency, time to first token, gateway overhead,
  tokens, cost, budgets, rate limiting, provider attempts, retries, fallbacks, circuit state,
  provider health, event-loop lag.
- **Dashboards** (Grafana, generated by `scripts/build_dashboards.py`): *Operations*, *Business*
  (spend per team), *Performance*.
- **Alerts** (Prometheus → Alertmanager → Slack): provider error rate, circuit open, all
  providers failing, budget at 80% and 100%, P99 above SLA. Each says what the gateway is
  already doing and what to do. Set `SLACK_WEBHOOK_URL` in `.env` to receive them.
- **Logs:** one JSON line per request (team, provider, tokens, cost, latency).

## Tests

```powershell
pytest tests/unit                      # 125 tests, in-process: fake Redis (with Lua), fake clocks
pytest tests/integration               # 11 tests against the running stack (skipped if it is down)
python loadtest/run.py                 # k6 load test + checks; writes loadtest/results/REPORT.md
```

The integration suite covers exact rate limiting under 120 concurrent requests, budgets with
150 concurrent requests (no overshoot, spend equals the sum of what was served), fallback,
circuit open/close, 40 concurrent streams compared word for word, mid-stream failures, and
metrics counting every request.

## Limitations and next steps

- **One process tops out at about 200 requests/s of gateway work.** Limits and budgets are in
  Redis, so replicas share them; circuit breakers and health stats are per process, as with
  most client-side breakers. Scale out with several replicas behind a load balancer.
- Fallback chains are configured by hand; no automatic matching of model capabilities.
- Priorities reserve capacity but there is no request queue; low-priority requests get 429.
- No response cache yet (exact or semantic).
- Configuration is read at start-up; limits and budgets change live through the admin API.

## Project layout

```
gateway/          FastAPI app: auth, enrichment, limits/, resilience/, providers/, observability/, admin/
config/           gateway.yaml (teams, chains, limits), pricing.yaml
infra/            Prometheus, alert rules, Alertmanager, Grafana provisioning + dashboards
scripts/          setup_demo.py, demo.py, create_team_key.py, build_dashboards.py
loadtest/         k6 script, runner, results/REPORT.md
tests/            unit/ (in-process), integration/ (live stack)
docs/             DEMO.md (video script), RESUME.md
```

## Docs

- [WORKFLOW.md](WORKFLOW.md): architecture, request flow, build phases
- [PREREQUISITES.md](PREREQUISITES.md): tools to install and concepts to learn
- [docs/DEMO.md](docs/DEMO.md): 4-minute demo script
- [docs/RESUME.md](docs/RESUME.md): how to describe the project
