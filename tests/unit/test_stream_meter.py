"""Stream meter: relay, count, cut, and account."""

import json
from collections.abc import AsyncIterator

import httpx

from app.services.estimator import WordTokenizer
from app.services.stream_meter import StreamMeter, StreamOutcome


def chunk(text: str) -> bytes:
    body = {"choices": [{"index": 0, "delta": {"content": text}}]}
    return f"data: {json.dumps(body)}\n\n".encode()


def usage(prompt: int, completion: int) -> bytes:
    body = {
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    return f"data: {json.dumps(body)}\n\n".encode()


DONE = b"data: [DONE]\n\n"


async def feed(parts: list[bytes]) -> AsyncIterator[bytes]:
    for p in parts:
        yield p


async def collect(meter: StreamMeter, parts: list[bytes]) -> bytes:
    out = b""
    async for piece in meter.relay(feed(parts)):
        out += piece
    return out


async def test_relays_everything_and_reads_usage() -> None:
    parts = [chunk("tok "), chunk("tok "), usage(4, 2), DONE]
    meter = StreamMeter(WordTokenizer(), output_allowance=10)

    out = await collect(meter, parts)

    assert out == b"".join(parts)
    assert meter.outcome is StreamOutcome.COMPLETED
    assert meter.output_tokens == 2
    s = meter.settlement(prompt_estimate=99)
    assert (s.actual, s.estimated) == (6, False)


async def test_events_split_across_network_chunks() -> None:
    whole = chunk("a b") + chunk("c") + DONE
    pieces = [whole[i : i + 7] for i in range(0, len(whole), 7)]
    meter = StreamMeter(WordTokenizer(), output_allowance=10)

    out = await collect(meter, pieces)

    assert out == whole
    assert meter.output_tokens == 3


async def test_missing_usage_settles_flagged_estimate() -> None:
    meter = StreamMeter(WordTokenizer(), output_allowance=10)
    await collect(meter, [chunk("tok "), chunk("tok "), chunk("tok "), DONE])
    s = meter.settlement(prompt_estimate=5)
    assert (s.actual, s.estimated) == (8, True)


async def test_cut_at_ceiling_sends_terminal_event() -> None:
    meter = StreamMeter(WordTokenizer(), output_allowance=2)
    out = await collect(meter, [chunk("tok ")] * 5 + [usage(1, 5), DONE])

    events = out.decode().strip().split("\n\n")
    content_events = [e for e in events if '"content"' in e]
    assert len(content_events) == 2  # never past the allowance
    assert events[-2].startswith("event: error")
    assert (
        json.loads(events[-2].split("data: ", 1)[1])["error"]["type"]
        == "budget_exceeded"
    )
    assert events[-1] == "data: [DONE]"
    assert meter.outcome is StreamOutcome.CUT
    assert meter.output_tokens == 3  # the refused chunk was generated, so it counts
    assert meter.settlement(prompt_estimate=1).estimated


async def test_upstream_read_error_becomes_terminal_event() -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield chunk("tok ")
        raise httpx.ReadError("connection reset")

    meter = StreamMeter(WordTokenizer(), output_allowance=10)
    out = b""
    async for piece in meter.relay(broken()):
        out += piece

    assert meter.outcome is StreamOutcome.UPSTREAM_ERROR
    assert b'"upstream_error"' in out
    assert meter.output_tokens == 1


async def test_disconnect_leaves_outcome_unset() -> None:
    meter = StreamMeter(WordTokenizer(), output_allowance=10)
    relay = meter.relay(feed([chunk("tok "), chunk("tok "), DONE]))
    await anext(relay)
    await relay.aclose()  # what cancellation at a yield amounts to

    assert meter.outcome is None
    assert meter.final_outcome() is StreamOutcome.CLIENT_DISCONNECT
    assert meter.output_tokens == 1


async def test_usage_without_total_is_summed() -> None:
    raw = b'data: {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4}}\n\n'
    meter = StreamMeter(WordTokenizer(), output_allowance=10)
    await collect(meter, [raw, DONE])
    assert meter.settlement(0).actual == 7


async def test_non_json_and_crlf_are_tolerated() -> None:
    meter = StreamMeter(WordTokenizer(), output_allowance=10)
    out = await collect(meter, [b": keepalive\r\n\r\n", b"data: not json\n\n", DONE])
    assert meter.outcome is StreamOutcome.COMPLETED
    assert out.endswith(DONE)
