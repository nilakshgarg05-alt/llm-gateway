# LLM Gateway

A production-style API gateway in front of LLM providers (OpenAI, Anthropic, Ollama) with
per-team rate limiting and budgets, automatic fallback routing, and full observability.

> 🚧 Work in progress: Phase 0 (skeleton) complete. See [WORKFLOW.md](WORKFLOW.md) for the roadmap.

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
