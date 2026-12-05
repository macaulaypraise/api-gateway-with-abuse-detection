"""SignalStore against real Redis with a FakeClock."""

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.core.clock import FakeClock
from app.services.signals import WINDOW_S, SignalStore, subject_for

TEST_REDIS_URL = os.environ["TEST_REDIS_URL"]
T0 = 1_800_000_000.0 - (1_800_000_000.0 % WINDOW_S)  # start of a window


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(start=T0)


def test_subject_prefers_the_account() -> None:
    assert subject_for("alice", "1.2.3.4") == "u:alice"
    assert subject_for("anonymous", "1.2.3.4") == "ip:1.2.3.4"
    assert subject_for(None, "1.2.3.4") == "ip:1.2.3.4"


async def test_timing_needs_enough_gaps(redis_client: Redis, clock: FakeClock) -> None:
    store = SignalStore(redis_client, clock)
    for _ in range(8):  # 7 gaps
        f = await store.observe_request("u:a", "/x")
        clock.advance(1.0)
    assert f.timing_cv is None and f.rate_rpm is None
    f = await store.observe_request("u:a", "/x")  # 8 gaps
    assert f.timing_cv == pytest.approx(0.0)
    assert f.rate_rpm == pytest.approx(60.0)


async def test_novelty_and_errors_over_two_windows(
    redis_client: Redis, clock: FakeClock
) -> None:
    store = SignalStore(redis_client, clock)
    for i in range(30):
        f = await store.observe_request("u:s", f"/items/{i}")
        await store.record_status("u:s", 404 if i % 10 == 0 else 200)
        clock.advance(30.0)  # 900 s: spans the window boundary
    # 29 requests seen when the last was scored, all distinct, 3 errors
    assert f.path_novelty == pytest.approx(1.0, abs=0.05)
    assert f.error_ratio == pytest.approx(3 / 30, abs=0.01)


async def test_repeat_visits_lower_novelty(
    redis_client: Redis, clock: FakeClock
) -> None:
    store = SignalStore(redis_client, clock)
    for i in range(40):
        f = await store.observe_request("u:h", f"/items/{i % 5}")
        clock.advance(2.0)
    assert f.path_novelty == pytest.approx(5 / 40, abs=0.02)


async def test_gateway_429s_are_not_errors(
    redis_client: Redis, clock: FakeClock
) -> None:
    store = SignalStore(redis_client, clock)
    for _ in range(25):
        await store.observe_request("u:b", "/x")
        await store.record_status("u:b", 429)
    f = await store.observe_request("u:b", "/x")
    assert f.error_ratio == 0.0


async def test_old_windows_drop_out(redis_client: Redis, clock: FakeClock) -> None:
    store = SignalStore(redis_client, clock)
    for i in range(25):
        await store.observe_request("u:c", f"/p/{i}")
    clock.advance(2 * WINDOW_S)
    f = await store.observe_request("u:c", "/p/0")
    assert f.path_novelty is None  # 1 request in the look-back


async def test_login_failure_spread_and_breached_ratio(
    redis_client: Redis, clock: FakeClock
) -> None:
    store = SignalStore(redis_client, clock)
    for i in range(6):
        await store.record_login_failure("ip:9.9.9.9", f"victim{i}", breached=True)
    await store.record_login_failure("ip:9.9.9.9", "victim0", breached=False)
    f = await store.observe_request("ip:9.9.9.9", "/auth/login")
    assert f.fail_usernames == 6
    assert f.breached_fail_ratio == pytest.approx(6 / 7)
    assert await store.clients_failing_on("victim0") == 1


async def test_breached_ratio_needs_two_failures(
    redis_client: Redis, clock: FakeClock
) -> None:
    store = SignalStore(redis_client, clock)
    await store.record_login_failure("ip:8.8.8.8", "me", breached=True)
    f = await store.observe_request("ip:8.8.8.8", "/auth/login")
    assert f.fail_usernames == 1 and f.breached_fail_ratio is None
