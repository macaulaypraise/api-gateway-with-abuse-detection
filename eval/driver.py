"""
Event-driven, in-process scenario runner.

All sessions of a scenario are merged onto one simulated timeline. For each
event the driver moves the FakeClock to the event time, compresses Redis TTLs
to match, and sends the request through the full ASGI app (every v1
middleware, real Redis, real Postgres) via httpx's ASGITransport.

What this measures: the gateway's decision logic on precisely known traffic.
What it does not: network effects. Requests are sent one at a time, and the
gateway sees the scheduled times exactly unless a jitter model is applied
(``jitter_ms``), which adds |N(0, jitter_ms)| delay per request.

Import this module only after ``eval.env.bootstrap_env()``.
"""

import logging
import random
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import bcrypt
import structlog
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text

from app.config import get_settings
from app.core.clock import FakeClock
from app.core.database import AsyncSessionFactory, Base, engine
from app.core.security import create_access_token
from app.main import app
from app.models.user import User, UserRole
from app.services.breach_check import PrefixChecker
from app.services.rules import (
    ACTIVE_KEY,
    Snapshot,
    default_rules,
    install_snapshot,
    version_key,
)
from eval.adversaries import PROBE_PASSWORD
from eval.breach import LEAKED_PREFIX
from eval.model import Event, Role, Scenario
from eval.redis_time import TtlShifter

SIM_EPOCH = 1_800_000_000.0
TTL_SHIFT_STEP_S = 1.0


class Outcome:
    OK = "ok"
    SOFT_BLOCK = "soft_block"  # abuse detector: 429 temporary block
    AUTH_BLOCK = "auth_block"  # login route stuffing check: 403
    HARD_BLOCK = "hard_block"  # Bloom filter: 403
    RATE_LIMITED = "rate_limited"  # sliding window: 429
    LOGIN_OK = "login_ok"
    LOGIN_FAILED = "login_failed"  # 401: attempt reached the password check
    LOOP_DETECTED = "loop_detected"  # MCP repeated-call breaker: 429
    TOOL_QUOTA = "tool_quota"  # MCP per-tool quota: 429
    MCP_MISMATCH = "mcp_mismatch"  # MCP header/body mismatch: 400
    OTHER = "other"

    BLOCKS = frozenset({SOFT_BLOCK, AUTH_BLOCK, HARD_BLOCK, LOOP_DETECTED, TOOL_QUOTA})


def classify(resp: Response) -> tuple[str, bool]:
    """Return (outcome, throttled).

    ``throttled`` marks a request the abuse detector delayed but still served
    (v1 adds Retry-After to a 200 or 401). It is a behavioural action too.
    """
    code = resp.status_code
    detail = ""
    if resp.headers.get("content-type", "").startswith("application/json"):
        body: Any = resp.json()
        detail = str(body.get("detail", "")) if isinstance(body, dict) else ""
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict) and code >= 400:  # MCP JSON-RPC error
            data = error.get("data")
            reason = str(data.get("reason", "")) if isinstance(data, dict) else ""
            if reason in (Outcome.LOOP_DETECTED, Outcome.TOOL_QUOTA):
                return reason, False
            if error.get("code") == -32020:
                return Outcome.MCP_MISMATCH, False
    # A delayed request can end in any served status (a scraper's 404 too)
    throttled = code in (200, 401, 404) and "retry-after" in resp.headers
    if code == 200:
        return (
            Outcome.LOGIN_OK if "access_token" in resp.text else Outcome.OK
        ), throttled
    if code == 401:
        return Outcome.LOGIN_FAILED, throttled
    if code == 429:
        if detail.startswith("Rate limit exceeded"):
            return Outcome.RATE_LIMITED, False
        return Outcome.SOFT_BLOCK, False
    if code == 403:
        blocked = (
            Outcome.AUTH_BLOCK if "failed attempts" in detail else Outcome.HARD_BLOCK
        )
        return blocked, False
    return f"{Outcome.OTHER}:{code}", False


@dataclass
class Record:
    session_id: str
    role: Role
    label: str
    t: float
    outcome: str
    throttled: bool
    path: str = ""

    @property
    def behavioural_action(self) -> bool:
        return self.throttled or self.outcome in Outcome.BLOCKS

    @property
    def any_action(self) -> bool:
        return self.behavioural_action or self.outcome == Outcome.RATE_LIMITED


@dataclass
class RunResult:
    scenario: Scenario
    jitter_ms: float
    records: list[Record] = field(default_factory=list)
    real_seconds: float = 0.0
    max_lag_s: float = 0.0  # worst (real - simulated) between TTL shifts
    keys_expired_by_shift: int = 0


@dataclass
class Harness:
    client: AsyncClient
    redis: Any
    clock: FakeClock


async def _prepare_database(probe_usernames: list[str]) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text("TRUNCATE TABLE users, rule_versions RESTART IDENTITY CASCADE")
        )
    # Cheap hash (rounds=4): eval-only users, keeps login probes fast.
    hashed = bcrypt.hashpw(PROBE_PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
    async with AsyncSessionFactory() as db:
        for name in probe_usernames:
            db.add(
                User(
                    username=name,
                    email=f"{name}@eval.local",
                    hashed_password=hashed,
                    is_active=True,
                    role=UserRole.USER,
                )
            )
        await db.commit()


@asynccontextmanager
async def harness(probe_usernames: list[str]) -> AsyncIterator[Harness]:
    clock = FakeClock(start=SIM_EPOCH, advance_on_sleep=False)
    previous_clock = getattr(app.state, "clock", None)
    app.state.clock = clock
    app.state.breach_checker = PrefixChecker(LEAKED_PREFIX)
    await _prepare_database(probe_usernames)
    try:
        # Drive the raw app, not manager.app: asgi-lifespan 2.1 shares one
        # scope["state"] dict across all requests, unlike uvicorn, which copies it.
        async with LifespanManager(app):
            # Lifespan configured INFO logging; per-request warnings would flood
            # the run. Keep errors only.
            structlog.configure(
                wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR)
            )
            # Start from a clean slate: a rule pointer left in the eval Redis DB
            # by an earlier run would otherwise be loaded and applied.
            await app.state.redis.flushdb()
            install_snapshot(app.state, Snapshot(0, default_rules(get_settings())))
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://eval"
            ) as client:
                yield Harness(client=client, redis=app.state.redis, clock=clock)
    finally:
        app.state.clock = previous_clock
        app.state.breach_checker = None


def _jittered(events: list[Event], jitter_ms: float, rng: random.Random) -> list[Event]:
    if jitter_ms <= 0:
        return sorted(events, key=lambda e: e.t)
    last: dict[str, float] = {}
    out: list[Event] = []
    for ev in sorted(events, key=lambda e: e.t):
        t = ev.t + abs(rng.gauss(0, jitter_ms / 1000))
        t = max(t, last.get(ev.session_id, -1.0) + 0.001)  # keep per-session order
        last[ev.session_id] = t
        out.append(Event(t, ev.session_id, ev.method, ev.path, ev.json, ev.headers))
    return sorted(out, key=lambda e: e.t)


async def run_scenario(
    h: Harness, scenario: Scenario, *, jitter_ms: float = 0.0, seed: int = 0
) -> RunResult:
    await h.redis.flushdb()
    await app.state.bloom.sync_from_redis()
    # The flush removed the rule pointer; put back the snapshot this process
    # applies, or the rules watcher would fall back to the defaults mid-run.
    snap = getattr(app.state, "rules", None)
    if snap is not None and snap.version > 0:
        await h.redis.set(version_key(snap.version), snap.rules.model_dump_json())
        await h.redis.set(ACTIVE_KEY, snap.version)
    base = h.clock.now() + 3600.0
    h.clock.set(base)
    shifter = TtlShifter(h.redis)
    tokens = {
        s.id: create_access_token({"sub": s.username, "role": "user"})
        for s in scenario.sessions.values()
        if s.authenticated
    }

    result = RunResult(scenario=scenario, jitter_ms=jitter_ms)
    events = _jittered(scenario.events, jitter_ms, random.Random(seed))
    started = time.perf_counter()
    last_shift_sim = 0.0
    last_shift_real = started

    for ev in events:
        sim_delta = ev.t - last_shift_sim
        if sim_delta >= TTL_SHIFT_STEP_S:
            now_real = time.perf_counter()
            real_delta = now_real - last_shift_real
            result.max_lag_s = max(result.max_lag_s, real_delta - sim_delta)
            await shifter.shift(int((sim_delta - real_delta) * 1000))
            last_shift_sim, last_shift_real = ev.t, time.perf_counter()

        h.clock.set(base + ev.t)
        session = scenario.sessions[ev.session_id]
        headers = {**(ev.headers or {}), "X-Forwarded-For": session.ip}
        if session.id in tokens:
            headers["Authorization"] = f"Bearer {tokens[session.id]}"
        resp = await h.client.request(ev.method, ev.path, headers=headers, json=ev.json)
        outcome, throttled = classify(resp)
        result.records.append(
            Record(
                session.id,
                session.role,
                session.label,
                ev.t,
                outcome,
                throttled,
                ev.path,
            )
        )

    result.real_seconds = time.perf_counter() - started
    result.keys_expired_by_shift = shifter.expired_total
    return result
