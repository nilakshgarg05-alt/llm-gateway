"""Admission control: rate limits + priority + budget before a request goes upstream,
and reconciliation afterwards.

    ticket = await enforcer.admit(...)      # may raise 400 / 429 / 402
    ... call the provider ...
    await enforcer.settle(ticket, usage)    # usage=None if the call failed
"""
from dataclasses import dataclass, field

from opentelemetry import trace

from gateway.errors import GatewayError
from gateway.observability import metrics as m
from gateway.observability.tracing import noop_tracer
from gateway.limits.budget import MICRO, BudgetManager, Reservation
from gateway.limits.policy import EffectiveLimits
from gateway.limits.rate_limiter import Bucket, RateLimiter
from gateway.observability.logging import log_event
from gateway.schemas import ChatRequest, Message, Usage

# Share of global capacity each priority must leave for higher priorities.
DEFAULT_RESERVE = {"high": 0.0, "normal": 0.1, "low": 0.3}


def estimate_input_tokens(messages: list[Message]) -> int:
    """Fast, provider-neutral estimate (~4 characters per token + per-message overhead).
    It only sizes the reservation: real usage from the provider is reconciled afterwards."""
    return sum(len(m.content) // 4 + 4 for m in messages) + 2


@dataclass
class Ticket:
    team_id: str
    est_tokens: int
    tpm_bucket: Bucket | None
    reservation: Reservation | None
    headers: dict[str, str] = field(default_factory=dict)
    settled: bool = False


class Enforcer:
    def __init__(self, limiter: RateLimiter, budgets: BudgetManager, global_cfg: dict | None = None,
                 tracer: trace.Tracer | None = None):
        self.limiter = limiter
        self.budgets = budgets
        self.tracer = tracer or noop_tracer()
        g = global_cfg or {}
        self.global_rpm = g.get("requests_per_min")
        self.reserve = {**DEFAULT_RESERVE, **(g.get("priority_reserve") or {})}

    def buckets(self, team_id: str, limits: EffectiveLimits, est_tokens: int) -> list[Bucket]:
        out = []
        if limits.requests_per_min:
            out.append(Bucket("team_requests_per_min", f"gw:rl:{team_id}:rpm", limits.requests_per_min, 1))
        if limits.tokens_per_min:
            out.append(Bucket("team_tokens_per_min", f"gw:rl:{team_id}:tpm", limits.tokens_per_min, est_tokens))
        if self.global_rpm:
            floor = self.global_rpm * self.reserve.get(limits.priority, 0.0)
            out.append(Bucket("global_capacity", "gw:rl:global:rpm", self.global_rpm, 1, floor))
        return out

    async def admit(self, team_id: str, limits: EffectiveLimits, req: ChatRequest,
                    candidates: list[tuple[str, str]]) -> Ticket:
        """`candidates`: the (provider, model) pairs the router may use for this request."""
        est_in = estimate_input_tokens(req.messages)
        est_tokens = est_in + req.max_tokens

        if limits.tokens_per_min and est_tokens > limits.tokens_per_min:
            raise GatewayError(400, "request_too_large",
                               f"Request may use ~{est_tokens} tokens, more than your limit of "
                               f"{limits.tokens_per_min} tokens/min. Lower max_tokens or shorten the input.")

        buckets = self.buckets(team_id, limits, est_tokens)
        with self.tracer.start_as_current_span("gateway.rate_limit_check", attributes={
                "gateway.team": team_id, "gateway.priority": limits.priority,
                "gateway.estimated_tokens": est_tokens}) as span:
            decision = await self.limiter.acquire(buckets)
            span.set_attribute("gateway.rate_limit.allowed", decision.allowed)
            if decision.denied_by:
                span.set_attribute("gateway.rate_limit.denied_by", decision.denied_by)
        if not decision.allowed:
            m.RATE_LIMITED.labels(team_id, decision.denied_by).inc()
            log_event("rate_limited", team=team_id, limit=decision.denied_by,
                      priority=limits.priority, retry_after_s=decision.retry_after_s)
            reason = ("Gateway is near capacity; lower-priority traffic is being held back"
                      if decision.denied_by == "global_capacity"
                      else f"Rate limit exceeded ({decision.denied_by})")
            raise GatewayError(429, "rate_limit_exceeded", reason,
                               headers={"Retry-After": str(decision.retry_after_s)},
                               limit=decision.denied_by, retry_after_s=decision.retry_after_s)

        tpm_bucket = next((b for b in buckets if b.name == "team_tokens_per_min"), None)
        try:
            with self.tracer.start_as_current_span("gateway.budget_check",
                                                   attributes={"gateway.team": team_id}) as span:
                reservation = await self.budgets.reserve(team_id, limits.budget, candidates, est_in, req.max_tokens)
                if reservation:
                    span.set_attributes({"gateway.budget.reserved_usd": reservation.reserved_micro / MICRO,
                                         "gateway.budget.spent_usd": reservation.spent_after_micro / MICRO,
                                         "gateway.budget.limit_usd": reservation.period.limit_usd})
        except GatewayError:
            if tpm_bucket:
                await self.limiter.adjust(tpm_bucket, est_tokens)  # give the tokens back
            raise

        headers = {}
        if limits.requests_per_min:
            headers["X-RateLimit-Limit-Requests"] = str(limits.requests_per_min)
            headers["X-RateLimit-Remaining-Requests"] = str(decision.remaining.get("team_requests_per_min", 0))
        if limits.tokens_per_min:
            headers["X-RateLimit-Limit-Tokens"] = str(limits.tokens_per_min)
            headers["X-RateLimit-Remaining-Tokens"] = str(max(0, decision.remaining.get("team_tokens_per_min", 0)))
        if reservation:
            r = reservation
            headers["X-Budget-Limit-USD"] = f"{r.period.limit_usd:.2f}"
            headers["X-Budget-Spent-USD"] = f"{r.spent_after_micro / MICRO:.6f}"
            if r.spent_after_micro >= r.warn_at * r.limit_micro:
                pct = 100 * r.spent_after_micro / r.limit_micro
                headers["X-Budget-Warning"] = f"{pct:.0f}% of {r.period.name} budget used"

        return Ticket(team_id, est_tokens, tpm_bucket, reservation, headers)

    async def settle(self, ticket: Ticket, usage: Usage | None,
                     provider: str | None = None, model: str | None = None) -> float:
        """Reconcile after the call: `usage` and the provider/model that served it,
        or usage=None if every attempt failed. Returns the real cost in USD."""
        if ticket.settled:
            return 0.0
        ticket.settled = True

        used = (usage.input_tokens + usage.output_tokens) if usage else 0
        if ticket.tpm_bucket:
            await self.limiter.adjust(ticket.tpm_bucket, ticket.est_tokens - used)

        if not ticket.reservation:
            return 0.0
        if usage is None or provider is None or model is None:
            await self.budgets.release(ticket.reservation)
            return 0.0
        cost = await self.budgets.settle(ticket.reservation, provider, model,
                                         usage.input_tokens, usage.output_tokens)
        return cost / MICRO
