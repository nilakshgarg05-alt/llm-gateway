# LLM Gateway

A production-style API gateway in front of LLM providers (OpenAI, Anthropic, Ollama) with
per-team rate limiting and budgets, automatic fallback routing, and full observability.

> 🚧 Work in progress: Phases 1–3 (unified proxy, rate limiting and budgets, resilience) complete. See [WORKFLOW.md](WORKFLOW.md) for the roadmap.

## What works now
- **One API, many providers:** OpenAI, Anthropic, Ollama and a mock provider behind `POST /v1/chat`
- **Team API keys:** stored only as SHA-256 hashes; per-team allowed model tiers
- **Model tiers:** a team asks for `tier-fast` / `tier-smart`; the gateway picks the provider
- **Streaming:** Server-Sent Events passthrough, with usage reported at the end
- **Request enrichment:** per-team system prompt and blocked terms
- **Structured JSON logs** per request: team, provider, tokens, cost, latency, time to first token
- **Rate limiting:** per-team requests/min and tokens/min, as token buckets in Redis
  (atomic Lua, shared by every gateway replica, Redis server clock). `429` + `Retry-After`.
- **Priority tiers:** a global capacity bucket where low-priority teams must leave a reserve,
  so user-facing traffic still gets through when batch jobs are busy
- **Budgets:** per-team monthly or daily USD caps. The worst-case cost is reserved atomically
  before the call and settled to the real cost after, so concurrent requests cannot overshoot.
  Warning header and log at `warn_at` (default 80%), `402` when the cap is hit.
- **Admin API:** view usage, change limits and budgets live (no restart), audit log of every change
- **Retries:** retryable errors (timeouts, 429, 5xx) are retried with exponential backoff and full
  jitter, within an overall deadline. Non-retryable errors (e.g. 400) are returned at once.
- **Automatic fallback:** each model tier is a chain of provider/model targets; when one fails
  after its retries, the next one serves the request. Streams fall back until the first token.
- **Circuit breakers:** per target. After 5 failures in 30 s the circuit opens and traffic skips
  that provider; after a cooldown one trial request decides whether it closes again.
- **Health tracking:** rolling error rate and P50/P99 latency per target, status
  healthy / degraded / down, optional active probes, and a history of every state change.

## Admin API

Send `X-Admin-Key: <ADMIN_API_KEY from .env>` and, optionally, `X-Admin-User: <your name>` for the audit log.

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/teams` | Every team's effective limits |
| GET | `/admin/teams/{id}/usage` | Requests/tokens available now, budget spent |
| PUT | `/admin/teams/{id}/limits` | Change `requests_per_min`, `tokens_per_min`, `monthly_usd` / `daily_usd`, `warn_at`, `priority` |
| DELETE | `/admin/teams/{id}/limits` | Drop overrides, back to `config/gateway.yaml` |
| GET | `/admin/audit` | Who changed what, and when |
| GET | `/admin/providers` | Health, circuit state, error rate, P50/P99 per provider/model |
| GET | `/admin/providers/history` | Circuit and health state changes, for incident review |
| POST | `/admin/providers/{provider}/{model}/reset` | Close a circuit by hand |
| PUT | `/admin/providers/mock/simulate` | Make the mock provider fail or slow down (demos) |

Responses carry `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Attempts` and
`X-Gateway-Fallback` so callers can see which provider served them.

Prices used for budgets are in [config/pricing.yaml](config/pricing.yaml).

## Using it

```powershell
# create a key for a team, then put the printed hash in config/gateway.yaml
python scripts/create_team_key.py my-team

curl -X POST http://localhost:8000/v1/chat `
  -H "Authorization: Bearer <team-key>" -H "Content-Type: application/json" `
  -d '{"model":"tier-fast","messages":[{"role":"user","content":"Hi"}],"stream":false}'
```

| Status | Meaning |
|---|---|
| 401 | Missing or invalid API key |
| 402 | Team budget used up |
| 403 | Team not allowed to use that model tier |
| 400 | Unknown tier, blocked content, or request larger than the team's tokens/min |
| 429 | Rate limited: wait `Retry-After` seconds |
| 502 / 503 / 504 | Provider error / unavailable / timed out |

## Quick start

```powershell
# 1. Python env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env

# 2. Infrastructure (Redis, Prometheus, Grafana)
docker compose up -d

# 3. Gateway
uvicorn gateway.main:app --reload
```

| Service | URL |
|---|---|
| Gateway health | http://localhost:8000/health |
| Gateway metrics | http://localhost:8000/metrics |
| API docs | http://localhost:8000/docs |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 (admin / admin) |

Run everything in Docker instead: `docker compose --profile full up -d --build`

## Tests

```powershell
pytest
```

## Docs
- [PREREQUISITES.md](PREREQUISITES.md): setup and what to learn
- [WORKFLOW.md](WORKFLOW.md): architecture, request flow, build plan
