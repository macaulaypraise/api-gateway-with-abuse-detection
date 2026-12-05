"""v2 abuse score end to end: count vs enforce, shadow override, login signals,
and the versioned rule store."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest_asyncio
from asgi_lifespan import LifespanManager
from prometheus_client import REGISTRY

from app.core.clock import FakeClock
from app.core.security import create_access_token
from app.main import app
from app.services.breach_check import PrefixChecker
from app.services.rules import (
    ACTIVE_KEY,
    AbuseScoreRule,
    Mode,
    RuleSet,
    RuleStore,
    install_snapshot,
)
from app.workers.rules_watcher import refresh_rules

T0 = 1_800_000_000.0


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def bearer(user: str = "alice") -> dict[str, str]:
    token = create_access_token({"sub": user, "role": "user"})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def gw(abuse_v2: None) -> AsyncIterator[tuple[httpx.AsyncClient, FakeClock]]:
    clock = FakeClock(start=T0, advance_on_sleep=True)
    app.state.clock = clock
    app.state.breach_checker = PrefixChecker("lk-")
    records: list[dict[str, Any]] = []
    app.state.score_observer = records.append
    app.state.observed = records
    try:
        async with LifespanManager(app):
            # Raw app, not manager.app: per-request scope state (see stage 0)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gw"
            ) as c:
                yield c, clock
    finally:
        app.state.clock = None
        app.state.breach_checker = None
        app.state.score_observer = None


async def activate(rule: AbuseScoreRule) -> int:
    store: RuleStore = app.state.rule_store
    version = await store.publish(RuleSet(abuse_score=rule), author="test")
    install_snapshot(app.state, await store.activate(version))
    return version


async def sweep(
    c: httpx.AsyncClient, clock: FakeClock, n: int, gap: float = 1.0
) -> list[httpx.Response]:
    out = []
    for i in range(n):
        out.append(await c.get(f"/gateway/items/{1000 + i}", headers=bearer()))
        clock.advance(gap)
    return out


async def test_count_mode_never_blocks(gw: tuple[httpx.AsyncClient, FakeClock]) -> None:
    c, clock = gw
    # Every request scores >= block_at (0), so every one is a would-be block
    await activate(
        AbuseScoreRule(
            mode=Mode.COUNT, weights={"timing": 1.0}, throttle_at=0, block_at=0
        )
    )
    before = metric("rule_count_mode_hits_total", rule="abuse_score", action="block")
    responses = await sweep(c, clock, 30, gap=0.5)
    assert {r.status_code for r in responses} <= {200, 404}
    assert not any("retry-after" in r.headers for r in responses)
    after = metric("rule_count_mode_hits_total", rule="abuse_score", action="block")
    assert after - before == 30


async def test_default_rules_are_count_mode(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, clock = gw
    assert await app.state.rule_store.active_version() is None
    responses = await sweep(c, clock, 30, gap=1.0)  # exact interval
    assert all(r.status_code != 429 for r in responses)


async def test_enforce_blocks_a_fixed_interval_client(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, clock = gw
    await activate(
        AbuseScoreRule(
            mode=Mode.ENFORCE, weights={"timing": 1.0}, throttle_at=0.5, block_at=0.9
        )
    )
    responses = await sweep(c, clock, 12)
    codes = [r.status_code for r in responses]
    # 8 gaps are needed before timing speaks: request 9 is the first scored
    assert all(code in (200, 404) for code in codes[:8])
    assert codes[8:] == [429] * 4
    assert responses[-1].headers["Retry-After"] == "300"
    # Blocks are per subject: another account is unaffected
    other = await c.get("/gateway/items/1", headers=bearer("bob"))
    assert other.status_code == 200


async def test_shadow_mode_overrides_enforce(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, clock = gw
    await activate(
        AbuseScoreRule(
            mode=Mode.ENFORCE, weights={"timing": 1.0}, throttle_at=0, block_at=0
        )
    )
    await app.state.redis.set("config:shadow_mode_enabled", "true")
    responses = await sweep(c, clock, 5)
    assert all(r.status_code != 429 for r in responses)
    assert {rec["mode"] for rec in app.state.observed} == {"count"}


async def test_irregular_timing_is_not_blocked(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, clock = gw
    await activate(
        AbuseScoreRule(
            mode=Mode.ENFORCE, weights={"timing": 1.0}, throttle_at=0.5, block_at=0.9
        )
    )
    for gap in [1.0, 7.5, 2.0, 30.0, 3.1, 0.6, 12.0, 4.4, 9.0, 1.7, 22.0, 2.5]:
        r = await c.get("/gateway/items/7", headers=bearer())
        assert r.status_code == 200
        clock.advance(gap)


async def test_failed_logins_feed_spread_and_breach_signals(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, clock = gw
    await activate(
        AbuseScoreRule(
            mode=Mode.ENFORCE,
            weights={"fail_spread": 1.0, "breached": 1.0},
            throttle_at=0.6,
            block_at=0.9,
        )
    )
    codes = []
    for i in range(8):
        r = await c.post(
            "/auth/login", json={"username": f"victim{i}", "password": f"lk-{i}"}
        )
        codes.append(r.status_code)
        clock.advance(45.0)
    assert codes[:5] == [401] * 5
    assert 429 in codes[5:]
    last = app.state.observed[-1]
    assert last["features"]["breached_fail_ratio"] == 1.0
    assert last["features"]["fail_usernames"] >= 5


async def test_machine_lanes_and_health_are_not_scored(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    c, _ = gw
    await c.get("/health")
    assert app.state.observed == []


# ── Rule store ───────────────────────────────────────────────────────────────


async def test_publish_is_inactive_until_activated(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    store: RuleStore = app.state.rule_store
    v1 = await store.publish(RuleSet(description="a"), author="t")
    v2 = await store.publish(RuleSet(description="b"), author="t")
    assert (v1, v2) == (1, 2)
    assert await store.active_version() is None
    snap = await store.activate(v1)
    assert snap.rules.description == "a"
    history = await store.history()
    assert [h["version"] for h in history] == [2, 1]
    assert history[1]["activated_at"] is not None


async def test_watcher_follows_the_pointer(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    store: RuleStore = app.state.rule_store
    version = await store.publish(RuleSet(description="remote"), author="t")
    await store.activate(version)  # another process activated it
    assert await refresh_rules(app.state, store) is True
    assert app.state.rules.version == version
    assert await refresh_rules(app.state, store) is False  # no change


async def test_corrupt_serving_copy_keeps_last_good_snapshot(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    store: RuleStore = app.state.rule_store
    good = await activate(AbuseScoreRule())
    await app.state.redis.set("rules:v99", '{"abuse_score": {"block_at": 7}}')
    await app.state.redis.set(ACTIVE_KEY, 99)
    assert await refresh_rules(app.state, store) is False
    assert app.state.rules.version == good


async def test_redis_loss_restores_pointer_and_never_reuses_versions(
    gw: tuple[httpx.AsyncClient, FakeClock],
) -> None:
    store: RuleStore = app.state.rule_store
    v = await activate(AbuseScoreRule(mode=Mode.ENFORCE))
    await app.state.redis.flushdb()
    assert await store.restore_pointer() == v
    snap = await store.load_active()
    assert snap is not None and snap.rules.abuse_score.mode is Mode.ENFORCE
    await app.state.redis.delete("rules:seq")
    assert await store.publish(RuleSet(), author="t") == v + 1


async def test_admin_rule_endpoints(
    client: httpx.AsyncClient, admin_token: str
) -> None:
    admin = {"Authorization": f"Bearer {admin_token}"}
    body = RuleSet(abuse_score=AbuseScoreRule(block_at=0.7)).model_dump(mode="json")

    assert (
        await client.post("/admin/rules", json=body, headers=bearer())
    ).status_code == 403
    bad = {**body, "abuse_score": {**body["abuse_score"], "weights": {"nope": 1}}}
    assert (
        await client.post("/admin/rules", json=bad, headers=admin)
    ).status_code == 422

    resp = await client.post("/admin/rules", json=body, headers=admin)
    assert resp.status_code == 201
    version = resp.json()["version"]
    assert (
        await client.post("/admin/rules/999/activate", headers=admin)
    ).status_code == 404
    resp = await client.post(f"/admin/rules/{version}/activate", headers=admin)
    assert resp.json() == {"active_version": version}

    state = (await client.get("/admin/rules", headers=admin)).json()
    assert state["active_version"] == version
    assert state["rules"]["abuse_score"]["block_at"] == 0.7
    assert state["history"][0]["created_by"] == "admin"
    stats = await client.get("/admin/rules/count-stats", headers=admin)
    assert stats.status_code == 200 and "count_mode_hits" in stats.json()
