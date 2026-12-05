"""
Human traffic: a synthetic timing model and loaders for recorded sessions.

No verified public labelled dataset of human vs bot API traffic was found
(v2/DESIGN.md §7), so the baseline is (a) sessions you record yourself with
eval/record_human.py and (b) this synthetic model. The synthetic defaults are
assumptions, not fitted values; when recordings exist the model is refitted
from them and the results say which source was used.
"""

import json
import math
import random
import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from eval.model import Role, Scenario, Session
from eval.paths import BROWSE, HumanPathModel

RECORDINGS_DIR = Path(__file__).parent / "data" / "human"

BURST_GAP_MAX_S = 1.0  # gaps shorter than this count as "burst" in a recording
LONG_PAUSE_MIN_S = 30.0


@dataclass(frozen=True)
class HumanTimingModel:
    # Reading/thinking time between deliberate actions (log-normal)
    think_median_s: float = 4.0
    think_sigma: float = 1.0
    # A deliberate action sometimes fires a few quick follow-up requests
    burst_prob: float = 0.2
    burst_size_max: int = 3
    burst_gap_min_s: float = 0.15
    burst_gap_max_s: float = 0.8
    # Occasional distraction
    long_pause_prob: float = 0.05
    long_pause_min_s: float = LONG_PAUSE_MIN_S
    long_pause_max_s: float = 180.0
    source: str = "synthetic-defaults"

    def gaps(self, rng: random.Random, n: int) -> list[float]:
        out: list[float] = []
        while len(out) < n:
            if rng.random() < self.long_pause_prob:
                out.append(rng.uniform(self.long_pause_min_s, self.long_pause_max_s))
            else:
                out.append(
                    rng.lognormvariate(math.log(self.think_median_s), self.think_sigma)
                )
            if rng.random() < self.burst_prob:
                for _ in range(rng.randint(1, self.burst_size_max)):
                    out.append(rng.uniform(self.burst_gap_min_s, self.burst_gap_max_s))
        return out[:n]

    @classmethod
    def fit(cls, gaps: list[float]) -> "HumanTimingModel":
        """Coarse refit from recorded gaps. Needs at least 20 gaps."""
        if len(gaps) < 20:
            raise ValueError(f"need >= 20 recorded gaps to fit, got {len(gaps)}")
        burst = [g for g in gaps if g < BURST_GAP_MAX_S]
        pauses = [g for g in gaps if g >= LONG_PAUSE_MIN_S]
        think = [g for g in gaps if BURST_GAP_MAX_S <= g < LONG_PAUSE_MIN_S]
        if len(think) < 5:
            raise ValueError("too few think-time gaps (1–30 s) to fit")
        logs = [math.log(g) for g in think]
        deliberate = len(think) + len(pauses)
        base = cls()
        return replace(
            base,
            think_median_s=math.exp(statistics.median(logs)),
            think_sigma=max(statistics.stdev(logs), 0.05),
            # bursts per deliberate action ≈ burst gaps / (actions × mean size)
            burst_prob=min(len(burst) / (deliberate * 2.0), 0.9),
            long_pause_prob=len(pauses) / deliberate,
            burst_gap_min_s=min(burst) if burst else base.burst_gap_min_s,
            burst_gap_max_s=max(burst) if burst else base.burst_gap_max_s,
            source=f"fitted-from-{len(gaps)}-recorded-gaps",
        )


def load_recorded_sessions(directory: Path = RECORDINGS_DIR) -> list[list[float]]:
    """Return per-session gap lists from eval/data/human/*.jsonl."""
    sessions: list[list[float]] = []
    for path in sorted(directory.glob("*.jsonl")):
        times = sorted(
            float(json.loads(line)["t"])
            for line in path.read_text().splitlines()
            if line.strip()
        )
        gaps = [b - a for a, b in zip(times, times[1:], strict=False) if b > a]
        if gaps:
            sessions.append(gaps)
    return sessions


def timing_model() -> HumanTimingModel:
    recorded = [g for s in load_recorded_sessions() for g in s]
    return HumanTimingModel.fit(recorded) if len(recorded) >= 20 else HumanTimingModel()


def ip_for(block: int, index: int) -> str:
    """Distinct addresses for large populations: 100.<64+block>.<i//250>.<i%250+1>."""
    return f"100.{64 + block}.{index // 250}.{index % 250 + 1}"


def human_population(
    rng: random.Random,
    model: HumanTimingModel,
    *,
    count: int,
    start_window_s: float,
    duration_s: float,
    path_model: HumanPathModel = BROWSE,
    label: str = "H",
    ip_block: int = 0,
) -> Scenario:
    """Authenticated people browsing the demo catalogue at human pace."""
    scenario = Scenario("humans", f"human population ({label})", duration_s)
    prefix = label.lower()
    for i in range(count):
        session = Session(
            id=f"{prefix}-{i}",
            role=Role.HUMAN,
            label=label,
            ip=ip_for(ip_block, i),
            username=f"{prefix}_user_{i}",
            authenticated=True,
        )
        n = rng.randint(20, 80)
        t = rng.uniform(0, start_window_s)
        times = [t]
        for gap in model.gaps(rng, n - 1):
            t += gap
            if t > duration_s:
                break
            times.append(t)
        scenario.add(session, times, "GET", path_model.paths(rng, len(times)))
    return scenario


# Hard variant: fast, regular, exploring people — the population a detector
# is most likely to mistake for a scraper.
HARD_TIMING = HumanTimingModel(
    think_median_s=2.0,
    think_sigma=0.5,
    burst_prob=0.1,
    long_pause_prob=0.01,
    source="hard-variant",
)
