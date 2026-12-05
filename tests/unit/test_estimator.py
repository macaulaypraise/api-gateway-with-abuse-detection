"""Pre-call token estimate."""

import pytest

from app.services import estimator as est
from app.services.estimator import (
    CharTokenizer,
    WordTokenizer,
    estimate_request,
    get_tokenizer,
)

WORDS = WordTokenizer()


def test_prompt_plus_max_tokens() -> None:
    body = {
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "one two three"},
        ],
        "max_tokens": 50,
    }
    e = estimate_request(body, WORDS, default_output_tokens=256)
    assert (e.prompt_tokens, e.output_tokens, e.total) == (5, 50, 55)
    assert not e.coarse


def test_default_output_when_max_tokens_missing_or_invalid() -> None:
    for extra in ({}, {"max_tokens": 0}, {"max_tokens": "lots"}):
        body = {"messages": [{"role": "user", "content": "hi"}], **extra}
        assert (
            estimate_request(body, WORDS, default_output_tokens=256).output_tokens
            == 256
        )


def test_max_completion_tokens_is_honoured() -> None:
    body = {"messages": [], "max_completion_tokens": 77}
    assert estimate_request(body, WORDS, 256).output_tokens == 77


def test_image_parts_make_the_estimate_coarse() -> None:
    body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this"},
                    {"type": "image_url", "image_url": {"url": "data:..."}},
                ],
            }
        ]
    }
    e = estimate_request(body, WORDS, 10)
    assert e.prompt_tokens == 3
    assert e.coarse


def test_char_tokenizer_is_always_coarse_and_adds_overhead() -> None:
    body = {"messages": [{"role": "user", "content": "abcdefgh"}], "max_tokens": 1}
    e = estimate_request(body, CharTokenizer(), 10)
    assert e.prompt_tokens == 2 + est.MESSAGE_OVERHEAD_TOKENS
    assert e.coarse


def test_malformed_messages_are_coarse_not_fatal() -> None:
    e = estimate_request({"messages": ["not a dict"]}, WORDS, 10)
    assert e.coarse and e.prompt_tokens == 0


def test_tiktoken_counts_text() -> None:
    tok = get_tokenizer("tiktoken")
    if tok.name != "tiktoken":
        pytest.skip("tiktoken encoding unavailable offline; fallback covered below")
    assert tok.count("hello world") == 2


def test_unknown_tokenizer_name_is_an_error() -> None:
    with pytest.raises(ValueError):
        get_tokenizer("nope")


def test_tiktoken_failure_falls_back_to_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> est.Tokenizer:
        raise OSError("download blocked")

    monkeypatch.setitem(est._FACTORIES, "broken", broken)
    get_tokenizer.cache_clear()
    try:
        assert get_tokenizer("broken").name == "chars"
    finally:
        get_tokenizer.cache_clear()
