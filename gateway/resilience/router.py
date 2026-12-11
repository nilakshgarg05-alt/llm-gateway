"""Resilient routing: fallback chains + retries + circuit breakers + health tracking.

For a model tier, walk its chain in order. For each provider/model target:
  - skip it if its provider is not configured or its circuit is open
  - call it; on a *retryable* error retry with exponential backoff (up to max_attempts)
  - when its retries are used up (or its circuit opens), fall back to the next target
A non-retryable error (e.g. 400 bad request) is returned at once: another
provider would reject the same request too.
"""
import asyncio
import json
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from gateway.errors import GatewayError
from gateway.observability import metrics as m
from gateway.observability.logging import log_event
from gateway.observability.tracing import noop_tracer
from gateway.providers.base import Provider, ProviderError
from gateway.resilience.circuit_breaker import CircuitBreaker, State
from gateway.resilience.health import HealthTracker
from gateway.resilience.retry import backoff_delay_s
from gateway.schemas import ChatRequest, Completion, StreamChunk

HISTORY_KEY = "gw:provider_history"


def parse_target(target: str) -> tuple[str, str]:
    """'ollama/llama3.1:8b' -> ('ollama', 'llama3.1:8b')"""
    provider, sep, model = target.partition("/")
    if not sep or not provider or not model:
        raise ValueError(f"Invalid target '{target}', expected 'provider/model'")
    return provider, model


@dataclass
class Candidate:
    provider: Provider
    model: str

    @property
    def target(self) -> str:
        return f"{self.provider.name}/{self.model}"


@dataclass
class Attempt:
    target: str
    attempt: int
    ok: bool
    latency_ms: float | None = None
    error: str | None = None
    skipped: str | None = None  # e.g. "circuit_open"


@dataclass
class StreamStart:
    candidate: Candidate
    first: StreamChunk | None
    rest: AsyncIterator[StreamChunk]
    attempts: list[Attempt]


class Router:
    def __init__(self, chains: dict[str, list[str]], providers: dict[str, Provider],
                 circuit_cfg: dict | None = None, retry_cfg: dict | None = None, health_cfg: dict | None = None,
                 redis=None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, rng: random.Random | None = None,
                 tracer: trace.Tracer | None = None):
        self.chains = chains
        self.providers = providers
        self.redis = redis
        self.tracer = tracer or noop_tracer()
        self.clock = clock
        self.sleep = sleep
        self.rng = rng or random.Random()

        cb = circuit_cfg or {}
        self.cb_threshold = int(cb.get("failure_threshold", 5))
        self.cb_window_s = float(cb.get("window_seconds", 30))
        self.cb_cooldown_s = float(cb.get("cooldown_seconds", 60))

        rt = retry_cfg or {}
        self.max_attempts = max(1, int(rt.get("max_attempts", 3)))
        self.base_delay_ms = float(rt.get("base_delay_ms", 200))
        self.max_delay_ms = float(rt.get("max_delay_ms", 2000))
        self.deadline_s = float(rt.get("deadline_s", 120))

        self.health_cfg = health_cfg or {}
        self._breakers: dict[str, CircuitBreaker] = {}
        self._trackers: dict[str, HealthTracker] = {}
        self._last_status: dict[str, str] = {}
        self._pending_history: list[dict] = []

    # ------------------------------------------------------------ per-target state
    def breaker(self, target: str) -> CircuitBreaker:
        if target not in self._breakers:
            self._breakers[target] = CircuitBreaker(
                target, self.cb_threshold, self.cb_window_s, self.cb_cooldown_s,
                clock=self.clock, on_change=self._on_circuit_change)
            m.CIRCUIT_STATE.labels(*m.split_target(target)).set(0)
        return self._breakers[target]

    def tracker(self, target: str) -> HealthTracker:
        if target not in self._trackers:
            h = self.health_cfg
            self._trackers[target] = HealthTracker(
                target, window_s=float(h.get("window_seconds", 60)),
                degraded_error_rate=float(h.get("degraded_error_rate", 0.2)),
                degraded_p99_ms=float(h.get("degraded_p99_ms", 20_000)), clock=self.clock)
        return self._trackers[target]

    def _on_circuit_change(self, target: str, old: State, new: State, reason: str) -> None:
        log_event("circuit_state_change", target=target, old=old.value, new=new.value, reason=reason)
        provider, model = m.split_target(target)
        m.CIRCUIT_STATE.labels(provider, model).set(m.CIRCUIT_VALUES[new.value])
        m.CIRCUIT_TRANSITIONS.labels(provider, model, new.value).inc()
        trace.get_current_span().add_event("circuit_state_change",
                                           {"gateway.target": target, "from": old.value, "to": new.value})
        self._pending_history.append({"kind": "circuit", "target": target, "from": old.value,
                                      "to": new.value, "reason": reason})

    def _check_status_change(self, target: str) -> None:
        status = self.tracker(target).status(self.breaker(target).state.value)
        m.PROVIDER_STATUS.labels(*m.split_target(target)).set(m.STATUS_VALUES[status])
        old = self._last_status.get(target, "unknown")
        if status != old:
            self._last_status[target] = status
            log_event("provider_health_change", target=target, old=old, new=status)
            self._pending_history.append({"kind": "health", "target": target, "from": old, "to": status})

    async def _flush_history(self) -> None:
        if not self._pending_history:
            return
        entries, self._pending_history = self._pending_history, []
        if self.redis is None:
            return
        max_len = int(self.health_cfg.get("history_max", 500))
        for e in entries:
            await self.redis.lpush(HISTORY_KEY, json.dumps({"ts": time.time(), **e}))
        await self.redis.ltrim(HISTORY_KEY, 0, max_len - 1)

    async def _record(self, cand: Candidate, ok: bool, latency_ms: float | None, error: str | None = None) -> None:
        br = self.breaker(cand.target)
        if ok:
            br.record_success()
        else:
            br.record_failure(error or "")
        self.tracker(cand.target).record(ok, latency_ms, "traffic", error)
        self._check_status_change(cand.target)
        await self._flush_history()

    # ------------------------------------------------------------ routing
    def candidates(self, tier: str) -> list[Candidate]:
        chain = self.chains.get(tier)
        if not chain:
            raise GatewayError(400, "invalid_model", f"Unknown model tier '{tier}'")
        out = []
        for target in chain:
            provider_name, model = parse_target(target)
            if provider_name in self.providers:
                out.append(Candidate(self.providers[provider_name], model))
        if not out:
            raise GatewayError(503, "no_provider_available", f"No configured provider can serve '{tier}'")
        return out

    async def _run(self, cands: list[Candidate], op: Callable[[Candidate], Awaitable]):
        attempts: list[Attempt] = []
        start = self.clock()

        for cand in cands:
            br = self.breaker(cand.target)
            provider_name, model = cand.provider.name, cand.model
            for n in range(1, self.max_attempts + 1):
                if not br.allow():
                    attempts.append(Attempt(cand.target, n, ok=False, skipped=f"circuit_{br.state.value}"))
                    m.PROVIDER_ATTEMPTS.labels(provider_name, model, "skipped_circuit_open").inc()
                    trace.get_current_span().add_event("target_skipped",
                                                       {"gateway.target": cand.target, "reason": "circuit open"})
                    break
                if n > 1:
                    m.RETRIES.labels(provider_name, model).inc()

                t0 = self.clock()
                error: ProviderError | None = None
                with self.tracer.start_as_current_span(
                        "gateway.llm_call", record_exception=False, set_status_on_exception=False,
                        attributes={"gen_ai.system": provider_name, "gen_ai.request.model": model,
                                    "gateway.target": cand.target, "gateway.attempt": n}) as span:
                    try:
                        result = await op(cand)
                    except ProviderError as e:
                        error = e
                        span.set_status(Status(StatusCode.ERROR, e.message))
                        span.set_attribute("error.type", "retryable" if e.retryable else "non_retryable")
                        span.set_attribute("gateway.upstream_status", e.status_code)
                    except BaseException as e:
                        br.release_trial()  # cancelled or crashed: no verdict on the provider
                        span.record_exception(e)
                        raise
                    latency = round((self.clock() - t0) * 1000, 1)
                    span.set_attribute("gateway.latency_ms", latency)
                    if error is None and isinstance(result, Completion):
                        span.set_attributes({"gen_ai.usage.input_tokens": result.usage.input_tokens,
                                             "gen_ai.usage.output_tokens": result.usage.output_tokens})

                if error is not None:
                    attempts.append(Attempt(cand.target, n, False, latency, str(error)))
                    if not error.retryable:
                        m.PROVIDER_ATTEMPTS.labels(provider_name, model, "non_retryable_error").inc()
                        br.release_trial()
                        error.attempts = attempts
                        raise error
                    m.PROVIDER_ATTEMPTS.labels(provider_name, model, "retryable_error").inc()
                    await self._record(cand, False, latency, error.message)

                    if n == self.max_attempts or br.state != State.CLOSED:
                        break
                    delay = backoff_delay_s(n, self.base_delay_ms, self.max_delay_ms, self.rng)
                    if self.clock() - start + delay > self.deadline_s:
                        break
                    await self.sleep(delay)
                    continue

                attempts.append(Attempt(cand.target, n, True, latency))
                m.PROVIDER_ATTEMPTS.labels(provider_name, model, "ok").inc()
                m.PROVIDER_LATENCY.labels(provider_name, model).observe(latency / 1000)
                await self._record(cand, True, latency)
                if len(attempts) > 1:
                    log_event("fallback_or_retry_succeeded", served_by=cand.target, attempts=len(attempts))
                return result, cand, attempts

        log_event("all_providers_failed", attempts=[asdict(a) for a in attempts])
        raise GatewayError(503, "all_providers_failed",
                           "Every provider for this request failed or is temporarily unavailable",
                           attempts=[asdict(a) for a in attempts])

    async def complete(self, cands: list[Candidate], req: ChatRequest) -> tuple[Completion, Candidate, list[Attempt]]:
        return await self._run(cands, lambda c: c.provider.complete(req, c.model))

    async def open_stream(self, cands: list[Candidate], req: ChatRequest) -> StreamStart:
        """Start a stream, falling back only until the first chunk arrives.
        After that the caller is committed to this provider."""
        async def op(c: Candidate):
            gen = c.provider.stream(req, c.model)
            try:
                first = await anext(gen)
            except StopAsyncIteration:
                first = None
            except BaseException:
                await gen.aclose()
                raise
            return first, gen

        (first, rest), cand, attempts = await self._run(cands, op)
        return StreamStart(cand, first, rest, attempts)

    async def report_stream_failure(self, cand: Candidate, error: ProviderError) -> None:
        """A stream broke after its first chunk: count it against the provider."""
        m.PROVIDER_ATTEMPTS.labels(cand.provider.name, cand.model, "stream_interrupted").inc()
        await self._record(cand, False, None, error.message)

    # ------------------------------------------------------------ probes & status
    def all_targets(self) -> list[str]:
        seen = []
        for chain in self.chains.values():
            for t in chain:
                if parse_target(t)[0] in self.providers and t not in seen:
                    seen.append(t)
        return seen

    async def probe_all(self) -> None:
        """Active health check: a tiny request to each target of the configured providers.
        Probes feed health stats only; circuits are decided by real traffic."""
        probe_providers = set(self.health_cfg.get("probe_providers", ["mock"]))
        timeout_s = float(self.health_cfg.get("probe_timeout_s", 10))
        req = ChatRequest(model="probe", messages=[{"role": "user", "content": "ping"}], max_tokens=1)

        for target in self.all_targets():
            provider_name, model = parse_target(target)
            if provider_name not in probe_providers:
                continue
            t0 = self.clock()
            try:
                await asyncio.wait_for(self.providers[provider_name].complete(req, model), timeout_s)
                ok, err = True, None
            except (ProviderError, asyncio.TimeoutError) as e:
                ok, err = False, str(e) or "probe timed out"
            self.tracker(target).record(ok, round((self.clock() - t0) * 1000, 1), "probe", err)
            self._check_status_change(target)
        await self._flush_history()

    async def probe_loop(self) -> None:
        interval = float(self.health_cfg.get("probe_interval_s", 30))
        if interval <= 0:
            return
        while True:
            try:
                await self.probe_all()
            except Exception as e:  # never let the probe loop die
                log_event("probe_loop_error", error=repr(e))
            await asyncio.sleep(interval)

    def status(self) -> dict:
        out = {}
        for target in self.all_targets():
            br, tr = self.breaker(target), self.tracker(target)
            out[target] = {
                "status": tr.status(br.state.value),
                "circuit": br.snapshot(),
                "health": tr.stats(),
                "last_error": tr.last_error,
                "last_probe": tr.last_probe,
            }
        return out

    async def reset(self, target: str, actor: str) -> None:
        self.breaker(target).reset(f"manual reset by {actor}")
        self._check_status_change(target)
        await self._flush_history()

    async def history(self, limit: int = 50) -> list[dict]:
        if self.redis is None:
            return []
        return [json.loads(x) for x in await self.redis.lrange(HISTORY_KEY, 0, limit - 1)]
