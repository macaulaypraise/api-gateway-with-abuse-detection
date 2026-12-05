"""
Spike for Stage 2: does a client disconnect reach a streaming generator
through the full v1 middleware stack (six BaseHTTPMiddleware layers)?

Stage 2 releases budget leases on disconnect. If cancellation does not reach
the generator, leases leak and the middleware has to become pure ASGI first.

The test mounts a temporary streaming route whose generator, after its first
chunk, waits forever (an upstream stall). Only a propagated disconnect can
end it. The ASGI call is driven by hand so the disconnect is delivered at a
chosen moment, the way uvicorn delivers it.

Result (Starlette 1.0, uvicorn 0.42): it propagates. Caveat for Stage 2:
uvicorn advertises ASGI spec 2.3, so Starlette runs a disconnect listener. A
server advertising 2.4 makes Starlette rely on send() raising OSError
instead, and a stalled generator would not notice until its next chunk. The
stream meter should therefore not depend on framework cancellation alone;
lease expiry is the backstop.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from fastapi.responses import StreamingResponse

from app.core.security import create_access_token
from app.main import app

SPIKE_PATH = "/__spike/stream"
BOUND_S = 5.0  # upper bound for the whole exchange, not a sleep


@pytest.fixture
def spike_route() -> AsyncIterator[dict[str, bool]]:
    state = {"started": False, "cancelled": False, "cleaned_up": False}

    async def endless() -> AsyncIterator[bytes]:
        try:
            state["started"] = True
            yield b"data: first\n\n"
            await asyncio.Event().wait()  # never set: only cancellation ends this
            yield b"data: unreachable\n\n"
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        finally:
            state["cleaned_up"] = True

    async def endpoint() -> StreamingResponse:
        return StreamingResponse(endless(), media_type="text/event-stream")

    app.add_api_route(SPIKE_PATH, endpoint, methods=["GET"])
    yield state
    app.router.routes[:] = [
        r for r in app.router.routes if getattr(r, "path", None) != SPIKE_PATH
    ]


def _scope() -> dict[str, Any]:
    token = create_access_token({"sub": "spike_user", "role": "user"})
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # what uvicorn sends
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": SPIKE_PATH,
        "raw_path": SPIKE_PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }


async def test_disconnect_cancels_stream_through_full_middleware_stack(
    spike_route: dict[str, bool],
) -> None:
    first_chunk_sent = asyncio.Event()
    sent: list[dict[str, Any]] = []
    request_delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await first_chunk_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            first_chunk_sent.set()

    async with LifespanManager(app):
        await asyncio.wait_for(app(_scope(), receive, send), timeout=BOUND_S)

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200
    assert spike_route["started"]
    assert spike_route["cancelled"], "disconnect did not cancel the generator"
    assert spike_route["cleaned_up"]
