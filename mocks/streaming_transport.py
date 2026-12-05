"""
httpx transport that streams an in-process ASGI app chunk by chunk.

httpx's own ASGITransport waits for the whole response body before returning,
so a stalled or dropped upstream stream cannot be tested through it. This
transport runs the app in a task and hands each body chunk to httpx as it is
sent. Closing the response (or cancelling the reader) delivers an
``http.disconnect`` to the app and cancels it, like a closed TCP connection.

An exception raised inside the app after the response started surfaces to the
reader as ``httpx.ReadError``, which is how a dropped upstream connection
looks to a real client.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import httpx

_END = object()


class _QueueStream(httpx.AsyncByteStream):
    def __init__(
        self, queue: asyncio.Queue[Any], task: asyncio.Task[None], closed: asyncio.Event
    ) -> None:
        self._queue = queue
        self._task = task
        self._closed = closed

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            item = await self._queue.get()
            if item is _END:
                return
            if isinstance(item, BaseException):
                raise httpx.ReadError(f"upstream stream broke: {item!r}") from item
            yield item

    async def aclose(self) -> None:
        self._closed.set()
        if not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task


class ASGIStreamTransport(httpx.AsyncBaseTransport):
    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        started: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        closed = asyncio.Event()
        request_sent = False

        scope = {
            "type": "http",
            # 2.3, like uvicorn: Starlette then listens for http.disconnect
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "root_path": "",
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "client": ("127.0.0.1", 0),
            "server": (request.url.host, request.url.port or 80),
        }

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                started.set_result(message)
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    await queue.put(message["body"])
                if not message.get("more_body", False):
                    await queue.put(_END)

        async def run() -> None:
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # surfaced to the reader
                if not started.done():
                    started.set_exception(exc)
                else:
                    await queue.put(exc)

        task = asyncio.create_task(run())
        start = await started
        return httpx.Response(
            status_code=start["status"],
            headers=[(k.decode(), v.decode()) for k, v in start.get("headers", [])],
            stream=_QueueStream(queue, task, closed),
            request=request,
        )
