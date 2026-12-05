from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from redis.asyncio import Redis

from app.config import get_settings
from app.core.metrics import RULE_COUNT_MODE_HITS
from app.dependencies import get_redis, require_admin
from app.services.bloom_filter import BloomFilterService
from app.services.graduated_response import GraduatedResponseService
from app.services.rules import (
    RuleError,
    RuleSet,
    RuleStore,
    Snapshot,
    current_rules,
    install_snapshot,
)
from app.services.shadow_logger import ShadowLogger

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/shadow-stats")
async def shadow_stats(
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),  # enforces admin check
) -> dict[str, Any]:
    """Aggregate shadow events by rule for threshold tuning."""
    logger = ShadowLogger(redis)
    return await logger.get_shadow_stats()


@router.post("/block-ip/{ip}")
async def block_ip(
    ip: str,
    request: Request,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Hard block — add IP to Bloom filter and persist to Redis.
    Updates the live in-memory filter immediately so the middleware
    enforces the block on the next request, not after the 60s sync cycle.
    """
    bloom: BloomFilterService = request.app.state.bloom
    await bloom.add_ip_to_redis(ip)
    return {"hard_blocked": ip}


@router.post("/block-agent")
async def block_agent(
    user_agent: str,
    request: Request,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Add a user-agent string to the abusive agents Bloom filter.
    Updates the live in-memory filter immediately.
    """
    bloom: BloomFilterService = request.app.state.bloom
    await bloom.add_agent_to_redis(user_agent)
    return {"blocked_agent": user_agent}


@router.post("/soft-block-ip/{ip}")
async def soft_block_ip(
    ip: str,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Soft block — temporary 429 block with auto-expiry TTL."""
    graduated = GraduatedResponseService(redis)
    await graduated.apply_soft_block(ip)
    return {"soft_blocked": ip}


@router.delete("/soft-block-ip/{ip}")
async def remove_soft_block(
    ip: str,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Lift a soft block manually before it expires."""
    graduated = GraduatedResponseService(redis)
    await graduated.remove_soft_block(ip)
    return {"unblocked": ip}


@router.get("/block-status/{ip}")
async def block_status(
    ip: str,
    request: Request,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Check the current block state of an IP."""
    graduated = GraduatedResponseService(redis)
    bloom: BloomFilterService = request.app.state.bloom

    state = await graduated.get_client_state(ip)
    in_bloom = bloom.might_contain_ip(ip)

    return {
        "ip": ip,
        "soft_blocked": state.value == "soft_block",
        "hard_blocked_bloom": in_bloom,
    }


@router.post("/shadow-mode")
async def set_shadow_mode(
    enabled: bool,
    request: Request,
    redis: Redis = Depends(get_redis),
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Toggle shadow mode at runtime without redeployment."""
    await redis.set("config:shadow_mode_enabled", str(enabled).lower())
    return {"shadow_mode_enabled": enabled}


# ── Versioned rules (v2) ─────────────────────────────────────────────────────


def _rule_store(request: Request) -> RuleStore:
    store: RuleStore = request.app.state.rule_store
    return store


@router.get("/rules")
async def get_rules(
    request: Request,
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """The rule set this process applies, and recent versions."""
    snap: Snapshot | None = getattr(request.app.state, "rules", None)
    version = snap.version if snap is not None else 0
    rules = current_rules(request.app.state, get_settings())
    return {
        "active_version": version,
        "rules": rules.model_dump(mode="json"),
        "history": await _rule_store(request).history(),
    }


@router.post("/rules", status_code=201)
async def publish_rules(
    rules: RuleSet,
    request: Request,
    admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """Validate and store a rule set as a new, inactive version."""
    version = await _rule_store(request).publish(rules, author=admin)
    return {"version": version, "active": False}


@router.post("/rules/{version}/activate")
async def activate_rules(
    version: int,
    request: Request,
    _: str = Depends(require_admin),
) -> dict[str, Any]:
    """Point every process at ``version``. This process switches now; others
    within one watcher interval."""
    try:
        snapshot = await _rule_store(request).activate(version)
    except RuleError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    install_snapshot(request.app.state, snapshot)
    return {"active_version": version}


@router.get("/rules/count-stats")
async def rule_count_stats(_: str = Depends(require_admin)) -> dict[str, Any]:
    """Would-be actions per rule while in count mode (this process, since start)."""
    stats: dict[str, dict[str, float]] = {}
    for metric in RULE_COUNT_MODE_HITS.collect():
        for sample in metric.samples:
            if sample.name.endswith("_total"):
                rule, action = sample.labels["rule"], sample.labels["action"]
                stats.setdefault(rule, {})[action] = sample.value
    return {"count_mode_hits": stats}
