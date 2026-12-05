"""MCP proxy: header checks, loop breaker and per-tool quotas end to end."""

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from prometheus_client import REGISTRY

from app.config import get_settings
from app.core.security import create_access_token
from app.main import app
from app.services.rules import McpRule, Mode, RuleSet, install_snapshot
from mocks.mock_mcp import app as mock_mcp

V_NEW = "2026-07-28"


class CaptureTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.inner = httpx.ASGITransport(app=mock_mcp.app)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


class FailingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)


def auth(subject: str = "agent-1") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {create_access_token({'sub': subject, 'role': 'user'})}"
    }


def call(
    tool: str = "search_docs", req_id: int = 1, **arguments: object
) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {"query": "otters"}},
    }


def mcp_headers(
    tool: str = "search_docs", method: str = "tools/call"
) -> dict[str, str]:
    return {"MCP-Protocol-Version": V_NEW, "Mcp-Method": method, "Mcp-Name": tool}


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def mcp_settings() -> AsyncIterator[None]:
    s = get_settings()
    saved = (
        s.mcp_loop_threshold,
        s.mcp_tool_quotas,
        s.mcp_tool_quota_default,
        s.scraping_entropy_threshold,
    )
    s.mcp_loop_threshold = 5
    s.mcp_tool_quotas = '{"generate_report": 2}'
    s.mcp_tool_quota_default = 1000
    # Back-to-back in-process requests have near-constant gaps, which v1's
    # timing check flags at random. These tests are about the MCP policy.
    s.scraping_entropy_threshold = 0.0
    yield
    (
        s.mcp_loop_threshold,
        s.mcp_tool_quotas,
        s.mcp_tool_quota_default,
        s.scraping_entropy_threshold,
    ) = saved


@pytest_asyncio.fixture
async def upstream(mcp_settings: None) -> AsyncIterator[CaptureTransport]:
    transport = CaptureTransport()
    app.state.mcp_upstream = httpx.AsyncClient(
        transport=transport, base_url="http://mock-mcp"
    )
    yield transport
    await app.state.mcp_upstream.aclose()
    app.state.mcp_upstream = None


@pytest_asyncio.fixture
async def gateway(upstream: CaptureTransport) -> AsyncIterator[httpx.AsyncClient]:
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gw"
        ) as c:
            yield c


async def test_valid_call_is_forwarded_with_mcp_headers_but_not_gateway_auth(
    gateway: httpx.AsyncClient, upstream: CaptureTransport
) -> None:
    resp = await gateway.post(
        "/v1/mcp", json=call(), headers={**auth(), **mcp_headers()}
    )

    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["_meta"]["received_headers"] == {
        "Mcp-Method": "tools/call",
        "Mcp-Name": "search_docs",
        "Mcp-Protocol-Version": V_NEW,
    }
    forwarded = upstream.requests[0].headers
    assert "authorization" not in forwarded  # no token passthrough


async def test_header_body_mismatch_rejected_with_400(
    gateway: httpx.AsyncClient, upstream: CaptureTransport
) -> None:
    before = metric("mcp_header_mismatches_total", reason="name_differs")
    resp = await gateway.post(
        "/v1/mcp",
        json=call("generate_report"),
        headers={**auth(), **mcp_headers("search_docs")},  # cheap name, costly body
    )

    assert resp.status_code == 400
    body = resp.json()
    assert body["jsonrpc"] == "2.0" and body["id"] == 1
    assert body["error"]["code"] == -32020
    assert upstream.requests == []
    assert metric("mcp_header_mismatches_total", reason="name_differs") == before + 1


async def test_missing_headers_on_new_protocol_version_rejected(
    gateway: httpx.AsyncClient,
) -> None:
    resp = await gateway.post(
        "/v1/mcp", json=call(), headers={**auth(), "MCP-Protocol-Version": V_NEW}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["data"]["reason"] == "method_missing"


async def test_loop_breaker_trips(gateway: httpx.AsyncClient) -> None:
    before = metric("loop_breaker_trips_total", tool="search_docs")
    statuses = [
        (
            await gateway.post(
                "/v1/mcp", json=call(req_id=i), headers={**auth(), **mcp_headers()}
            )
        ).status_code
        for i in range(7)
    ]

    assert statuses == [200] * 5 + [429, 429]
    tripped = await gateway.post(
        "/v1/mcp", json=call(req_id=99), headers={**auth(), **mcp_headers()}
    )
    err = tripped.json()["error"]
    assert err["data"]["reason"] == "loop_detected"
    assert int(tripped.headers["Retry-After"]) >= 1
    assert metric("loop_breaker_trips_total", tool="search_docs") == before + 3

    # Different arguments, or a different agent, are not affected
    other_args = await gateway.post(
        "/v1/mcp", json=call(query="beavers"), headers={**auth(), **mcp_headers()}
    )
    other_agent = await gateway.post(
        "/v1/mcp", json=call(), headers={**auth("agent-2"), **mcp_headers()}
    )
    assert (other_args.status_code, other_agent.status_code) == (200, 200)


async def test_varied_tool_sequence_does_not_trip(gateway: httpx.AsyncClient) -> None:
    statuses = []
    for i in range(30):
        tool = ("search_docs", "fetch_page")[i % 2]
        args = (
            {"query": f"q{i}"}
            if tool == "search_docs"
            else {"url": f"https://x/{i // 3}"}
        )
        resp = await gateway.post(
            "/v1/mcp",
            json=call(tool, i, **args),
            headers={**auth(), **mcp_headers(tool)},
        )
        statuses.append(resp.status_code)
    assert set(statuses) == {200}


async def test_per_tool_quota(gateway: httpx.AsyncClient) -> None:
    statuses = []
    for i in range(3):
        resp = await gateway.post(
            "/v1/mcp",
            json=call("generate_report", i, period=f"q{i}"),
            headers={**auth(), **mcp_headers("generate_report")},
        )
        statuses.append(resp.status_code)
    assert statuses == [200, 200, 429]
    assert resp.json()["error"]["data"] == {
        "reason": "tool_quota",
        "tool": "generate_report",
        "limit": 2,
    }

    # Quota is per tool: other tools still work
    ok = await gateway.post("/v1/mcp", json=call(), headers={**auth(), **mcp_headers()})
    assert ok.status_code == 200


async def test_non_tool_methods_pass_without_quota(gateway: httpx.AsyncClient) -> None:
    body = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    hdrs = {**auth(), "MCP-Protocol-Version": V_NEW, "Mcp-Method": "tools/list"}
    for _ in range(10):
        resp = await gateway.post("/v1/mcp", json=body, headers=hdrs)
        assert resp.status_code == 200, resp.text
    assert len(resp.json()["result"]["tools"]) == 3


async def test_invalid_json_is_a_parse_error(gateway: httpx.AsyncClient) -> None:
    resp = await gateway.post(
        "/v1/mcp",
        content=b"{nope",
        headers={**auth(), "content-type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700


async def test_requires_authentication(gateway: httpx.AsyncClient) -> None:
    resp = await gateway.post("/v1/mcp", json=call(), headers=mcp_headers())
    assert resp.status_code == 401


async def test_upstream_unreachable_is_502(gateway: httpx.AsyncClient) -> None:
    app.state.mcp_upstream = httpx.AsyncClient(
        transport=FailingTransport(), base_url="http://x"
    )
    resp = await gateway.post(
        "/v1/mcp", json=call(), headers={**auth(), **mcp_headers()}
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == -32000


async def test_per_tool_loop_threshold_overrides_default(
    gateway: httpx.AsyncClient,
) -> None:
    s = get_settings()
    saved = s.mcp_loop_thresholds
    saved_quotas = s.mcp_tool_quotas
    s.mcp_loop_thresholds = '{"generate_report": 2}'
    s.mcp_tool_quotas = "{}"
    try:
        costly = [
            (
                await gateway.post(
                    "/v1/mcp",
                    json=call("generate_report", i, period="q1"),
                    headers={**auth(), **mcp_headers("generate_report")},
                )
            ).status_code
            for i in range(3)
        ]
        cheap = [
            (
                await gateway.post(
                    "/v1/mcp", json=call(req_id=i), headers={**auth(), **mcp_headers()}
                )
            ).status_code
            for i in range(3)
        ]
    finally:
        s.mcp_loop_thresholds = saved
        s.mcp_tool_quotas = saved_quotas
    assert costly == [200, 200, 429]  # its own threshold: 2
    assert cheap == [200, 200, 200]  # default threshold: 5


async def test_mcp_limits_come_from_the_active_rule_set(
    gateway: httpx.AsyncClient,
) -> None:
    store = app.state.rule_store
    rules = RuleSet(mcp=McpRule(loop_threshold=2, tool_quota_default=1000))
    install_snapshot(app.state, await store.activate(await store.publish(rules, "t")))
    codes = [
        (
            await gateway.post(
                "/v1/mcp", json=call(), headers={**auth(), **mcp_headers()}
            )
        ).status_code
        for _ in range(3)
    ]
    assert codes == [200, 200, 429]  # rule says 2, settings say 5


async def test_mcp_count_mode_counts_but_never_stops(
    gateway: httpx.AsyncClient,
) -> None:
    store = app.state.rule_store
    rules = RuleSet(
        mcp=McpRule(mode=Mode.COUNT, loop_threshold=1, tool_quota_default=1)
    )
    install_snapshot(app.state, await store.activate(await store.publish(rules, "t")))
    before = metric("rule_count_mode_hits_total", rule="mcp", action="loop_detected")
    codes = {
        (
            await gateway.post(
                "/v1/mcp", json=call(), headers={**auth(), **mcp_headers()}
            )
        ).status_code
        for _ in range(5)
    }
    assert codes == {200}
    assert (
        metric("rule_count_mode_hits_total", rule="mcp", action="loop_detected")
        == before + 4
    )
    # Protocol validity is not a rule: a mismatch is still refused
    resp = await gateway.post(
        "/v1/mcp", json=call("generate_report"), headers={**auth(), **mcp_headers()}
    )
    assert resp.status_code == 400
