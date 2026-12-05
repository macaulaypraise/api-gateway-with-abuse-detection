"""
Concurrent-burst check of v1's sliding-window limiter.

The limiter stores each request as zset member '{now_ms}-{client_id}'.
Concurrent requests from one client in the same millisecond share a member,
so they are counted once and the limit is exceeded. This measures by how
much, three ways:

(a) service level, frozen clock — worst case, every call in one millisecond;
(b) service level, real clock — the burst fired with asyncio.gather;
(c) HTTP through the full middleware stack, real clock — closest to traffic.
"""

import asyncio
from typing import Any

from app.core.clock import REAL_CLOCK, Clock, FakeClock
from app.core.security import create_access_token
from app.main import app
from app.services.rate_limiter import RateLimiter


async def _service_burst(
    redis: Any, clock: Clock, *, limit: int, concurrency: int
) -> int:
    limiter = RateLimiter(redis, clock)
    results = await asyncio.gather(
        *(
            limiter.check_rate_limit("burst-client", limit, window_seconds=60)
            for _ in range(concurrency)
        )
    )
    return sum(1 for allowed, _ in results if allowed)


async def _http_burst(client: Any, *, concurrency: int) -> int:
    """Return how many requests the limiter admitted (anything that is not
    the limiter's own 429). Later middleware may still block admitted ones."""
    token = create_access_token({"sub": "burst_user", "role": "user"})
    headers = {"Authorization": f"Bearer {token}", "X-Forwarded-For": "198.18.0.1"}
    responses = await asyncio.gather(
        *(client.get("/gateway/proxy", headers=headers) for _ in range(concurrency))
    )
    return sum(
        1
        for r in responses
        if not (r.status_code == 429 and r.json()["detail"].startswith("Rate limit"))
    )


async def run(
    redis: Any,
    client: Any,
    *,
    limit: int = 100,
    concurrency: int = 300,
    trials: int = 5,
) -> dict[str, Any]:
    frozen: list[int] = []
    real: list[int] = []
    http: list[int] = []
    for _ in range(trials):
        await redis.flushdb()
        frozen.append(
            await _service_burst(
                redis, FakeClock(), limit=limit, concurrency=concurrency
            )
        )
        await redis.flushdb()
        real.append(
            await _service_burst(
                redis, REAL_CLOCK, limit=limit, concurrency=concurrency
            )
        )

    # (c) goes through the app, so its limit is the configured setting.
    previous_clock = app.state.clock
    app.state.clock = REAL_CLOCK
    try:
        for _ in range(trials):
            await redis.flushdb()
            http.append(await _http_burst(client, concurrency=concurrency))
    finally:
        app.state.clock = previous_clock
    await redis.flushdb()

    return {
        "limit": limit,
        "concurrency": concurrency,
        "trials": trials,
        "admitted_frozen_clock": frozen,
        "admitted_real_clock": real,
        "admitted_http_real_clock": http,
        "max_overshoot_real_clock": max(real) - limit,
        "max_overshoot_http": max(http) - limit,
        "note": (
            "Frozen clock is the worst case (all requests in one millisecond). "
            "Real-clock numbers depend on machine speed and scheduling: local "
            "Redis, one process, in-process ASGI transport."
        ),
    }
