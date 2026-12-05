"""The adversary and human generators: deterministic and as specified."""

import json
import random
from collections import Counter
from pathlib import Path

import pytest

from eval import humans as humans_mod
from eval.adversaries import (
    ADVERSARIES,
    a1_fixed_interval,
    a4_distributed_low_and_slow,
    login_probes,
)
from eval.breach import is_leaked
from eval.humans import HumanTimingModel, human_population, load_recorded_sessions
from eval.model import Role
from eval.paths import distinct_existing_items

V1_RATE_LIMIT = 100
V1_WINDOW_S = 60.0


@pytest.fixture(autouse=True)
def no_recordings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Keep A3 independent of whatever is in eval/data/human on this machine
    monkeypatch.setattr(humans_mod, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(
        "eval.adversaries.load_recorded_sessions",
        lambda: load_recorded_sessions(tmp_path),
    )


def _max_in_window(times: list[float], window: float) -> int:
    times = sorted(times)
    best, lo = 0, 0
    for hi, t in enumerate(times):
        while t - times[lo] >= window:
            lo += 1
        best = max(best, hi - lo + 1)
    return best


@pytest.mark.parametrize("name", list(ADVERSARIES))
def test_generators_are_deterministic(name: str) -> None:
    model = HumanTimingModel()
    a = ADVERSARIES[name](random.Random(1), model)
    b = ADVERSARIES[name](random.Random(1), model)
    assert a.events == b.events
    assert all(s.role is Role.ATTACKER for s in a.sessions.values())


@pytest.mark.parametrize("name", ["A1", "A2", "A3", "A3m", "A5"])
def test_scrapers_stay_under_v1_rate_limit(name: str) -> None:
    sc = ADVERSARIES[name](random.Random(3), HumanTimingModel())
    per_session: dict[str, list[float]] = {}
    for e in sc.events:
        per_session.setdefault(e.session_id, []).append(e.t)
    for times in per_session.values():
        assert _max_in_window(times, V1_WINDOW_S) < V1_RATE_LIMIT


def test_a1_gaps_are_exact() -> None:
    sc = a1_fixed_interval(random.Random(0), HumanTimingModel(), sessions=1, requests=5)
    times = sorted(e.t for e in sc.events)
    gaps = {round(b - a, 9) for a, b in zip(times, times[1:], strict=False)}
    assert gaps == {1.0}


def test_a4_spreads_attempts_across_ips_and_usernames() -> None:
    sc = a4_distributed_low_and_slow(random.Random(0), HumanTimingModel())
    usernames = Counter(e.json["username"] for e in sc.events if e.json)
    per_ip = Counter(e.session_id for e in sc.events)
    assert max(usernames.values()) == 1
    assert max(per_ip.values()) <= 10
    assert len({s.ip for s in sc.sessions.values()}) == 100


def test_human_population_is_authenticated_and_unique() -> None:
    sc = human_population(
        random.Random(0), HumanTimingModel(), count=5, start_window_s=60, duration_s=900
    )
    sessions = list(sc.sessions.values())
    assert len({s.ip for s in sessions}) == 5
    assert all(s.authenticated and s.role is Role.HUMAN for s in sessions)
    assert all(e.t <= 900 for e in sc.events)


def test_login_probes_mostly_use_correct_password() -> None:
    sc = login_probes(random.Random(0), count=50, duration_s=3600)
    assert all(e.json and e.json["username"].startswith("probe_") for e in sc.events)
    wrong = [
        e for e in sc.events if e.json and e.json["password"] != "probe-password-123"
    ]
    assert 0.02 < len(wrong) / len(sc.events) < 0.09


@pytest.mark.parametrize("name", ["C0", "A4"])
def test_stuffers_send_leaked_passwords(name: str) -> None:
    sc = ADVERSARIES[name](random.Random(0), HumanTimingModel())
    assert all(e.json and is_leaked(e.json["password"]) for e in sc.events)


def _yield_per_session(name: str) -> float:
    sc = ADVERSARIES[name](random.Random(5), HumanTimingModel())
    by_session: dict[str, list[str]] = {}
    for e in sc.events:
        by_session.setdefault(e.session_id, []).append(e.path)
    return sum(distinct_existing_items(p) for p in by_session.values()) / len(
        by_session
    )


def test_scrapers_extract_far_more_than_full_mimic() -> None:
    # The cost of perfect mimicry: browsing like a person re-fetches popular
    # items, so A3m collects a fraction of what a sweeping scraper does.
    assert _yield_per_session("A1") > 2 * _yield_per_session("A3m")


def test_fit_recovers_think_time_median() -> None:
    truth = HumanTimingModel(
        think_median_s=6.0, think_sigma=0.5, burst_prob=0.0, long_pause_prob=0.0
    )
    gaps = truth.gaps(random.Random(0), 2000)
    fitted = HumanTimingModel.fit(gaps)
    assert fitted.think_median_s == pytest.approx(6.0, rel=0.1)
    assert fitted.source.startswith("fitted-from-2000")


def test_fit_needs_enough_data() -> None:
    with pytest.raises(ValueError):
        HumanTimingModel.fit([2.0] * 10)


def test_load_recorded_sessions(tmp_path: Path) -> None:
    rows = [{"t": 100.0}, {"t": 103.5}, {"t": 104.0}]
    (tmp_path / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    assert load_recorded_sessions(tmp_path) == [[3.5, 0.5]]
