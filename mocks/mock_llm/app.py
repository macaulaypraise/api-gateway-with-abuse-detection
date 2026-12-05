"""
Mock LLM upstream — OpenAI-style chat completions with failure switches.

Every response is deterministic. One output "token" is one chunk containing
the text "tok ". Prompt tokens are counted as whitespace-separated words in
the message contents; that is a mock convention, not a real tokenizer.

Behaviour is selected per request, by header or query parameter
(header wins):

    X-Mock-Mode / ?mode=
        normal           stream, then a final usage chunk, then [DONE]
        no_usage         stream, then [DONE]; usage is never reported
        stall            stall halfway for X-Mock-Stall-Seconds, then finish
        slow_first_byte  wait X-Mock-First-Byte-Delay-Ms before the first chunk
        upstream_429     return 429 with Retry-After; no stream
        drop             stop halfway and abort the stream with no usage/[DONE]

    X-Mock-Output-Tokens   actual output length (default: max_tokens or 64).
                           Lets tests make the gateway's estimate deliberately
                           too low or too high.
    X-Mock-Token-Delay-Ms  delay between chunks (default 0)
    X-Mock-Tokens-Per-Chunk  tokens per content chunk (default 1); fewer, larger
                           chunks for long load runs

Run:  uvicorn mocks.mock_llm.app:app --port 8100
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

DEFAULT_OUTPUT_TOKENS = 64
DEFAULT_STALL_SECONDS = 30.0
DEFAULT_FIRST_BYTE_DELAY_MS = 2000
TOKEN_TEXT = "tok "

# Indirection so tests can replace waiting without real sleeps.
Sleeper = Callable[[float], Awaitable[None]]
sleep: Sleeper = asyncio.sleep


class Mode(StrEnum):
    NORMAL = "normal"
    NO_USAGE = "no_usage"
    STALL = "stall"
    SLOW_FIRST_BYTE = "slow_first_byte"
    UPSTREAM_429 = "upstream_429"
    DROP = "drop"


class Message(BaseModel):
    role: str
    content: str = ""


class ChatRequest(BaseModel):
    model: str = "mock-1"
    messages: list[Message] = Field(default_factory=list)
    max_tokens: int | None = None
    stream: bool = True


class MockStreamDropped(Exception):
    """Raised inside the stream to simulate an upstream connection drop."""


app = FastAPI(title="AGAD mock LLM")


def _option(request: Request, header: str, query: str) -> str | None:
    return request.headers.get(header) or request.query_params.get(query)


def _int_option(request: Request, header: str, query: str, default: int) -> int:
    raw = _option(request, header, query)
    return int(raw) if raw is not None else default


def _float_option(request: Request, header: str, query: str, default: float) -> float:
    raw = _option(request, header, query)
    return float(raw) if raw is not None else default


def count_prompt_tokens(messages: list[Message]) -> int:
    return sum(len(m.content.split()) for m in messages)


def _chunk(completion_id: str, model: str, payload: dict[str, Any]) -> str:
    body = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        **payload,
    }
    return f"data: {json.dumps(body)}\n\n"


async def _stream(
    *,
    mode: Mode,
    model: str,
    prompt_tokens: int,
    output_tokens: int,
    token_delay_s: float,
    stall_s: float,
    first_byte_delay_s: float,
    tokens_per_chunk: int = 1,
) -> AsyncIterator[str]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    halfway = output_tokens // 2
    step = max(1, tokens_per_chunk)

    if mode is Mode.SLOW_FIRST_BYTE:
        await sleep(first_byte_delay_s)

    for i in range(0, output_tokens, step):
        if i <= halfway < i + step and mode is Mode.STALL:
            await sleep(stall_s)
        if i <= halfway < i + step and mode is Mode.DROP:
            raise MockStreamDropped(f"dropped after {i} tokens")
        n = min(step, output_tokens - i)
        yield _chunk(
            completion_id,
            model,
            {"choices": [{"index": 0, "delta": {"content": TOKEN_TEXT * n}}]},
        )
        if token_delay_s:
            await sleep(token_delay_s)

    yield _chunk(
        completion_id,
        model,
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    )
    if mode is not Mode.NO_USAGE:
        yield _chunk(
            completion_id,
            model,
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": output_tokens,
                    "total_tokens": prompt_tokens + output_tokens,
                },
            },
        )
    yield "data: [DONE]\n\n"


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "mock-llm"}


@app.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request) -> Response:
    mode = Mode(_option(request, "X-Mock-Mode", "mode") or Mode.NORMAL)
    prompt_tokens = count_prompt_tokens(body.messages)
    output_tokens = _int_option(
        request,
        "X-Mock-Output-Tokens",
        "output_tokens",
        body.max_tokens or DEFAULT_OUTPUT_TOKENS,
    )

    if mode is Mode.UPSTREAM_429:
        return JSONResponse(
            status_code=429,
            content={"error": {"type": "rate_limit", "message": "mock upstream 429"}},
            headers={"Retry-After": "1"},
        )

    if not body.stream:
        return JSONResponse(
            {
                "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                "object": "chat.completion",
                "model": body.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": TOKEN_TEXT * output_tokens,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": output_tokens,
                    "total_tokens": prompt_tokens + output_tokens,
                },
            }
        )

    stream = _stream(
        mode=mode,
        model=body.model,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        token_delay_s=_int_option(request, "X-Mock-Token-Delay-Ms", "token_delay_ms", 0)
        / 1000,
        stall_s=_float_option(
            request, "X-Mock-Stall-Seconds", "stall_seconds", DEFAULT_STALL_SECONDS
        ),
        tokens_per_chunk=_int_option(
            request, "X-Mock-Tokens-Per-Chunk", "tokens_per_chunk", 1
        ),
        first_byte_delay_s=_int_option(
            request,
            "X-Mock-First-Byte-Delay-Ms",
            "first_byte_delay_ms",
            DEFAULT_FIRST_BYTE_DELAY_MS,
        )
        / 1000,
    )
    return StreamingResponse(stream, media_type="text/event-stream")
