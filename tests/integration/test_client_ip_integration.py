"""Per-IP failure tracking uses the resolved client IP."""

from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis

from app.config import get_settings

TEST_REDIS_URL = "redis://localhost:6379/1"


@pytest.fixture
def trust_loopback() -> Iterator[None]:
    # httpx's ASGITransport presents the peer as 127.0.0.1
    settings = get_settings()
    original = settings.trusted_proxies
    settings.trusted_proxies = "127.0.0.1"
    yield
    settings.trusted_proxies = original


async def _failed_login(client: AsyncClient, xff: str | None = None) -> int:
    headers = {"X-Forwarded-For": xff} if xff else {}
    resp = await client.post(
        "/auth/login",
        json={"username": "nobody", "password": "wrong-password"},
        headers=headers,
    )
    return resp.status_code


async def _failed_auth_keys() -> set[str]:
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    keys = {k async for k in redis.scan_iter("failed_auth:*")}
    await redis.aclose()
    return keys


async def test_header_ignored_when_no_proxy_trusted(client: AsyncClient) -> None:
    assert await _failed_login(client, xff="203.0.113.9") == 401
    assert "failed_auth:127.0.0.1" in await _failed_auth_keys()
    assert "failed_auth:203.0.113.9" not in await _failed_auth_keys()


async def test_header_used_when_peer_is_trusted(
    client: AsyncClient, trust_loopback: None
) -> None:
    assert await _failed_login(client, xff="203.0.113.9") == 401
    keys = await _failed_auth_keys()
    assert "failed_auth:203.0.113.9" in keys
    assert "failed_auth:127.0.0.1" not in keys


async def test_resolved_ip_does_not_leak_between_requests(
    client: AsyncClient, trust_loopback: None
) -> None:
    # The test client shares request.state across requests (asgi-lifespan),
    # so a cache on request.state would pin the first IP.
    await _failed_login(client, xff="203.0.113.1")
    await _failed_login(client, xff="203.0.113.2")
    keys = await _failed_auth_keys()
    assert {"failed_auth:203.0.113.1", "failed_auth:203.0.113.2"} <= keys
