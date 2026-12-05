"""
Signal recorders and readers for the v2 abuse score.

Subjects: ``u:{username}`` for authenticated requests, ``ip:{address}``
otherwise (IP is demoted, not dropped: v2/DESIGN.md D9). Every key of a
subject shares the hash tag ``{subject}`` so one pipeline stays on one shard.

Windowed signals use two fixed windows (current and previous, 600 s each),
which gives a 600–1200 s look-back without a sliding structure. Distinct
counts use HyperLogLog (PFADD/PFCOUNT, ~0.8% error), so memory per subject is
bounded however many paths or usernames an attacker tries.

One pipeline per request records and reads together; recording is not
atomic with reading, which is fine for statistics.
"""

import statistics

from redis.asyncio import Redis

from app.core.clock import REAL_CLOCK, Clock
from app.services.abuse_score import (
    MIN_GAPS,
    MIN_LOGIN_FAILURES,
    MIN_WINDOW_REQUESTS,
    Features,
)

WINDOW_S = 600
TIMING_SAMPLES = MIN_GAPS + 13  # 21 timestamps = 20 gaps
TIMING_TTL_S = 3600
WINDOW_TTL_S = 2 * WINDOW_S + 60


def subject_for(client_id: str | None, client_ip: str) -> str:
    if client_id and client_id != "anonymous":
        return f"u:{client_id}"
    return f"ip:{client_ip}"


def _k(subject: str, name: str, window: int | None = None) -> str:
    base = f"sig:{{{subject}}}:{name}"
    return base if window is None else f"{base}:{window}"


def _int(raw: bytes | str | None) -> int:
    return int(raw or 0)


def _timing(raw: list[bytes | str]) -> tuple[float | None, float | None]:
    # Newest first (LPUSH); a reordered pair from concurrent requests gives a
    # negative gap, so sort.
    stamps = sorted(int(x) for x in raw)
    gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
    if len(gaps) < MIN_GAPS:
        return None, None
    mean = statistics.fmean(gaps)
    if mean <= 0:
        return 0.0, None
    cv = statistics.pstdev(gaps) / mean
    rpm = 60_000.0 / mean
    return cv, rpm


class SignalStore:
    def __init__(self, redis: Redis, clock: Clock = REAL_CLOCK) -> None:
        self.redis = redis
        self.clock = clock

    def _window(self) -> int:
        return int(self.clock.now() // WINDOW_S)

    async def observe_request(self, subject: str, path: str) -> Features:
        """Record this request, then return the subject's features."""
        now_ms = self.clock.now_ms()
        w = self._window()
        t_key = _k(subject, "t")
        p_cur, p_prev = _k(subject, "paths", w), _k(subject, "paths", w - 1)
        n_cur, n_prev = _k(subject, "n", w), _k(subject, "n", w - 1)

        pipe = self.redis.pipeline(transaction=False)
        pipe.lpush(t_key, now_ms)
        pipe.ltrim(t_key, 0, TIMING_SAMPLES - 1)
        pipe.expire(t_key, TIMING_TTL_S)
        pipe.pfadd(p_cur, path)
        pipe.expire(p_cur, WINDOW_TTL_S)
        pipe.incr(n_cur)
        pipe.expire(n_cur, WINDOW_TTL_S)
        pipe.lrange(t_key, 0, -1)  # 7
        pipe.pfcount(p_cur, p_prev)  # 8
        pipe.mget(  # 9
            n_cur,
            n_prev,
            _k(subject, "4xx", w),
            _k(subject, "4xx", w - 1),
            _k(subject, "fails", w),
            _k(subject, "fails", w - 1),
            _k(subject, "breached", w),
            _k(subject, "breached", w - 1),
        )
        pipe.pfcount(_k(subject, "fail_users", w), _k(subject, "fail_users", w - 1))
        res = await pipe.execute()

        cv, rpm = _timing(res[7])
        distinct = int(res[8])
        n, errors, fails, breached = (
            _int(res[9][i]) + _int(res[9][i + 1]) for i in range(0, 8, 2)
        )
        enough = n >= MIN_WINDOW_REQUESTS
        return Features(
            timing_cv=cv,
            rate_rpm=rpm,
            path_novelty=min(distinct / n, 1.0) if enough else None,
            error_ratio=errors / n if enough else None,
            fail_usernames=int(res[10]),
            breached_fail_ratio=(
                breached / fails if fails >= MIN_LOGIN_FAILURES else None
            ),
        )

    async def record_status(self, subject: str, status: int) -> None:
        """Count client errors. 429 is excluded: it is the gateway's own
        enforcement, and counting it would make a block feed itself."""
        if 400 <= status < 500 and status != 429:
            key = _k(subject, "4xx", self._window())
            pipe = self.redis.pipeline(transaction=False)
            pipe.incr(key)
            pipe.expire(key, WINDOW_TTL_S)
            await pipe.execute()

    async def record_login_failure(
        self, subject: str, username: str, breached: bool | None
    ) -> None:
        """A failed login by ``subject`` against ``username``.

        Also records which clients failed on each username (the other spread
        direction). That signal is recorded but not scored: acting on it lets
        an attacker lock a victim out by failing on purpose (DESIGN §7).
        """
        w = self._window()
        keys = [
            _k(subject, "fails", w),
            _k(subject, "fail_users", w),
            _k(f"name:{username}", "fail_clients", w),
        ]
        pipe = self.redis.pipeline(transaction=False)
        pipe.incr(keys[0])
        pipe.pfadd(keys[1], username)
        pipe.pfadd(keys[2], subject)
        if breached:
            keys.append(_k(subject, "breached", w))
            pipe.incr(keys[-1])
        for key in keys:
            pipe.expire(key, WINDOW_TTL_S)
        await pipe.execute()

    async def clients_failing_on(self, username: str) -> int:
        """Distinct clients that failed on ``username`` (two windows)."""
        w = self._window()
        subject = f"name:{username}"
        return int(
            await self.redis.pfcount(
                _k(subject, "fail_clients", w), _k(subject, "fail_clients", w - 1)
            )
        )
