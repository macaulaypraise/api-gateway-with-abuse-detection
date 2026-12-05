"""Streaming response that runs a cleanup callback however the response ends."""

from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class SettlingStreamingResponse(StreamingResponse):
    """StreamingResponse that runs ``on_close`` once the response ends, whether
    it completed, the client disconnected, or the request was cancelled.

    The callback is shielded: an outer anyio cancellation (shutdown, an
    enclosing timeout) is level-triggered and would otherwise cancel it too.
    """

    def __init__(self, *args: Any, on_close: Callable[[], Awaitable[None]], **kw: Any):
        super().__init__(*args, **kw)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._on_close()
