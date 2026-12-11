"""Admin API: view usage, change limits and budgets without a restart, read the audit log.

Auth: header `X-Admin-Key: <ADMIN_API_KEY>`. Optional `X-Admin-User: <name>` is recorded
in the audit log. The API is disabled while ADMIN_API_KEY is unset or still 'change-me'.
"""
import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from gateway.errors import GatewayError
from gateway.limits import policy

router = APIRouter(prefix="/admin", tags=["admin"])


async def require_admin(request: Request, x_admin_key: str | None = Header(default=None),
                        x_admin_user: str | None = Header(default=None)) -> str:
    expected = request.app.state.settings.admin_api_key
    if not expected or expected == "change-me":
        raise GatewayError(503, "admin_disabled", "Admin API is disabled: set ADMIN_API_KEY in .env")
    if not x_admin_key or not hmac.compare_digest(x_admin_key, expected):
        raise GatewayError(401, "authentication_error", "Missing or invalid X-Admin-Key")
    return (x_admin_user or "admin")[:64]


class LimitsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests_per_min: int | None = Field(None, gt=0)
    tokens_per_min: int | None = Field(None, gt=0)
    monthly_usd: float | None = Field(None, ge=0)
    daily_usd: float | None = Field(None, ge=0)
    warn_at: float | None = Field(None, gt=0, le=1)
    priority: Literal["high", "normal", "low"] | None = None


def _team_cfg(request: Request, team_id: str) -> dict:
    cfg = request.app.state.gateway_config["teams"].get(team_id)
    if cfg is None:
        raise GatewayError(404, "not_found", f"Unknown team '{team_id}'")
    return cfg


@router.get("/teams")
async def list_teams(request: Request, _: str = Depends(require_admin)):
    redis = request.app.state.redis
    out = {}
    for team_id, cfg in request.app.state.gateway_config["teams"].items():
        limits = await policy.effective_limits(redis, team_id, cfg)
        out[team_id] = {"allowed_models": cfg.get("allowed_models", []), **limits.to_dict()}
    return out


@router.get("/teams/{team_id}/usage")
async def team_usage(team_id: str, request: Request, _: str = Depends(require_admin)):
    state = request.app.state
    cfg = _team_cfg(request, team_id)
    limits = await policy.effective_limits(state.redis, team_id, cfg)

    rate = {}
    for b in state.enforcer.buckets(team_id, limits, est_tokens=0):
        if b.name.startswith("team_"):
            rate[b.name] = {"limit": int(b.per_min), "available_now": await state.limiter.peek(b)}

    return {
        "team": team_id,
        "priority": limits.priority,
        "rate_limits": rate,
        "budget": await state.budgets.status(team_id, limits.budget),
        "overrides": await policy.get_overrides(state.redis, team_id),
    }


@router.put("/teams/{team_id}/limits")
async def update_limits(team_id: str, body: LimitsUpdate, request: Request, actor: str = Depends(require_admin)):
    cfg = _team_cfg(request, team_id)
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise GatewayError(400, "invalid_request", "No changes given")
    if "monthly_usd" in changes and "daily_usd" in changes:
        raise GatewayError(400, "invalid_request", "Set either monthly_usd or daily_usd, not both")
    limits = await policy.set_overrides(request.app.state.redis, team_id, cfg, changes, actor)
    return {"team": team_id, "effective_limits": limits.to_dict()}


@router.delete("/teams/{team_id}/limits")
async def reset_limits(team_id: str, request: Request, actor: str = Depends(require_admin)):
    cfg = _team_cfg(request, team_id)
    limits = await policy.clear_overrides(request.app.state.redis, team_id, cfg, actor)
    return {"team": team_id, "effective_limits": limits.to_dict()}


@router.delete("/teams/{team_id}/spend")
async def reset_spend(team_id: str, request: Request, actor: str = Depends(require_admin)):
    """Zero the team's spend for the current day and month (demos, load tests, refunds)."""
    _team_cfg(request, team_id)
    state = request.app.state
    before = await state.budgets.reset_spend(team_id)
    await policy.audit(state.redis, actor, "reset_spend", team_id, {"spent_usd": before},
                       {"spent_usd": {k: 0 for k in before}})
    return {"team": team_id, "previous_spend_usd": before}


# ------------------------------------------------------------------ providers (Phase 3)

@router.get("/providers")
async def providers_status(request: Request, _: str = Depends(require_admin)):
    """Health, circuit state, error rate and latency percentiles for every provider/model target."""
    return request.app.state.router.status()


@router.get("/providers/history")
async def providers_history(request: Request, limit: int = Query(50, ge=1, le=500),
                            _: str = Depends(require_admin)):
    """Circuit and health state changes, newest first: for post-incident analysis."""
    return {"entries": await request.app.state.router.history(limit)}


@router.post("/providers/{target:path}/reset")
async def reset_circuit(target: str, request: Request, actor: str = Depends(require_admin)):
    r = request.app.state.router
    if target not in r.all_targets():
        raise GatewayError(404, "not_found", f"Unknown target '{target}'")
    before = r.breaker(target).snapshot()
    await r.reset(target, actor)
    await policy.audit(request.app.state.redis, actor, "reset_circuit", target, before,
                       r.breaker(target).snapshot(), kind="provider")
    return {target: r.status()[target]}


class MockSimulation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fail_rate: float | None = Field(None, ge=0, le=1)
    model: str | None = Field(None, description="Apply fail_rate to this mock model only")
    latency_ms: float | None = Field(None, ge=0, le=60_000)
    stream_fail_after: int | None = Field(None, ge=-1, description="Break streams after N chunks; -1 = off")


@router.put("/providers/mock/simulate")
async def simulate_mock(body: MockSimulation, request: Request, actor: str = Depends(require_admin)):
    """Make the mock provider slow or failing, to demonstrate retries, fallback and circuit breakers."""
    mock = request.app.state.providers.get("mock")
    if mock is None:
        raise GatewayError(404, "not_found", "The mock provider is not configured")
    before = mock.settings()
    if body.fail_rate is not None:
        if body.model:
            mock.model_fail_rates[body.model] = body.fail_rate
        else:
            mock.fail_rate = body.fail_rate
            mock.model_fail_rates.clear()
    if body.latency_ms is not None:
        mock.latency_ms = body.latency_ms
    if body.stream_fail_after is not None:
        mock.stream_fail_after = None if body.stream_fail_after < 0 else body.stream_fail_after
    await policy.audit(request.app.state.redis, actor, "simulate", "mock", before, mock.settings(), kind="provider")
    return mock.settings()


@router.get("/audit")
async def audit_log(request: Request, limit: int = Query(50, ge=1, le=1000), _: str = Depends(require_admin)):
    return {"entries": await policy.read_audit(request.app.state.redis, limit)}
