"""
Shared HTTP client for the LLM upstream.

One ``httpx.AsyncClient`` per process, created in lifespan and kept on
``app.state.upstream``. Tests and the eval harness put their own client
(pointing at the in-process mock) on ``app.state.upstream`` instead.
"""

from typing import Any

import httpx
from starlette.requests import Request

from app.config import Settings

# Client headers forwarded upstream. The gateway's own Authorization header is
# never forwarded: the upstream gets the gateway's key, if one is configured.
_FORWARD = {"accept", "content-type", "user-agent"}
# Test hooks for the mock upstream (X-Mock-Mode etc.); harmless elsewhere.
_FORWARD_PREFIX = "x-mock-"


def create_upstream_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.llm_upstream_url,
        timeout=httpx.Timeout(
            connect=5.0,
            read=settings.llm_upstream_read_timeout_seconds,
            write=30.0,
            pool=5.0,
        ),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )


def create_mcp_upstream_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.mcp_upstream_url,
        timeout=httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=5.0),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )


def upstream_from(app: Any) -> httpx.AsyncClient:
    client: httpx.AsyncClient = app.state.upstream
    return client


def forward_headers(request: Request, settings: Settings) -> dict[str, str]:
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() in _FORWARD or k.lower().startswith(_FORWARD_PREFIX)
    }
    if settings.llm_upstream_api_key:
        headers["authorization"] = f"Bearer {settings.llm_upstream_api_key}"
    return headers
