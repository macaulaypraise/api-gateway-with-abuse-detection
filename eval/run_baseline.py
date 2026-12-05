"""
Stage 0: run v1 against the adversary models and write result files.

    poetry run python -m eval.run_baseline                 # defaults
    poetry run python -m eval.run_baseline --jitter-ms 0,1,5 --seed 7

Needs the test Postgres and a local Redis (make dev, or your own). Flushes the
eval Redis DB (EVAL_REDIS_URL, default redis://localhost:6379/2) between
scenarios. Never point it at Upstash: every Redis command counts.

Writes eval/results/<name>.json (full numbers) and <name>.md (summary).
"""

import argparse
import asyncio
import json
import platform
import random
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval.env import bootstrap_env

ENV = bootstrap_env()

# App-dependent imports must follow bootstrap_env().
from app.config import get_settings  # noqa: E402
from eval import limiter_burst  # noqa: E402
from eval.adversaries import ADVERSARIES, login_probes  # noqa: E402
from eval.driver import harness, run_scenario  # noqa: E402
from eval.humans import human_population, timing_model  # noqa: E402
from eval.metrics import summarize  # noqa: E402
from eval.model import Scenario  # noqa: E402

RESULTS_DIR = Path(__file__).parent / "results"
POPULATION_DURATION_S = 1800.0


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def build_scenario(name: str, seed: int, humans: int, probes: int) -> Scenario:
    model = timing_model()
    if name == "H0":
        sc = Scenario(
            "H0",
            "humans and login probes only (false-positive baseline)",
            POPULATION_DURATION_S,
        )
    else:
        sc = ADVERSARIES[name](random.Random(f"{seed}-{name}"), model)
    duration = max(sc.duration_s, POPULATION_DURATION_S)
    sc.duration_s = duration
    # Same human population and probes in every scenario (fixed seeds).
    sc.merge(
        human_population(
            random.Random(f"{seed}-humans"),
            model,
            count=humans,
            start_window_s=600.0,
            duration_s=duration,
        )
    )
    sc.merge(
        login_probes(random.Random(f"{seed}-probes"), count=probes, duration_s=duration)
    )
    return sc


def settings_snapshot() -> dict[str, Any]:
    s = get_settings()
    keys = [
        "rate_limit_requests",
        "rate_limit_window_seconds",
        "auth_failure_ip_threshold",
        "auth_failure_user_threshold",
        "auth_failure_window_seconds",
        "scraping_entropy_threshold",
        "scraping_sample_size",
        "shadow_mode_enabled",
        "trusted_proxies",
    ]
    return {k: getattr(s, k) for k in keys}


def _pct(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:.1f}%"


def render_markdown(data: dict[str, Any]) -> str:
    meta = data["meta"]
    lines = [
        f"# {meta['title']}",
        "",
        f"Generated {meta['generated_at']} from commit `{meta['git_commit']}`"
        f"{' (dirty)' if meta['git_dirty'] else ''}. Seed {meta['seed']}. "
        f"Human timing: {meta['human_timing_source']}.",
        "",
        "In-process run: every v1 middleware, real Redis and Postgres, simulated "
        "time. *Jitter* adds |N(0, σ)| ms of arrival delay per request to model "
        "network noise. See `eval/README.md` for method and limits.",
        "",
        "- Attacker columns count sessions (for A4 and C0, one session = one "
        "source IP). **Blocked** = got a soft block, login stuffing block or "
        "Bloom block. **Throttled only** = only ever delayed (v1 adds 2 s and "
        "still serves the request). **Any action** also counts the volume rate "
        "limiter.",
        "- **Human FP** = human sessions that received any action, rate limiting "
        "included.",
        "- **Probe logins OK** = legitimate logins that succeeded during the "
        "scenario (collateral damage).",
        "",
    ]
    for jitter in meta["jitter_ms"]:
        lines += [
            f"## Jitter σ = {jitter:g} ms",
            "",
            "| Scenario | Attack | Blocked | Throttled only | Any action "
            "| Median reqs to first action | Guesses reaching password check "
            "| Human FP | Probe logins OK |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for s in data["scenarios"]:
            if s["jitter_ms"] != jitter:
                continue
            roles = s["roles"]
            a = roles.get("attacker")
            h = roles["human"]
            p = roles["probe"]
            if a:
                n = a["sessions"]
                blocked = f"{a['sessions_blocked']}/{n}"
                throttled = f"{a['sessions_throttled_only']}/{n}"
                anyact = f"{a['sessions_with_any_action']}/{n}"
                med = a["median_requests_before_first_behavioural_action"]
                med_s = "–" if med is None else f"{med:g}"
                guesses = (
                    f"{a['password_checks_reached']}/{a['requests']}"
                    if "password_checks_reached" in a
                    else "n/a"
                )
            else:
                blocked = throttled = anyact = med_s = guesses = "n/a"
            lines.append(
                f"| {s['scenario']} | {s['description']} | {blocked} | {throttled} "
                f"| {anyact} | {med_s} | {guesses} "
                f"| {_pct(h['session_any_action_rate'])} "
                f"| {_pct(p['login_success_rate'])} |"
            )
        lines.append("")
    b = data["limiter_burst"]
    lines += [
        "## Limiter under a concurrent burst (service level)",
        "",
        f"Limit {b['limit']}, {b['concurrency']} concurrent calls from one client, "
        f"{b['trials']} trials.",
        "",
        f"- Frozen clock (worst case): admitted {b['admitted_frozen_clock']}",
        f"- Real clock: admitted {b['admitted_real_clock']}",
        f"- Real clock, HTTP through full stack: admitted "
        f"{b['admitted_http_real_clock']}",
        "",
        b["note"],
        "",
    ]
    return "\n".join(lines)


async def main(args: argparse.Namespace) -> None:
    names = (
        ["H0", *ADVERSARIES] if args.scenarios == "all" else args.scenarios.split(",")
    )
    jitters = [float(j) for j in args.jitter_ms.split(",")]
    probe_names = [f"probe_{i}" for i in range(args.probes)]
    model = timing_model()

    scenario_results: list[dict[str, Any]] = []
    async with harness(probe_names) as h:
        redis_version = (await h.redis.info("server")).get("redis_version", "unknown")
        for jitter in jitters:
            for name in names:
                sc = build_scenario(name, args.seed, args.humans, args.probes)
                res = await run_scenario(h, sc, jitter_ms=jitter, seed=args.seed)
                summary = summarize(res)
                scenario_results.append(summary)
                a = summary["roles"].get("attacker", {})
                print(
                    f"[jitter={jitter:g}ms] {name}: {summary['requests']} req in "
                    f"{summary['real_seconds']}s; attacker detected "
                    f"{a.get('sessions_with_behavioural_action', '-')}/"
                    f"{a.get('sessions', '-')}; human FP "
                    f"{summary['roles']['human']['sessions_with_any_action']}"
                )
        burst = await limiter_burst.run(
            h.redis, h.client, limit=get_settings().rate_limit_requests
        )

    data = {
        "meta": {
            "title": args.title,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "git_commit": _git("rev-parse", "--short", "HEAD"),
            "git_dirty": bool(_git("status", "--porcelain")),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.processor() or platform.machine(),
            "redis_version": redis_version,
            "seed": args.seed,
            "jitter_ms": jitters,
            "humans": args.humans,
            "probes": args.probes,
            "human_timing_source": model.source,
            "settings": settings_snapshot(),
        },
        "scenarios": scenario_results,
        "limiter_burst": burst,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / f"{args.name}.json"
    md_path = RESULTS_DIR / f"{args.name}.md"
    json_path.write_text(json.dumps(data, indent=2) + "\n")
    md_path.write_text(render_markdown(data))
    print(f"wrote {json_path} and {md_path}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--name", default="v1_baseline")
    p.add_argument("--title", default="AGAD v1 baseline against adversary models")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--jitter-ms", default="0,1,5")
    p.add_argument("--humans", type=int, default=40)
    p.add_argument("--probes", type=int, default=10)
    p.add_argument("--scenarios", default="all", help="all, or e.g. H0,A1,A4")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
