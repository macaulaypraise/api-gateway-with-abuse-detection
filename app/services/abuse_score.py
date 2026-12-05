"""
The v2 abuse score: pure functions, no I/O (v2/DESIGN.md D9).

``components`` turns raw features into per-signal suspicion values in [0, 1];
``score`` is their weighted mean over the signals that are available; and
``decide`` maps a score onto v1's graduated response. Keeping the whole chain
pure means the eval can recompute scores offline for any weights from one
recorded run, and the unit tests need no Redis.

The transform reference points below were set from the design reasoning in
eval/README.md ("Traffic content") *before* any weight search, and are not
tuned. They are informed by the same assumptions the synthetic traffic was
generated from, which is a real limitation: see v2/DESIGN.md.
"""

from dataclasses import dataclass, fields
from enum import StrEnum

# Minimum samples before a signal speaks (fewer = "unknown", not "innocent")
MIN_GAPS = 8
MIN_WINDOW_REQUESTS = 20
MIN_LOGIN_FAILURES = 2


@dataclass(frozen=True)
class Features:
    """Raw per-subject signals, read from Redis by app/services/signals.py."""

    timing_cv: float | None = None  # stdev/mean of recent inter-request gaps
    rate_rpm: float | None = None  # requests per minute over the same gaps
    path_novelty: float | None = None  # distinct paths / requests (two windows)
    error_ratio: float | None = None  # 4xx (not 429) / requests (two windows)
    fail_usernames: int = 0  # distinct usernames this client failed on
    breached_fail_ratio: float | None = None  # failed logins with leaked pw

    def as_dict(self) -> dict[str, float | int | None]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


SIGNALS = ("timing", "rate", "novelty", "errors", "fail_spread", "breached")


def _ramp(value: float, low: float, high: float) -> float:
    """0 at or below ``low``, 1 at or above ``high``, linear between."""
    if value <= low:
        return 0.0
    if value >= high:
        return 1.0
    return (value - low) / (high - low)


def components(f: Features) -> dict[str, float]:
    """Suspicion per available signal. Missing signals are absent, not 0."""
    out: dict[str, float] = {}
    if f.timing_cv is not None:
        # Exact intervals (cv 0) are machine-like; cv >= 0.5 says nothing.
        # A Poisson process has cv 1, so this cannot see A2 (by design).
        out["timing"] = 1.0 - _ramp(f.timing_cv, 0.0, 0.5)
    if f.rate_rpm is not None:
        out["rate"] = _ramp(f.rate_rpm, 20.0, 60.0)
    if f.path_novelty is not None:
        # People re-open popular items; sweeps almost never repeat a path.
        out["novelty"] = _ramp(f.path_novelty, 0.6, 0.95)
    if f.error_ratio is not None:
        # Missing items: people mostly follow links; sweeps hit every gap.
        out["errors"] = _ramp(f.error_ratio, 0.03, 0.12)
    if f.fail_usernames:
        # One person mistypes their own name; stuffers spread across many.
        out["fail_spread"] = _ramp(float(f.fail_usernames), 1.0, 5.0)
    if f.breached_fail_ratio is not None:
        # Humans' failures are leaked ~41% of the time; stuffers' always.
        out["breached"] = _ramp(f.breached_fail_ratio, 0.5, 0.9)
    return out


def score(comps: dict[str, float], weights: dict[str, float]) -> float:
    """Weighted mean over available signals; 0 when none are available."""
    total = sum(weights.get(k, 0.0) for k in comps)
    if total <= 0:
        return 0.0
    return sum(weights.get(k, 0.0) * v for k, v in comps.items()) / total


class Action(StrEnum):
    ALLOW = "allow"
    THROTTLE = "throttle"
    BLOCK = "block"


def decide(value: float, throttle_at: float, block_at: float) -> Action:
    if value >= block_at:
        return Action.BLOCK
    if value >= throttle_at:
        return Action.THROTTLE
    return Action.ALLOW
