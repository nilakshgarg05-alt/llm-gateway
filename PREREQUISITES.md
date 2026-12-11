# LLM Gateway: Prerequisites

Everything you need to **know**, **install** and **set up** before building the
LLM Gateway (rate limiting, fallback routing, observability).

Run `.\check_prereqs.ps1` at any time to see what is still missing.

---

## 1. Your machine: current status (checked 11 Dec 2026)

| Tool | Status | Needed for |
|---|---|---|
| Python 3.11+ | ✅ 3.13 installed | Gateway code |
| pip | ✅ installed | Python packages |
| Git | ✅ installed | Version control, GitHub |
| VS Code | ✅ installed | Editor |
| WSL | ✅ available | Required by Docker Desktop |
| Node.js | ✅ installed | Optional (k6 alternative tooling) |
| Docker Desktop | ✅ 29.10.1 installed, engine running | Redis, Prometheus, Grafana, mock providers |
| Ollama | ✅ installed | Free local LLM provider |
| **k6** | ❌ missing | Load testing (Phase 5) |

**Hardware:** 8 GB RAM minimum (16 GB recommended if you run Ollama and Docker together), 15 GB free disk.

---

## 2. Software to install

Install in this order.

### 2.1 Docker Desktop (required)
1. Download: https://www.docker.com/products/docker-desktop/
2. During setup, keep **"Use WSL 2 instead of Hyper-V"** checked.
3. Restart the PC, open Docker Desktop once, and wait until it says *Engine running*.
4. Verify:
   ```powershell
   docker --version
   docker compose version
   docker run hello-world
   ```

> Redis, Prometheus and Grafana all run **inside Docker**: you do **not** install them separately on Windows.

### 2.2 Ollama (free local LLM, no API key)
1. Download: https://ollama.com/download
2. Pull a small model:
   ```powershell
   ollama pull llama3.2:1b
   ollama run llama3.2:1b "Say hello"
   ```

### 2.3 k6 (load testing, needed in Phase 5)
```powershell
winget install k6 --source winget
k6 version
```

### 2.4 Python virtual environment and packages
```powershell
cd C:\Users\nilak\OneDrive\Desktop\project
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
> If activation is blocked, run once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

### 2.5 VS Code extensions
- Python (Microsoft)
- Docker (Microsoft)
- YAML (Red Hat)
- REST Client *or* Thunder Client (to test API calls)

### 2.6 Helpful tools (optional)
- **Postman** or **Bruno**: API testing GUI
- **RedisInsight**: view Redis keys visually (https://redis.io/insight/)

---

## 3. Accounts and API keys

| Account | Required? | Cost | Notes |
|---|---|---|---|
| GitHub | ✅ Yes | Free | Host the repo; this is what recruiters see |
| Ollama (local) | ✅ Yes | Free | Main provider for development |
| Anthropic API | Optional | Pay-as-you-go | Real fallback provider; https://console.anthropic.com |
| OpenAI API | Optional | Pay-as-you-go | Real primary provider; https://platform.openai.com |
| Slack workspace | Optional | Free | Alert notifications (Phase 4) |

**You can build the whole project for ₹0** using Ollama and the **mock providers**.
Add real API keys only for the final demo, and set a small spending limit in each console.

🔐 **Never commit API keys.** Put them in `.env` (copy `.env.example`) and keep `.env` in `.gitignore`.

---

## 4. Knowledge prerequisites

Learn these **before or alongside** each phase. Priorities: 🔴 must know before starting · 🟡 learn during the phase · 🟢 nice to have.

### 🔴 Before Phase 1
| Topic | What you need to understand | Resource |
|---|---|---|
| Python async | `async`/`await`, event loop, `asyncio.gather` | Python docs: *Coroutines and Tasks* |
| HTTP and REST | Methods, status codes (200, 401, 429, 500, 503), headers | MDN *HTTP Overview* |
| FastAPI basics | Routes, Pydantic models, dependencies, middleware | fastapi.tiangolo.com tutorial |
| `httpx` | Async HTTP client, timeouts, streaming responses | python-httpx.org |
| Git and GitHub | commit, branch, push, `.gitignore` | GitHub Skills |
| LLM APIs | Chat message format, tokens, `max_tokens`, streaming | Anthropic and OpenAI API docs |

### 🟡 Phase 1: Unified proxy
- **Server-Sent Events (SSE)**: how LLM streaming works (`text/event-stream`)
- **Adapter pattern**: one interface, many provider implementations
- Differences between the OpenAI and Anthropic request and response formats

### 🟡 Phase 2: Rate limiting and budgets
- **Redis basics**: strings, hashes, `INCR`, `EXPIRE`, TTL
- **Rate limiting algorithms**: token bucket, leaky bucket, fixed window, sliding window (know the trade-offs; this is a common interview question)
- **Redis Lua scripts**: atomic check-and-update to avoid race conditions
- **Token counting**: `tiktoken`, and how to estimate output tokens before the call
- `Retry-After` header and HTTP 429 semantics

### 🟡 Phase 3: Resilience
- **Retry with exponential backoff and jitter**
- **Circuit breaker pattern**: closed → open → half-open states
- Retryable errors (429, 5xx, timeouts) vs. non-retryable errors (400, 401, 403)
- Health checks: active vs. passive

### 🟡 Phase 4: Observability
- **Three pillars**: logs, metrics, traces
- **OpenTelemetry**: spans, traces, context propagation
- **Prometheus**: counter, gauge and histogram; PromQL basics (`rate()`, `histogram_quantile()`); label cardinality
- **Grafana**: panels, data sources, dashboard provisioning as JSON
- Percentiles: why P99 matters more than the average

### 🟡 Phase 5: Testing
- **pytest** and **pytest-asyncio**
- Mocking HTTP with `respx`
- **k6** scripting basics: virtual users, stages, thresholds
- **docker-compose**: services, networks, volumes, healthchecks

### 🟢 Nice to have (extra features)
- Embeddings and vector similarity (semantic caching)
- Regex and NER for PII redaction (Aadhaar, PAN, phone, email)
- Priority queues (`asyncio.PriorityQueue`)

---

## 5. Suggested learning timeline (student pace)

| Week | Focus |
|---|---|
| 0 | Install everything in section 2; learn async Python, FastAPI and HTTP |
| 1–2 | Phase 1: proxy, provider adapters, streaming |
| 3 | Phase 2: Redis, token bucket, budgets |
| 4 | Phase 3: retries, fallback, circuit breakers |
| 5 | Phase 4: OpenTelemetry, Prometheus, Grafana |
| 6 | Phase 5: tests and load tests |
| 7 | Phase 6: README, architecture diagram, demo video, resume bullets |

---

## 6. Ready-to-start checklist

- [ ] Docker Desktop installed and `docker run hello-world` works
- [ ] Ollama installed and `llama3.2:1b` responds
- [ ] `.venv` created and `pip install -r requirements.txt` succeeds
- [ ] `.env` created from `.env.example` (no real keys committed)
- [ ] GitHub repo created
- [ ] Comfortable with async Python and FastAPI basics
- [ ] Can explain a token bucket in your own words
- [ ] `.\check_prereqs.ps1` shows everything ✅
