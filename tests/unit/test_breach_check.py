"""Pwned Passwords range check: k-anonymity, padding, fail-open, cache."""

import hashlib

import httpx
import pytest

from app.services.breach_check import NullChecker, PrefixChecker, PwnedPasswordsChecker

LEAKED = "password123"
SHA = hashlib.sha1(LEAKED.encode()).hexdigest().upper()


def _range_body(include_hit: bool) -> str:
    lines = [
        "0018A45C4D1DEF81644B54AB7F969B88D65:3",
        "00D4F6E8FA6EECAD2A3AA415EEC418D38EC:0",
    ]
    if include_hit:
        lines.append(f"{SHA[5:]}:12345")
    return "\r\n".join(lines)


class Recorder:
    def __init__(self, *, include_hit: bool = True, fail: Exception | None = None):
        self.requests: list[httpx.Request] = []
        self.include_hit = include_hit
        self.fail = fail

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        return httpx.Response(200, text=_range_body(self.include_hit))


def _checker(rec: Recorder) -> PwnedPasswordsChecker:
    client = httpx.AsyncClient(transport=httpx.MockTransport(rec))
    return PwnedPasswordsChecker(client, base_url="https://range.test/range/")


async def test_only_the_prefix_leaves_the_process() -> None:
    rec = Recorder()
    assert await _checker(rec).is_breached(LEAKED) is True
    (req,) = rec.requests
    assert req.url.path == f"/range/{SHA[:5]}"
    assert req.headers["Add-Padding"] == "true"
    assert SHA[5:] not in str(req.url) and LEAKED not in str(req.url)
    assert not req.content


async def test_miss_and_padding_entries() -> None:
    assert await _checker(Recorder(include_hit=False)).is_breached(LEAKED) is False


async def test_padding_entry_with_zero_count_is_not_a_hit() -> None:
    class ZeroCount(Recorder):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=f"{SHA[5:]}:0")

    assert await _checker(ZeroCount()).is_breached(LEAKED) is False


@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("slow"), httpx.ConnectError("down")],
)
async def test_fails_open(error: Exception) -> None:
    assert await _checker(Recorder(fail=error)).is_breached(LEAKED) is None


async def test_server_error_fails_open() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(503))
    )
    assert await PwnedPasswordsChecker(client).is_breached(LEAKED) is None


async def test_prefix_is_cached() -> None:
    rec = Recorder()
    checker = _checker(rec)
    await checker.is_breached(LEAKED)
    await checker.is_breached(LEAKED)
    assert len(rec.requests) == 1


async def test_offline_checkers() -> None:
    assert await NullChecker().is_breached("x") is None
    assert await PrefixChecker("lk-").is_breached("lk-abc") is True
    assert await PrefixChecker("lk-").is_breached("abc") is False
