"""Phase 5 load test: run k6 against the gateway and check the results.

    python loadtest/run.py                       # baseline + steady (with outage) + spike
    python loadtest/run.py --phases spike        # one phase
    python loadtest/run.py --gateway-url http://localhost:8000 --k6-url http://host.docker.internal:8000
                                                 # gateway running locally under uvicorn

Needs: the stack running (docker compose --profile full up -d) and keys from scripts/setup_demo.py.
Each phase: prepare limits -> snapshot /metrics -> run k6 (in Docker) -> snapshot again ->
compare k6's own counts with the gateway's counters and with Prometheus -> write REPORT.md.
"""
import argparse
import json
import math
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.setup_demo import ENV, parse_env, read_text, reset_state  # noqa: E402

RESULTS = ROOT / "loadtest" / "results"
TEAMS = ["search-team", "batch-jobs", "chat-app"]
STATUS_MAP = {"200": {"ok"}, "402": {"budget_exceeded"}, "429": {"rate_limit_exceeded"}, "503": {"overloaded"}}

BIG = {"requests_per_min": 1_000_000, "tokens_per_min": 100_000_000}
LIMITS = {
    "search-team": {**BIG, "monthly_usd": 100_000},
    "batch-jobs": {**BIG, "requests_per_min": 600, "monthly_usd": 100_000},   # rate limit is hit
    "chat-app": {**BIG, "daily_usd": 20},                                     # budget runs out
}
BATCH_RPM = LIMITS["batch-jobs"]["requests_per_min"]
CHAT_BUDGET = LIMITS["chat-app"]["daily_usd"]


# ------------------------------------------------------------------ helpers

class Metrics:
    """Parsed Prometheus text: sum samples by name and label filters."""

    def __init__(self, text: str):
        self.samples = [(s.name, s.labels, s.value)
                        for fam in text_string_to_metric_families(text) for s in fam.samples]

    def total(self, name: str, **match) -> float:
        return sum(v for n, labels, v in self.samples
                   if n == name and all(labels.get(k) in (want if isinstance(want, set) else {want})
                                        for k, want in match.items()))


def scrape(gw: httpx.Client) -> Metrics:
    return Metrics(gw.get("/metrics").text)


def prom_query(url: str, query: str) -> dict[tuple, float]:
    r = httpx.get(f"{url}/api/v1/query", params={"query": query}, timeout=10).json()
    return {tuple(sorted(x["metric"].items())): float(x["value"][1]) for x in r["data"]["result"]}


def pct(n: float, d: float) -> str:
    return f"{100 * n / d:.1f}%" if d else "n/a"


class Report:
    def __init__(self):
        self.lines: list[str] = []
        self.failures: list[str] = []

    def check(self, ok: bool, what: str, detail: str = "") -> bool:
        mark = "PASS" if ok else "FAIL"
        self.lines.append(f"| {mark} | {what} | {detail} |")
        print(f"  [{mark}] {what} {detail}")
        if not ok:
            self.failures.append(what)
        return ok

    def add(self, *lines: str):
        self.lines.extend(lines)


# ------------------------------------------------------------------ phases

def prepare(gw: httpx.Client) -> None:
    for team, limits in LIMITS.items():
        gw.put(f"/admin/teams/{team}/limits", json=limits).raise_for_status()
        gw.delete(f"/admin/teams/{team}/spend").raise_for_status()
    gw.put("/admin/providers/mock/simulate",
           json={"fail_rate": 0, "latency_ms": 50, "stream_fail_after": -1}).raise_for_status()
    for target in gw.get("/admin/providers").json():
        gw.post(f"/admin/providers/{target}/reset").raise_for_status()


def outage(gw: httpx.Client, start_after: float, length: float, log: list) -> threading.Thread:
    """Make mock/primary fail completely for `length` seconds, then recover and close its circuit."""
    def run():
        time.sleep(start_after)
        gw.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"})
        log.append(("outage_start", time.time()))
        time.sleep(length)
        gw.put("/admin/providers/mock/simulate", json={"fail_rate": 0.0, "model": "primary"})
        circuit = gw.get("/admin/providers").json()["mock/primary"]
        log.append(("circuit_before_recovery", circuit.get("circuit", circuit)))
        gw.post("/admin/providers/mock/primary/reset")
        log.append(("outage_end", time.time()))
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def run_k6(phase: str, k6_url: str, extra_env: dict) -> int:
    env = {"SCENARIO": phase, "GATEWAY_URL": k6_url, **extra_env}
    cmd = ["docker", "compose", "--profile", "loadtest", "run", "--rm", "--quiet-pull"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd += ["k6"]
    print(f"\n=== {phase}: {' '.join(c for c in cmd if not c.startswith('DEV_KEY'))}")
    proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, encoding="utf-8", errors="replace")
    out = proc.stdout.strip().splitlines()
    summary_start = next((i for i, line in enumerate(out) if line.startswith("scenario=")), len(out))
    print("\n".join(out[summary_start:]))
    if proc.returncode not in (0, 99):          # 99 = a threshold failed; reported below
        print(proc.stdout[-3000:], proc.stderr[-3000:])
        raise SystemExit(f"k6 failed with exit code {proc.returncode}")
    return proc.returncode


def k6_counts(data: dict) -> dict[tuple[str, str], int]:
    out = {}
    for team in TEAMS:
        for status in ("200", "402", "429", "503", "other"):
            met = data["metrics"].get(f"resp_{team.replace('-', '_')}_{status}")
            out[(team, status)] = int(met["values"]["count"]) if met else 0
    return out


def k6_value(data: dict, metric: str, field: str = "count", default=0):
    met = data["metrics"].get(metric)
    return met["values"].get(field, default) if met else default


def run_phase(phase: str, args, gw: httpx.Client, rep: Report) -> dict:
    prepare(gw)
    before = scrape(gw)
    batch_avail = gw.get("/admin/teams/batch-jobs/usage").json()["rate_limits"]["team_requests_per_min"]["available_now"]
    t0 = time.time()
    events: list = []
    thread = None
    if phase == "steady":
        thread = outage(gw, args.outage_start, args.outage_length, events)

    # LT_* (not K6_*): k6 reads K6_VUS, K6_ITERATIONS... as its own options, overriding the scenarios
    extra = {"LT_RATE": args.rate, "LT_DURATION": f"{args.duration}s", "LT_ITERATIONS": args.iterations,
             "LT_VUS": args.vus}
    run_k6(phase, args.k6_url, extra)
    if thread:
        thread.join()
    elapsed = time.time() - t0
    after = scrape(gw)
    data = json.loads((RESULTS / f"k6-{phase}.json").read_text(encoding="utf-8"))
    counts = k6_counts(data)
    total = sum(counts.values())

    rep.add("", f"## Phase: {phase}", "",
            f"{total:,} requests in {data['state']['testRunDurationMs'] / 1000:.1f} s "
            f"({k6_value(data, 'http_reqs', 'rate'):.0f} req/s).", "",
            "| team | 200 | 402 budget | 429 rate limit | 503 shed (overloaded) | other |", "|---|---|---|---|---|---|")
    for team in TEAMS:
        rep.add(f"| {team} | " + " | ".join(f"{counts[(team, s)]:,}" for s in ("200", "402", "429", "503", "other")) + " |")

    lat = data["metrics"]["http_req_duration"]["values"]
    rep.add("", f"Client-side latency (includes the mock's {50} ms provider delay): "
                f"p50 {lat['med']:.1f} ms, p95 {lat['p(95)']:.1f} ms, p99 {lat['p(99)']:.1f} ms.", "")

    oh = data["metrics"].get("gateway_overhead_ms", {}).get("values")
    gw_count = after.total("gateway_overhead_seconds_count") - before.total("gateway_overhead_seconds_count")
    gw_sum = after.total("gateway_overhead_seconds_sum") - before.total("gateway_overhead_seconds_sum")
    under10 = (after.total("gateway_overhead_seconds_bucket", le="0.01")
               - before.total("gateway_overhead_seconds_bucket", le="0.01"))
    result = {"phase": phase, "counts": {f"{t}|{s}": n for (t, s), n in counts.items()}}
    if oh:
        result["overhead"] = oh
        rep.add(f"Gateway overhead (non-streaming, per request, from `X-Gateway-Overhead-Ms`): "
                f"p50 **{oh['med']:.2f} ms**, p95 {oh['p(95)']:.2f} ms, p99 {oh['p(99)']:.2f} ms, "
                f"mean {oh['avg']:.2f} ms; {pct(under10, gw_count)} of requests under 10 ms "
                f"(gateway histogram).", "")

    rep.add("| result | check | detail |", "|---|---|---|")

    # 1. every response is accounted for, and the gateway's counters agree with k6 exactly
    rep.check(counts_ok_all(counts),
              "No unexpected errors (only 200/402/429/503-overloaded)", f"other={sum(counts[(t, 'other')] for t in TEAMS)}")
    mismatches = []
    for team in TEAMS:
        for status, labels in STATUS_MAP.items():
            g = after.total("gateway_requests_total", team=team, status=labels) - \
                before.total("gateway_requests_total", team=team, status=labels)
            if int(g) != counts[(team, status)]:
                mismatches.append(f"{team}/{status}: k6 {counts[(team, status)]} vs gateway {int(g)}")
    rep.check(not mismatches, "Gateway request counters match k6 exactly (per team and status)",
              "; ".join(mismatches) or f"{total:,} requests, {len(TEAMS) * len(STATUS_MAP)} series")

    # 2. data integrity
    corrupt = k6_value(data, "streams_corrupt") + k6_value(data, "bodies_corrupt")
    rep.check(corrupt == 0, "No corrupted or mixed-up responses",
              f"{k6_value(data, 'streams_ok'):,} streams + non-streaming bodies verified word for word")

    acct = (after.total("gateway_errors_total", type="accounting_failed")
            - before.total("gateway_errors_total", type="accounting_failed"))
    rep.check(acct == 0, "Every request's cost and tokens were settled", f"accounting failures: {int(acct)}")
    shed = sum(counts[(t, "503")] for t in TEAMS)
    if shed:
        rep.add(f"| info | Load shedding | {shed:,} requests ({pct(shed, total)}) rejected at once with "
                f"503 + Retry-After because the event loop was saturated |")

    # 3. rate limit accuracy: batch-jobs may get at most what was in the bucket plus the refill
    if phase != "baseline":
        allowed = counts[("batch-jobs", "200")] + counts[("batch-jobs", "402")]
        bound = batch_avail + BATCH_RPM / 60 * elapsed
        demand = allowed + counts[("batch-jobs", "429")]
        rep.check(allowed <= math.ceil(bound) and allowed >= min(demand, batch_avail),
                  f"Rate limit holds under load (batch-jobs {BATCH_RPM} req/min)",
                  f"allowed {allowed} of {demand}; ceiling {bound:.0f} "
                  f"(= {batch_avail} in bucket + {BATCH_RPM}/min x {elapsed:.0f} s); used {pct(allowed, bound)} of ceiling")
        result["rate_limit"] = {"allowed": allowed, "demand": demand, "ceiling": bound}

    # 4. budget cap: chat-app never spends more than its budget, and is blocked when it runs out
    if phase != "baseline":
        budget = gw.get("/admin/teams/chat-app/usage").json()["budget"]
        blocked = counts[("chat-app", "402")]
        # Never overspent. Requests in flight hold a worst-case reservation, so under heavy
        # concurrency a team is blocked a little before its *settled* spend reaches 100%.
        rep.check(budget["spent_usd"] <= CHAT_BUDGET and (blocked == 0 or budget["spent_usd"] >= 0.8 * CHAT_BUDGET),
                  f"Budget cap holds (chat-app ${CHAT_BUDGET}/day)",
                  f"spent ${budget['spent_usd']:.4f} of ${CHAT_BUDGET} ({budget['used_pct']}%), "
                  + (f"{blocked:,} requests blocked with 402 once spent + in-flight reservations reached the cap" if blocked
                     else "budget not used up in this phase, so nothing blocked"))
        result["budget"] = budget

    # 5. fallback under a simulated outage
    if phase == "steady":
        backup = k6_value(data, "served_by_backup")
        fb = (after.total("gateway_fallbacks_total", tier="tier-mock")
              - before.total("gateway_fallbacks_total", tier="tier-mock"))
        opened = (after.total("gateway_circuit_transitions_total", model="primary", to_state="open")
                  - before.total("gateway_circuit_transitions_total", model="primary", to_state="open"))
        skipped = (after.total("gateway_provider_attempts_total", model="primary", outcome="skipped_circuit_open")
                   - before.total("gateway_provider_attempts_total", model="primary", outcome="skipped_circuit_open"))
        retries = after.total("gateway_retries_total", model="primary") - before.total("gateway_retries_total", model="primary")
        rep.check(backup > 0 and counts_ok_all(counts) and int(fb) == backup,
                  "Fallback during the outage: every request still answered",
                  f"{backup:,} requests served by mock/backup (gateway counter: {int(fb):,}); 0 failed")
        rep.check(opened >= 1 and skipped > 0,
                  "Circuit breaker opened and skipped the dead provider",
                  f"opened {int(opened)}x; {int(skipped):,} calls skipped instead of waiting on retries "
                  f"(only {int(retries)} retries were spent before it opened)")
        circuit = next((v for k, v in events if k == "circuit_before_recovery"), None)
        rep.add(f"| info | Outage window | mock/primary failed for {args.outage_length} s starting "
                f"{args.outage_start} s in; circuit before recovery: `{json.dumps(circuit)}` |")
        result["fallback"] = {"backup": backup, "gateway_fallbacks": fb, "circuit_opened": opened, "skipped": skipped}

    # 6. dashboards: Prometheus (what Grafana reads) agrees with the gateway's own counters
    if args.prometheus_url:
        time.sleep(args.scrape_wait)
        now = scrape(gw)
        prom = prom_query(args.prometheus_url, "sum by (team, status) (gateway_requests_total)")
        diffs = []
        for key, value in prom.items():
            labels = dict(key)
            local = now.total("gateway_requests_total", team=labels.get("team"), status=labels.get("status"))
            if int(local) != int(value):
                diffs.append(f"{labels}: prometheus {int(value)} vs gateway {int(local)}")
        prom_total = sum(prom.values())
        rep.check(not diffs and prom_total == now.total("gateway_requests_total"),
                  "Dashboards are accurate: Prometheus matches the gateway",
                  "; ".join(diffs) or f"{int(prom_total):,} requests across {len(prom)} series, identical")
    return result


def counts_ok_all(counts) -> bool:
    return sum(counts[(t, "other")] for t in TEAMS) == 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--phases", nargs="+", default=["baseline", "steady", "spike"],
                   choices=["baseline", "steady", "spike"])
    p.add_argument("--gateway-url", default="http://localhost:8000", help="for this script")
    p.add_argument("--k6-url", default="http://gateway:8000", help="as seen from the k6 container")
    p.add_argument("--prometheus-url", default="http://localhost:9090", help="'' to skip")
    p.add_argument("--rate", type=int, default=100, help="steady: requests per second")
    p.add_argument("--duration", type=int, default=60, help="steady: seconds")
    p.add_argument("--iterations", type=int, default=5000, help="spike: total requests")
    p.add_argument("--vus", type=int, default=500, help="spike: concurrent clients")
    p.add_argument("--outage-start", type=float, default=20)
    p.add_argument("--outage-length", type=float, default=20)
    p.add_argument("--scrape-wait", type=float, default=12)
    args = p.parse_args()

    env = parse_env(read_text(ENV)[0])
    RESULTS.mkdir(parents=True, exist_ok=True)
    gw = httpx.Client(base_url=args.gateway_url, timeout=30,
                      headers={"X-Admin-Key": env["ADMIN_API_KEY"], "X-Admin-User": "loadtest"})
    health = gw.get("/health").json()
    print(f"gateway {health['version']} at {args.gateway_url}: {health['status']}")

    rep = Report()
    rep.add("# Load test report", "",
            f"Run {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC against gateway {health['version']} "
            f"({args.gateway_url}). Generated by `loadtest/run.py`; raw k6 output in `loadtest/results/`.", "",
            "All traffic uses `tier-mock` (mock/primary -> mock/backup, 50 ms simulated provider latency), "
            "so the numbers measure the gateway, not an LLM. Mixed traffic: search-team 40% (high priority, "
            "25% streaming), batch-jobs 35% (low priority, rate-limited to "
            f"{BATCH_RPM}/min), chat-app 25% (normal priority, 30% streaming, ${CHAT_BUDGET}/day budget).")
    results = []
    try:
        for phase in args.phases:
            results.append(run_phase(phase, args, gw, rep))
    finally:
        reset_state(args.gateway_url)

    total = sum(sum(r["counts"].values()) for r in results)
    rep.lines[4:4] = [f"**{total:,} requests in total. "
                      + ("All checks passed.**" if not rep.failures else
                         f"{len(rep.failures)} check(s) failed: {', '.join(rep.failures)}.**"), ""]
    (RESULTS / "REPORT.md").write_text("\n".join(rep.lines) + "\n", encoding="utf-8")
    (RESULTS / "results.json").write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    print(f"\nreport: {RESULTS / 'REPORT.md'}")
    sys.exit(1 if rep.failures else 0)


if __name__ == "__main__":
    main()
