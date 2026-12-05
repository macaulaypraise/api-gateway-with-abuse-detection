"""Rule sets are validated before they can be stored or activated."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import get_settings
from app.services.rules import (
    AbuseScoreRule,
    McpRule,
    Mode,
    RuleSet,
    Snapshot,
    current_rules,
    default_rules,
    effective_mode,
)


def test_abuse_score_defaults_to_count_mode() -> None:
    # Nothing new blocks until someone activates enforcement (D12)
    assert RuleSet().abuse_score.mode is Mode.COUNT
    assert RuleSet().mcp.mode is Mode.ENFORCE  # Stage 3 behaviour kept


@pytest.mark.parametrize(
    "kwargs",
    [
        {"weights": {"timing": 1.0, "telepathy": 1.0}},
        {"weights": {"timing": -1.0}},
        {"weights": {"timing": 0.0}},
        {"throttle_at": 0.9, "block_at": 0.5},
        {"block_at": 1.5},
        {"block_ttl_s": 0},
        {"surprise": True},
    ],
)
def test_invalid_abuse_rules_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AbuseScoreRule.model_validate(kwargs)


def test_invalid_mcp_rules_are_rejected() -> None:
    with pytest.raises(ValidationError):
        McpRule(loop_thresholds={"generate_report": 0})


def test_rule_set_round_trips_through_json() -> None:
    rules = RuleSet(
        description="x",
        abuse_score=AbuseScoreRule(mode=Mode.ENFORCE, weights={"timing": 2.0}),
    )
    assert RuleSet.model_validate_json(rules.model_dump_json()) == rules


def test_shadow_mode_forces_count() -> None:
    assert effective_mode(Mode.ENFORCE, shadow=True) is Mode.COUNT
    assert effective_mode(Mode.ENFORCE, shadow=False) is Mode.ENFORCE
    assert effective_mode(Mode.COUNT, shadow=False) is Mode.COUNT


def test_defaults_follow_settings_until_a_version_is_active() -> None:
    s = get_settings()
    saved = s.mcp_loop_thresholds
    try:
        s.mcp_loop_thresholds = '{"generate_report": 3}'
        assert default_rules(s).mcp.loop_thresholds == {"generate_report": 3}
        state = SimpleNamespace(rules=Snapshot(0, RuleSet()))
        assert current_rules(state, s).mcp.loop_thresholds == {"generate_report": 3}
        active = RuleSet(mcp=McpRule(loop_threshold=7))
        state.rules = Snapshot(4, active)
        assert current_rules(state, s) is active
    finally:
        s.mcp_loop_thresholds = saved
