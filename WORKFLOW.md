# LLM Gateway: Project Workflow

How the system works (runtime workflow) and how you build it (development workflow).
Diagrams use Mermaid: they render on GitHub and in VS Code's Markdown preview
(install the "Markdown Preview Mermaid Support" extension if they don't show).

---

## 1. Architecture

```mermaid
flowchart LR
    C[Client apps / teams] -->|Bearer API key| G

    subgraph G[LLM Gateway - FastAPI, one asyncio process]
        LS[Load shedder] --> A[Auth]
        A --> E[Enrichment + tier lookup]
        E --> RL[Rate limits + priority]
        RL --> B[Budget reserve]
        B --> R[Router: retries, fallback chain]
        R --> CB[Circuit breakers + health]
        CB --> P[Provider adapters]
    end

    RL <--> RD[(Redis: buckets, spend, overrides, audit)]
    B <--> RD

    P --> O1[OpenAI]
    P --> O2[Anthropic]
    P --> O3[Ollama - local]
    P --> O4[Mock providers]

    G -->|/metrics| PR[Prometheus] --> GF[Grafana]
    PR -->|alerts| AM[Alertmanager] --> SL[Slack]
    G -->|OTLP traces| J[Jaeger]
    ADM[Admin API] -.->|live limit changes| RD
    CFG[config/gateway.yaml] -.->|at start-up| G
```

---

## 2. Request lifecycle (runtime workflow)

What happens to **every** request, in order:

```mermaid
flowchart TD
    S([Request arrives]) --> A{Valid team API key?}
    A -- No --> E401[401 Unauthorized]
    A -- Yes --> M{Model allowed for team?}
    M -- No --> E403[403 Forbidden]
    M -- Yes --> RL{Token bucket has capacity?}
    RL -- No --> E429[429 + Retry-After]
    RL -- Yes --> BU{Within budget?}
    BU -- No --> E402[402 Budget exceeded]
    BU -- Yes --> EN[Enrich: system prompt, filters]
    EN --> CH[Pick provider from fallback chain]
    CH --> CBQ{Circuit open?}
    CBQ -- Yes --> NEXT[Next provider in chain]
    NEXT --> CBQ
    CBQ -- No --> CALL[Call provider]
    CALL --> OK{Success?}
    OK -- Yes --> STR[Stream / return response]
    OK -- Retryable error --> RT{Retries < 3?}
    RT -- Yes --> BO[Exponential backoff] --> CALL
    RT -- No --> FAIL[Record failure in circuit breaker] --> NEXT
    OK -- Non-retryable --> E4XX[Return error to client]
    STR --> LOG[Count tokens, compute cost, update budget, emit metrics + trace]
    LOG --> D([Done])
```

**Key rules**
- **Retryable:** 429, 500, 502, 503, 504, timeouts. **Not retryable:** 400, 401, 403, content-policy errors.
- **Streaming fallback:** fall back only **before the first token** is sent. After that, end the stream with an error event.
- **Rate limit check and budget deduction are atomic** (Redis Lua script) so concurrent requests can't overshoot.
- **Output tokens are unknown up front:** reserve `input + max_tokens`, then refund the difference after the response.
- If every provider in the chain fails → **503 Service Unavailable**.

### Circuit breaker states

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: N failures in M seconds
    Open --> HalfOpen: cooldown elapsed
    HalfOpen --> Closed: test request succeeds
    HalfOpen --> Open: test request fails
```

---

## 3. Folder structure

```
project/
├── gateway/
│   ├── main.py                # FastAPI app, routes
│   ├── config.py              # load + hot-reload gateway.yaml
│   ├── auth.py                # team API key validation
│   ├── schemas.py             # unified request/response models
│   ├── providers/
│   │   ├── base.py            # Provider interface
│   │   ├── openai.py
│   │   ├── anthropic.py
│   │   ├── ollama.py
│   │   └── mock.py            # configurable failures/latency
│   ├── limits/
│   │   ├── token_bucket.lua   # atomic Redis script
│   │   ├── rate_limiter.py
│   │   └── budget.py
│   ├── resilience/
│   │   ├── retry.py
│   │   ├── circuit_breaker.py
│   │   ├── health.py
│   │   └── router.py          # fallback chains
│   ├── observability/
│   │   ├── metrics.py         # Prometheus
│   │   ├── tracing.py         # OpenTelemetry
│   │   └── logging.py
│   └── admin/
│       └── routes.py          # admin API
├── config/
│   ├── gateway.yaml           # teams, limits, budgets, fallback chains
│   └── pricing.yaml           # $ per 1M tokens per model
├── infra/
│   ├── prometheus.yml
│   ├── alerts.yml
│   └── grafana/dashboards/    # operations, business, performance JSON
├── tests/
│   ├── unit/
│   └── integration/
├── loadtest/
│   └── k6_script.js
├── docker-compose.yml
├── Dockerfile
└── README.md
```

### Example `config/gateway.yaml`

```yaml
teams:
  search-team:
    api_key_hash: "sha256:..."
    allowed_models: [tier-fast, tier-smart]
    rate_limit: { requests_per_min: 60, tokens_per_min: 50000 }
    budget: { monthly_usd: 50, warn_at: 0.8 }
    priority: high
  batch-jobs:
    api_key_hash: "sha256:..."
    allowed_models: [tier-fast]
    rate_limit: { requests_per_min: 20, tokens_per_min: 20000 }
    budget: { monthly_usd: 10, warn_at: 0.8 }
    priority: low

fallback_chains:
  tier-smart: [openai/gpt-4o, anthropic/claude-sonnet, ollama/llama3.2]
  tier-fast:  [ollama/llama3.2:1b, mock/fast]

circuit_breaker: { failure_threshold: 5, window_seconds: 30, cooldown_seconds: 60 }
retry: { max_attempts: 3, base_delay_ms: 200, max_delay_ms: 2000 }
```

---

## 4. Development workflow (phase by phase)

Each phase = one Git branch → tests pass → merge to `main`.

| Phase | Week | Branch | Build | Done when | Status |
|---|---|---|---|---|---|
| **0. Setup** | 0 | `main` | Install Docker, repo, skeleton folders, docker-compose with Redis | `docker compose up` runs Redis; `/health` returns 200 | ✅ |
| **1. Proxy** | 1–2 | `phase-1-proxy` | Unified schema, 4 provider adapters, team auth, streaming, enrichment | Same request works against Ollama and mock; streaming works in curl | ✅ |
| **2. Limits** | 3 | `phase-2-limits` | Lua token bucket, budgets with cost tracking, priorities, admin API | 100 parallel requests → exact limit enforced; 429 has `Retry-After`; budget blocks at cap | ✅ |
| **3. Resilience** | 4 | `phase-3-resilience` | Retry + backoff, circuit breaker, health checks, fallback router | Kill the mock provider → traffic moves to fallback; circuit opens, then recovers | ✅ |
| **4. Observability** | 5 | `phase-4-observability` | OTel spans, Prometheus metrics, 3 Grafana dashboards, Slack alerts | Every request visible in Grafana; alert fires on simulated outage | ✅ |
| **5. Testing** | 6 | `phase-5-testing` | Integration tests, k6 load test (5,000 requests), full docker-compose | Tests green; overhead measured (target <10 ms) | ✅ |
| **6. Polish** | 7 | `phase-6-polish` | README, architecture diagram, demo video, resume bullets | Fresh clone + `docker compose up` works for a stranger | ✅ (record the video with docs/DEMO.md) |

---

## 5. Daily coding loop

```mermaid
flowchart LR
    P[Pick one small task] --> B[Write code]
    B --> T[Write / run tests]
    T --> R[Run locally + try with curl]
    R --> OK{Works?}
    OK -- No --> B
    OK -- Yes --> C[Commit with clear message]
    C --> P
```

```powershell
# start of session
.\.venv\Scripts\Activate.ps1
docker compose up -d redis prometheus grafana
uvicorn gateway.main:app --reload

# test a request
curl -X POST http://localhost:8000/v1/chat `
  -H "Authorization: Bearer <team-key>" `
  -H "Content-Type: application/json" `
  -d '{"model":"tier-fast","messages":[{"role":"user","content":"Hi"}]}'

# before committing
pytest
git add . ; git commit -m "phase-2: add Lua token bucket"
```

---

## 6. Demo workflow (final 4-minute video)

1. **Normal traffic:** k6 sends mixed requests; Grafana shows requests per second and latency.
2. **Rate limit:** the `batch-jobs` team floods the gateway and gets 429s, while `search-team` is unaffected.
3. **Outage:** the mock primary provider is switched to fail; requests fall back and the circuit breaker opens. The dashboard shows it.
4. **Recovery:** the mock is restored; the circuit goes half-open, then closed.
5. **Budget:** a team crosses 80% → Slack warning; at 100% → blocked.
6. **Numbers:** show the load-test results (requests per second, P99 overhead, availability).

---

## 7. Endpoints summary

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat` | Main LLM endpoint (streaming with `"stream": true`) |
| GET | `/health` | Gateway health |
| GET | `/metrics` | Prometheus scrape endpoint |
| GET | `/admin/teams/{id}/usage` | Rate limit and budget status |
| PUT | `/admin/teams/{id}/limits` | Change limits without restart (audited) |
| GET | `/admin/providers` | Provider health and circuit states |
