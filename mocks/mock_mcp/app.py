"""
Mock MCP server — minimal JSON-RPC 2.0 over HTTP POST.

Deliberately not built on the `mcp` SDK: which SDK release supports the
2026-07-28 specification is still an open item (v2/DESIGN.md §10). This mock
covers only what the gateway needs to exercise in Stage 3: `initialize`,
`tools/list` and `tools/call`, with three tools of different cost.

Every result echoes the MCP routing headers it received under
`_meta.received_headers`, so gateway tests can assert what was forwarded.

Per-request switches (header or query):
    X-Mock-Mode / ?mode=
        normal   default
        error    every call returns a JSON-RPC error
        slow     wait X-Mock-Delay-Ms (default 1000) before answering

Run:  uvicorn mocks.mock_mcp.app:app --port 8200
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

PROTOCOL_VERSION = "2026-07-28"  # verify against the published spec (DESIGN §10)
ROUTING_HEADERS = ("Mcp-Method", "Mcp-Name", "Mcp-Protocol-Version")

Sleeper = Callable[[float], Awaitable[None]]
sleep: Sleeper = asyncio.sleep

TOOLS: dict[str, dict[str, Any]] = {
    "search_docs": {
        "description": "Cheap lookup. Returns three fake hits.",
        "cost_units": 1,
    },
    "fetch_page": {
        "description": "Medium cost. Returns a fake page body.",
        "cost_units": 5,
    },
    "generate_report": {
        "description": "Expensive. Returns a fake multi-section report.",
        "cost_units": 50,
    },
}

app = FastAPI(title="AGAD mock MCP server")


def _received_headers(request: Request) -> dict[str, str]:
    return {h: request.headers[h] for h in ROUTING_HEADERS if h in request.headers}


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "search_docs":
        query = str(arguments.get("query", ""))
        text = "\n".join(f"hit {i} for {query!r}" for i in range(1, 4))
    elif name == "fetch_page":
        text = f"page body for {arguments.get('url', '')!r}"
    else:
        text = "\n".join(f"section {i}: lorem ipsum" for i in range(1, 11))
    return {
        "content": [{"type": "text", "text": text}],
        "isError": False,
        "_meta": {"cost_units": TOOLS[name]["cost_units"]},
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "mock-mcp"}


@app.post("/mcp")
async def mcp(request: Request) -> JSONResponse:
    payload = await request.json()
    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}
    mode = request.headers.get("X-Mock-Mode") or request.query_params.get("mode")

    if mode == "slow":
        delay_ms = int(request.headers.get("X-Mock-Delay-Ms", "1000"))
        await sleep(delay_ms / 1000)
    if mode == "error":
        return JSONResponse(_rpc_error(req_id, -32603, "mock internal error"))

    meta = {"received_headers": _received_headers(request)}

    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "agad-mock-mcp", "version": "0.1.0"},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": name,
                    "description": spec["description"],
                    "inputSchema": {"type": "object"},
                }
                for name, spec in TOOLS.items()
            ]
        }
    elif method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return JSONResponse(_rpc_error(req_id, -32602, f"unknown tool: {name}"))
        result = _call_tool(name, params.get("arguments") or {})
        result["_meta"] = {**result["_meta"], **meta}
        return JSONResponse(_rpc_result(req_id, result))
    else:
        return JSONResponse(_rpc_error(req_id, -32601, f"method not found: {method}"))

    result["_meta"] = meta
    return JSONResponse(_rpc_result(req_id, result))
