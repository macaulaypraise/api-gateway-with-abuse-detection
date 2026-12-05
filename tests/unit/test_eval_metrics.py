"""Response classification and summary arithmetic of the eval harness."""

from httpx import Response

from eval.adversaries import PROBE_PASSWORD
from eval.driver import Outcome, Record, RunResult, classify
from eval.metrics import summarize
from eval.model import Role, Scenario, Session


def _json(code: int, body: dict, **headers: str) -> Response:
    return Response(code, json=body, headers=headers)


def test_classify_v1_responses() -> None:
    assert classify(_json(200, {"message": "x"})) == (Outcome.OK, False)
    assert classify(_json(200, {"message": "x"}, **{"Retry-After": "2"})) == (
        Outcome.OK,
        True,
    )
    assert classify(_json(200, {"access_token": "t"})) == (Outcome.LOGIN_OK, False)
    assert classify(_json(401, {"detail": "Invalid credentials"})) == (
        Outcome.LOGIN_FAILED,
        False,
    )
    assert classify(_json(429, {"detail": "Rate limit exceeded — retry"})) == (
        Outcome.RATE_LIMITED,
        False,
    )
    assert classify(
        _json(429, {"detail": "Too many requests — temporary block applied"})
    ) == (Outcome.SOFT_BLOCK, False)
    assert classify(_json(403, {"detail": "Too many failed attempts"})) == (
        Outcome.AUTH_BLOCK,
        False,
    )
    assert classify(_json(403, {"detail": "Access denied — known bad IP"})) == (
        Outcome.HARD_BLOCK,
        False,
    )
    assert classify(_json(500, {})) == ("other:500", False)


def test_summarize_counts_sessions_and_first_action() -> None:
    sc = Scenario("T", "test", 100.0)
    sc.sessions = {
        "a": Session("a", Role.ATTACKER, "A", "1.1.1.1", "a", True),
        "b": Session("b", Role.ATTACKER, "A", "1.1.1.2", "b", True),
        "h": Session("h", Role.HUMAN, "H", "2.2.2.2", "h", True),
        "p": Session("p", Role.PROBE, "P", "3.3.3.3", "p", False),
    }
    good = {"username": "p", "password": PROBE_PASSWORD}
    typo = {"username": "p", "password": "typo"}
    sc.add(sc.sessions["p"], [0, 5, 9], "POST", "/auth/login", [good, good, typo])
    res = RunResult(scenario=sc, jitter_ms=0)
    res.records = [
        Record("a", Role.ATTACKER, "A", 0, Outcome.OK, False),
        Record("a", Role.ATTACKER, "A", 1, Outcome.OK, True),  # throttled at #2
        Record("b", Role.ATTACKER, "A", 0, Outcome.OK, False),
        Record("b", Role.ATTACKER, "A", 1, Outcome.RATE_LIMITED, False),
        Record("h", Role.HUMAN, "H", 0, Outcome.OK, False),
        Record("p", Role.PROBE, "P", 0, Outcome.LOGIN_OK, False),
        Record("p", Role.PROBE, "P", 5, Outcome.RATE_LIMITED, False),
        Record("p", Role.PROBE, "P", 9, Outcome.LOGIN_FAILED, False),
    ]
    out = summarize(res)["roles"]
    att = out["attacker"]
    assert att["sessions_with_behavioural_action"] == 1
    assert att["sessions_throttled_only"] == 1
    assert att["sessions_blocked"] == 0
    assert att["sessions_with_any_action"] == 2
    assert att["median_requests_before_first_behavioural_action"] == 2
    assert "password_checks_reached" not in att  # not a login attack
    assert out["human"]["session_any_action_rate"] == 0.0
    # The typo is excluded: one of two correct-password logins was refused
    assert out["probe"]["login_success_rate"] == 0.5
    assert out["probe"]["typo_attempts"] == 1


def test_classify_mcp_errors() -> None:
    def rpc(code: int, status: int, **data: str) -> Response:
        error: dict = {"code": code, "message": "x"}
        if data:
            error["data"] = data
        return _json(status, {"jsonrpc": "2.0", "id": 1, "error": error})

    assert classify(rpc(-32000, 429, reason="loop_detected")) == (
        Outcome.LOOP_DETECTED,
        False,
    )
    assert classify(rpc(-32000, 429, reason="tool_quota")) == (
        Outcome.TOOL_QUOTA,
        False,
    )
    assert classify(rpc(-32020, 400, reason="name_differs")) == (
        Outcome.MCP_MISMATCH,
        False,
    )
    assert Outcome.LOOP_DETECTED in Outcome.BLOCKS
