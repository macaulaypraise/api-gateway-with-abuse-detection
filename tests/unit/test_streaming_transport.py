"""The streaming test transport delivers chunks as they are produced."""

import asyncio

import httpx
import pytest

from mocks.mock_llm import app as mock_llm
from mocks.streaming_transport import ASGIStreamTransport

BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 6}


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=ASGIStreamTransport(mock_llm.app), base_url="http://mock-llm"
    )


async def test_full_stream_arrives() -> None:
    async with client() as c:
        resp = await c.post("/v1/chat/completions", json=BODY)
    assert resp.status_code == 200
    assert resp.text.count('"content"') == 6
    assert resp.text.endswith("data: [DONE]\n\n")


async def test_first_chunk_arrives_before_a_stall_ends() -> None:
    async with client() as c:
        async with c.stream(
            "POST",
            "/v1/chat/completions",
            json=BODY,
            headers={"X-Mock-Mode": "stall", "X-Mock-Stall-Seconds": "3600"},
        ) as resp:
            it = resp.aiter_bytes()
            first = await asyncio.wait_for(anext(it), timeout=5)
            assert b'"content"' in first
            # closing here must not wait for the hour-long stall


async def test_drop_surfaces_as_read_error() -> None:
    async with client() as c:
        with pytest.raises(httpx.ReadError):
            async with c.stream(
                "POST",
                "/v1/chat/completions",
                json=BODY,
                headers={"X-Mock-Mode": "drop"},
            ) as resp:
                async for _ in resp.aiter_bytes():
                    pass


async def test_non_200_status_passes_through() -> None:
    async with client() as c:
        resp = await c.post(
            "/v1/chat/completions", json=BODY, headers={"X-Mock-Mode": "upstream_429"}
        )
    assert resp.status_code == 429
