"""LLM proxy with leased budgets: every exit path settles or releases."""

import json
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from prometheus_client import REGISTRY
from redis.asyncio import Redis

from app.config import get_settings
from app.core.security import create_access_token
from app.main import app
from app.services.budget import BudgetKey, BudgetLedger
from eval import asgi_driver
from mocks.mock_llm import app as mock_llm
from mocks.streaming_transport import ASGIStreamTransport

TEST_REDIS_URL = "redis://localhost:6379/1"
SUBJECT = "alice"
PATH = "/v1/llm/chat/completions"
PROMPT = {"role": "user", "content": "one two three four"}  # 4 words


class CountingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return await self.inner.handle_async_request(request)


class FailingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)


def auth() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {create_access_token({'sub': SUBJECT, 'role': 'user'})}"
    }


def body(max_tokens: int = 10, **extra: object) -> dict[str, object]:
    return {"model": "mock-1", "messages": [PROMPT], "max_tokens": max_tokens, **extra}


@pytest.fixture
def settings_for_mock() -> AsyncIterator[None]:
    s = get_settings()
    saved = (s.budget_tokenizer, s.budget_default_limit_tokens)
    s.budget_tokenizer = "words"  # count like the mock does
    yield
    s.budget_tokenizer, s.budget_default_limit_tokens = saved


@pytest_asyncio.fixture
async def upstream(settings_for_mock: None) -> AsyncIterator[CountingTransport]:
    transport = CountingTransport(ASGIStreamTransport(mock_llm.app))
    app.state.upstream = httpx.AsyncClient(
        transport=transport, base_url="http://mock-llm"
    )
    yield transport
    await app.state.upstream.aclose()
    app.state.upstream = None


@pytest_asyncio.fixture
async def gateway(upstream: CountingTransport) -> AsyncIterator[httpx.AsyncClient]:
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gw"
        ) as c:
            yield c


async def ledger_state() -> tuple[int, int, int]:
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    state = await BudgetLedger(redis).state(BudgetKey(SUBJECT, "tokens", 3600))
    await redis.aclose()
    return state.used, state.reserved, state.active_leases


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def content_events(text: str) -> int:
    return text.count('"content"')


async def test_completed_stream_settles_provider_usage(
    gateway: httpx.AsyncClient,
) -> None:
    before = metric("stream_settlements_total", outcome="completed", estimated="false")
    resp = await gateway.post(PATH, json=body(10), headers=auth())

    assert resp.status_code == 200
    assert content_events(resp.text) == 10
    assert '"usage"' in resp.text and resp.text.endswith("data: [DONE]\n\n")
    assert await ledger_state() == (14, 0, 0)  # 4 prompt + 10 output, from usage
    assert (
        metric("stream_settlements_total", outcome="completed", estimated="false")
        == before + 1
    )


async def test_missing_usage_settles_flagged_estimate(
    gateway: httpx.AsyncClient,
) -> None:
    before = metric("budget_settled_tokens_total", meter="tokens", estimated="true")
    resp = await gateway.post(
        PATH, json=body(10), headers={**auth(), "X-Mock-Mode": "no_usage"}
    )

    assert content_events(resp.text) == 10
    assert await ledger_state() == (14, 0, 0)  # prompt estimate + metered output
    assert (
        metric("budget_settled_tokens_total", meter="tokens", estimated="true")
        == before + 14
    )


async def test_stream_cut_at_ceiling(gateway: httpx.AsyncClient) -> None:
    before = metric("stream_cuts_total")
    resp = await gateway.post(
        PATH, json=body(5), headers={**auth(), "X-Mock-Output-Tokens": "40"}
    )

    events = resp.text.strip().split("\n\n")
    assert content_events(resp.text) == 5  # never more than the lease allows
    assert events[-2].startswith("event: error")
    error = json.loads(events[-2].split("data: ", 1)[1])["error"]
    assert error["type"] == "budget_exceeded"
    assert events[-1] == "data: [DONE]"
    used, reserved, leases = await ledger_state()
    assert (used, reserved, leases) == (4 + 6, 0, 0)  # refused chunk was generated
    assert metric("stream_cuts_total") == before + 1


async def test_budget_exceeded_refuses_without_calling_upstream(
    gateway: httpx.AsyncClient, upstream: CountingTransport
) -> None:
    get_settings().budget_default_limit_tokens = 10
    resp = await gateway.post(PATH, json=body(50), headers=auth())

    assert resp.status_code == 429
    assert "Budget exceeded" in resp.json()["detail"]
    assert int(resp.headers["Retry-After"]) >= 1
    assert upstream.calls == 0
    assert await ledger_state() == (0, 0, 0)


async def test_upstream_429_releases_lease_and_relays(
    gateway: httpx.AsyncClient,
) -> None:
    resp = await gateway.post(
        PATH, json=body(10), headers={**auth(), "X-Mock-Mode": "upstream_429"}
    )
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "1"
    assert await ledger_state() == (0, 0, 0)


async def test_upstream_unreachable_releases_lease(gateway: httpx.AsyncClient) -> None:
    app.state.upstream = httpx.AsyncClient(
        transport=FailingTransport(), base_url="http://x"
    )
    resp = await gateway.post(PATH, json=body(10), headers=auth())

    assert resp.status_code == 502
    assert await ledger_state() == (0, 0, 0)


async def test_upstream_drop_ends_with_error_event_and_settles(
    gateway: httpx.AsyncClient,
) -> None:
    resp = await gateway.post(
        PATH, json=body(10), headers={**auth(), "X-Mock-Mode": "drop"}
    )

    assert '"upstream_error"' in resp.text
    assert content_events(resp.text) == 5  # mock drops halfway
    assert await ledger_state() == (4 + 5, 0, 0)


async def test_non_stream_json_settles_usage(gateway: httpx.AsyncClient) -> None:
    resp = await gateway.post(PATH, json=body(7, stream=False), headers=auth())

    assert resp.status_code == 200
    assert resp.json()["usage"]["total_tokens"] == 11
    assert await ledger_state() == (11, 0, 0)


async def test_requires_authentication(gateway: httpx.AsyncClient) -> None:
    resp = await gateway.post(PATH, json=body(10))
    assert resp.status_code == 401


async def test_invalid_json_rejected(gateway: httpx.AsyncClient) -> None:
    resp = await gateway.post(
        PATH,
        content=b"not json",
        headers={**auth(), "content-type": "application/json"},
    )
    assert resp.status_code == 400
    assert await ledger_state() == (0, 0, 0)


# ── Disconnects: driven by hand, the way uvicorn delivers them ───────────────


async def _drive(
    disconnect_after: int, mock_headers: dict[str, str]
) -> asgi_driver.DriverResult:
    async with LifespanManager(app):
        return await asgi_driver.call(
            app,
            path=PATH,
            body=body(10),
            headers={**auth(), **mock_headers},
            disconnect_after_chunks=disconnect_after,
        )


async def test_disconnect_releases_lease(upstream: CountingTransport) -> None:
    before = metric(
        "stream_settlements_total", outcome="client_disconnect", estimated="true"
    )
    # Mock stalls for an hour after 5 of 10 tokens; the client leaves after 3.
    result = await _drive(3, {"X-Mock-Mode": "stall", "X-Mock-Stall-Seconds": "3600"})

    assert result.status == 200 and result.disconnected
    used, reserved, leases = await ledger_state()
    assert (reserved, leases) == (0, 0)
    assert 4 + 3 <= used <= 4 + 5  # what was generated before the client left
    assert (
        metric(
            "stream_settlements_total", outcome="client_disconnect", estimated="true"
        )
        == before + 1
    )


async def test_disconnect_before_first_byte_releases_lease(
    upstream: CountingTransport,
) -> None:
    result = await _drive(
        0, {"X-Mock-Mode": "slow_first_byte", "X-Mock-First-Byte-Delay-Ms": "3600000"}
    )

    assert result.disconnected
    assert await ledger_state() == (4, 0, 0)  # prompt was sent, nothing generated


async def test_outer_cancellation_still_settles(upstream: CountingTransport) -> None:
    """Server shutdown or an enclosing timeout cancels the whole request with
    an anyio cancel scope. Cancel scopes are level-triggered: without the
    shield around settlement, the settle call itself would be cancelled."""
    import anyio

    chunks = 0
    request_sent = False

    async def receive() -> dict[str, object]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": json.dumps(body(10)).encode()}
        await anyio.sleep_forever()
        return {}

    async with LifespanManager(app):
        async with anyio.create_task_group() as tg:

            async def send(message: dict[str, object]) -> None:
                nonlocal chunks
                if message["type"] == "http.response.body" and message.get("body"):
                    chunks += 1
                    if chunks == 3:
                        tg.cancel_scope.cancel()  # e.g. shutdown mid-stream

            headers = {**auth(), "X-Mock-Mode": "stall", "X-Mock-Stall-Seconds": "3600"}
            scope = asgi_driver.http_scope(
                "POST",
                PATH,
                {"content-type": "application/json", **headers},
                ("127.0.0.1", 1),
            )
            tg.start_soon(app, scope, receive, send)

    used, reserved, leases = await ledger_state()
    assert (reserved, leases) == (0, 0)
    assert used >= 4 + 3
