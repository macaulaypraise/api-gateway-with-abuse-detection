"""
MCP proxy route (v2 Stage 3).

POST /v1/mcp → MCP upstream (Streamable HTTP, JSON or event-stream answers)

1. Parse the JSON-RPC body and check it against the Mcp-* headers (SEP-2243).
2. For tools/call: loop breaker, then per-tool quota, keyed on the
   authenticated subject.
3. Relay the request with its MCP headers. The gateway's own Authorization
   header is never forwarded (MCP forbids token passthrough); the upstream
   gets the gateway's key, if configured.
4. Relay the answer as it streams; close the upstream however it ends.

Errors are JSON-RPC error objects (see app.main), because MCP clients parse
those, not FastAPI's {"detail": ...}.
"""

import json
from functools import cache
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.config import get_settings
from app.core.exceptions import McpError, McpParseError, McpUpstreamError
from app.core.metrics import MCP_REQUESTS
from app.core.streaming import SettlingStreamingResponse
from app.services.mcp_policy import McpPolicy, parse_call

logger = structlog.get_logger()
router = APIRouter(prefix="/v1/mcp", tags=["mcp-proxy"])

_FORWARD = {"accept", "content-type", "user-agent", "mcp-protocol-version"}
_FORWARD_PREFIXES = ("mcp-method", "mcp-name", "mcp-param-", "x-mock-")


@cache
def _per_tool(raw: str) -> dict[str, int]:
    """Parse a {"tool": int} JSON setting (MCP_TOOL_QUOTAS, MCP_LOOP_THRESHOLDS)."""
    parsed = json.loads(raw or "{}")
    if not isinstance(parsed, dict):
        raise ValueError("per-tool settings must be a JSON object")
    return {str(k): int(v) for k, v in parsed.items()}


def _policy(request: Request) -> McpPolicy:
    s = get_settings()
    return McpPolicy(
        request.app.state.redis,
        tool_quotas=_per_tool(s.mcp_tool_quotas),
        default_quota=s.mcp_tool_quota_default,
        quota_window_s=s.mcp_tool_quota_window_seconds,
        loop_threshold=s.mcp_loop_threshold,
        loop_window_s=s.mcp_loop_window_seconds,
        loop_thresholds=_per_tool(s.mcp_loop_thresholds),
    )


def _forward_headers(request: Request) -> dict[str, str]:
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() in _FORWARD or k.lower().startswith(_FORWARD_PREFIXES)
    }
    key = get_settings().mcp_upstream_api_key
    if key:
        headers["authorization"] = f"Bearer {key}"
    return headers


@router.post("")
async def proxy_mcp(request: Request) -> Response:
    raw = await request.body()
    try:
        body: Any = json.loads(raw)
    except ValueError:
        raise McpParseError("Body is not valid JSON") from None

    try:
        call = parse_call(request.headers, body)
        subject = str(getattr(request.state, "client_id", "anonymous"))
        await _policy(request).enforce(subject, call)
    except McpError as exc:
        MCP_REQUESTS.labels(
            method=str(body.get("method", "?")) if isinstance(body, dict) else "?",
            outcome=str(exc.data.get("reason", type(exc).__name__)),
        ).inc()
        raise

    client: httpx.AsyncClient = request.app.state.mcp_upstream
    try:
        upstream = await client.send(
            client.build_request(
                "POST",
                get_settings().mcp_upstream_path,
                content=raw,
                headers=_forward_headers(request),
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        MCP_REQUESTS.labels(method=call.method, outcome="upstream_unavailable").inc()
        raise McpUpstreamError(
            f"MCP upstream unavailable: {type(exc).__name__}",
            request_id=call.request_id,
        ) from exc

    MCP_REQUESTS.labels(method=call.method, outcome="forwarded").inc()
    passthrough = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() in {"retry-after", "cache-control"}
    }
    return SettlingStreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
        headers=passthrough,
        on_close=upstream.aclose,
    )
