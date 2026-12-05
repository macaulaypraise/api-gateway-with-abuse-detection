"""Tests for the mock LLM upstream. These prove the failure switches work
before any gateway code depends on them."""

import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from mocks.mock_llm import app as mock_llm

BODY = {
    "model": "mock-1",
    "messages": [{"role": "user", "content": "one two three four"}],
    "max_tokens": 10,
}


@pytest_asyncio.fixture
async def llm() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=mock_llm.app), base_url="http://mock"
    ) as client:
        yield client


@pytest.fixture
def recorded_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(mock_llm, "sleep", fake_sleep)
    return calls


def parse_sse(text: str) -> list[dict | str]:
    events: list[dict | str] = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        data = line.removeprefix("data: ")
        events.append(data if data == "[DONE]" else json.loads(data))
    return events


def content_chunks(events: list[dict | str]) -> int:
    return sum(
        1
        for e in events
        if isinstance(e, dict)
        and e.get("choices")
        and e["choices"][0]["delta"].get("content")
    )


def usage_of(events: list[dict | str]) -> dict | None:
    for e in events:
        if isinstance(e, dict) and e.get("usage"):
            return e["usage"]
    return None


async def test_normal_stream_reports_usage(llm: AsyncClient) -> None:
    resp = await llm.post("/v1/chat/completions", json=BODY)
    events = parse_sse(resp.text)

    assert resp.status_code == 200
    assert content_chunks(events) == 10
    assert usage_of(events) == {
        "prompt_tokens": 4,
        "completion_tokens": 10,
        "total_tokens": 14,
    }
    assert events[-1] == "[DONE]"


async def test_output_tokens_override_differs_from_max_tokens(
    llm: AsyncClient,
) -> None:
    resp = await llm.post(
        "/v1/chat/completions", json=BODY, headers={"X-Mock-Output-Tokens": "25"}
    )
    events = parse_sse(resp.text)
    assert content_chunks(events) == 25
    usage = usage_of(events)
    assert usage is not None
    assert usage["completion_tokens"] == 25


async def test_no_usage_mode_omits_usage(llm: AsyncClient) -> None:
    resp = await llm.post(
        "/v1/chat/completions", json=BODY, headers={"X-Mock-Mode": "no_usage"}
    )
    events = parse_sse(resp.text)
    assert content_chunks(events) == 10
    assert usage_of(events) is None
    assert events[-1] == "[DONE]"


async def test_mode_via_query_param(llm: AsyncClient) -> None:
    resp = await llm.post("/v1/chat/completions?mode=no_usage", json=BODY)
    assert usage_of(parse_sse(resp.text)) is None


async def test_upstream_429(llm: AsyncClient) -> None:
    resp = await llm.post(
        "/v1/chat/completions", json=BODY, headers={"X-Mock-Mode": "upstream_429"}
    )
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "1"


async def test_stall_waits_halfway_then_finishes(
    llm: AsyncClient, recorded_sleeps: list[float]
) -> None:
    resp = await llm.post(
        "/v1/chat/completions",
        json=BODY,
        headers={"X-Mock-Mode": "stall", "X-Mock-Stall-Seconds": "7.5"},
    )
    assert recorded_sleeps == [7.5]
    assert usage_of(parse_sse(resp.text)) is not None


async def test_slow_first_byte(llm: AsyncClient, recorded_sleeps: list[float]) -> None:
    await llm.post(
        "/v1/chat/completions",
        json=BODY,
        headers={
            "X-Mock-Mode": "slow_first_byte",
            "X-Mock-First-Byte-Delay-Ms": "1500",
        },
    )
    assert recorded_sleeps == [1.5]


async def test_drop_aborts_stream_halfway(llm: AsyncClient) -> None:
    received: list[str] = []
    with pytest.raises(mock_llm.MockStreamDropped):
        async with llm.stream(
            "POST", "/v1/chat/completions", json=BODY, headers={"X-Mock-Mode": "drop"}
        ) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    received.append(line)
    # Halfway point of 10 tokens; no usage chunk, no [DONE]
    assert len(received) <= 5
    assert all("usage" not in line and "[DONE]" not in line for line in received)


async def test_non_stream_returns_usage(llm: AsyncClient) -> None:
    resp = await llm.post("/v1/chat/completions", json={**BODY, "stream": False})
    assert resp.status_code == 200
    assert resp.json()["usage"]["completion_tokens"] == 10


async def test_health(llm: AsyncClient) -> None:
    resp = await llm.get("/health")
    assert resp.json()["service"] == "mock-llm"


async def test_tokens_per_chunk_groups_output(llm: AsyncClient) -> None:
    resp = await llm.post(
        "/v1/chat/completions",
        json={**BODY, "max_tokens": 10},
        headers={"X-Mock-Tokens-Per-Chunk": "4"},
    )
    events = parse_sse(resp.text)
    assert content_chunks(events) == 3  # 4 + 4 + 2
    usage = usage_of(events)
    assert usage is not None and usage["completion_tokens"] == 10
