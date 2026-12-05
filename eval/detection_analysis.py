"""
Offline analysis for the Stage 4 detection eval: pure numpy, no I/O.

The harness records, for every scored request, the per-signal components
(app/services/abuse_score.py). Because the score is a pure function of those
components and the weights, any weight vector can be evaluated offline from
one count-mode run, without replaying traffic.

A session's score is the highest score any of its requests reached: one
flagged request is enough to act on a session. A threshold "at 1% FPR" is the
lowest threshold that flags no more than 1% of legitimate sessions.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from app.services.abuse_score import SIGNALS

Array = npt.NDArray[np.float64]


@dataclass
class SessionInfo:
    key: str  # unique across runs, e.g. "seed1/A1/a1-3"
    group: str  # "legit:<population>" or the adversary label (A1, C0, ...)


@dataclass
class Dataset:
    comps: Array  # rows × signals, NaN where a signal was not available
    session_idx: npt.NDArray[np.int64]  # row -> index into sessions
    sessions: list[SessionInfo]

    @classmethod
    def build(
        cls, rows: Sequence[tuple[str, dict[str, float]]], sessions: list[SessionInfo]
    ) -> "Dataset":
        """``rows``: (session key, components) per scored request."""
        index = {s.key: i for i, s in enumerate(sessions)}
        comps = np.full((len(rows), len(SIGNALS)), np.nan)
        sidx = np.empty(len(rows), dtype=np.int64)
        for r, (key, c) in enumerate(rows):
            sidx[r] = index[key]
            for j, name in enumerate(SIGNALS):
                if name in c:
                    comps[r, j] = c[name]
        order = np.argsort(sidx, kind="stable")
        return cls(comps[order], sidx[order], sessions)

    def groups(self) -> list[str]:
        return sorted({s.group for s in self.sessions})

    def mask(self, prefix: str) -> npt.NDArray[np.bool_]:
        """Sessions whose group starts with ``prefix`` (pools legit:x and legit:x/P)."""
        return np.array([s.group.startswith(prefix) for s in self.sessions])

    def group_mask(self, group: str) -> npt.NDArray[np.bool_]:
        """Exactly one group: "A3" must not include "A3m"."""
        return np.array([s.group == group for s in self.sessions])


def weight_vector(weights: dict[str, float]) -> Array:
    return np.array([weights.get(s, 0.0) for s in SIGNALS], dtype=np.float64)


def request_scores(comps: Array, w: Array) -> Array:
    """Same as abuse_score.score, vectorised: mean over available signals."""
    present = ~np.isnan(comps)
    num = np.where(present, comps, 0.0) @ w
    den = present.astype(np.float64) @ w
    out = np.zeros(len(comps))
    np.divide(num, den, out=out, where=den > 0)
    return out


def session_scores(ds: Dataset, w: Array) -> Array:
    """Max request score per session (0 for sessions never scored)."""
    out = np.zeros(len(ds.sessions))
    if len(ds.comps):
        np.maximum.at(out, ds.session_idx, request_scores(ds.comps, w))
    return out


def threshold_at_fpr(legit: Array, fpr: float) -> float:
    """Lowest threshold t with mean(legit >= t) <= fpr."""
    if len(legit) == 0:
        return 0.0
    ranked = np.sort(legit)[::-1]
    k = int(np.floor(fpr * len(legit)))
    if k >= len(ranked):
        return 0.0
    return float(np.nextafter(ranked[k], np.inf))


def rate_at(scores: Array, threshold: float) -> float:
    return float(np.mean(scores >= threshold)) if len(scores) else float("nan")


def roc(legit: Array, attack: Array) -> tuple[Array, Array, float]:
    """FPR, TPR (flag when score >= t) over all distinct thresholds, and AUC."""
    thresholds = np.unique(np.concatenate([legit, attack, [np.inf]]))[::-1]
    fpr = np.array([np.mean(legit >= t) for t in thresholds])
    tpr = np.array([np.mean(attack >= t) for t in thresholds])
    fpr = np.concatenate([[0.0], fpr, [1.0]])
    tpr = np.concatenate([[0.0], tpr, [1.0]])
    auc = float(np.sum(np.diff(fpr) * (tpr[1:] + tpr[:-1]) / 2))
    return fpr, tpr, auc


@dataclass
class Fit:
    weights: dict[str, float]
    threshold: float
    objective: float
    evaluations: int


def objective(
    ds: Dataset, w: Array, legit_prefix: str, targets: Sequence[str], fpr: float
) -> tuple[float, float]:
    """Mean recall over ``targets`` at the threshold giving ``fpr`` on legit."""
    scores = session_scores(ds, w)
    t = threshold_at_fpr(scores[ds.mask(legit_prefix)], fpr)
    recalls = [rate_at(scores[ds.group_mask(g)], t) for g in targets]
    return float(np.mean(recalls)), t


GRID = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0)


def coordinate_ascent(
    ds: Dataset,
    *,
    legit_prefix: str,
    targets: Sequence[str],
    fpr: float = 0.01,
    passes: int = 3,
    grid: Sequence[float] = GRID,
) -> Fit:
    """Start from equal weights; for each signal in turn try every grid value
    and keep a strict improvement. Small, deterministic and hard to overfit
    compared with a full grid, which matters with few attacker sessions."""
    weights = dict.fromkeys(SIGNALS, 1.0)
    best, t = objective(ds, weight_vector(weights), legit_prefix, targets, fpr)
    n = 1
    for _ in range(passes):
        improved = False
        for name in SIGNALS:
            for value in grid:
                if value == weights[name]:
                    continue
                trial = {**weights, name: value}
                if sum(trial.values()) <= 0:
                    continue
                score, thr = objective(
                    ds, weight_vector(trial), legit_prefix, targets, fpr
                )
                n += 1
                if score > best + 1e-9:
                    best, t, weights, improved = score, thr, trial, True
        if not improved:
            break
    return Fit(weights, t, best, n)
