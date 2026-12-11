"""LLM Gateway: FastAPI entry point.

Run locally:  uvicorn gateway.main:app --reload
"""
import time
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from gateway.config import get_settings, load_gateway_config

VERSION = "0.1.0"


def create_app(redis_client=None) -> FastAPI:
    """Build the app. Pass `redis_client` in tests to inject a fake Redis."""
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_redis = app.state.redis is None
        if owns_redis:
            app.state.redis = redis.from_url(settings.redis_url, decode_responses=True)
        yield
        if owns_redis:
            await app.state.redis.aclose()

    app = FastAPI(title="LLM Gateway", version=VERSION, lifespan=lifespan)
    app.state.redis = redis_client
    app.state.gateway_config = load_gateway_config(settings.gateway_config_path)
    app.state.started_at = time.time()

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
            "uptime_s": round(time.time() - app.state.started_at, 1),
        }
        return JSONResponse(body, status_code=200 if healthy else 503)

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()
