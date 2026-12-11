"""One-command demo setup: API keys for every team, an admin key, and a clean demo state.

    python scripts/setup_demo.py                  # keys + .env (works offline)
    python scripts/setup_demo.py --reset          # also reset limits/spend/circuits on a running gateway
    python scripts/setup_demo.py --rotate         # issue new keys for every team

What it does
  1. Creates .env from .env.example if it is missing.
  2. Sets ADMIN_API_KEY to a random value if it is unset or still 'change-me'.
  3. For each team in config/gateway.yaml, keeps the key in .env (DEV_KEY_<TEAM>) if its
     hash matches the config, otherwise issues a new key and writes its hash to the config.
     Re-running it is safe: nothing changes when everything already matches.
  4. With --reset: clears limit overrides and spend for every team, turns off mock failure
     simulation and closes all circuits, so a reviewer starts from a known state.

Restart the gateway after keys change (the config is read at start-up).
"""
import argparse
import os
import re
import secrets
import sys
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway.auth import hash_key  # noqa: E402

CONFIG = ROOT / "config" / "gateway.yaml"
ENV = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"


def env_name(team: str) -> str:
    return "DEV_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", team).upper()


def read_text(path: Path) -> tuple[str, bool]:
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw.decode("utf-8-sig"), bom


def write_text(path: Path, text: str, bom: bool = False) -> None:
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))


def parse_env(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def set_env(text: str, name: str, value: str) -> str:
    nl = "\r\n" if "\r\n" in text else "\n"
    pattern = re.compile(rf"^{re.escape(name)}\s*=.*$", re.M)
    if pattern.search(text):
        return pattern.sub(lambda _: f"{name}={value}", text, count=1)
    if text and not text.endswith(("\n", "\r")):
        text += nl
    return text + f"{name}={value}{nl}"


def set_team_hash(text: str, team: str, new_hash: str) -> str:
    # the api_key_hash line inside this team's block (team names are 2-space indented under teams:)
    pattern = re.compile(
        rf'(^  {re.escape(team)}:\s*\r?\n(?:(?:    |\s*\r?\n).*\r?\n)*?    api_key_hash:\s*")([^"]*)(")', re.M)
    text, n = pattern.subn(lambda m: m.group(1) + new_hash + m.group(3), text, count=1)
    if n != 1:
        raise SystemExit(f"Could not find api_key_hash for team '{team}' in {CONFIG}")
    return text


def setup_keys(rotate: bool) -> dict[str, str]:
    if not ENV.exists():
        write_text(ENV, ENV_EXAMPLE.read_text(encoding="utf-8-sig"))
        print(f"created {ENV.name} from {ENV_EXAMPLE.name}")
    env_text, env_bom = read_text(ENV)
    env = parse_env(env_text)
    cfg_text, cfg_bom = read_text(CONFIG)
    teams = yaml.safe_load(cfg_text)["teams"]

    if env.get("ADMIN_API_KEY", "change-me") in ("", "change-me") or rotate:
        env_text = set_env(env_text, "ADMIN_API_KEY", secrets.token_hex(24))
        print("ADMIN_API_KEY: new random key written to .env")

    keys = {}
    for team, tcfg in teams.items():
        name = env_name(team)
        key = env.get(name, "")
        if key and not rotate and hash_key(key) == tcfg.get("api_key_hash"):
            print(f"{team:<14} key in .env matches config ({name})")
        else:
            key = f"gw_{team}_{secrets.token_urlsafe(24)}"
            cfg_text = set_team_hash(cfg_text, team, hash_key(key))
            env_text = set_env(env_text, name, key)
            print(f"{team:<14} NEW key -> .env {name}; hash -> config/gateway.yaml")
        keys[team] = key

    write_text(ENV, env_text, env_bom)
    write_text(CONFIG, cfg_text, cfg_bom)
    # sanity check: the config still parses and every key resolves to its team
    check = yaml.safe_load(read_text(CONFIG)[0])["teams"]
    assert all(hash_key(keys[t]) == check[t]["api_key_hash"] for t in keys)
    return keys


def reset_state(url: str) -> None:
    admin = parse_env(read_text(ENV)[0])["ADMIN_API_KEY"]
    h = {"X-Admin-Key": admin, "X-Admin-User": "setup_demo"}
    with httpx.Client(base_url=url, headers=h, timeout=10) as c:
        try:
            teams = c.get("/admin/teams").raise_for_status().json()
        except httpx.HTTPError as e:
            raise SystemExit(f"Gateway not reachable at {url} ({e}). Start it, or drop --reset.")
        for team in teams:
            c.delete(f"/admin/teams/{team}/limits").raise_for_status()
            c.delete(f"/admin/teams/{team}/spend").raise_for_status()
        c.put("/admin/providers/mock/simulate",
              json={"fail_rate": 0, "latency_ms": 50, "stream_fail_after": -1}).raise_for_status()
        for target in c.get("/admin/providers").json():
            c.post(f"/admin/providers/{target}/reset").raise_for_status()
    print(f"reset limits, spend, mock simulation and circuits on {url}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rotate", action="store_true", help="issue new keys for every team and the admin")
    p.add_argument("--reset", action="store_true", help="reset demo state on a running gateway")
    p.add_argument("--url", default=os.environ.get("GATEWAY_URL", "http://localhost:8000"))
    args = p.parse_args()

    keys = setup_keys(args.rotate)
    if args.reset:
        reset_state(args.url)

    first = next(iter(keys))
    print("\nTry it (PowerShell):")
    print(f'  $k = (Select-String "^{env_name(first)}=" .env).Line.Split("=",2)[1]')
    print(f'  curl.exe -s {args.url}/v1/chat -H "Authorization: Bearer $k" -H "Content-Type: application/json" '
          '-d \'{"model":"tier-mock","messages":[{"role":"user","content":"hi"}]}\'')
    print("\nTeams: " + ", ".join(f"{t} ({yaml.safe_load(read_text(CONFIG)[0])['teams'][t].get('priority', 'normal')})"
                                  for t in keys))
    print("Restart the gateway if any key changed.")


if __name__ == "__main__":
    main()
