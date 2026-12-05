"""
Environment for in-process evaluation runs.

Must run before anything imports ``app.config`` (settings are cached).
Uses the test Postgres database and a separate Redis DB (default 2) because
every scenario flushes Redis.
"""

import os

from dotenv import load_dotenv

EVAL_TRUSTED_PROXY = "127.0.0.1"  # httpx ASGITransport's peer address


def bootstrap_env() -> dict[str, str]:
    load_dotenv(".env.test")
    database_url = (
        os.environ.get("EVAL_DATABASE_URL") or os.environ["TEST_DATABASE_URL"]
    )
    redis_url = os.environ.get("EVAL_REDIS_URL", "redis://localhost:6379/2")
    os.environ["DATABASE_URL"] = database_url
    os.environ["REDIS_URL"] = redis_url
    os.environ["APP_ENV"] = "eval"
    os.environ["SHADOW_MODE_ENABLED"] = "false"  # measure enforcement
    # The harness sends X-Forwarded-For per simulated client.
    os.environ["TRUSTED_PROXIES"] = EVAL_TRUSTED_PROXY
    os.environ.setdefault("SECRET_KEY", "eval-only-secret")
    # Never call the real Pwned Passwords API; the harness installs an
    # offline checker that recognises eval/breach.py's leaked passwords.
    os.environ["BREACH_CHECK_ENABLED"] = "false"
    return {"database_url": database_url, "redis_url": redis_url}
