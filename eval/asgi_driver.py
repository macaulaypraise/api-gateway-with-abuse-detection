"""
Drive an ASGI app by hand and disconnect at a chosen point, like uvicorn.

httpx cannot deliver an ``http.disconnect`` mid-response, so the proxy's
disconnect tests and the Stage 2 disconnect run call the app directly. The
scope advertises ASGI spec 2.3, which is what uvicorn 0.42 sends; Starlette
then runs its disconnect listener and cancels the response on disconnect.
"""

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DriverResult:
    status: int | None = None
    chunks: list[bytes] = field(default_factory=list)
    disconnected: bool = False

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)


def http_scope(
    method: str, path: str, headers: dict[str, str], client: tuple[str, int]
) -> dict[str, Any]:
    raw = [(b"host", b"gateway")] + [
        (k.lower().encode(), v.encode()) for k, v in headers.items()
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw,
        "client": client,
        "server": ("gateway", 80),
    }


async def call(
    app: Any,
    *,
    path: str,
    body: dict[str, Any],
    headers: dict[str, str],
    disconnect_after_chunks: int | None = None,
    timeout_s: float = 10.0,
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> DriverResult:
    """POST ``body``; if ``disconnect_after_chunks`` is set, disconnect once that
    many non-empty body chunks have been sent (0 = right after the headers)."""
    result = DriverResult()
    payload = json.dumps(body).encode()
    request_sent = False
    trigger = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await trigger.wait()
        result.disconnected = True
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            result.status = message["status"]
            if disconnect_after_chunks == 0:
                trigger.set()
        elif message["type"] == "http.response.body":
            if message.get("body"):
                result.chunks.append(message["body"])
                if (
                    disconnect_after_chunks is not None
                    and len(result.chunks) >= disconnect_after_chunks
                ):
                    trigger.set()
            if not message.get("more_body", False):
                trigger.set()  # finished: a real client would now close too

    headers = {"content-type": "application/json", **headers}
    await asyncio.wait_for(
        app(http_scope("POST", path, headers, client), receive, send), timeout=timeout_s
    )
    return result
