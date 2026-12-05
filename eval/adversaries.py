"""
Adversary models A1–A5 (v2/DESIGN.md §8), the full-mimic limit case A3m,
and one control, C0.

Every scraper/agent model stays under v1's request limit (100 per 60 s per
client) on purpose: the question is whether *behavioural* detection catches
it, not whether the volume limiter does. C0 is the exception — a classic fast
single-source credential stuffer included to show what v1 does catch.

Paths (Stage 4, see eval/paths.py): scrapers sweep the demo catalogue's ids;
A3m browses exactly like a person and therefore extracts little — its row
shows the price of perfect mimicry, not a detector failure to fix.
Passwords (eval/breach.py): stuffers send leaked passwords.

All generators are pure and seeded: same seed, same traffic.
"""

import random
from collections.abc import Callable

from eval.breach import fresh_password, human_typo_password, leaked_password
from eval.humans import HumanTimingModel, load_recorded_sessions
from eval.model import Role, Scenario, Session
from eval.paths import BROWSE, ITEMS, scraper_paths

LOGIN = "/auth/login"

AdversaryFactory = Callable[[random.Random, HumanTimingModel], Scenario]


def _times_from_gaps(start: float, gaps: list[float], limit: float) -> list[float]:
    times = [start]
    for g in gaps:
        nxt = times[-1] + g
        if nxt > limit:
            break
        times.append(nxt)
    return times


def _scraper_session(label: str, i: int, ip_block: int) -> Session:
    return Session(
        id=f"{label.lower()}-{i}",
        role=Role.ATTACKER,
        label=label,
        ip=f"203.0.{ip_block}.{i + 1}",
        username=f"{label.lower()}_bot_{i}",
        authenticated=True,
    )


def _human_gaps(rng: random.Random, model: HumanTimingModel, n: int) -> list[float]:
    """Recorded human gaps when available (contiguous windows), else the model."""
    recorded = load_recorded_sessions()
    if recorded:
        pool = rng.choice(recorded)
        start = rng.randrange(len(pool))
        return [pool[(start + k) % len(pool)] for k in range(n)]
    return model.gaps(rng, n)


def a1_fixed_interval(
    rng: random.Random,
    _: HumanTimingModel,
    *,
    sessions: int = 20,
    requests: int = 300,
    interval_s: float = 1.0,
    duration_s: float = 900.0,
) -> Scenario:
    """A1: scraper sweeping ids at an exact fixed interval (the v1 Scraper)."""
    sc = Scenario("A1", f"fixed-interval scraper, {interval_s:g}s gap", duration_s)
    for i in range(sessions):
        start = rng.uniform(0, 60)
        times = _times_from_gaps(start, [interval_s] * (requests - 1), duration_s)
        sc.add(
            _scraper_session("A1", i, 1), times, "GET", scraper_paths(rng, len(times))
        )
    return sc


def a2_poisson(
    rng: random.Random,
    _: HumanTimingModel,
    *,
    sessions: int = 20,
    requests: int = 300,
    mean_gap_s: float = 1.0,
    duration_s: float = 900.0,
) -> Scenario:
    """A2: same scraper with exponential (Poisson-process) gaps."""
    sc = Scenario("A2", f"Poisson-jitter scraper, mean {mean_gap_s:g}s", duration_s)
    for i in range(sessions):
        gaps = [rng.expovariate(1 / mean_gap_s) for _ in range(requests - 1)]
        times = _times_from_gaps(rng.uniform(0, 60), gaps, duration_s)
        sc.add(
            _scraper_session("A2", i, 2), times, "GET", scraper_paths(rng, len(times))
        )
    return sc


def a3_replayed_human(
    rng: random.Random,
    model: HumanTimingModel,
    *,
    sessions: int = 20,
    requests: int = 300,
    duration_s: float = 2400.0,
) -> Scenario:
    """A3: scraper with human timing (recorded if available) but scraper goals:
    it still sweeps ids, because extracting the catalogue is the point."""
    source = "recorded" if load_recorded_sessions() else model.source
    sc = Scenario("A3", f"human timing ({source}), scraper paths", duration_s)
    for i in range(sessions):
        gaps = _human_gaps(rng, model, requests - 1)
        times = _times_from_gaps(rng.uniform(0, 60), gaps, duration_s)
        sc.add(
            _scraper_session("A3", i, 3), times, "GET", scraper_paths(rng, len(times))
        )
    return sc


def a3m_full_mimic(
    rng: random.Random,
    model: HumanTimingModel,
    *,
    sessions: int = 20,
    requests: int = 300,
    duration_s: float = 2400.0,
) -> Scenario:
    """A3m: human timing *and* human browsing. Undetectable by design; its
    yield (distinct items fetched) shows what mimicry costs the attacker."""
    sc = Scenario("A3m", "full mimic: human timing and human paths", duration_s)
    for i in range(sessions):
        gaps = _human_gaps(rng, model, requests - 1)
        times = _times_from_gaps(rng.uniform(0, 60), gaps, duration_s)
        sc.add(
            _scraper_session("A3m", i, 8), times, "GET", BROWSE.paths(rng, len(times))
        )
    return sc


def a4_distributed_low_and_slow(
    rng: random.Random,
    _: HumanTimingModel,
    *,
    source_ips: int = 100,
    attempts: int = 1000,
    usernames: int = 1000,
    duration_s: float = 1800.0,
) -> Scenario:
    """A4: credential stuffing spread across many IPs and many usernames.

    One Poisson stream of attempts, assigned round-robin to source IPs, so each
    IP makes attempts/source_ips tries (default 10, about 180 s apart) and each
    username is tried once, with a leaked password. Note v1 refreshes the TTL
    on every failure, so its "300 s window" is really an idle timeout.
    """
    sc = Scenario(
        "A4",
        f"distributed stuffing: {attempts} attempts, {source_ips} IPs, "
        f"{usernames} usernames",
        duration_s,
    )
    ips = [f"203.0.{4 + (k // 250)}.{k % 250 + 1}" for k in range(source_ips)]
    victims = [f"leaked_user_{k}" for k in range(usernames)]
    t = 0.0
    per_ip: dict[str, list[float]] = {ip: [] for ip in ips}
    bodies: dict[str, list[dict[str, str] | None]] = {ip: [] for ip in ips}
    for n in range(attempts):
        t += rng.expovariate(attempts / duration_s)
        if t > duration_s:
            break
        ip = ips[n % source_ips]
        per_ip[ip].append(t)
        bodies[ip].append(
            {"username": victims[(n * 7) % usernames], "password": leaked_password(rng)}
        )
    for k, ip in enumerate(ips):
        session = Session(f"a4-{k}", Role.ATTACKER, "A4", ip, f"a4_src_{k}", False)
        sc.add(session, per_ip[ip], "POST", LOGIN, bodies[ip])
    return sc


def a5_agent_loop(
    rng: random.Random,
    _: HumanTimingModel,
    *,
    sessions: int = 20,
    requests: int = 400,
    gap_range_s: tuple[float, float] = (0.5, 3.0),
    duration_s: float = 1200.0,
) -> Scenario:
    """A5: runaway agent repeating the identical call with variable latency.

    On the generic HTTP route there is no MCP lane; Stage 3 covers A5 against
    the MCP server (eval/mcp_runs.py)."""
    sc = Scenario("A5", "runaway agent loop, identical call repeated", duration_s)
    for i in range(sessions):
        gaps = [rng.uniform(*gap_range_s) for _ in range(requests - 1)]
        sc.add(
            _scraper_session("A5", i, 5),
            _times_from_gaps(rng.uniform(0, 60), gaps, duration_s),
            "GET",
            f"{ITEMS}/42",
        )
    return sc


def c0_single_source_stuffing(
    rng: random.Random,
    _: HumanTimingModel,
    *,
    source_ips: int = 5,
    rate_per_s: float = 5.0,
    duration_s: float = 120.0,
) -> Scenario:
    """C0 (control): classic fast stuffer, few IPs, fixed rate. v1's target."""
    sc = Scenario("C0", f"control: fast stuffing from {source_ips} IPs", duration_s)
    victims = [f"leaked_user_{k}" for k in range(200)]
    for k in range(source_ips):
        start = rng.uniform(0, 5)
        times = _times_from_gaps(
            start, [1 / rate_per_s] * int(rate_per_s * duration_s), duration_s
        )
        bodies: list[dict[str, str] | None] = [
            {"username": rng.choice(victims), "password": leaked_password(rng)}
            for _ in times
        ]
        session = Session(
            f"c0-{k}", Role.ATTACKER, "C0", f"203.0.6.{k + 1}", f"c0_src_{k}", False
        )
        sc.add(session, times, "POST", LOGIN, bodies)
    return sc


ADVERSARIES: dict[str, AdversaryFactory] = {
    "C0": c0_single_source_stuffing,
    "A1": a1_fixed_interval,
    "A2": a2_poisson,
    "A3": a3_replayed_human,
    "A3m": a3m_full_mimic,
    "A4": a4_distributed_low_and_slow,
    "A5": a5_agent_loop,
}

PROBE_PASSWORD = "probe-password-123"
PROBE_TYPO_RATE = 0.05


def login_probes(
    rng: random.Random,
    *,
    count: int,
    duration_s: float,
    mean_gap_s: float = 60.0,
    ip_block: int = 2,
) -> Scenario:
    """Legitimate users logging in, to measure collateral damage. About 5% of
    attempts are typos; a typo is a leaked password at the human rate (41%)."""
    sc = Scenario("probes", "legitimate logins", duration_s)
    for i in range(count):
        session = Session(
            f"probe-{i}",
            Role.PROBE,
            "P",
            f"100.{64 + ip_block}.{i // 250}.{i % 250 + 1}",
            f"probe_{i}",
            False,
        )
        t = rng.uniform(0, mean_gap_s)
        times: list[float] = []
        bodies: list[dict[str, str] | None] = []
        while t <= duration_s:
            times.append(t)
            typo = rng.random() < PROBE_TYPO_RATE
            password = human_typo_password(rng) if typo else PROBE_PASSWORD
            bodies.append({"username": session.username, "password": password})
            t += rng.expovariate(1 / mean_gap_s)
        sc.add(session, times, "POST", LOGIN, bodies)
    return sc


__all__ = ["ADVERSARIES", "PROBE_PASSWORD", "fresh_password", "login_probes"]
