"""
Stage 3: adversary A5 (runaway agent loop) against the MCP lane.

    poetry run python -m eval.mcp_runs        # or: make eval-mcp

Three agent populations share one simulated timeline through the full
gateway (every middleware, real Redis), with the mock MCP server upstream:

- runaway (A5): 20 agents repeat one identical tools/call (generate_report
  with the same arguments) every 0.5–3 s for 20 minutes;
- normal: 20 agents doing varied work at the same pace: search_docs (60%),
  fetch_page (35%), generate_report (5%), with arguments drawn from skewed
  pools, so popular queries repeat naturally;
- pollers: 5 legitimate agents checking the same page every ~5 s for 10
  minutes. To a counter on (subject, tool, arguments) this looks exactly
  like a loop; the run measures how badly.

Run with one global loop threshold (3, 5, 10 identical calls per 60 s) and
with per-tool thresholds set by cost class before this run was looked at:
generate_report 3, search_docs and fetch_page 20 (the mock's cost units are
50, 1 and 5). The per-tool row is also run on a held-out seed, so it is not
judged only on the traffic it was discussed against. Per-tool quotas stay at
their defaults (120 per minute per tool) so they do not mask the breaker. 5 ms of arrival jitter keeps v1's timing check out of the way, as a
real network would. Local Redis and Postgres only.
"""

import argparse
import asyncio
import json
import random
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from eval.env import bootstrap_env

ENV = bootstrap_env()

import httpx  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402
from eval.driver import Outcome, Record, harness, run_scenario  # noqa: E402
from eval.meta import run_meta  # noqa: E402
from eval.model import Role, Scenario, Session  # noqa: E402
from mocks.mock_mcp import app as mock_mcp  # noqa: E402

RESULTS_DIR = Path(__file__).parent / "results"
PER_TOOL = {"generate_report": 3, "search_docs": 20, "fetch_page": 20}
HELD_OUT_SEED = 1042
PATH = "/v1/mcp"
VERSION = "2026-07-28"
JITTER_MS = 5.0


def _rpc(
    tool: str, args: dict[str, Any], req_id: int
) -> tuple[dict[str, Any], dict[str, str]]:
    body = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }
    headers = {
        "MCP-Protocol-Version": VERSION,
        "Mcp-Method": "tools/call",
        "Mcp-Name": tool,
    }
    return body, headers


def _zipf_pick(rng: random.Random, n: int, s: float = 1.1) -> int:
    weights = [1 / (k**s) for k in range(1, n + 1)]
    return rng.choices(range(n), weights=weights)[0]


def _times(
    rng: random.Random, n: int, gap: tuple[float, float], start_max: float
) -> list[float]:
    t = rng.uniform(0, start_max)
    out = []
    for _ in range(n):
        out.append(t)
        t += rng.uniform(*gap)
    return out


def build_scenario(seed: int) -> Scenario:
    sc = Scenario("A5-MCP", "agent loop vs normal agents vs pollers", 1300.0)

    def add(
        session: Session, times: list[float], calls: list[tuple[str, dict[str, Any]]]
    ) -> None:
        bodies, headers = [], []
        for i, (tool, args) in enumerate(calls):
            b, h = _rpc(tool, args, i)
            bodies.append(b)
            headers.append(h)
        sc.add(session, times, "POST", PATH, bodies, headers)

    rng = random.Random(f"{seed}-runaway")
    for i in range(20):
        s = Session(
            f"runaway-{i}",
            Role.ATTACKER,
            "runaway",
            f"203.0.7.{i + 1}",
            f"runaway_agent_{i}",
            True,
        )
        times = _times(rng, 400, (0.5, 3.0), 60)
        add(
            s,
            times,
            [("generate_report", {"period": "2026-Q3", "format": "pdf"})] * len(times),
        )

    rng = random.Random(f"{seed}-normal")
    for i in range(20):
        s = Session(
            f"normal-{i}",
            Role.HUMAN,
            "normal",
            f"100.64.3.{i + 1}",
            f"normal_agent_{i}",
            True,
        )
        times = _times(rng, 400, (0.5, 3.0), 60)
        calls: list[tuple[str, dict[str, Any]]] = []
        for _ in times:
            roll = rng.random()
            if roll < 0.60:
                calls.append(("search_docs", {"query": f"topic-{_zipf_pick(rng, 50)}"}))
            elif roll < 0.95:
                calls.append(
                    (
                        "fetch_page",
                        {"url": f"https://docs.example/{_zipf_pick(rng, 100)}"},
                    )
                )
            else:
                calls.append(
                    ("generate_report", {"period": f"2026-Q{rng.randint(1, 4)}"})
                )
        add(s, times, calls)

    rng = random.Random(f"{seed}-pollers")
    for i in range(5):
        s = Session(
            f"poller-{i}",
            Role.PROBE,
            "poller",
            f"100.64.4.{i + 1}",
            f"poller_agent_{i}",
            True,
        )
        times = _times(rng, 120, (4.5, 5.5), 60)
        add(
            s,
            times,
            [("fetch_page", {"url": f"https://status.example/job/{i}"})] * len(times),
        )
    return sc


def summarize(records: list[Record], label: str) -> dict[str, Any]:
    by_session: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        if r.label == label:
            by_session[r.session_id].append(r)
    blocked_kinds = (Outcome.LOOP_DETECTED, Outcome.TOOL_QUOTA)
    attempted = sum(len(v) for v in by_session.values())
    reached = sum(1 for v in by_session.values() for r in v if r.outcome == Outcome.OK)
    loops = sum(
        1 for v in by_session.values() for r in v if r.outcome == Outcome.LOOP_DETECTED
    )
    quota = sum(
        1 for v in by_session.values() for r in v if r.outcome == Outcome.TOOL_QUOTA
    )
    other = attempted - reached - loops - quota
    first: list[int] = []
    tripped = 0
    for recs in by_session.values():
        idx = next((i for i, r in enumerate(recs) if r.outcome in blocked_kinds), None)
        if idx is not None:
            tripped += 1
            first.append(idx + 1)
    return {
        "agents": len(by_session),
        "agents_tripped": tripped,
        "calls_attempted": attempted,
        "calls_reached_upstream": reached,
        "calls_stopped_loop": loops,
        "calls_stopped_quota": quota,
        "calls_other_outcome": other,
        "stopped_pct": round(100 * (loops + quota) / attempted, 2)
        if attempted
        else None,
        "median_calls_before_first_stop": statistics.median(first) if first else None,
    }


def render_markdown(meta: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    lines = [
        f"# {meta['title']}",
        "",
        f"Generated {meta['generated_at']} from commit `{meta['git_commit']}`"
        f"{' (dirty)' if meta['git_dirty'] else ''} on {meta['platform']}, "
        f"Redis {meta['redis_version']}.",
        "",
        "Simulated 20 minutes through the full gateway to the mock MCP server. Runaway: "
        "20 agents repeating one identical `generate_report` call every 0.5–3 s. Normal: "
        "20 agents with varied tools and skewed (Zipf) argument pools at the same pace. "
        "Pollers: 5 legitimate agents fetching the same status page every ~5 s. Loop "
        "window 60 s; per-tool quotas at defaults. 5 ms arrival jitter.",
        "",
        "| Loop thresholds | Seed | Population | Agents tripped | Calls attempted "
        "| Reached upstream | Stopped | Median calls before first stop |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        for pop in ("runaway", "normal", "poller"):
            p = row[pop]
            med = p["median_calls_before_first_stop"]
            lines.append(
                f"| {row['config']} | {row['seed']} | {pop} | {p['agents_tripped']}/{p['agents']} "
                f"| {p['calls_attempted']:,} | {p['calls_reached_upstream']:,} "
                f"| {p['stopped_pct']}% | {'–' if med is None else f'{med:g}'} |"
            )
    lines += [
        "",
        f"Per-tool = {json.dumps(PER_TOOL)}, default 10 for other tools. "
        "A runaway agent is stopped after `threshold` identical calls and then gets "
        "`threshold` more per window, so its upstream calls drop to about "
        "threshold ÷ attempts per minute. Pollers are legitimate repeat callers that a "
        "(subject, tool, arguments) counter cannot tell apart from a loop: any "
        "threshold below their rate stops them too. Exempting known idempotent "
        "status tools, or giving them their own threshold, is the fix; it is a "
        "policy decision, not something the counter can learn.",
        "",
    ]
    return "\n".join(lines)


async def main(args: argparse.Namespace) -> None:
    configs: list[tuple[str, int, dict[str, int], int]] = [
        (f"global {t}", int(t), {}, args.seed) for t in args.thresholds.split(",")
    ]
    configs += [
        ("per-tool", 10, PER_TOOL, args.seed),
        ("per-tool", 10, PER_TOOL, HELD_OUT_SEED),
    ]
    settings = get_settings()
    saved = (settings.mcp_loop_threshold, settings.mcp_loop_thresholds)
    app.state.mcp_upstream = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mock_mcp.app), base_url="http://mock-mcp"
    )
    rows: list[dict[str, Any]] = []
    try:
        async with harness(probe_usernames=[]) as h:
            redis_version = (await h.redis.info("server")).get(
                "redis_version", "unknown"
            )
            for config, default, per_tool, seed in configs:
                settings.mcp_loop_threshold = default
                settings.mcp_loop_thresholds = json.dumps(per_tool)
                result = await run_scenario(
                    h, build_scenario(seed), jitter_ms=JITTER_MS, seed=seed
                )
                row: dict[str, Any] = {
                    "config": config,
                    "seed": seed,
                    "loop_threshold_default": default,
                    "loop_thresholds": per_tool,
                    "real_seconds": round(result.real_seconds, 1),
                    "max_ttl_lag_s": round(max(result.max_lag_s, 0.0), 3),
                    "runaway": summarize(result.records, "runaway"),
                    "normal": summarize(result.records, "normal"),
                    "poller": summarize(result.records, "poller"),
                }
                rows.append(row)
                print(
                    f"{config} (seed {seed}): runaway stopped "
                    f"{row['runaway']['stopped_pct']}%, normal tripped "
                    f"{row['normal']['agents_tripped']}/20, pollers tripped "
                    f"{row['poller']['agents_tripped']}/5 ({row['real_seconds']}s)"
                )
    finally:
        settings.mcp_loop_threshold, settings.mcp_loop_thresholds = saved
        await app.state.mcp_upstream.aclose()
        app.state.mcp_upstream = None

    meta = run_meta("Stage 3: agent loop (A5) against the MCP lane", redis_version)
    data = {"meta": meta, "seed": args.seed, "jitter_ms": JITTER_MS, "rows": rows}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "mcp_loop.json").write_text(json.dumps(data, indent=2) + "\n")
    (RESULTS_DIR / "mcp_loop.md").write_text(render_markdown(meta, rows))
    print("wrote eval/results/mcp_loop.json and .md")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--thresholds", default="3,5,10")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
