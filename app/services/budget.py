"""
Leased budget ledger (v2 Stage 1).

A budget holds ``limit``, ``used`` and ``reserved`` for one subject, meter and
fixed window. Before an expensive call the caller reserves an estimate and
gets a lease with an expiry. Afterwards it settles the lease with the actual
amount, or releases it when nothing was produced.

Guarantees (each is a test):
- ``used + reserved <= limit`` after every reservation. ``used`` alone can pass
  the limit when actual usage beats the estimate; that excess is the overshoot
  the Stage 1 run measures.
- An expired lease is reclaimed by the next reserve or settle on the same
  budget, so a crashed gateway instance cannot hold budget forever.
- Settling twice is a no-op. Settling after the lease expired charges the
  actual amount to the current window as debt; ``reserved`` never goes below 0.
- Time comes from Redis ``TIME`` so instances cannot disagree. Tests and the
  eval harness may inject a clock instead; production code passes none.

Redis layout (one hash tag per budget, so one script touches one slot):
    bud:{<subject>:<meter>:<window_s>}:state    hash  used, reserved, window, limit
    bud:{<subject>:<meter>:<window_s>}:leases   zset  lease id -> expiry ms
    bud:{<subject>:<meter>:<window_s>}:amounts  hash  lease id -> reserved
    bud:{<subject>:<meter>:<window_s>}:settled  zset  settled id -> marker expiry
The current window number lives inside ``state`` and rolls inside the script,
so callers never compute window boundaries from their own clocks.
"""

import re
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any, cast

import structlog
from redis.asyncio import Redis

from app.core.clock import Clock
from app.core.metrics import (
    BUDGET_LATE_SETTLES,
    BUDGET_LEASES_RECLAIMED,
    BUDGET_OVERSHOOT_TOKENS,
    BUDGET_RESERVATIONS,
    BUDGET_SETTLED_TOKENS,
)

logger = structlog.get_logger()

LUA_DIR = Path(__file__).resolve().parent.parent / "core" / "lua"
_SAFE = re.compile(r"[^A-Za-z0-9_.:@\-]")


@cache
def _script_source(name: str) -> str:
    common = (LUA_DIR / "budget_common.lua").read_text()
    return common + "\n" + (LUA_DIR / f"{name}.lua").read_text()


def _tag_part(value: str) -> str:
    """Keep key parts free of braces and spaces so the hash tag stays intact."""
    cleaned = _SAFE.sub("_", value)
    if not cleaned:
        raise ValueError("budget key parts must not be empty")
    return cleaned


@dataclass(frozen=True)
class BudgetKey:
    subject: str
    meter: str = "tokens"
    window_s: int = 3600

    def __post_init__(self) -> None:
        if self.window_s <= 0:
            raise ValueError("window_s must be positive")

    @property
    def tag(self) -> str:
        return f"{_tag_part(self.subject)}:{_tag_part(self.meter)}:{self.window_s}"

    @property
    def keys(self) -> list[str]:
        base = f"bud:{{{self.tag}}}"
        return [f"{base}:state", f"{base}:leases", f"{base}:amounts", f"{base}:settled"]

    @property
    def window_ms(self) -> int:
        return self.window_s * 1000


@dataclass(frozen=True)
class Lease:
    id: str
    budget: BudgetKey
    amount: int
    ttl_ms: int
    expires_at_ms: int
    limit: int
    used: int  # ledger state right after this reservation
    reserved: int


@dataclass(frozen=True)
class Denied:
    budget: BudgetKey
    requested: int
    limit: int
    used: int
    reserved: int
    retry_after_s: int  # until the window rolls; leases may free budget sooner


class SettleStatus(StrEnum):
    SETTLED = "settled"
    DUPLICATE = "duplicate"
    LATE = "late"


@dataclass(frozen=True)
class SettleResult:
    status: SettleStatus
    released: int  # reservation returned
    charged: int  # added to used
    used: int
    reserved: int
    limit: int | None


@dataclass(frozen=True)
class BudgetState:
    used: int
    reserved: int
    limit: int | None
    window: int | None
    active_leases: int


def _retention_ms(window_ms: int, ttl_ms: int) -> int:
    # Keep state for the whole window, and settle markers long enough to catch
    # a retried settle of the longest-lived lease.
    return max(window_ms, ttl_ms) + 2 * ttl_ms


class BudgetLedger:
    def __init__(self, redis: Redis, clock: Clock | None = None) -> None:
        """``clock=None`` (production) uses Redis TIME inside the scripts."""
        self.redis = redis
        self.clock = clock
        self._reserve = redis.register_script(_script_source("budget_reserve"))
        self._settle = redis.register_script(_script_source("budget_settle"))

    def _now_arg(self) -> str:
        return "" if self.clock is None else str(self.clock.now_ms())

    async def reserve(
        self,
        budget: BudgetKey,
        amount: int,
        limit: int,
        *,
        ttl_s: float,
        lease_id: str | None = None,
    ) -> Lease | Denied:
        if amount < 0 or limit < 0:
            raise ValueError("amount and limit must be non-negative")
        lease_id = lease_id or uuid.uuid4().hex
        ttl_ms = int(ttl_s * 1000)
        raw: list[Any] = await self._reserve(
            keys=budget.keys,
            args=[
                lease_id,
                amount,
                limit,
                ttl_ms,
                budget.window_ms,
                _retention_ms(budget.window_ms, ttl_ms),
                self._now_arg(),
            ],
        )
        granted, used, reserved, lim, when_ms, reclaimed, reclaimed_n, now_ms, _ = (
            int(x) for x in raw
        )
        if reclaimed_n:
            BUDGET_LEASES_RECLAIMED.labels(meter=budget.meter).inc(reclaimed_n)
            logger.info(
                "budget_leases_reclaimed",
                budget=budget.tag,
                count=reclaimed_n,
                amount=reclaimed,
            )
        if not granted:
            BUDGET_RESERVATIONS.labels(meter=budget.meter, result="denied").inc()
            return Denied(
                budget=budget,
                requested=amount,
                limit=lim,
                used=used,
                reserved=reserved,
                retry_after_s=max(1, -(-(when_ms - now_ms) // 1000)),
            )
        BUDGET_RESERVATIONS.labels(meter=budget.meter, result="granted").inc()
        return Lease(
            id=lease_id,
            budget=budget,
            amount=amount,
            ttl_ms=ttl_ms,
            expires_at_ms=when_ms,
            limit=lim,
            used=used,
            reserved=reserved,
        )

    async def settle(
        self, lease: Lease, actual: int, *, estimated: bool
    ) -> SettleResult:
        """Swap the lease's reservation for ``actual``.

        ``estimated=True`` marks an amount the gateway counted itself because
        the provider never reported usage; it is metered separately.
        """
        if actual < 0:
            raise ValueError("actual must be non-negative")
        result = await self._run_settle(lease, actual)
        if result.status is not SettleStatus.DUPLICATE and actual:
            BUDGET_SETTLED_TOKENS.labels(
                meter=lease.budget.meter, estimated=str(estimated).lower()
            ).inc(actual)
        if result.status is SettleStatus.SETTLED and actual > lease.amount:
            BUDGET_OVERSHOOT_TOKENS.labels(meter=lease.budget.meter).inc(
                actual - lease.amount
            )
        if result.status is SettleStatus.LATE:
            BUDGET_LATE_SETTLES.labels(meter=lease.budget.meter).inc()
            logger.warning(
                "budget_late_settle",
                budget=lease.budget.tag,
                lease=lease.id,
                charged=actual,
            )
        return result

    async def release(self, lease: Lease) -> SettleResult:
        """Return the whole reservation; for calls that produced nothing."""
        return await self._run_settle(lease, 0)

    async def _run_settle(self, lease: Lease, actual: int) -> SettleResult:
        budget = lease.budget
        raw: list[Any] = await self._settle(
            keys=budget.keys,
            args=[
                lease.id,
                actual,
                budget.window_ms,
                _retention_ms(budget.window_ms, lease.ttl_ms),
                self._now_arg(),
            ],
        )
        status = raw[0].decode() if isinstance(raw[0], bytes) else str(raw[0])
        used, reserved, lim, released, charged, _, reclaimed_n = (
            int(x) for x in raw[1:]
        )
        if reclaimed_n:
            BUDGET_LEASES_RECLAIMED.labels(meter=budget.meter).inc(reclaimed_n)
        return SettleResult(
            status=SettleStatus(status),
            released=released,
            charged=charged,
            used=used,
            reserved=reserved,
            limit=None if lim < 0 else lim,
        )

    async def state(self, budget: BudgetKey) -> BudgetState:
        """Raw ledger state for inspection and tests. Does not roll or reclaim."""
        state_key, leases_key = budget.keys[0], budget.keys[1]
        raw = await cast(
            Awaitable[list[Any]],
            self.redis.hmget(state_key, ["used", "reserved", "limit", "window"]),
        )
        used, reserved, limit, window = (None if v is None else int(v) for v in raw)
        return BudgetState(
            used=used or 0,
            reserved=reserved or 0,
            limit=limit,
            window=window,
            active_leases=int(await self.redis.zcard(leases_key)),
        )
