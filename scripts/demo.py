"""Drive the live demo: background traffic plus one command per scene.

    python scripts/demo.py traffic              # steady mixed traffic until Ctrl+C (keep it running)
    python scripts/demo.py flood                # batch-jobs floods: it gets 429s, search-team does not
    python scripts/demo.py outage --seconds 60  # mock/primary fails: fallback, circuit opens, recovers
    python scripts/demo.py budget               # chat-app crosses 80% (warning) then 100% (402)
    python scripts/demo.py reset                # everything back to config defaults

Open Grafana (http://localhost:3000, folder "LLM Gateway") next to the terminal.
See docs/DEMO.md for the full video script.
"""
import argparse
import asyncio
import random
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.setup_demo import ENV, env_name, parse_env, read_text, reset_state  # noqa: E402

E = parse_env(read_text(ENV)[0])
TEAMS = {"search-team": 0.5, "batch-jobs": 0.3, "chat-app": 0.2}


def team_headers(team: str) -> dict:
    return {"Authorization": f"Bearer {E[env_name(team)]}"}


def admin(url: str) -> httpx.Client:
    return httpx.Client(base_url=url, timeout=10,
                        headers={"X-Admin-Key": E["ADMIN_API_KEY"], "X-Admin-User": "demo"})


def body(text: str, stream: bool = False) -> dict:
    return {"model": "tier-mock", "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": text}]}


async def send(c: httpx.AsyncClient, team: str, stats: dict, stream: bool = False) -> None:
    try:
        r = await c.post("/v1/chat", json=body(f"demo {random.randint(0, 10**6)}", stream), headers=team_headers(team))
        code = str(r.status_code)
        if r.status_code == 200 and r.headers.get("x-gateway-fallback") == "true":
            code = "200 (fallback)"
    except httpx.HTTPError:
        code = "connection error"
    stats.setdefault(team, {}).setdefault(code, 0)
    stats[team][code] += 1


def show(stats: dict, title: str) -> None:
    line = " | ".join(f"{t}: " + ", ".join(f"{k}x{v}" for k, v in sorted(s.items())) for t, s in stats.items())
    print(f"\r{title} {line}"[:200].ljust(200), end="", flush=True)


async def traffic(url: str, rps: float) -> None:
    stats: dict = {}
    async with httpx.AsyncClient(base_url=url, timeout=30) as c:
        tasks = set()
        while True:
            team = random.choices(list(TEAMS), weights=list(TEAMS.values()))[0]
            t = asyncio.create_task(send(c, team, stats, stream=random.random() < 0.2))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            show(stats, "traffic")
            await asyncio.sleep(random.expovariate(rps))


async def flood(url: str, n: int) -> None:
    stats: dict = {}
    async with httpx.AsyncClient(base_url=url, timeout=30) as c:
        await asyncio.gather(*(send(c, "batch-jobs", stats) for _ in range(n)),
                             *(send(c, "search-team", stats) for _ in range(n // 10)))
    show(stats, "flood")
    print("\nbatch-jobs hit its own limit (429 + Retry-After); search-team was not affected.")


def outage(url: str, seconds: int) -> None:
    with admin(url) as a:
        a.put("/admin/providers/mock/simulate", json={"fail_rate": 1.0, "model": "primary"}).raise_for_status()
        print(f"mock/primary is DOWN for {seconds}s: requests fall back to mock/backup, the circuit opens.")
        end = time.time() + seconds
        served: dict[str, int] = {}
        with httpx.Client(base_url=url, timeout=30) as c:
            while time.time() < end:
                # a little traffic of its own, so the scene works without `demo.py traffic`
                for _ in range(3):
                    r = c.post("/v1/chat", json=body("outage demo"), headers=team_headers("search-team"))
                    k = f"{r.status_code} via {r.headers.get('x-gateway-model', '-')}"
                    served[k] = served.get(k, 0) + 1
                st = a.get("/admin/providers").json()["mock/primary"]
                print(f"\r  mock/primary: status={st['status']:<8} circuit={st['circuit']['state']:<9} "
                      f"responses: {served}  {int(end - time.time()):>3}s left   ", end="", flush=True)
                time.sleep(1)
        a.put("/admin/providers/mock/simulate", json={"fail_rate": 0.0, "model": "primary"}).raise_for_status()
        print("\nmock/primary is back. The circuit closes after its cooldown and a successful trial request")
        print("(or now: POST /admin/providers/mock/primary/reset).")


async def budget(url: str) -> None:
    with admin(url) as a:
        a.delete("/admin/teams/chat-app/spend").raise_for_status()
        a.put("/admin/teams/chat-app/limits", json={"daily_usd": 1.0, "requests_per_min": 10_000}).raise_for_status()
    print("chat-app budget set to $1.00/day. Spending it (mock prices are deliberately high)...")
    async with httpx.AsyncClient(base_url=url, timeout=30) as c:
        warned = False
        for i in range(200):
            r = await c.post("/v1/chat", json=body(f"budget demo {i}"), headers=team_headers("chat-app"))
            if r.status_code == 402:
                print(f"\n  402 after {i} requests: {r.json()['error']['message']}")
                break
            if "x-budget-warning" in r.headers and not warned:
                warned = True
                print(f"\n  warning: {r.headers['x-budget-warning']}  (Slack alert: TeamBudgetNearCap)")
            print(f"\r  spent ${float(r.headers.get('x-budget-spent-usd', 0)):.4f} of $1.00", end="", flush=True)
    print("Reset with: python scripts/demo.py reset")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scene", choices=["traffic", "flood", "outage", "budget", "reset"])
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--rps", type=float, default=20, help="traffic: requests per second")
    p.add_argument("--seconds", type=int, default=60, help="outage: how long")
    p.add_argument("--requests", type=int, default=300, help="flood: how many")
    args = p.parse_args()
    try:
        if args.scene == "traffic":
            asyncio.run(traffic(args.url, args.rps))
        elif args.scene == "flood":
            asyncio.run(flood(args.url, args.requests))
        elif args.scene == "outage":
            outage(args.url, args.seconds)
        elif args.scene == "budget":
            asyncio.run(budget(args.url))
        else:
            reset_state(args.url)
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
