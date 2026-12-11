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


@router.get("/audit")
async def audit_log(request: Request, limit: int = Query(50, ge=1, le=1000), _: str = Depends(require_admin)):
    return {"entries": await policy.read_audit(request.app.state.redis, limit)}
