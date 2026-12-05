"""Turn run records into the numbers that go into result files."""

import statistics
from collections import Counter, defaultdict
from typing import Any

from eval.adversaries import PROBE_PASSWORD
from eval.driver import Outcome, Record, RunResult
from eval.model import Role


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def _role_summary(records: list[Record], session_ids: list[str]) -> dict[str, Any]:
    by_session: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        by_session[r.session_id].append(r)
    active = [s for s in session_ids if by_session[s]]

    detected: list[str] = []
    first_action: list[int] = []
    for sid in active:
        recs = by_session[sid]
        idx = next((i for i, r in enumerate(recs) if r.behavioural_action), None)
        if idx is not None:
            detected.append(sid)
            first_action.append(idx + 1)
    any_action = [s for s in active if any(r.any_action for r in by_session[s])]
    blocked = [
        s for s in active if any(r.outcome in Outcome.BLOCKS for r in by_session[s])
    ]

    outcomes = Counter(r.outcome for r in records)
    behavioural_requests = sum(r.behavioural_action for r in records)
    return {
        "sessions": len(active),
        "requests": len(records),
        "sessions_with_behavioural_action": len(detected),
        "session_behavioural_rate": _rate(len(detected), len(active)),
        "sessions_blocked": len(blocked),
        "session_blocked_rate": _rate(len(blocked), len(active)),
        "sessions_throttled_only": len(detected) - len(blocked),
        "sessions_with_any_action": len(any_action),
        "session_any_action_rate": _rate(len(any_action), len(active)),
        "requests_with_behavioural_action": behavioural_requests,
        "request_behavioural_rate": _rate(behavioural_requests, len(records)),
        "requests_rate_limited": outcomes.get(Outcome.RATE_LIMITED, 0),
        "requests_throttled": sum(r.throttled for r in records),
        "median_requests_before_first_behavioural_action": (
            statistics.median(first_action) if first_action else None
        ),
        "outcomes": dict(sorted(outcomes.items())),
    }


def summarize(result: RunResult) -> dict[str, Any]:
    sc = result.scenario
    roles: dict[str, Any] = {}
    for role in Role:
        ids = [s.id for s in sc.sessions.values() if s.role is role]
        recs = [r for r in result.records if r.role is role]
        if ids:
            roles[role.value] = _role_summary(recs, ids)

    attacker = roles.get(Role.ATTACKER.value)
    if attacker is not None:
        out = attacker["outcomes"]
        login_reqs = out.get(Outcome.LOGIN_FAILED, 0) + out.get(Outcome.LOGIN_OK, 0)
        login_attack = any(
            e.path == "/auth/login"
            for e in sc.events
            if sc.sessions[e.session_id].role is Role.ATTACKER
        )
        if login_attack:
            # Guesses that reached the password check: the attacker's real yield
            attacker["password_checks_reached"] = login_reqs
            attacker["password_check_rate"] = _rate(login_reqs, attacker["requests"])

    probe = roles.get(Role.PROBE.value)
    if probe is not None:
        # Collateral damage: correct-password logins that did not succeed.
        # Typo attempts (about 5%) fail by design and are excluded.
        correct = sum(
            1
            for e in sc.events
            if sc.sessions[e.session_id].role is Role.PROBE
            and e.json is not None
            and e.json.get("password") == PROBE_PASSWORD
        )
        probe["correct_password_attempts"] = correct
        probe["typo_attempts"] = probe["requests"] - correct
        probe["login_success_rate"] = _rate(
            probe["outcomes"].get(Outcome.LOGIN_OK, 0), correct
        )

    return {
        "scenario": sc.name,
        "description": sc.description,
        "jitter_ms": result.jitter_ms,
        "simulated_seconds": sc.duration_s,
        "requests": len(result.records),
        "real_seconds": round(result.real_seconds, 2),
        "max_ttl_lag_s": round(max(result.max_lag_s, 0.0), 3),
        "roles": roles,
    }
