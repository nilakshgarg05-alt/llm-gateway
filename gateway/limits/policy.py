"""Effective per-team limits = YAML config + admin overrides stored in Redis.

Overrides live in Redis so a change applies at once on every gateway replica,
with no restart or redeploy. Every change is written to an audit log.
"""
import json
import time
from dataclasses import asdict, dataclass

AUDIT_KEY = "gw:audit"
AUDIT_MAX = 1000
PRIORITIES = ("high", "normal", "low")


def overrides_key(team_id: str) -> str:
    return f"gw:overrides:{team_id}"


@dataclass
class EffectiveLimits:
    requests_per_min: int | None
    tokens_per_min: int | None
    budget: dict | None
    priority: str

    def to_dict(self) -> dict:
        return asdict(self)


def merge(team_cfg: dict, ov: dict) -> EffectiveLimits:
    rl = dict(team_cfg.get("rate_limit") or {})
    budget = dict(team_cfg.get("budget") or {}) or None

    for k in ("requests_per_min", "tokens_per_min"):
        if k in ov:
            rl[k] = ov[k]
    if "monthly_usd" in ov or "daily_usd" in ov:
        warn_at = (budget or {}).get("warn_at", 0.8)
        budget = {"monthly_usd": ov["monthly_usd"]} if "monthly_usd" in ov else {"daily_usd": ov["daily_usd"]}
        budget["warn_at"] = warn_at
    if "warn_at" in ov and budget:
        budget["warn_at"] = ov["warn_at"]

    return EffectiveLimits(
        requests_per_min=rl.get("requests_per_min"),
        tokens_per_min=rl.get("tokens_per_min"),
        budget=budget,
        priority=ov.get("priority", team_cfg.get("priority", "normal")),
    )


async def get_overrides(redis, team_id: str) -> dict:
    raw = await redis.get(overrides_key(team_id))
    return json.loads(raw) if raw else {}


async def effective_limits(redis, team_id: str, team_cfg: dict) -> EffectiveLimits:
    return merge(team_cfg, await get_overrides(redis, team_id))


async def audit(redis, actor: str, action: str, subject: str, before: dict, after: dict,
                kind: str = "team") -> dict:
    """Append to the audit log. `kind` names what was changed: "team" or "provider"."""
    entry = {"ts": time.time(), "actor": actor, "action": action, kind: subject,
             "before": before, "after": after}
    await redis.lpush(AUDIT_KEY, json.dumps(entry))
    await redis.ltrim(AUDIT_KEY, 0, AUDIT_MAX - 1)
    return entry


async def set_overrides(redis, team_id: str, team_cfg: dict, changes: dict, actor: str) -> EffectiveLimits:
    before = await get_overrides(redis, team_id)
    after = dict(before)
    # monthly and daily budgets are alternatives: setting one removes the other
    if "monthly_usd" in changes:
        after.pop("daily_usd", None)
    if "daily_usd" in changes:
        after.pop("monthly_usd", None)
    after.update(changes)

    await redis.set(overrides_key(team_id), json.dumps(after))
    await audit(redis, actor, "set_limits", team_id,
                merge(team_cfg, before).to_dict(), merge(team_cfg, after).to_dict())
    return merge(team_cfg, after)


async def clear_overrides(redis, team_id: str, team_cfg: dict, actor: str) -> EffectiveLimits:
    before = await get_overrides(redis, team_id)
    await redis.delete(overrides_key(team_id))
    await audit(redis, actor, "clear_limits", team_id,
                merge(team_cfg, before).to_dict(), merge(team_cfg, {}).to_dict())
    return merge(team_cfg, {})


async def read_audit(redis, limit: int = 50) -> list[dict]:
    return [json.loads(x) for x in await redis.lrange(AUDIT_KEY, 0, limit - 1)]
