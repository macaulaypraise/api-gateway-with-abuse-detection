"""
Clock abstraction.

Every service that reads time or waits takes a Clock so tests and the
evaluation harness can control time instead of sleeping. Production uses
RealClock; tests and eval/ use FakeClock.

The app-wide clock lives on ``app.state.clock`` (set in lifespan unless a
caller already set one) and middleware reads it with ``clock_from(app)``.

Note: Redis TTLs (EXPIRE, SET EX) still run on wall-clock time inside Redis.
A FakeClock cannot move them; the eval harness compensates separately.
"""

import asyncio
import time
from typing import Any, Protocol


class Clock(Protocol):
    def now(self) -> float:
        """Current time as Unix epoch seconds."""
        ...

    def now_ms(self) -> int:
        """Current time as Unix epoch milliseconds."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds``."""
        ...


class RealClock:
    def now(self) -> float:
        return time.time()

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class FakeClock:
    """
    Manually advanced clock.

    advance_on_sleep=True (default): ``sleep`` moves time forward, which suits
    unit tests of a single flow. The eval harness sets it to False, because it
    drives many clients on one timeline and a throttled client's wait must not
    move time for everyone else; requested sleeps are still recorded.
    """

    def __init__(
        self, start: float = 1_700_000_000.0, *, advance_on_sleep: bool = True
    ) -> None:
        self._now = float(start)
        self.advance_on_sleep = advance_on_sleep
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self._now

    def now_ms(self) -> int:
        return int(round(self._now * 1000))

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("FakeClock cannot move backwards")
        self._now += seconds

    def set(self, epoch_seconds: float) -> None:
        if epoch_seconds < self._now:
            raise ValueError("FakeClock cannot move backwards")
        self._now = float(epoch_seconds)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.advance_on_sleep:
            self.advance(seconds)
        await asyncio.sleep(0)  # still yield to the event loop


REAL_CLOCK = RealClock()


def clock_from(app: Any) -> Clock:
    """Return the app's clock, or the real clock if none was set."""
    clock: Clock | None = getattr(app.state, "clock", None)
    return clock if clock is not None else REAL_CLOCK
