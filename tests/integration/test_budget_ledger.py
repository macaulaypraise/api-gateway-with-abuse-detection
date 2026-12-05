"""Leased budget ledger against real Redis. Time is injected; nothing sleeps."""

import asyncio

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.core.clock import FakeClock
from app.services.budget import (
    BudgetKey,
    BudgetLedger,
    Denied,
    Lease,
    SettleStatus,
)

TEST_REDIS_URL = "redis://localhost:6379/1"
T0 = 1_800_000_000.0  # mid-window for 3600 s windows: 1.8e9 / 3600 = 500000 exactly
BUDGET = BudgetKey("user-1", "tokens", 3600)


@pytest_asyncio.fixture
async def redis_client():
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(start=T0 + 60)  # one minute into a window


@pytest.fixture
def ledger(redis_client: Redis, clock: FakeClock) -> BudgetLedger:
    return BudgetLedger(redis_client, clock)


async def _lease(
    ledger: BudgetLedger, amount: int, limit: int = 1000, ttl: float = 60
) -> Lease:
    result = await ledger.reserve(BUDGET, amount, limit, ttl_s=ttl)
    assert isinstance(result, Lease)
    return result


async def test_reserve_and_settle_swaps_reservation_for_actual(
    ledger: BudgetLedger,
) -> None:
    lease = await _lease(ledger, 300)
    assert (lease.used, lease.reserved) == (0, 300)

    result = await ledger.settle(lease, 250, estimated=False)

    assert result.status is SettleStatus.SETTLED
    assert (result.released, result.charged) == (300, 250)
    state = await ledger.state(BUDGET)
    assert (state.used, state.reserved, state.active_leases) == (250, 0, 0)


async def test_reservation_beyond_limit_is_denied_and_changes_nothing(
    ledger: BudgetLedger,
) -> None:
    await _lease(ledger, 800)
    denied = await ledger.reserve(BUDGET, 300, 1000, ttl_s=60)

    assert isinstance(denied, Denied)
    assert (denied.used, denied.reserved, denied.limit) == (0, 800, 1000)
    assert denied.retry_after_s == 3600 - 60  # until the window rolls
    assert (await ledger.state(BUDGET)).reserved == 800


async def test_concurrent_reserve_never_exceeds_limit(ledger: BudgetLedger) -> None:
    results = await asyncio.gather(
        *(ledger.reserve(BUDGET, 7, 1000, ttl_s=60) for _ in range(500))
    )
    granted = [r for r in results if isinstance(r, Lease)]
    state = await ledger.state(BUDGET)

    assert len(granted) == 1000 // 7
    assert state.used + state.reserved <= 1000
    assert state.reserved == 7 * len(granted)
    # Each grant saw the invariant hold at the moment it was made
    assert all(g.used + g.reserved <= 1000 for g in granted)


async def test_lease_reclaimed_after_ttl(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    stale = await _lease(ledger, 600, ttl=30)
    clock.advance(31)

    fresh = await ledger.reserve(BUDGET, 900, 1000, ttl_s=30)

    assert isinstance(fresh, Lease)  # only possible if the 600 came back
    state = await ledger.state(BUDGET)
    assert (state.reserved, state.active_leases) == (900, 1)
    assert stale.id != fresh.id


async def test_settle_is_idempotent(ledger: BudgetLedger) -> None:
    lease = await _lease(ledger, 100)
    first = await ledger.settle(lease, 80, estimated=False)
    second = await ledger.settle(lease, 80, estimated=False)

    assert first.status is SettleStatus.SETTLED
    assert second.status is SettleStatus.DUPLICATE
    assert (second.charged, second.released) == (0, 0)
    assert (await ledger.state(BUDGET)).used == 80


async def test_late_settle_charges_debt_and_reserved_stays_non_negative(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    lease = await _lease(ledger, 400, ttl=30)
    clock.advance(31)
    await _lease(ledger, 100)  # reclaims the expired lease

    result = await ledger.settle(lease, 350, estimated=True)

    assert result.status is SettleStatus.LATE
    assert result.charged == 350
    state = await ledger.state(BUDGET)
    assert state.used == 350
    assert state.reserved == 100  # only the live lease; never negative


async def test_late_settle_without_intermediate_reserve_still_reclaims(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    lease = await _lease(ledger, 400, ttl=30)
    clock.advance(31)

    result = await ledger.settle(lease, 50, estimated=False)

    assert result.status is SettleStatus.LATE
    state = await ledger.state(BUDGET)
    assert (state.used, state.reserved, state.active_leases) == (50, 0, 0)


async def test_settle_after_window_roll_is_charged_to_current_window(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    lease = await _lease(ledger, 500, ttl=7200)  # outlives the window
    done = await _lease(ledger, 200)
    await ledger.settle(done, 200, estimated=False)
    assert (await ledger.state(BUDGET)).used == 200

    clock.advance(3600)  # next window
    result = await ledger.settle(lease, 450, estimated=False)

    assert result.status is SettleStatus.SETTLED
    state = await ledger.state(BUDGET)
    assert state.used == 450  # previous window's 200 is gone; this charge counts
    assert state.reserved == 0


async def test_open_lease_keeps_holding_budget_across_window_roll(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    await _lease(ledger, 900, ttl=7200)
    clock.advance(3600)

    denied = await ledger.reserve(BUDGET, 200, 1000, ttl_s=60)

    assert isinstance(denied, Denied)
    assert (denied.used, denied.reserved) == (0, 900)


async def test_release_returns_whole_reservation(ledger: BudgetLedger) -> None:
    lease = await _lease(ledger, 700)
    result = await ledger.release(lease)

    assert result.status is SettleStatus.SETTLED
    assert (result.released, result.charged) == (700, 0)
    state = await ledger.state(BUDGET)
    assert (state.used, state.reserved) == (0, 0)


async def test_reserve_is_idempotent_for_the_same_lease_id(
    ledger: BudgetLedger,
) -> None:
    first = await ledger.reserve(BUDGET, 300, 1000, ttl_s=60, lease_id="req-1")
    again = await ledger.reserve(BUDGET, 300, 1000, ttl_s=60, lease_id="req-1")

    assert isinstance(first, Lease) and isinstance(again, Lease)
    assert (await ledger.state(BUDGET)).reserved == 300


async def test_overshoot_appears_in_used_not_in_reserved(ledger: BudgetLedger) -> None:
    lease = await _lease(ledger, 1000)  # fills the budget
    await ledger.settle(lease, 1300, estimated=False)  # estimate was too low

    state = await ledger.state(BUDGET)
    assert (state.used, state.reserved) == (1300, 0)
    assert isinstance(await ledger.reserve(BUDGET, 1, 1000, ttl_s=60), Denied)


async def test_budgets_are_isolated_by_subject_meter_and_window(
    ledger: BudgetLedger,
) -> None:
    others = [
        BudgetKey("user-2", "tokens", 3600),
        BudgetKey("user-1", "cost_micro_usd", 3600),
        BudgetKey("user-1", "tokens", 60),
    ]
    await _lease(ledger, 1000)
    for key in others:
        assert isinstance(await ledger.reserve(key, 1000, 1000, ttl_s=60), Lease)


async def test_production_mode_uses_redis_time(redis_client: Redis) -> None:
    ledger = BudgetLedger(redis_client)  # no clock: Redis TIME
    lease = await ledger.reserve(BUDGET, 10, 100, ttl_s=60)
    assert isinstance(lease, Lease)

    seconds, micros = await redis_client.time()
    redis_now_ms = seconds * 1000 + micros // 1000
    assert 59_000 <= lease.expires_at_ms - redis_now_ms <= 60_000


async def test_all_keys_share_one_hash_tag() -> None:
    keys = BudgetKey("tenant{a} b", "tokens", 60).keys
    tags = {k[k.index("{") + 1 : k.index("}")] for k in keys}
    assert tags == {"tenant_a__b:tokens:60"}
    assert all(k.count("{") == 1 and k.count("}") == 1 for k in keys)


async def test_invalid_amounts_rejected(ledger: BudgetLedger) -> None:
    with pytest.raises(ValueError):
        await ledger.reserve(BUDGET, -1, 100, ttl_s=60)
    lease = await _lease(ledger, 10)
    with pytest.raises(ValueError):
        await ledger.settle(lease, -5, estimated=False)


async def test_metrics_count_overshoot_estimates_and_late_settles(
    ledger: BudgetLedger, clock: FakeClock
) -> None:
    from prometheus_client import REGISTRY

    def value(name: str, **labels: str) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    before_over = value("budget_overshoot_tokens_total", meter="tokens")
    before_est = value("budget_settled_tokens_total", meter="tokens", estimated="true")
    before_late = value("late_settles_total", meter="tokens")

    lease = await _lease(ledger, 100)
    await ledger.settle(lease, 130, estimated=True)
    expiring = await _lease(ledger, 50, ttl=10)
    clock.advance(11)
    await ledger.settle(expiring, 20, estimated=False)

    assert value("budget_overshoot_tokens_total", meter="tokens") - before_over == 30
    assert (
        value("budget_settled_tokens_total", meter="tokens", estimated="true")
        - before_est
        == 130
    )
    assert value("late_settles_total", meter="tokens") - before_late == 1
