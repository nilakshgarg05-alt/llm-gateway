"""LLM Gateway: FastAPI entry point.

Run locally:  uvicorn gateway.main:app --reload
"""
import asyncio
import json
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime

import redis.asyncio as redis
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from gateway.admin.routes import router as admin_router
from gateway.auth import Team, build_team_index, get_team
from gateway.config import Settings, get_settings, load_gateway_config, load_yaml
from gateway.enrichment import enrich
from gateway.errors import GatewayError, gateway_error_handler
from gateway.limits import policy
from gateway.limits.budget import BudgetManager, Pricing
from gateway.limits.enforcer import Enforcer, Ticket, estimate_input_tokens
from gateway.limits.rate_limiter import RateLimiter
from gateway.observability.logging import log_request
from gateway.providers.base import Provider, ProviderError
from gateway.providers.registry import build_providers
from gateway.resilience.router import resolve
from gateway.schemas import ChatRequest, ChatResponse, Usage

VERSION = "0.3.0"

# Keep references to background settle tasks so they are not garbage-collected.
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


def create_app(redis_client=None, gateway_config: dict | None = None,
               providers: dict[str, Provider] | None = None, settings: Settings | None = None,
               pricing: dict | None = None, clock_ms: Callable[[], int] | None = None,
               now: Callable[[], datetime] | None = None) -> FastAPI:
    """Build the app. Tests inject a fake Redis, config, providers, settings and clocks."""
    settings = settings or get_settings()
    config = gateway_config or load_gateway_config(settings.gateway_config_path)
    pricing_cfg = pricing if pricing is not None else load_yaml(settings.pricing_config_path)

    def init_services(app: FastAPI) -> None:
        app.state.limiter = RateLimiter(app.state.redis, clock_ms=clock_ms)
        app.state.budgets = BudgetManager(app.state.redis, Pricing(pricing_cfg), now=now)
        app.state.enforcer = Enforcer(app.state.limiter, app.state.budgets, config.get("global_limits"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_redis = app.state.redis is None
        if owns_redis:
            app.state.redis = redis.from_url(settings.redis_url, decode_responses=True)
            init_services(app)
        yield
        for p in app.state.providers.values():
            await p.aclose()
        if owns_redis:
            await app.state.redis.aclose()

    app = FastAPI(title="LLM Gateway", version=VERSION, lifespan=lifespan)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.include_router(admin_router)
    app.state.settings = settings
    app.state.redis = redis_client
    app.state.gateway_config = config
    app.state.team_index = build_team_index(config["teams"])
    app.state.providers = providers if providers is not None else build_providers(settings, config.get("providers"))
    app.state.started_at = time.time()
    if redis_client is not None:
        init_services(app)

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
            "providers": sorted(app.state.providers),
            "uptime_s": round(time.time() - app.state.started_at, 1),
        }
        return JSONResponse(body, status_code=200 if healthy else 503)

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # -------------------------------------------------------------------- chat
    @app.post("/v1/chat")
    async def chat(req: ChatRequest, team: Team = Depends(get_team)):
        if req.model not in team.allowed_models:
            raise GatewayError(403, "model_not_allowed",
                               f"Team '{team.id}' may not use '{req.model}'", allowed=team.allowed_models)

        upstream_req = enrich(req, team.config)
        provider, model = resolve(req.model, app.state.gateway_config["fallback_chains"], app.state.providers)

        # Phase 2: rate limits, priority and budget (raises 400 / 429 / 402)
        limits = await policy.effective_limits(app.state.redis, team.id, team.config)
        ticket: Ticket = await app.state.enforcer.admit(team.id, limits, upstream_req, provider.name, model)

        request_id = "gw-" + uuid.uuid4().hex[:16]
        headers = {"X-Request-ID": request_id, "X-Gateway-Provider": provider.name,
                   "X-Gateway-Model": model, **ticket.headers}
        log_base = {"request_id": request_id, "team": team.id, "priority": limits.priority,
                    "model_requested": req.model, "provider": provider.name, "model_served": model,
                    "stream": req.stream}
        start = time.perf_counter()

        def elapsed_ms() -> float:
            return round((time.perf_counter() - start) * 1000, 1)

        async def fail(e: ProviderError):
            await _run_to_completion(app.state.enforcer.settle(ticket, None))
            log_request(**log_base, status="error", error=str(e), latency_ms=elapsed_ms())
            return _provider_error(e)

        # ---- non-streaming
        if not req.stream:
            try:
                result = await provider.complete(upstream_req, model)
            except ProviderError as e:
                raise await fail(e) from e
            except asyncio.CancelledError:
                _spawn(app.state.enforcer.settle(ticket, None))  # client left: release, then stop
                raise

            cost = await _run_to_completion(app.state.enforcer.settle(ticket, result.usage))
            extra = {"response": result.content} if settings.log_content else {}
            log_request(**log_base, status="ok", latency_ms=elapsed_ms(),
                        input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens,
                        cost_usd=cost, response_chars=len(result.content), **extra)
            body = ChatResponse(id=request_id, model_requested=req.model, model_served=model,
                                provider=provider.name, content=result.content,
                                finish_reason=result.finish_reason, usage=result.usage)
            return JSONResponse(body.model_dump(), headers=headers)

        # ---- streaming
        # Pull the first chunk before answering, so an upstream failure still
        # becomes a proper HTTP error (and, in Phase 3, can fall back).
        chunks = provider.stream(upstream_req, model)
        try:
            first = await anext(chunks)
        except ProviderError as e:
            raise await fail(e) from e
        except StopAsyncIteration:
            first = None
        ttft_ms = elapsed_ms()

        async def finalize(status: str, error: str | None, usage: Usage | None, text: str):
            if usage is None:
                # No final usage from the provider (mid-stream failure or client left):
                # bill an estimate of what was actually produced.
                usage = Usage(input_tokens=estimate_input_tokens(upstream_req.messages),
                              output_tokens=len(text) // 4)
            cost = await app.state.enforcer.settle(ticket, usage)
            extra = {"response": text} if settings.log_content else {}
            log_request(**log_base, status=status, error=error, latency_ms=elapsed_ms(), ttft_ms=ttft_ms,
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
                if first is not None:
                    if (event := handle(first)):
                        yield event
                    async for chunk in chunks:
                        if (event := handle(chunk)):
                            yield event
                status = "ok"
                yield _sse({"type": "done", "id": request_id, "provider": provider.name,
                            "model_served": model, "finish_reason": finish_reason,
                            "usage": (final_usage or Usage()).model_dump()})
            except ProviderError as e:
                # Mid-stream failure: headers are already sent, so report it in-band.
                status, error = "error", str(e)
                yield _sse({"type": "error", "message": e.message, "provider": e.provider})
            finally:
                await _run_to_completion(finalize(status, error, final_usage, "".join(parts)))

        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    return app


app = create_app()
