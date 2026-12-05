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
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.config import get_settings
from app.core.exceptions import (
    LoopDetectedError,
    McpError,
    McpParseError,
    McpUpstreamError,
    ToolQuotaExceededError,
)
from app.core.metrics import MCP_REQUESTS, RULE_ACTIONS, RULE_COUNT_MODE_HITS
from app.core.streaming import SettlingStreamingResponse
from app.services.mcp_policy import McpPolicy, parse_call
from app.services.rules import Mode, current_rules

logger = structlog.get_logger()
router = APIRouter(prefix="/v1/mcp", tags=["mcp-proxy"])

_FORWARD = {"accept", "content-type", "user-agent", "mcp-protocol-version"}
_FORWARD_PREFIXES = ("mcp-method", "mcp-name", "mcp-param-", "x-mock-")


def _policy(request: Request) -> tuple[McpPolicy, Mode]:
    """MCP limits come from the active rule set (built-in defaults: settings)."""
    settings = get_settings()
    rule = current_rules(request.app.state, settings).mcp
    policy = McpPolicy(
        request.app.state.redis,
        tool_quotas=rule.tool_quotas,
        default_quota=rule.tool_quota_default,
        quota_window_s=rule.quota_window_s,
        loop_threshold=rule.loop_threshold,
        loop_window_s=rule.loop_window_s,
        loop_thresholds=rule.loop_thresholds,
    )
    return policy, rule.mode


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
        # Header/body consistency is protocol validity, not a tunable rule:
        # it is enforced in every mode.
        call = parse_call(request.headers, body)
        subject = str(getattr(request.state, "client_id", "anonymous"))
        policy, mode = _policy(request)
        try:
            await policy.enforce(subject, call)
        except (LoopDetectedError, ToolQuotaExceededError) as exc:
            reason = str(exc.data.get("reason", type(exc).__name__))
            RULE_ACTIONS.labels(rule="mcp", action=reason, mode=mode.value).inc()
            if mode is not Mode.COUNT:
                raise
            RULE_COUNT_MODE_HITS.labels(rule="mcp", action=reason).inc()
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
