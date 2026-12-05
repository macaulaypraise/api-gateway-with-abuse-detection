"""Run metadata shared by every result file."""

import platform
import subprocess
from datetime import UTC, datetime
from typing import Any


def git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def run_meta(title: str, redis_version: str) -> dict[str, Any]:
    return {
        "title": title,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": git("rev-parse", "--short", "HEAD"),
        # Result files are always written before they are committed, so they
        # must not mark the run as dirty; any other change does.
        "git_dirty": bool(git("status", "--porcelain", "--", ".", ":!eval/results")),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.processor() or platform.machine(),
        "redis_version": redis_version,
    }
