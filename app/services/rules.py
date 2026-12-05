"""
Versioned rule sets with count mode (v2/DESIGN.md D12).

A rule set is validated with Pydantic before it can be stored, and again
before activation. Publishing writes the durable record to Postgres
(``rule_versions``) and the serving copy to Redis (``rules:v{n}``);
activation moves the ``rules:active`` pointer. Each process applies an
in-memory snapshot, refreshed by ``workers/rules_watcher.py`` when the
pointer changes, so the hot path never reads rules from Redis.

Every rule carries a mode. ``count`` decides and records the action but never
enforces it (AWS WAF's term; Cloudflare calls it log). v1's shadow mode is
kept as a global override: while it is on, every rule behaves as count.

With no active version, the built-in defaults apply: the abuse score in
count mode (nothing new blocks until someone activates enforcement), and the
MCP limits from settings in enforce mode, as Stage 3 shipped them.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any, Self

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.metrics import RULES_ACTIVE_VERSION
from app.models.rule_version import RuleVersion
from app.services.abuse_score import SIGNALS

logger = structlog.get_logger()

SEQ_KEY = "rules:seq"
ACTIVE_KEY = "rules:active"


def version_key(version: int) -> str:
    return f"rules:v{version}"


class Mode(StrEnum):
    COUNT = "count"
    ENFORCE = "enforce"


def effective_mode(mode: Mode, shadow: bool) -> Mode:
    return Mode.COUNT if shadow else mode


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AbuseScoreRule(_Strict):
    mode: Mode = Mode.COUNT
    weights: dict[str, float] = Field(
        default_factory=lambda: dict.fromkeys(SIGNALS, 1.0)
    )
    throttle_at: float = Field(default=0.5, ge=0.0, le=1.0)
    block_at: float = Field(default=0.8, ge=0.0, le=1.0)
    block_ttl_s: int = Field(default=300, ge=1, le=86_400)

    @model_validator(mode="after")
    def _check(self) -> Self:
        unknown = set(self.weights) - set(SIGNALS)
        if unknown:
            raise ValueError(f"unknown signals: {sorted(unknown)}")
        if any(w < 0 for w in self.weights.values()):
            raise ValueError("weights must be non-negative")
        if sum(self.weights.values()) <= 0:
            raise ValueError("at least one weight must be positive")
        if self.throttle_at > self.block_at:
            raise ValueError("throttle_at must not exceed block_at")
        return self


class McpRule(_Strict):
    mode: Mode = Mode.ENFORCE
    tool_quota_default: int = Field(default=120, ge=1)
    tool_quotas: dict[str, int] = Field(default_factory=dict)
    quota_window_s: int = Field(default=60, ge=1)
    loop_threshold: int = Field(default=10, ge=1)
    loop_thresholds: dict[str, int] = Field(default_factory=dict)
    loop_window_s: int = Field(default=60, ge=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        for name, table in (
            ("tool_quotas", self.tool_quotas),
            ("loop_thresholds", self.loop_thresholds),
        ):
            if any(v < 1 for v in table.values()):
                raise ValueError(f"{name} values must be >= 1")
        return self


class RuleSet(_Strict):
    description: str = ""
    abuse_score: AbuseScoreRule = Field(default_factory=AbuseScoreRule)
    mcp: McpRule = Field(default_factory=McpRule)


def _json_table(raw: str) -> dict[str, int]:
    data = json.loads(raw or "{}")
    return {str(k): int(v) for k, v in data.items()}


@lru_cache(maxsize=32)
def _defaults(
    quota_default: int,
    quotas: str,
    quota_window_s: int,
    loop_threshold: int,
    loop_thresholds: str,
    loop_window_s: int,
) -> RuleSet:
    return RuleSet(
        description="built-in defaults",
        mcp=McpRule(
            tool_quota_default=quota_default,
            tool_quotas=_json_table(quotas),
            quota_window_s=quota_window_s,
            loop_threshold=loop_threshold,
            loop_thresholds=_json_table(loop_thresholds),
            loop_window_s=loop_window_s,
        ),
    )


def default_rules(settings: Settings) -> RuleSet:
    """Built-in rules: MCP limits from settings, abuse score in count mode.
    Read at call time (cached by value), so settings stay the fallback."""
    return _defaults(
        settings.mcp_tool_quota_default,
        settings.mcp_tool_quotas,
        settings.mcp_tool_quota_window_seconds,
        settings.mcp_loop_threshold,
        settings.mcp_loop_thresholds,
        settings.mcp_loop_window_seconds,
    )


@dataclass(frozen=True)
class Snapshot:
    version: int  # 0 = built-in defaults
    rules: RuleSet


class RuleError(Exception):
    """A rule set could not be published or activated."""


class RuleStore:
    def __init__(
        self, redis: Redis, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        self.redis = redis
        self.sessions = sessions

    async def publish(self, rules: RuleSet, author: str) -> int:
        """Store a validated rule set as a new, inactive version."""
        body = rules.model_dump(mode="json")
        version = int(await self.redis.incr(SEQ_KEY))
        async with self.sessions() as db:
            # Redis can lose its sequence (flush, failover); never reuse a
            # version that Postgres already holds.
            latest = await db.scalar(
                select(RuleVersion.version)
                .order_by(RuleVersion.version.desc())
                .limit(1)
            )
            if latest is not None and version <= latest:
                version = latest + 1
                await self.redis.set(SEQ_KEY, version)
            db.add(RuleVersion(version=version, body=body, created_by=author))
            await db.commit()
        await self.redis.set(version_key(version), rules.model_dump_json())
        logger.info("rules_published", version=version, author=author)
        return version

    async def _body(self, version: int) -> RuleSet:
        raw = await self.redis.get(version_key(version))
        if raw is None:
            async with self.sessions() as db:
                row = await db.get(RuleVersion, version)
            if row is None:
                raise RuleError(f"rule version {version} does not exist")
            rules = RuleSet.model_validate(row.body)
            await self.redis.set(version_key(version), rules.model_dump_json())
            return rules
        try:
            return RuleSet.model_validate_json(raw)
        except ValidationError as exc:
            raise RuleError(f"rule version {version} is invalid: {exc}") from exc

    async def activate(self, version: int) -> Snapshot:
        rules = await self._body(version)  # validates again before switching
        async with self.sessions() as db:
            await db.execute(
                update(RuleVersion)
                .where(RuleVersion.version == version)
                .values(activated_at=datetime.now(UTC))
            )
            await db.commit()
        await self.redis.set(ACTIVE_KEY, version)
        logger.info("rules_activated", version=version)
        return Snapshot(version, rules)

    async def active_version(self) -> int | None:
        raw = await self.redis.get(ACTIVE_KEY)
        return int(raw) if raw is not None else None

    async def load_active(self) -> Snapshot | None:
        version = await self.active_version()
        if version is None:
            return None
        return Snapshot(version, await self._body(version))

    async def restore_pointer(self) -> int | None:
        """After Redis lost its state, point it back at the last version
        activated in Postgres. Returns the restored version, if any."""
        if await self.active_version() is not None:
            return None
        async with self.sessions() as db:
            row = await db.scalar(
                select(RuleVersion)
                .where(RuleVersion.activated_at.is_not(None))
                .order_by(RuleVersion.activated_at.desc())
                .limit(1)
            )
        if row is None:
            return None
        await self.redis.set(
            version_key(row.version), RuleSet.model_validate(row.body).model_dump_json()
        )
        await self.redis.set(ACTIVE_KEY, row.version)
        logger.warning("rules_pointer_restored", version=row.version)
        return row.version

    async def history(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.sessions() as db:
            rows = (
                await db.scalars(
                    select(RuleVersion)
                    .order_by(RuleVersion.version.desc())
                    .limit(limit)
                )
            ).all()
        return [
            {
                "version": r.version,
                "created_by": r.created_by,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "activated_at": r.activated_at.isoformat() if r.activated_at else None,
                "description": r.body.get("description", ""),
            }
            for r in rows
        ]


def install_snapshot(state: Any, snapshot: Snapshot) -> None:
    """Swap the snapshot a process applies (one attribute write: atomic for
    the event loop)."""
    state.rules = snapshot
    RULES_ACTIVE_VERSION.set(snapshot.version)


def current_rules(state: Any, settings: Settings) -> RuleSet:
    snap: Snapshot | None = getattr(state, "rules", None)
    if snap is None or snap.version == 0:
        return default_rules(settings)
    return snap.rules
