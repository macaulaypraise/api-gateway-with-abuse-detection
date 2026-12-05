"""v1 services driven by a FakeClock against real Redis — no sleeps."""

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.core.clock import FakeClock
from app.services.abuse_detector import AbuseDetector
from app.services.rate_limiter import RateLimiter

TEST_REDIS_URL = "redis://localhost:6379/1"


@pytest_asyncio.fixture
async def redis_client():
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    yield client
    await client.flushdb()
    await client.aclose()


async def test_sliding_window_reopens_after_fake_window(redis_client: Redis) -> None:
    clock = FakeClock(start=1_700_000_000.0)
    limiter = RateLimiter(redis_client, clock)

    for _ in range(3):
        allowed, _ = await limiter.check_rate_limit("c1", limit=3, window_seconds=60)
        assert allowed
        clock.advance(0.01)

    allowed, _ = await limiter.check_rate_limit("c1", limit=3, window_seconds=60)
    assert not allowed

    clock.advance(61)
    allowed, _ = await limiter.check_rate_limit("c1", limit=3, window_seconds=60)
    assert allowed


async def test_fixed_interval_timing_has_zero_spread(redis_client: Redis) -> None:
    clock = FakeClock(start=1_700_000_000.0)
    detector = AbuseDetector(redis_client, clock)

    for _ in range(5):
        await detector.record_request_timing("bot", max_samples=20)
        clock.advance(1.0)

    assert await detector.compute_timing_entropy("bot") == 0.0


@pytest.mark.xfail(
    strict=True,
    reason=(
        "v1 bug, kept for the Stage 0 baseline: the limiter's zset member is "
        "'{now_ms}-{client_id}', so requests from one client in the same "
        "millisecond collapse into one entry and are under-counted"
    ),
)
async def test_same_millisecond_requests_are_each_counted(redis_client: Redis) -> None:
    clock = FakeClock(start=1_700_000_000.0)  # time does not move
    limiter = RateLimiter(redis_client, clock)

    admitted = 0
    for _ in range(10):
        allowed, _ = await limiter.check_rate_limit("c1", limit=3, window_seconds=60)
        admitted += allowed

    assert admitted == 3
