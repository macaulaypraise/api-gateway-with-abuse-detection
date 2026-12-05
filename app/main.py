import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx
import structlog
from fastapi import Depends, FastAPI
from fastapi import Request as FastAPIRequest
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.pool import QueuePool

from app.config import Settings, get_settings
from app.core.clock import REAL_CLOCK
from app.core.database import AsyncSessionFactory, engine
from app.core.exceptions import (
    AbuseDetectedError,
    McpError,
    RateLimitExceededError,
)
from app.core.logging import configure_logging
from app.core.metrics import record_pool_stats
from app.core.redis_client import close_redis_client, create_redis_client
from app.core.upstream import create_mcp_upstream_client, create_upstream_client
from app.dependencies import get_settings_dep
from app.middleware.abuse_detector import AbuseDetectorMiddleware
from app.middleware.auth import AuthMiddleware
from app.middleware.bloom_filter import BloomFilterMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_id import RequestIDMiddleware
from app.middleware.shadow_mode import ShadowModeMiddleware
from app.routers import admin, auth, gateway, mcp_proxy, proxy
from app.services.bloom_filter import BloomFilterService
from app.services.breach_check import NullChecker, PwnedPasswordsChecker
from app.services.rules import RuleStore
from app.workers.bloom_sync import bloom_sync_worker
from app.workers.rules_watcher import refresh_rules, rules_watcher

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging()
    logger = structlog.get_logger()

    # ── Startup ───────────────────────────────────────────────
    # Tests and the eval harness may set a FakeClock before startup.
    if getattr(app.state, "clock", None) is None:
        app.state.clock = REAL_CLOCK

    app.state.redis = await create_redis_client()

    # Shared LLM upstream client, unless a test already installed one.
    owns_upstream = getattr(app.state, "upstream", None) is None
    if owns_upstream:
        app.state.upstream = create_upstream_client(get_settings())
    owns_mcp_upstream = getattr(app.state, "mcp_upstream", None) is None
    if owns_mcp_upstream:
        app.state.mcp_upstream = create_mcp_upstream_client(get_settings())

    # Initial Bloom filter load
    app.state.bloom = BloomFilterService(app.state.redis)
    await app.state.bloom.sync_from_redis()

    # Start background sync worker as a non-blocking task
    sync_task = asyncio.create_task(
        bloom_sync_worker(app.state.redis),
        name="bloom_sync_worker",
    )

    # Breached-password signal (fails open; tests and eval install their own)
    owns_breach_client = None
    if getattr(app.state, "breach_checker", None) is None:
        cfg = get_settings()
        if cfg.breach_check_enabled:
            owns_breach_client = httpx.AsyncClient(
                headers={"User-Agent": "agad-gateway"}
            )
            app.state.breach_checker = PwnedPasswordsChecker(
                owns_breach_client,
                timeout_s=cfg.breach_check_timeout_seconds,
                base_url=cfg.breach_check_url,
            )
        else:
            app.state.breach_checker = NullChecker()

    # Versioned rules: restore the pointer if Redis lost it, load a snapshot,
    # then keep it fresh. A failure here leaves the built-in defaults active.
    app.state.rule_store = RuleStore(app.state.redis, AsyncSessionFactory)
    try:
        await app.state.rule_store.restore_pointer()
    except Exception as exc:
        logger.error("rules_restore_failed", error=str(exc))
    await refresh_rules(app.state, app.state.rule_store)
    rules_task = asyncio.create_task(
        rules_watcher(app.state, app.state.rule_store), name="rules_watcher"
    )
    logger.info("Application started")

    yield

    # ── Shutdown ──────────────────────────────────────────────
    rules_task.cancel()
    try:
        await rules_task
    except asyncio.CancelledError:
        pass
    if owns_breach_client is not None:
        await owns_breach_client.aclose()
        app.state.breach_checker = None
    sync_task.cancel()
    try:
        await sync_task
    except asyncio.CancelledError:
        logger.info("Bloom sync worker stopped cleanly")

    if owns_upstream:
        await app.state.upstream.aclose()
        app.state.upstream = None
    if owns_mcp_upstream:
        await app.state.mcp_upstream.aclose()
        app.state.mcp_upstream = None
    await close_redis_client(app.state.redis)
    logger.info("Application shutdown")


app = FastAPI(title="API Gateway with Abuse Detection", lifespan=lifespan)


@app.exception_handler(RateLimitExceededError)
async def rate_limit_handler(
    request: FastAPIRequest, exc: RateLimitExceededError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


@app.exception_handler(McpError)
async def mcp_error_handler(request: FastAPIRequest, exc: McpError) -> JSONResponse:
    """MCP clients parse JSON-RPC error objects, so render MCP errors as one."""
    error: dict[str, object] = {"code": exc.rpc_code, "message": exc.message}
    if exc.data:
        error["data"] = exc.data
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.http_status,
        content={"jsonrpc": "2.0", "id": exc.request_id, "error": error},
        headers=headers,
    )


@app.exception_handler(AbuseDetectedError)
async def abuse_handler(
    request: FastAPIRequest, exc: AbuseDetectedError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


# Middleware — added in reverse execution order
# Last added executes first on the way in
app.add_middleware(ShadowModeMiddleware)
app.add_middleware(AbuseDetectorMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(BloomFilterMiddleware)
app.add_middleware(AuthMiddleware)
app.add_middleware(RequestIDMiddleware)

# Routers
app.include_router(auth.router)
app.include_router(gateway.router)
app.include_router(admin.router)
app.include_router(proxy.router)
app.include_router(mcp_proxy.router)


@app.get("/health")
async def health() -> dict[str, Any]:
    try:
        await app.state.redis.ping()
        redis_status = "ok"
    except Exception:
        redis_status = "error"

    # Pool stats — cheap call, no I/O
    record_pool_stats(engine.sync_engine)
    pool = cast(QueuePool, engine.sync_engine.pool)
    db_pool = {
        "checked_out": pool.checkedout(),
        "checked_in": pool.checkedin(),
        "overflow": pool.overflow(),
        "size": pool.size(),
    }

    return {
        "status": "ok",
        "redis": redis_status,
        "bloom_filter_ips_loaded": app.state.bloom._loaded_ip_count,
        "bloom_filter_agents_loaded": app.state.bloom._loaded_agent_count,
        "db_pool": db_pool,
    }


@app.get("/metrics")
async def metrics() -> Response:
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.get("/debug/config")
async def debug_config(
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, Any]:
    if settings.app_env != "development":
        return {"error": "not available in production"}
    return {
        "app_env": settings.app_env,
        "rate_limit_requests": settings.rate_limit_requests,
        "shadow_mode_enabled": settings.shadow_mode_enabled,
    }
