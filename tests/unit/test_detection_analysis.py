"""Offline detection analysis: vectorised scores match the app's score."""

import random

import numpy as np
import pytest

from app.services.abuse_score import SIGNALS, score
from eval.detection_analysis import (
    Dataset,
    SessionInfo,
    coordinate_ascent,
    rate_at,
    request_scores,
    roc,
    session_scores,
    threshold_at_fpr,
    weight_vector,
)


def test_vectorised_score_matches_app_score() -> None:
    rng = random.Random(0)
    weights = {s: rng.choice([0.0, 0.5, 1.0, 3.0]) for s in SIGNALS}
    weights["timing"] = 1.0
    rows = []
    for _ in range(200):
        rows.append({s: rng.random() for s in SIGNALS if rng.random() < 0.6})
    ds = Dataset.build([("s", c) for c in rows], [SessionInfo("s", "legit:x")])
    vec = request_scores(ds.comps, weight_vector(weights))
    assert vec == pytest.approx([score(c, weights) for c in rows])


def test_session_score_is_the_max_and_unscored_sessions_are_zero() -> None:
    sessions = [SessionInfo("a", "A1"), SessionInfo("b", "A1"), SessionInfo("c", "A1")]
    rows = [("a", {"timing": 0.2}), ("b", {"timing": 0.9}), ("a", {"timing": 0.7})]
    ds = Dataset.build(rows, sessions)
    assert session_scores(ds, weight_vector({"timing": 1})) == pytest.approx(
        [0.7, 0.9, 0.0]
    )


def test_threshold_at_fpr_flags_at_most_that_share() -> None:
    legit = np.arange(100, dtype=float) / 100  # 0.00 .. 0.99
    t = threshold_at_fpr(legit, 0.01)
    assert rate_at(legit, t) <= 0.01
    assert rate_at(legit, np.nextafter(legit[98], -np.inf)) > 0.01
    # Ties at the cut are all excluded rather than exceeding the budget
    tied = np.array([0.5] * 10 + [0.0] * 90)
    assert rate_at(tied, threshold_at_fpr(tied, 0.05)) == 0.0


def test_roc_auc_extremes() -> None:
    legit = np.array([0.1, 0.2, 0.3])
    assert roc(legit, np.array([0.8, 0.9]))[2] == pytest.approx(1.0)
    assert roc(legit, np.array([0.0, 0.05]))[2] == pytest.approx(0.0)
    assert roc(legit, legit.copy())[2] == pytest.approx(0.5, abs=0.2)


def test_groups_do_not_swallow_prefixed_names() -> None:
    sessions = [SessionInfo("x", "A3"), SessionInfo("y", "A3m")]
    ds = Dataset.build([], sessions)
    assert ds.group_mask("A3").tolist() == [True, False]
    assert ds.mask("A3").tolist() == [True, True]


def test_coordinate_ascent_finds_the_separating_signal() -> None:
    rng = random.Random(1)
    sessions, rows = [], []
    for i in range(200):  # legit: noisy timing, quiet novelty
        sessions.append(SessionInfo(f"h{i}", "legit:p"))
        rows.append((f"h{i}", {"timing": rng.random(), "novelty": 0.1 * rng.random()}))
    for i in range(20):  # attackers: human timing, high novelty
        sessions.append(SessionInfo(f"a{i}", "A3"))
        rows.append((f"a{i}", {"timing": rng.random(), "novelty": 0.9}))
    fit = coordinate_ascent(
        Dataset.build(rows, sessions), legit_prefix="legit", targets=["A3"]
    )
    assert fit.objective == 1.0
    assert fit.weights["novelty"] > fit.weights["timing"]
