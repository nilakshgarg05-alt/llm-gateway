# Describing the project

Every number below comes from `loadtest/results/REPORT.md` or the test suite. If you change
the code, re-run `python loadtest/run.py` and update the numbers before using them.

## Resume entry

**LLM Gateway: rate limiting, fallback routing and observability for LLM APIs**
*Python, FastAPI, Redis/Lua, OpenTelemetry, Prometheus, Grafana, Docker, k6* · [GitHub link]

- Built an API gateway in front of OpenAI, Anthropic and local Ollama models that gives each team its own API key, rate limits, USD budget and priority, adding a median **~5 ms** of overhead per request.
- Implemented distributed rate limiting as atomic Redis Lua token buckets; under a 6,000-request mixed load test it admitted **97.8%** of the theoretical maximum and never exceeded it.
- Designed reserve-then-settle budget accounting in integer micro-dollars that never overspent, even with 500 concurrent clients, with an 80% warning and a 402 at the cap.
- Added retries with jittered backoff, per-provider circuit breakers and fallback chains; during a simulated 20 s provider outage **0 requests failed** (1,486 were served by the fallback), and the circuit skipped 1,480 calls to the dead provider.
- Instrumented every request with OpenTelemetry traces, 19 Prometheus metrics, 3 code-generated Grafana dashboards and Slack alerts; verified that dashboard totals exactly match the gateway's own counts under load.
- Load-tested with k6 (11,000+ requests per run, three scenarios); found and fixed Redis connection-pool exhaustion at 500 concurrent clients, and added adaptive load shedding on event-loop lag so overload returns 503 + Retry-After instead of timeouts.

Pick 3–4 bullets for a one-page resume. The first, third and fourth are the strongest.

## Short version (one line, for a projects list)

LLM API gateway (FastAPI, Redis, OpenTelemetry): per-team rate limits and budgets, automatic
provider fallback with circuit breakers, ~5 ms overhead, 0 failed requests during a simulated outage.

## Interview talking points

| Question | Answer in one breath |
|---|---|
| Why Lua in Redis? | Check-and-take has to be one atomic step, or two replicas both see "1 left" and both admit. Lua runs atomically on the Redis server. |
| How can budgets not overshoot with concurrent requests? | Each request reserves its worst-case cost (max_tokens on the priciest provider in its chain) before the call, atomically; afterwards the reservation is replaced by the real cost. |
| What's the trade-off of that? | A busy team gets blocked a little before 100% of its budget, because in-flight requests hold reservations. Safe beats exact for money. |
| Why circuit breakers if you already retry? | Retries cost time. Once a provider is clearly down, skipping it saves ~1 s per request; the load test shows 1,480 skipped calls. |
| Why can't streams always fall back? | Once the first token reaches the client, a switch would mix two answers. Before it, the gateway falls back; after it, it reports an error event in the stream. |
| Why shed on event-loop lag and not on concurrent requests? | LLM calls mostly wait on the network, which is free. A concurrency cap would throttle healthy slow calls; lag measures actual CPU saturation. |
| What would you do next? | Run several replicas behind a load balancer (limits are already shared in Redis), add a semantic cache, and queue low-priority requests instead of rejecting them. |
| What did the load test teach you? | It found a real bug (Redis pool exhaustion → 500s) and showed that rejecting overload had to happen before any parsing, or the rejections themselves used up the CPU. |
