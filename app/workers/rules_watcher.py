# app/workers/rules_watcher.py
import asyncio
from typing import Any

import structlog
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.services.rules import (
    RuleError,
    RuleStore,
    Snapshot,
    default_rules,
    install_snapshot,
)

logger = structlog.get_logger()


async def refresh_rules(state: Any, store: RuleStore) -> bool:
    """Bring this process's snapshot in line with the active pointer.

    Returns True when the snapshot changed. On any error the last good
    snapshot stays in place: a broken publish or a Redis blip must never
    leave a process without rules.
    """
    current: Snapshot | None = getattr(state, "rules", None)
    try:
        version = await store.active_version()
        if version is None:
            if current is None or current.version != 0:
                install_snapshot(state, Snapshot(0, default_rules(get_settings())))
                return True
            return False
        if current is not None and current.version == version:
            return False
        snapshot = await store.load_active()
    except (RuleError, RedisError, SQLAlchemyError, OSError) as exc:
        logger.error("rules_refresh_failed", error=str(exc))
        return False
    if snapshot is None:
        return False
    install_snapshot(state, snapshot)
    logger.info("rules_snapshot_installed", version=snapshot.version)
    return True


async def rules_watcher(state: Any, store: RuleStore) -> None:
    """Poll the active pointer: one GET per interval per process."""
    interval = get_settings().rules_poll_interval_seconds
    while True:
        try:
            await refresh_rules(state, store)
        except Exception as exc:  # never let the worker die
            logger.error("rules_watcher_error", error=str(exc))
        await asyncio.sleep(interval)
