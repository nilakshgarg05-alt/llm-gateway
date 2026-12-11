"""LLM Gateway: FastAPI entry point.

Run locally:  uvicorn gateway.main:app --reload
"""
import json
import time
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from gateway.auth import Team, build_team_index, get_team
from gateway.config import get_settings, load_gateway_config
from gateway.enrichment import enrich
from gateway.errors import GatewayError, gateway_error_handler
from gateway.observability.logging import log_request
from gateway.providers.base import Provider, ProviderError
from gateway.providers.registry import build_providers
from gateway.resilience.router import resolve
from gateway.schemas import ChatRequest, ChatResponse, Usage

VERSION = "0.2.0"


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _provider_error(e: ProviderError) -> GatewayError:
    return GatewayError(e.gateway_status, "provider_error", e.message, provider=e.provider, retryable=e.retryable)


def create_app(redis_client=None, gateway_config: dict | None = None,
               providers: dict[str, Provider] | None = None) -> FastAPI:
    """Build the app. Tests inject a fake Redis, a test config and mock providers."""
    settings = get_settings()
    config = gateway_config or load_gateway_config(settings.gateway_config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_redis = app.state.redis is None
        if owns_redis:
            app.state.redis = redis.from_url(settings.redis_url, decode_responses=True)
        yield
        for p in app.state.providers.values():
            await p.aclose()
        if owns_redis:
            await app.state.redis.aclose()

    app = FastAPI(title="LLM Gateway", version=VERSION, lifespan=lifespan)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.state.redis = redis_client
    app.state.gateway_config = config
    app.state.team_index = build_team_index(config["teams"])
    app.state.providers = providers if providers is not None else build_providers(settings, config.get("providers"))
    app.state.started_at = time.time()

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

        request_id = "gw-" + uuid.uuid4().hex[:16]
        headers = {"X-Request-ID": request_id, "X-Gateway-Provider": provider.name, "X-Gateway-Model": model}
        log_base = {"request_id": request_id, "team": team.id, "model_requested": req.model,
                    "provider": provider.name, "model_served": model, "stream": req.stream}
        start = time.perf_counter()

        def elapsed_ms() -> float:
            return round((time.perf_counter() - start) * 1000, 1)

        # ---- non-streaming
        if not req.stream:
            try:
                result = await provider.complete(upstream_req, model)
            except ProviderError as e:
                log_request(**log_base, status="error", error=str(e), latency_ms=elapsed_ms())
                raise _provider_error(e) from e

            extra = {"response": result.content} if settings.log_content else {}
            log_request(**log_base, status="ok", latency_ms=elapsed_ms(),
                        input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens,
                        response_chars=len(result.content), **extra)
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
            log_request(**log_base, status="error", error=str(e), latency_ms=elapsed_ms())
            raise _provider_error(e) from e
        except StopAsyncIteration:
            first = None
        ttft_ms = elapsed_ms()

        async def event_stream():
            parts: list[str] = []
            usage, finish_reason, status, error = Usage(), None, "ok", None

            def handle(chunk):
                nonlocal usage, finish_reason
                if chunk.usage:
                    usage = chunk.usage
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
                yield _sse({"type": "done", "id": request_id, "provider": provider.name,
                            "model_served": model, "finish_reason": finish_reason, "usage": usage.model_dump()})
            except ProviderError as e:
                # Mid-stream failure: headers are already sent, so report it in-band.
                status, error = "error", str(e)
                yield _sse({"type": "error", "message": e.message, "provider": e.provider})
            finally:
                text = "".join(parts)
                extra = {"response": text} if settings.log_content else {}
                log_request(**log_base, status=status, error=error, latency_ms=elapsed_ms(), ttft_ms=ttft_ms,
                            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                            response_chars=len(text), **extra)

        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    return app


app = create_app()
