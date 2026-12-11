# Demo video script (about 4 minutes)

Record the screen with two windows side by side: a terminal on the left, the browser on the
right. Free tools: OBS Studio, or Windows `Win + Alt + R` (Xbox Game Bar).

## Before recording

```powershell
docker compose run --rm setup                  # once: keys in .env
docker compose --profile full up -d --build    # whole stack
python scripts/demo.py reset                   # clean state
```

Open these browser tabs:

1. Grafana *LLM Gateway / Operations*: http://localhost:3000 (admin / admin). Set the time range to *Last 15 minutes* and refresh to 5 s.
2. Grafana *LLM Gateway / Business*.
3. Jaeger: http://localhost:16686, service `llm-gateway`.
4. `loadtest/results/REPORT.md`, opened in VS Code preview.

In a second terminal, start background traffic and leave it running for the whole video:

```powershell
python scripts/demo.py traffic --rps 20
```

## Scenes

| Time | Scene | Do | Say |
|---|---|---|---|
| 0:00 | **Problem** | Show the README architecture diagram | "Every team in a company calls LLM APIs directly: no limits, no fallback, no idea who spent what. This gateway sits in front of all providers and fixes that." |
| 0:30 | **One request** | `curl` one request; point at the `X-Gateway-*`, `X-RateLimit-*` and `X-Budget-*` headers | "Teams ask for a tier, not a vendor. The gateway picks the provider, and every response says who served it, what's left of the rate limit and the budget." |
| 0:50 | **Trace** | Jaeger: open the latest trace | "Every request is traced end to end: auth, rate-limit check, budget check, each provider attempt, with tokens and cost on the span." |
| 1:10 | **Rate limits** | `python scripts/demo.py flood` | "The batch team floods the gateway and gets 429s with Retry-After. The search team, high priority, is unaffected. The limits are token buckets in Redis, atomic in Lua, so they hold across replicas." |
| 1:40 | **Outage** | `python scripts/demo.py outage --seconds 60`; switch to the Operations dashboard | "Now the primary provider goes down. Requests retry, then fall back to the backup; the circuit breaker opens, so we stop wasting time on a dead provider. Users see no errors." |
| 2:30 | **Recovery** | Wait for the script to finish; show the circuit panel go back to closed | "The provider comes back; after a cooldown one trial request closes the circuit." |
| 2:50 | **Budget** | `python scripts/demo.py budget`; then the Business dashboard and the Slack channel | "Budgets are reserved before the call and settled after it, so even 150 parallel requests can't overspend. At 80% the team gets a warning and Slack gets an alert; at 100% the gateway returns 402." |
| 3:30 | **Numbers** | `REPORT.md` | "Load tested with k6: over 11,000 requests across three scenarios. About 5 ms gateway overhead per request, the rate limit within 3% of the theoretical ceiling, zero failed requests during the outage, and Prometheus matching the gateway's counts exactly. Under a 500-client spike it sheds load with 503 instead of falling over." |
| 3:55 | **Close** | The repo page | "Python, FastAPI, Redis, OpenTelemetry, Prometheus, Grafana, Docker. Link in the description." |

Afterwards: `python scripts/demo.py reset`.

## Tips

- Do one dry run first: the first request after start-up is slower.
- Keep each command on screen for a second or two before talking about it.
- If Slack isn't set up, show the alert in Alertmanager instead (http://localhost:9093).
