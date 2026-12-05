"""Tests for the mock MCP server."""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from mocks.mock_mcp import app as mock_mcp


@pytest_asyncio.fixture
async def mcp() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=mock_mcp.app), base_url="http://mock"
    ) as client:
        yield client


def rpc(method: str, params: dict | None = None, req_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}


async def test_initialize(mcp: AsyncClient) -> None:
    resp = await mcp.post("/mcp", json=rpc("initialize"))
    result = resp.json()["result"]
    assert result["protocolVersion"] == mock_mcp.PROTOCOL_VERSION
    assert "tools" in result["capabilities"]


async def test_tools_list_has_three_tools(mcp: AsyncClient) -> None:
    resp = await mcp.post("/mcp", json=rpc("tools/list"))
    names = {t["name"] for t in resp.json()["result"]["tools"]}
    assert names == {"search_docs", "fetch_page", "generate_report"}


async def test_tools_call_returns_cost_and_echoes_routing_headers(
    mcp: AsyncClient,
) -> None:
    resp = await mcp.post(
        "/mcp",
        json=rpc("tools/call", {"name": "generate_report", "arguments": {}}),
        headers={"Mcp-Method": "tools/call", "Mcp-Name": "generate_report"},
    )
    meta = resp.json()["result"]["_meta"]
    assert meta["cost_units"] == 50
    assert meta["received_headers"] == {
        "Mcp-Method": "tools/call",
        "Mcp-Name": "generate_report",
    }


async def test_unknown_tool_is_rpc_error(mcp: AsyncClient) -> None:
    resp = await mcp.post("/mcp", json=rpc("tools/call", {"name": "nope"}))
    assert resp.json()["error"]["code"] == -32602


async def test_unknown_method_is_rpc_error(mcp: AsyncClient) -> None:
    resp = await mcp.post("/mcp", json=rpc("resources/list"))
    assert resp.json()["error"]["code"] == -32601


async def test_error_mode(mcp: AsyncClient) -> None:
    resp = await mcp.post(
        "/mcp", json=rpc("tools/list"), headers={"X-Mock-Mode": "error"}
    )
    assert resp.json()["error"]["code"] == -32603


async def test_slow_mode_uses_injected_sleep(
    mcp: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(mock_mcp, "sleep", fake_sleep)
    await mcp.post(
        "/mcp",
        json=rpc("tools/list"),
        headers={"X-Mock-Mode": "slow", "X-Mock-Delay-Ms": "250"},
    )
    assert calls == [0.25]


async def test_health(mcp: AsyncClient) -> None:
    resp = await mcp.get("/health")
    assert resp.json()["service"] == "mock-mcp"
