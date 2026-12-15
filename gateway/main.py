"""LLM Gateway: FastAPI entry point.

Run locally:  uvicorn gateway.main:app --reload
"""
import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime

import redis.asyncio as redis
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.trace import Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.background import BackgroundTask

from gateway.admin.routes import require_admin, router as admin_router
from gateway.auth import Team, build_team_index, get_team, hash_key
from gateway.config import Settings, get_settings, load_gateway_config, load_yaml
from gateway.enrichment import enrich
from gateway.errors import GatewayError, gateway_error_handler
from gateway.limits import policy
from gateway.limits.budget import MICRO, BudgetManager, Pricing
from gateway.limits.enforcer import Enforcer, Ticket, estimate_input_tokens
from gateway.limits.rate_limiter import RateLimiter
from gateway.observability import metrics as m
from gateway.observability.logging import log_event, log_request
from gateway.observability.hosted import HostedTelemetry
from gateway.observability.tracing import setup_tracing, usage_attributes
from gateway.providers.base import Provider, ProviderError
from gateway.providers.registry import build_providers
from gateway.resilience.overload import LoopLagMonitor
from gateway.resilience.router import Attempt, Candidate, Router
from gateway.schemas import ChatRequest, ChatResponse, Usage

VERSION = "1.0.0"

# Keep references to background tasks so they are not garbage-collected.
_background: set[asyncio.Task] = set()


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _provider_error(e: ProviderError) -> GatewayError:
    return GatewayError(e.gateway_status, "provider_error", e.message, provider=e.provider, retryable=e.retryable)


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def _run_to_completion(coro):
    """Run `coro` to the end even if the request is cancelled (e.g. client disconnects),
    so budget and rate-limit bookkeeping is never lost."""
    return await asyncio.shield(_spawn(coro))


_SHED_BODY = json.dumps({"error": {"type": "overloaded",
                                   "message": "The gateway is at capacity; retry shortly"}}).encode()


class GatewayApp(FastAPI):
    """FastAPI, plus an outermost layer that runs before every middleware (tracing included):

    - notes when a request arrived, so measured gateway overhead covers the whole stack;
    - sheds load: when the event loop is saturated, /v1/chat is answered 503 + Retry-After at
      once. Rejecting this early costs microseconds; a rejection that went through parsing,
      tracing and validation would itself eat the CPU the gateway is short of.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["received_at"] = time.perf_counter()
            if scope["path"] == "/v1/chat" and self.state.load.overloaded():
                await self._shed(scope, send)
                return
        monitor = self.state.monitor
        if monitor and scope["type"] == "http" and scope["path"] == "/v1/chat":
            # ASGI returns after the response body, settlement and span completion.
            with monitor.capture() as spans:
                await super().__call__(scope, receive, send)
            if scope["state"].get("team_authenticated"):
                await monitor.publish(spans)
            return
        await super().__call__(scope, receive, send)

    async def _shed(self, scope, send) -> None:
        team = "unknown"
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        if auth.lower().startswith("bearer "):
            found = self.state.team_index.get(hash_key(auth[7:].strip()))
            team = found.id if found else team
        m.REQUESTS.labels(team, "-", "none", "none", "overloaded").inc()
        m.ERRORS.labels("503", "overloaded").inc()
        await send({"type": "http.response.start", "status": 503, "headers": [
            (b"content-type", b"application/json"), (b"retry-after", b"1"),
            (b"content-length", str(len(_SHED_BODY)).encode())]})
        await send({"type": "http.response.body", "body": _SHED_BODY})


def create_app(redis_client=None, gateway_config: dict | None = None,
               providers: dict[str, Provider] | None = None, settings: Settings | None = None,
               pricing: dict | None = None, clock_ms: Callable[[], int] | None = None,
               now: Callable[[], datetime] | None = None, router_opts: dict | None = None,
               span_exporter: SpanExporter | None = None) -> FastAPI:
    """Build the app. Tests inject a fake Redis, config, providers, settings, clocks and a span exporter."""
    settings = settings or get_settings()
    config = gateway_config or load_gateway_config(settings.gateway_config_path)
    pricing_cfg = pricing if pricing is not None else load_yaml(settings.pricing_config_path)
    monitor = None
    if settings.monitoring_url and settings.monitoring_token:
        monitor = HostedTelemetry(settings.monitoring_url, settings.monitoring_token)
    tracer_provider = setup_tracing(settings.otel_exporter_otlp_endpoint, VERSION, span_exporter or monitor)
    tracer = tracer_provider.get_tracer("gateway", VERSION)

    def init_services(app: FastAPI) -> None:
        app.state.limiter = RateLimiter(app.state.redis, clock_ms=clock_ms)
        app.state.budgets = BudgetManager(app.state.redis, Pricing(pricing_cfg), now=now)
        app.state.enforcer = Enforcer(app.state.limiter, app.state.budgets, config.get("global_limits"),
                                      tracer=tracer)
        app.state.router.redis = app.state.redis

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_redis = app.state.redis is None
        if owns_redis:
            # Blocking pool: under a burst, requests wait briefly for a free connection
            # instead of failing with "Too many connections" (found by the Phase 5 load test).
            pool = redis.BlockingConnectionPool.from_url(
                settings.redis_url, decode_responses=True,
                max_connections=settings.redis_max_connections, timeout=settings.redis_pool_timeout_s)
            app.state.redis = redis.Redis(connection_pool=pool)
            init_services(app)
        # Serverless instances can be suspended between requests. Periodic
        # probes and lag measurements would be misleading after a resume.
        tasks = [] if settings.vercel else [
            asyncio.create_task(app.state.router.probe_loop()),
            asyncio.create_task(app.state.load.run()),
        ]
        yield
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for p in app.state.providers.values():
            await p.aclose()
        if owns_redis:
            await app.state.redis.aclose()
        tracer_provider.shutdown()  # flush spans still in the export queue

    app = GatewayApp(title="LLM Gateway", version=VERSION, lifespan=lifespan)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    show_admin = not settings.vercel or settings.admin_api_key not in ("", "change-me")
    app.include_router(admin_router, include_in_schema=show_admin)
    # Server span per request; continues the caller's trace if it sends a `traceparent` header.
    FastAPIInstrumentor.instrument_app(app, tracer_provider=tracer_provider, excluded_urls="health,metrics",
                                       exclude_spans=["receive", "send"])

    app.state.settings = settings
    app.state.monitor = monitor
    app.state.tracer = tracer
    app.state.redis = redis_client
    app.state.gateway_config = config
    app.state.team_index = build_team_index(config["teams"])
    app.state.providers = providers if providers is not None else build_providers(settings, config.get("providers"))
    app.state.router = Router(config["fallback_chains"], app.state.providers,
                              circuit_cfg=config.get("circuit_breaker"), retry_cfg=config.get("retry"),
                              health_cfg=config.get("health"), tracer=tracer, **(router_opts or {}))
    app.state.started_at = time.time()
    app.state.load = LoopLagMonitor(settings.shed_loop_lag_ms)
    if redis_client is not None:
        init_services(app)

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse(settings.monitoring_url or "/docs")

    # ------------------------------------------------------------------ health
    @app.get("/health")
    async def health():
        try:
            await app.state.redis.ping()
            redis_status = "up"
        except Exception:
            redis_status = "down"

        healthy = redis_status == "up"
        body = {
            "status": "ok" if healthy else "degraded",
            "version": VERSION,
            "redis": redis_status,
            "teams_loaded": len(app.state.gateway_config["teams"]),
            "providers": {t: s["status"] for t, s in app.state.router.status().items()},
            "uptime_s": round(time.time() - app.state.started_at, 1),
        }
        return JSONResponse(body, status_code=200 if healthy else 503)

    @app.get("/metrics", dependencies=[Depends(require_admin)] if settings.vercel else [],
             include_in_schema=show_admin)
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # -------------------------------------------------------------------- chat
    @app.post("/v1/chat")
    async def chat(req: ChatRequest, request: Request, team: Team = Depends(get_team)):
        request.state.team_authenticated = True
        m.INFLIGHT.inc()
        state = {"streaming": False}
        with tracer.start_as_current_span("gateway.chat", attributes={
                "gateway.team": team.id, "gateway.tier": req.model, "gateway.stream": req.stream,
                "gen_ai.request.max_tokens": req.max_tokens}) as span:
            try:
                return await handle_chat(req, request, team, span, state)
            except GatewayError as e:
                tier = req.model if req.model in team.allowed_models else "unknown"
                m.REQUESTS.labels(team.id, tier, "none", "none", e.type).inc()
                span.set_attribute("gateway.error_type", e.type)
                span.set_status(Status(StatusCode.ERROR, e.message))
                raise
            except Exception:
                # unexpected (e.g. Redis down): still visible on dashboards, not only in logs
                m.REQUESTS.labels(team.id, req.model, "none", "none", "internal_error").inc()
                m.ERRORS.labels("500", "internal_error").inc()
                raise
            finally:
                if not state["streaming"]:  # a stream decrements when it finishes
                    m.INFLIGHT.dec()

    async def handle_chat(req: ChatRequest, request: Request, team: Team, span: trace.Span, state: dict):
        received_at = request.scope.get("state", {}).get("received_at", time.perf_counter())

        if req.model not in team.allowed_models:
            raise GatewayError(403, "model_not_allowed",
                               f"Team '{team.id}' may not use '{req.model}'", allowed=team.allowed_models)

        router: Router = app.state.router
        with tracer.start_as_current_span("gateway.provider_selection") as sel:
            upstream_req = enrich(req, team.config)
            cands = router.candidates(req.model)
            sel.set_attribute("gateway.candidates", [c.target for c in cands])

        # Rate limits, priority and budget (raises 400 / 429 / 402)
        limits = await policy.effective_limits(app.state.redis, team.id, team.config)
        ticket: Ticket = await app.state.enforcer.admit(
            team.id, limits, upstream_req, [(c.provider.name, c.model) for c in cands])

        request_id = "gw-" + uuid.uuid4().hex[:16]
        span.set_attributes({"gateway.request_id": request_id, "gateway.priority": limits.priority})
        log_base = {"request_id": request_id, "team": team.id, "priority": limits.priority,
                    "model_requested": req.model, "stream": req.stream}
        start = time.perf_counter()

        def elapsed_ms() -> float:
            return round((time.perf_counter() - start) * 1000, 1)

        def served(cand: Candidate, attempts: list[Attempt]) -> tuple[dict, dict]:
            fallback = cand.target != cands[0].target
            if fallback:
                m.FALLBACKS.labels(req.model, cand.provider.name, cand.model).inc()
            span.set_attributes({"gen_ai.system": cand.provider.name, "gen_ai.response.model": cand.model,
                                 "gateway.attempts": len(attempts), "gateway.fallback": fallback})
            headers = {"X-Request-ID": request_id, "X-Gateway-Provider": cand.provider.name,
                       "X-Gateway-Model": cand.model, "X-Gateway-Attempts": str(len(attempts)),
                       "X-Gateway-Fallback": str(fallback).lower(), **ticket.headers}
            log = {**log_base, "provider": cand.provider.name, "model_served": cand.model,
                   "attempts": len(attempts), "fallback": fallback}
            return headers, log

        def finished(cand: Candidate, status: str, usage: Usage, cost: float, duration_s: float) -> None:
            m.REQUESTS.labels(team.id, req.model, cand.provider.name, cand.model, status).inc()
            m.REQUEST_DURATION.labels(team.id, req.model, str(req.stream).lower()).observe(duration_s)
            m.record_usage(team.id, cand.provider.name, cand.model, usage.input_tokens, usage.output_tokens, cost)

        async def failed(error: Exception):
            await _run_to_completion(app.state.enforcer.settle(ticket, None))
            log_request(**log_base, status="error", error=str(error), latency_ms=elapsed_ms())

        # ---- non-streaming
        if not req.stream:
            routed_at = time.perf_counter()
            try:
                result, cand, attempts = await router.complete(cands, upstream_req)
            except ProviderError as e:      # non-retryable: no fallback
                await failed(e)
                raise _provider_error(e) from e
            except GatewayError as e:       # every provider failed
                await failed(e)
                raise
            except asyncio.CancelledError:
                _spawn(app.state.enforcer.settle(ticket, None))  # client left: release, then stop
                raise
            returned_at = time.perf_counter()

            usage = result.usage
            with tracer.start_as_current_span("gateway.response_processing"):
                headers, log = served(cand, attempts)
                cost = app.state.budgets.pricing.cost_micro(
                    cand.provider.name, cand.model, usage.input_tokens, usage.output_tokens) / MICRO
                body = ChatResponse(id=request_id, model_requested=req.model, model_served=cand.model,
                                    provider=cand.provider.name, content=result.content,
                                    finish_reason=result.finish_reason, usage=usage)
                response = JSONResponse(body.model_dump(), headers=headers)

            done_at = time.perf_counter()
            overhead_s = (routed_at - received_at) + (done_at - returned_at)
            latency_ms = elapsed_ms()
            m.GATEWAY_OVERHEAD.observe(overhead_s)
            response.headers["X-Gateway-Overhead-Ms"] = f"{overhead_s * 1000:.2f}"
            finished(cand, "ok", usage, cost, done_at - received_at)
            span.set_attributes(usage_attributes(usage.input_tokens, usage.output_tokens, cost))
            span.set_attribute("gateway.latency_ms", latency_ms)

            async def account():
                # Bookkeeping happens off the response path: the worst-case cost and tokens are
                # already reserved, so settling later can never let a team overspend. It saves
                # the client two or three Redis round trips.
                try:
                    await app.state.enforcer.settle(ticket, usage, cand.provider.name, cand.model)
                except Exception as e:  # the reservation stays charged: errs on the safe side
                    m.ERRORS.labels("-", "accounting_failed").inc()
                    log_event("accounting_failed", request_id=request_id, team=team.id, error=repr(e))
                extra = {"response": result.content} if settings.log_content else {}
                log_request(**log, status="ok", latency_ms=latency_ms,
                            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                            cost_usd=cost, response_chars=len(result.content), **extra)

            # Starts now and finishes even if the client disconnects; the ASGI call waits for it
            # after the body is sent (so tests and graceful shutdown see a settled budget).
            response.background = BackgroundTask(asyncio.shield, _spawn(account()))
            return response

        # ---- streaming
        # Fallback is only possible until the first chunk arrives; open_stream handles that.
        try:
            stream = await router.open_stream(cands, upstream_req)
        except ProviderError as e:
            await failed(e)
            raise _provider_error(e) from e
        except GatewayError as e:
            await failed(e)
            raise
        except asyncio.CancelledError:
            _spawn(app.state.enforcer.settle(ticket, None))
            raise

        cand = stream.candidate
        headers, log = served(cand, stream.attempts)
        ttft_ms = elapsed_ms()
        m.TIME_TO_FIRST_TOKEN.labels(cand.provider.name, cand.model).observe(ttft_ms / 1000)
        span.set_attribute("gateway.ttft_ms", ttft_ms)
        # The body is sent after this handler returns, so delivery gets its own span.
        delivery = tracer.start_span("gateway.response_delivery", context=trace.set_span_in_context(span))

        async def finalize(status: str, error: str | None, usage: Usage | None, text: str):
            if usage is None:
                # No final usage from the provider (mid-stream failure or client left):
                # bill an estimate of what was actually produced.
                usage = Usage(input_tokens=estimate_input_tokens(upstream_req.messages),
                              output_tokens=len(text) // 4)
            cost = await app.state.enforcer.settle(ticket, usage, cand.provider.name, cand.model)
            finished(cand, status, usage, cost, time.perf_counter() - received_at)
            delivery.set_attributes({**usage_attributes(usage.input_tokens, usage.output_tokens, cost),
                                     "gateway.status": status, "gateway.latency_ms": elapsed_ms()})
            if status != "ok":
                delivery.set_status(Status(StatusCode.ERROR, error or status))
            delivery.end()
            m.INFLIGHT.dec()
            extra = {"response": text} if settings.log_content else {}
            log_request(**log, status=status, error=error, latency_ms=elapsed_ms(), ttft_ms=ttft_ms,
                        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                        cost_usd=cost, response_chars=len(text), **extra)

        async def event_stream():
            parts: list[str] = []
            final_usage: Usage | None = None
            finish_reason, status, error = None, "incomplete", None

            def handle(chunk):
                nonlocal final_usage, finish_reason
                if chunk.usage:
                    final_usage = chunk.usage
                if chunk.finish_reason:
                    finish_reason = chunk.finish_reason
                if chunk.delta:
                    parts.append(chunk.delta)
                    return _sse({"type": "delta", "content": chunk.delta})
                return None

            try:
                if stream.first is not None:
                    if (event := handle(stream.first)):
                        yield event
                    async for chunk in stream.rest:
                        if (event := handle(chunk)):
                            yield event
                status = "ok"
                yield _sse({"type": "done", "id": request_id, "provider": cand.provider.name,
                            "model_served": cand.model, "finish_reason": finish_reason,
                            "usage": (final_usage or Usage()).model_dump()})
            except ProviderError as e:
                # Mid-stream failure: headers are already sent, so report it in-band.
                status, error = "error", str(e)
                await router.report_stream_failure(cand, e)
                yield _sse({"type": "error", "message": e.message, "provider": e.provider})
            finally:
                await _run_to_completion(finalize(status, error, final_usage, "".join(parts)))

        state["streaming"] = True
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    return app


app = create_app()
