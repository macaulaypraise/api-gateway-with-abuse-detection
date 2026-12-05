"""
MCP lane policy (v2 Stage 3): header/body consistency, per-tool quotas, and
a repeated-call (loop) breaker.

Header rules follow SEP-2243 as published in the MCP 2026-07-28 specification:
- ``Mcp-Method`` mirrors the JSON-RPC ``method`` on every request;
  ``Mcp-Name`` mirrors ``params.name`` (tools/call, prompts/get) or
  ``params.uri`` (resources/read).
- From protocol version 2026-07-28 both are required; a missing or different
  header is a ``HeaderMismatch`` (HTTP 400, JSON-RPC -32020). Header names are
  case-insensitive (Starlette already handles that); values are compared
  case-sensitively after trimming surrounding whitespace.
- The SEP says an intermediary that enforces policy on mirrored headers
  should not trust them for older versions. This gateway reads the body in
  proxy mode, so it never needs to: every decision below uses the body's
  values, and headers are only checked for agreement when present.

The header values are client- (often LLM-) controlled, so quotas key on the
authenticated subject, never on anything the request names about itself.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from redis.asyncio import Redis

from app.core.exceptions import (
    LoopDetectedError,
    McpHeaderMismatchError,
    McpInvalidRequestError,
    ToolQuotaExceededError,
)
from app.core.metrics import (
    MCP_HEADER_MISMATCHES,
    MCP_LOOP_TRIPS,
    MCP_TOOL_QUOTA_REJECTIONS,
)

HEADER_VALIDATION_VERSION = "2026-07-28"
NAMED_METHODS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
META_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
LUA_DIR = Path(__file__).resolve().parent.parent / "core" / "lua"


@cache
def _counter_source() -> str:
    return (LUA_DIR / "window_counter.lua").read_text()


@dataclass(frozen=True)
class McpCall:
    method: str
    name: str | None  # tool or prompt name, or resource URI
    protocol_version: str | None
    request_id: Any
    args_hash: str | None  # tools/call only

    @property
    def is_tool_call(self) -> bool:
        return self.method == "tools/call"


def _requires_headers(version: str | None) -> bool:
    # Protocol versions are ISO dates, so string order is date order.
    return version is not None and version.strip() >= HEADER_VALIDATION_VERSION


def args_hash(arguments: Any) -> str:
    """Stable hash of tool arguments: key order and whitespace do not matter."""
    canonical = json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _mismatch(reason: str, message: str, request_id: Any) -> McpHeaderMismatchError:
    MCP_HEADER_MISMATCHES.labels(reason=reason).inc()
    return McpHeaderMismatchError(
        message, request_id=request_id, data={"reason": reason}
    )


def parse_call(headers: Mapping[str, str], body: Any) -> McpCall:
    """Validate one JSON-RPC message against its Mcp-* headers."""
    if isinstance(body, list):
        raise McpInvalidRequestError("JSON-RPC batches are not supported")
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        raise McpInvalidRequestError("Body must be a JSON-RPC 2.0 object")
    request_id = body.get("id")
    method = body.get("method")
    if not isinstance(method, str) or not method:
        raise McpInvalidRequestError("Missing JSON-RPC method", request_id=request_id)
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise McpInvalidRequestError("params must be an object", request_id=request_id)

    version = headers.get("mcp-protocol-version")
    required = _requires_headers(version)
    header_method = headers.get("mcp-method")
    header_name = headers.get("mcp-name")

    if header_method is None:
        if required:
            raise _mismatch(
                "method_missing", "Mcp-Method header is required", request_id
            )
    elif header_method.strip() != method:
        raise _mismatch(
            "method_differs",
            f"Mcp-Method header {header_method.strip()!r} does not match body {method!r}",
            request_id,
        )

    name: str | None = None
    if method in NAMED_METHODS:
        field = NAMED_METHODS[method]
        body_name = params.get(field)
        if not isinstance(body_name, str) or not body_name:
            raise McpInvalidRequestError(
                f"params.{field} is required", request_id=request_id
            )
        name = body_name
        if header_name is None:
            if required:
                raise _mismatch(
                    "name_missing", "Mcp-Name header is required", request_id
                )
        elif header_name.strip() != body_name:
            raise _mismatch(
                "name_differs",
                f"Mcp-Name header {header_name.strip()!r} does not match body {body_name!r}",
                request_id,
            )

    meta = params.get("_meta")
    meta_version = meta.get(META_VERSION_KEY) if isinstance(meta, dict) else None
    if (
        version is not None
        and meta_version is not None
        and meta_version != version.strip()
    ):
        raise _mismatch(
            "version_differs",
            "MCP-Protocol-Version header does not match params._meta",
            request_id,
        )

    return McpCall(
        method=method,
        name=name,
        protocol_version=version.strip() if version else None,
        request_id=request_id,
        args_hash=args_hash(params.get("arguments"))
        if method == "tools/call"
        else None,
    )


_UNSAFE_KEY_CHARS = frozenset("{}: \t\r\n")


def _key_part(value: str) -> str:
    """Keep client-controlled text from changing the key's structure or hash tag."""
    if len(value) > 64 or any(c in _UNSAFE_KEY_CHARS for c in value):
        return "h:" + hashlib.sha256(value.encode()).hexdigest()[:16]
    return value


class McpPolicy:
    def __init__(
        self,
        redis: Redis,
        *,
        tool_quotas: Mapping[str, int],
        default_quota: int,
        quota_window_s: int,
        loop_threshold: int,
        loop_window_s: int,
        loop_thresholds: Mapping[str, int] | None = None,
    ) -> None:
        self._counter = redis.register_script(_counter_source())
        self.tool_quotas = dict(tool_quotas)
        self.default_quota = default_quota
        self.quota_window_ms = quota_window_s * 1000
        self.loop_threshold = loop_threshold
        self.loop_thresholds = dict(loop_thresholds or {})
        self.loop_window_ms = loop_window_s * 1000

    async def _count(self, key: str, window_ms: int) -> tuple[int, int]:
        n, ttl = await self._counter(keys=[key], args=[window_ms])
        return int(n), int(ttl)

    async def enforce(self, subject: str, call: McpCall) -> None:
        """Raise LoopDetectedError or ToolQuotaExceededError; else return."""
        if not call.is_tool_call or call.name is None:
            return
        tool = call.name
        sub = _key_part(subject)
        name = _key_part(tool)

        # Loop first: a looping agent should be told it is looping, not
        # merely that it ran out of quota.
        n, ttl = await self._count(
            f"loop:{{{sub}}}:{name}:{call.args_hash}", self.loop_window_ms
        )
        threshold = self.loop_thresholds.get(tool, self.loop_threshold)
        if n > threshold:
            MCP_LOOP_TRIPS.labels(tool=tool).inc()
            raise LoopDetectedError(
                f"Repeated identical call to {tool!r}: {n} times in the window "
                f"(limit {threshold})",
                request_id=call.request_id,
                data={"reason": "loop_detected", "tool": tool, "count": n},
                retry_after=max(1, -(-ttl // 1000)),
            )

        limit = self.tool_quotas.get(tool, self.default_quota)
        n, ttl = await self._count(f"mcp:{{{sub}}}:{name}", self.quota_window_ms)
        if n > limit:
            MCP_TOOL_QUOTA_REJECTIONS.labels(tool=tool).inc()
            raise ToolQuotaExceededError(
                f"Quota for tool {tool!r} is spent ({limit} per window)",
                request_id=call.request_id,
                data={"reason": "tool_quota", "tool": tool, "limit": limit},
                retry_after=max(1, -(-ttl // 1000)),
            )
