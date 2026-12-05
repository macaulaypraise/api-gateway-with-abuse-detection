"""The eval harness end to end, against the test Redis and Postgres."""

import random
from collections.abc import Iterator

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.config import get_settings
from app.main import app
from eval.adversaries import a1_fixed_interval
from eval.driver import Outcome, harness, run_scenario
from eval.humans import HumanTimingModel
from eval.redis_time import TtlShifter

TEST_REDIS_URL = "redis://localhost:6379/1"


@pytest_asyncio.fixture
async def redis_client():
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def trust_loopback() -> Iterator[None]:
    settings = get_settings()
    original = settings.trusted_proxies
    settings.trusted_proxies = "127.0.0.1"
    yield
    settings.trusted_proxies = original


async def test_ttl_shifter_compresses_and_expires(redis_client: Redis) -> None:
    await redis_client.set("short", "1", ex=300)
    await redis_client.set("long", "1", ex=3600)
    await redis_client.set("forever", "1")
    shifter = TtlShifter(redis_client)

    expired, shifted = await shifter.shift(200_000)  # 200 s of simulated time
    assert (expired, shifted) == (0, 2)
    assert 95_000 <= await redis_client.pttl("short") <= 100_000

    expired, _ = await shifter.shift(150_000)
    assert expired == 1
    assert await redis_client.exists("short") == 0
    assert await redis_client.exists("forever") == 1


async def test_harness_runs_fixed_interval_bot_end_to_end(trust_loopback: None) -> None:
    sc = a1_fixed_interval(
        random.Random(0), HumanTimingModel(), sessions=2, requests=12, duration_s=120
    )
    previous_clock = getattr(app.state, "clock", None)
    async with harness(probe_usernames=[]) as h:
        result = await run_scenario(h, sc, jitter_ms=0)
    assert getattr(app.state, "clock", None) is previous_clock  # restored

    by_session: dict[str, list[str]] = {}
    for r in result.records:
        by_session.setdefault(r.session_id, []).append(r.outcome)
    assert len(result.records) == 24
    for outcomes in by_session.values():
        # Perfectly regular gaps: v1's timing check soft-blocks on the third
        # request (three samples, two identical gaps) and the block holds.
        assert outcomes[:2] == [Outcome.OK] * 2
        assert set(outcomes[2:]) == {Outcome.SOFT_BLOCK}
