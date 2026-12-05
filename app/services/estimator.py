"""
Pre-call token estimate for an OpenAI-style chat request (v2 Stage 2).

estimate = prompt tokens (tokenizer over message text) + output allowance
(``max_tokens``, or the configured default when the client sets none).

The estimate is ``coarse`` when it is known to be weak: the tokenizer fell
back to a character heuristic, or the request carries content the tokenizer
cannot count (images, audio, files). Coarse estimates are still used; the
flag is logged and metered so the ledger shows how much of it is guesswork.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any, Protocol

import structlog

logger = structlog.get_logger()

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 4  # role and separators per message (approximate)
_TEXT_PART_TYPES = {"text", "input_text"}


class Tokenizer(Protocol):
    name: str
    exact: bool
    message_overhead: int  # tokens added per chat message for role/separators

    def count(self, text: str) -> int: ...


class CharTokenizer:
    """Characters ÷ 4. Always available; never exact."""

    name = "chars"
    exact = False
    message_overhead = MESSAGE_OVERHEAD_TOKENS

    def count(self, text: str) -> int:
        return -(-len(text) // CHARS_PER_TOKEN) if text else 0


class WordTokenizer:
    """Whitespace words. Matches the mock LLM's own counting; tests and eval only."""

    name = "words"
    exact = True
    message_overhead = 0

    def count(self, text: str) -> int:
        return len(text.split())


class TiktokenTokenizer:
    name = "tiktoken"
    exact = True
    message_overhead = MESSAGE_OVERHEAD_TOKENS

    def __init__(self, encoding: str = "cl100k_base") -> None:
        import tiktoken

        self._enc = tiktoken.get_encoding(encoding)  # may download on first use

    def count(self, text: str) -> int:
        return len(self._enc.encode(text, disallowed_special=())) if text else 0


_FACTORIES: dict[str, Callable[[], Tokenizer]] = {
    "tiktoken": TiktokenTokenizer,
    "words": WordTokenizer,
    "chars": CharTokenizer,
}


@cache
def get_tokenizer(name: str) -> Tokenizer:
    """Build once per name. tiktoken failures fall back to characters ÷ 4."""
    try:
        return _FACTORIES[name]()
    except KeyError:
        raise ValueError(f"unknown tokenizer {name!r}") from None
    except Exception as exc:  # e.g. encoding download blocked
        logger.warning("tokenizer_fallback", wanted=name, error=str(exc))
        return CharTokenizer()


@dataclass(frozen=True)
class Estimate:
    prompt_tokens: int
    output_tokens: int  # the output allowance the lease covers
    coarse: bool
    tokenizer: str

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.output_tokens


def _message_text(content: Any) -> tuple[str, bool]:
    """Return (text, has_uncountable_parts) for one message's content."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        texts: list[str] = []
        uncountable = False
        for part in content:
            if isinstance(part, dict) and part.get("type") in _TEXT_PART_TYPES:
                texts.append(str(part.get("text", "")))
            else:
                uncountable = True
        return "\n".join(texts), uncountable
    return str(content), True


def estimate_request(
    body: dict[str, Any], tokenizer: Tokenizer, default_output_tokens: int
) -> Estimate:
    messages = body.get("messages") or []
    prompt = 0
    coarse = not tokenizer.exact
    for message in messages:
        if not isinstance(message, dict):
            coarse = True
            continue
        text, uncountable = _message_text(message.get("content"))
        prompt += tokenizer.count(text) + tokenizer.message_overhead
        coarse = coarse or uncountable

    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    output = int(max_tokens) if isinstance(max_tokens, int) and max_tokens > 0 else 0
    if not output:
        output = default_output_tokens
    return Estimate(
        prompt_tokens=prompt,
        output_tokens=output,
        coarse=coarse,
        tokenizer=tokenizer.name,
    )
