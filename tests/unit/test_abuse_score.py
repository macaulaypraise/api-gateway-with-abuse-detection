"""The v2 score chain is pure: features → components → score → action."""

import pytest

from app.services.abuse_score import (
    SIGNALS,
    Action,
    Features,
    components,
    decide,
    score,
)

EQUAL = dict.fromkeys(SIGNALS, 1.0)


def test_missing_signals_are_absent_not_innocent() -> None:
    assert components(Features()) == {}
    assert score({}, EQUAL) == 0.0


def test_exact_interval_is_maximally_suspicious_on_timing() -> None:
    assert components(Features(timing_cv=0.0))["timing"] == 1.0


def test_poisson_timing_is_invisible() -> None:
    # A Poisson process has cv = 1, the same as many people: timing alone
    # cannot separate A2 from humans. This is the documented failure.
    assert components(Features(timing_cv=1.0))["timing"] == 0.0


@pytest.mark.parametrize(
    ("features", "signal", "expected"),
    [
        (Features(rate_rpm=10), "rate", 0.0),
        (Features(rate_rpm=40), "rate", 0.5),
        (Features(rate_rpm=90), "rate", 1.0),
        (Features(path_novelty=0.5), "novelty", 0.0),
        (Features(path_novelty=1.0), "novelty", 1.0),
        (Features(error_ratio=0.01), "errors", 0.0),
        (Features(error_ratio=0.12), "errors", 1.0),
        (Features(fail_usernames=1), "fail_spread", 0.0),
        (Features(fail_usernames=3), "fail_spread", 0.5),
        (Features(fail_usernames=9), "fail_spread", 1.0),
        (Features(breached_fail_ratio=0.41), "breached", 0.0),
        (Features(breached_fail_ratio=1.0), "breached", 1.0),
    ],
)
def test_component_ramps(features: Features, signal: str, expected: float) -> None:
    assert components(features)[signal] == pytest.approx(expected)


def test_no_failed_logins_means_no_spread_signal() -> None:
    assert "fail_spread" not in components(Features(fail_usernames=0))


def test_score_is_weighted_mean_over_available_signals() -> None:
    comps = {"timing": 1.0, "novelty": 0.0}
    assert score(comps, EQUAL) == 0.5
    assert score(comps, {**EQUAL, "timing": 3.0}) == 0.75
    # A weight for an absent signal does not dilute the score
    assert score({"novelty": 1.0}, EQUAL) == 1.0


def test_zero_weight_signals_are_ignored() -> None:
    assert score({"timing": 1.0}, {"timing": 0.0, "novelty": 1.0}) == 0.0


@pytest.mark.parametrize(
    ("value", "action"),
    [
        (0.1, Action.ALLOW),
        (0.5, Action.THROTTLE),
        (0.79, Action.THROTTLE),
        (0.8, Action.BLOCK),
    ],
)
def test_decide(value: float, action: Action) -> None:
    assert decide(value, throttle_at=0.5, block_at=0.8) is action
