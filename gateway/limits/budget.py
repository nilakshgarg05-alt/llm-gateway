"""Per-team spending budgets.

Money is stored as integer micro-dollars (1 USD = 1,000,000) so Redis INCRBY stays exact.
Flow: reserve the worst-case cost before the call -> settle to the real cost afterwards.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from math import ceil

from gateway.errors import GatewayError
from gateway.limits.rate_limiter import _lua
from gateway.observability import metrics as m
from gateway.observability.logging import log_event

MICRO = 1_000_000


class Pricing:
    """USD per 1M tokens, keyed 'provider/model' with optional 'provider/*' wildcard."""

    def __init__(self, cfg: dict | None):
        self.models: dict[str, dict] = (cfg or {}).get("models", {})
        self._warned: set[str] = set()

    def price(self, provider: str, model: str) -> tuple[float, float]:
        p = self.models.get(f"{provider}/{model}") or self.models.get(f"{provider}/*")
        if p is None:
            if f"{provider}/{model}" not in self._warned:
                self._warned.add(f"{provider}/{model}")
                log_event("pricing_missing", target=f"{provider}/{model}", note="treated as free")
            return 0.0, 0.0
        return float(p["input"]), float(p["output"])

    def cost_micro(self, provider: str, model: str, input_tokens: int, output_tokens: int) -> int:
        # $ per 1M tokens == micro-dollars per token
        p_in, p_out = self.price(provider, model)
        return ceil(input_tokens * p_in + output_tokens * p_out)


@dataclass
class Period:
    name: str        # "monthly" | "daily"
    id: str          # "2026-12" | "2026-12-11"
    limit_usd: float
    ttl_s: int


def budget_period(budget_cfg: dict, now: datetime) -> Period | None:
    if "daily_usd" in budget_cfg:
        return Period("daily", now.strftime("%Y-%m-%d"), float(budget_cfg["daily_usd"]), 2 * 86400)
    if "monthly_usd" in budget_cfg:
        return Period("monthly", now.strftime("%Y-%m"), float(budget_cfg["monthly_usd"]), 35 * 86400)
    return None


@dataclass
class Reservation:
    team_id: str
    key: str
    period: Period
    reserved_micro: int
    spent_after_micro: int   # spend including this reservation
    warn_at: float

    @property
    def limit_micro(self) -> int:
        return int(self.period.limit_usd * MICRO)


class BudgetManager:
    def __init__(self, redis, pricing: Pricing, now: Callable[[], datetime] | None = None):
        self.redis = redis
        self.pricing = pricing
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._reserve = redis.register_script(_lua("budget_reserve.lua"))

    @staticmethod
    def spend_key(team_id: str, period: Period) -> str:
        return f"gw:spend:{team_id}:{period.id}"

    async def reserve(self, team_id: str, budget_cfg: dict | None, candidates: list[tuple[str, str]],
                      est_input_tokens: int, max_output_tokens: int) -> Reservation | None:
        """`candidates` are the (provider, model) pairs that may serve the request (fallback chain).
        The most expensive one is reserved; settle() charges the one that actually served it."""
        period = budget_period(budget_cfg or {}, self.now())
        if period is None:
            return None  # team has no budget

        key = self.spend_key(team_id, period)
        worst_case = max(self.pricing.cost_micro(p, m, est_input_tokens, max_output_tokens)
                         for p, m in candidates)
        limit = int(period.limit_usd * MICRO)
        allowed, spent = await self._reserve(keys=[key], args=[limit, worst_case, period.ttl_s])
        spent = int(spent)
        m.BUDGET_LIMIT.labels(team_id, period.name).set(period.limit_usd)
        if not allowed:
            m.BUDGET_SPENT.labels(team_id, period.name).set(spent / MICRO)

        if not allowed:
            log_event("budget_blocked", team=team_id, period=period.id,
                      spent_usd=spent / MICRO, limit_usd=period.limit_usd, needed_usd=worst_case / MICRO)
            raise GatewayError(
                402, "budget_exceeded",
                f"Team '{team_id}' {period.name} budget of ${period.limit_usd:.2f} is used up or too low "
                f"for this request (spent ${spent / MICRO:.4f}, this request may cost up to "
                f"${worst_case / MICRO:.4f}). Resets next {'day' if period.name == 'daily' else 'month'} (UTC).",
                spent_usd=round(spent / MICRO, 6), limit_usd=period.limit_usd, period=period.id,
            )
        return Reservation(team_id, key, period, worst_case, spent,
                           float((budget_cfg or {}).get("warn_at", 0.8)))

    async def settle(self, res: Reservation, provider: str, model: str,
                     input_tokens: int, output_tokens: int) -> int:
        """Replace the reservation with the real cost. Returns the real cost in micro-dollars."""
        actual = self.pricing.cost_micro(provider, model, input_tokens, output_tokens)
        spent = int(await self.redis.incrby(res.key, actual - res.reserved_micro))
        m.BUDGET_SPENT.labels(res.team_id, res.period.name).set(spent / MICRO)
        await self._maybe_warn(res, spent)
        return actual

    async def release(self, res: Reservation) -> None:
        """The call failed: nothing was spent."""
        spent = int(await self.redis.incrby(res.key, -res.reserved_micro))
        m.BUDGET_SPENT.labels(res.team_id, res.period.name).set(spent / MICRO)

    async def _maybe_warn(self, res: Reservation, spent: int) -> None:
        if spent < res.warn_at * res.limit_micro:
            return
        # warn once per team per period, across all gateway replicas
        first = await self.redis.set(f"gw:budget_warned:{res.team_id}:{res.period.id}", 1,
                                     nx=True, ex=res.period.ttl_s)
        if first:
            log_event("budget_warning", team=res.team_id, period=res.period.id,
                      spent_usd=spent / MICRO, limit_usd=res.period.limit_usd,
                      used_pct=round(100 * spent / res.limit_micro, 1))

    async def reset_spend(self, team_id: str) -> dict:
        """Zero the current day's and month's spend (demos, tests, refunds). Returns the old values.
        Requests in flight still settle against the zeroed counter, so it may briefly show a
        small negative or positive drift; reset while the team is idle for exact numbers."""
        now = self.now()
        before = {}
        for cfg in ({"daily_usd": 0}, {"monthly_usd": 0}):
            period = budget_period(cfg, now)
            key = self.spend_key(team_id, period)
            before[period.name] = round(int(await self.redis.get(key) or 0) / MICRO, 6)
            await self.redis.delete(key, f"gw:budget_warned:{team_id}:{period.id}")
            m.BUDGET_SPENT.labels(team_id, period.name).set(0)
        return before

    async def status(self, team_id: str, budget_cfg: dict | None) -> dict | None:
        period = budget_period(budget_cfg or {}, self.now())
        if period is None:
            return None
        spent = int(await self.redis.get(self.spend_key(team_id, period)) or 0)
        return {
            "period": period.name,
            "period_id": period.id,
            "limit_usd": period.limit_usd,
            "spent_usd": round(spent / MICRO, 6),
            "used_pct": round(100 * spent / (period.limit_usd * MICRO), 2) if period.limit_usd else None,
            "warn_at": float((budget_cfg or {}).get("warn_at", 0.8)),
        }
