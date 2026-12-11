# LLM Gateway

A production-style API gateway in front of LLM providers (OpenAI, Anthropic, Ollama) with
per-team rate limiting and budgets, automatic fallback routing, and full observability.

> 🚧 Work in progress: Phase 1 (unified proxy) complete. See [WORKFLOW.md](WORKFLOW.md) for the roadmap.

## What works now
- **One API, many providers:** OpenAI, Anthropic, Ollama and a mock provider behind `POST /v1/chat`
- **Team API keys:** stored only as SHA-256 hashes; per-team allowed model tiers
- **Model tiers:** a team asks for `tier-fast` / `tier-smart`; the gateway picks the provider
- **Streaming:** Server-Sent Events passthrough, with usage reported at the end
- **Request enrichment:** per-team system prompt and blocked terms
- **Structured JSON logs** per request: team, provider, tokens, latency, time to first token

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
| 403 | Team not allowed to use that model tier |
| 400 | Unknown tier or blocked content |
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
