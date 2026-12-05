"""Clock abstraction and its use by the v1 services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.clock import REAL_CLOCK, FakeClock, RealClock, clock_from
from app.services.graduated_response import (
    THROTTLE_DELAY_SECONDS,
    GraduatedResponseService,
)
from app.services.rate_limiter import RateLimiter
from app.services.shadow_logger import ShadowLogger


def test_fake_clock_advances_and_reports_ms() -> None:
    clock = FakeClock(start=1000.0)
    clock.advance(1.2346)
    assert clock.now() == pytest.approx(1001.2346)
    assert clock.now_ms() == 1_001_235  # rounded, not truncated


def test_fake_clock_refuses_to_go_backwards() -> None:
    clock = FakeClock(start=10.0)
    with pytest.raises(ValueError):
        clock.advance(-1)
    with pytest.raises(ValueError):
        clock.set(5.0)


async def test_fake_clock_sleep_advances_by_default() -> None:
    clock = FakeClock(start=0.0)
    await clock.sleep(2.5)
    assert clock.now() == 2.5
    assert clock.sleeps == [2.5]


async def test_fake_clock_sleep_can_record_without_advancing() -> None:
    clock = FakeClock(start=0.0, advance_on_sleep=False)
    await clock.sleep(2.5)
    assert clock.now() == 0.0
    assert clock.sleeps == [2.5]


def test_real_clock_is_close_to_wall_time() -> None:
    import time

    assert abs(RealClock().now() - time.time()) < 1.0


def test_clock_from_falls_back_to_real_clock() -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    assert clock_from(app) is REAL_CLOCK

    fake = FakeClock()
    app.state.clock = fake
    assert clock_from(app) is fake


async def test_rate_limiter_uses_injected_clock() -> None:
    redis = MagicMock()
    script = AsyncMock(return_value=[1, 9])
    redis.register_script = MagicMock(return_value=script)
    clock = FakeClock(start=1_700_000_000.0)

    await RateLimiter(redis, clock).check_rate_limit("c1", 10, 60)

    args = script.call_args.kwargs["args"]
    assert args[0] == 1_700_000_000_000
    assert args[3] == "1700000000000-c1"


async def test_throttle_waits_on_clock_not_wall_time() -> None:
    clock = FakeClock(start=0.0)
    await GraduatedResponseService(MagicMock(), clock).apply_throttle()
    assert clock.sleeps == [THROTTLE_DELAY_SECONDS]
    assert clock.now() == THROTTLE_DELAY_SECONDS


async def test_shadow_logger_timestamp_comes_from_clock() -> None:
    redis = MagicMock()
    redis.set = AsyncMock()
    await ShadowLogger(redis, FakeClock(start=1234.9)).log_shadow_event(
        request_id="r1", rule_triggered="x", client_id="c", path="/p"
    )
    stored = redis.set.call_args.args[1]
    assert '"timestamp": 1234' in stored
