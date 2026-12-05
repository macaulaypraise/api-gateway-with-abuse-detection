"""
Breached-password signal (v2/project_guide.md E).

``PwnedPasswordsChecker`` uses the Pwned Passwords range API with
k-anonymity: only the first five hex characters of the password's SHA-1 leave
the process, and suffixes are compared locally. ``Add-Padding: true`` asks
the API to pad responses so their size does not reveal the prefix's bucket.

A result is a *signal*, never a block on its own, and the check fails open:
on timeout or error it returns None ("unknown"). Only failed logins are
checked, so a successful login adds no latency and no outbound call.
"""

import hashlib
import time
from collections import OrderedDict
from typing import Protocol

import httpx
import structlog

from app.core.metrics import BREACH_CHECKS

logger = structlog.get_logger()

RANGE_URL = "https://api.pwnedpasswords.com/range/"


class BreachChecker(Protocol):
    async def is_breached(self, password: str) -> bool | None: ...


class NullChecker:
    """Breach checking disabled: always unknown."""

    async def is_breached(self, password: str) -> bool | None:
        return None


class PrefixChecker:
    """Offline checker for tests and the eval harness: a password is
    'breached' when it starts with ``prefix`` (see eval/breach.py)."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix

    async def is_breached(self, password: str) -> bool | None:
        hit = password.startswith(self.prefix)
        BREACH_CHECKS.labels(result="hit" if hit else "miss").inc()
        return hit


def _sha1_upper(password: str) -> str:
    # SHA-1 is what the range API indexes; not used for any security purpose.
    return hashlib.sha1(password.encode(), usedforsecurity=False).hexdigest().upper()


class PwnedPasswordsChecker:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_s: float = 0.5,
        cache_size: int = 4096,
        cache_ttl_s: float = 3600.0,
        base_url: str = RANGE_URL,
    ) -> None:
        self.client = client
        self.timeout_s = timeout_s
        self.base_url = base_url
        self.cache_size = cache_size
        self.cache_ttl_s = cache_ttl_s
        # prefix -> (fetched_at, set of suffixes with count > 0)
        self._cache: OrderedDict[str, tuple[float, frozenset[str]]] = OrderedDict()

    async def _suffixes(self, prefix: str) -> frozenset[str]:
        cached = self._cache.get(prefix)
        if cached and time.monotonic() - cached[0] < self.cache_ttl_s:
            self._cache.move_to_end(prefix)
            return cached[1]
        resp = await self.client.get(
            self.base_url + prefix,
            headers={"Add-Padding": "true"},
            timeout=self.timeout_s,
        )
        resp.raise_for_status()
        found = set()
        for line in resp.text.splitlines():
            suffix, _, count = line.strip().partition(":")
            # Padding entries have a count of 0
            if suffix and count.strip() not in ("", "0"):
                found.add(suffix.upper())
        result = frozenset(found)
        self._cache[prefix] = (time.monotonic(), result)
        if len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)
        return result

    async def is_breached(self, password: str) -> bool | None:
        digest = _sha1_upper(password)
        try:
            suffixes = await self._suffixes(digest[:5])
        except (httpx.HTTPError, ValueError) as exc:
            BREACH_CHECKS.labels(result="error").inc()
            logger.warning("breach_check_failed", error=type(exc).__name__)
            return None
        hit = digest[5:] in suffixes
        BREACH_CHECKS.labels(result="hit" if hit else "miss").inc()
        return hit
