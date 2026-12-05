"""
Stream meter for server-sent-event LLM responses (v2 Stage 2).

Relays upstream SSE bytes to the client event by event while it:
- counts output tokens in each content delta (the provider bills what it
  generated, so a chunk refused at the ceiling is still counted);
- captures the provider's usage block when one arrives;
- cuts the stream before a chunk would take output past the lease's output
  allowance, and sends the client a terminal error event instead (D6);
- turns an upstream read error into a terminal error event.

The meter never settles anything itself. The proxy route reads ``outcome``,
``output_tokens`` and ``usage`` in its ``finally`` block, so settlement runs
on every exit path, including a client disconnect, which leaves ``outcome``
unset because the relay is cancelled at a ``yield``.
"""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from app.services.estimator import Tokenizer


class StreamOutcome(StrEnum):
    COMPLETED = "completed"
    CUT = "cut"
    CLIENT_DISCONNECT = "client_disconnect"
    UPSTREAM_ERROR = "upstream_error"


@dataclass(frozen=True)
class Settlement:
    actual: int
    estimated: bool  # True when the provider's usage was not available


def terminal_event(error_type: str, message: str, **extra: Any) -> bytes:
    payload = {"error": {"type": error_type, "message": message, **extra}}
    return f"event: error\ndata: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode()


class StreamMeter:
    def __init__(self, tokenizer: Tokenizer, output_allowance: int) -> None:
        self.tokenizer = tokenizer
        self.output_allowance = output_allowance
        self.output_tokens = 0
        self.usage: dict[str, Any] | None = None
        self.outcome: StreamOutcome | None = None
        self._buffer = b""

    # ── parsing ──────────────────────────────────────────────────────────
    def _inspect(self, event: bytes) -> int:
        """Record usage; return output tokens carried by this event."""
        tokens = 0
        for line in event.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if not data or data == b"[DONE]":
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            usage = obj.get("usage")
            if isinstance(usage, dict):
                self.usage = usage
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") if isinstance(choice, dict) else None
                text = delta.get("content") if isinstance(delta, dict) else None
                if isinstance(text, str) and text:
                    tokens += max(1, self.tokenizer.count(text))
        return tokens

    # ── relay ────────────────────────────────────────────────────────────
    async def relay(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        try:
            async for chunk in chunks:
                self._buffer += chunk.replace(b"\r\n", b"\n")
                while b"\n\n" in self._buffer:
                    event, self._buffer = self._buffer.split(b"\n\n", 1)
                    tokens = self._inspect(event)
                    if self.output_tokens + tokens > self.output_allowance:
                        self.output_tokens += tokens  # generated, so billed
                        self.outcome = StreamOutcome.CUT
                        yield terminal_event(
                            "budget_exceeded",
                            "Output reached the reserved token budget",
                            output_tokens=self.output_tokens,
                        )
                        return
                    self.output_tokens += tokens
                    yield event + b"\n\n"
            if self._buffer.strip():
                self._inspect(self._buffer)
                yield self._buffer
            self.outcome = StreamOutcome.COMPLETED
        except httpx.HTTPError as exc:
            self.outcome = StreamOutcome.UPSTREAM_ERROR
            yield terminal_event(
                "upstream_error", f"Upstream stream failed: {type(exc).__name__}"
            )

    # ── accounting ───────────────────────────────────────────────────────
    def final_outcome(self) -> StreamOutcome:
        return self.outcome or StreamOutcome.CLIENT_DISCONNECT

    def settlement(self, prompt_estimate: int) -> Settlement:
        """Provider usage when it arrived; otherwise our own count, flagged."""
        if self.usage is not None:
            total = self.usage.get("total_tokens")
            if not isinstance(total, int):
                total = int(self.usage.get("prompt_tokens") or 0) + int(
                    self.usage.get("completion_tokens") or 0
                )
            return Settlement(actual=total, estimated=False)
        return Settlement(actual=prompt_estimate + self.output_tokens, estimated=True)
