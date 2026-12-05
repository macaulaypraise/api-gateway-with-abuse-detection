"""
Stage 2 evidence runs through the full gateway (in-process, mock upstream).

    poetry run python -m eval.stream_runs                 # both runs
    poetry run python -m eval.stream_runs --run disconnects

disconnects  1,000 requests from 20 users, 50 in flight. Each client leaves
             at a random point: mid-stream, during an upstream stall, or before
             the first byte. Afterwards every budget must have reserved = 0
             and no live leases, with no lease reclaimed by expiry (the run is
             far shorter than the lease TTL, so a reclaim would mean a leak
             that only the TTL caught).

overshoot    Clients send no max_tokens, so each lease covers the 256-token
             default; actual output is 50–1,000 tokens. N concurrent callers
             drain one 200,000-token budget, with the stream cut on and off.
             The mock sends 8 tokens per chunk here: relaying one token per
             event through six BaseHTTPMiddleware layers makes c=200 take
             tens of minutes (profiled: ~2/3 of CPU is Starlette's per-chunk
             relay). The cut therefore has 8-token granularity in this run.

The request limiter and v1 timing check are disabled for these runs (their
settings are raised out of reach) because they would refuse the concurrent
traffic first; these runs measure the budget path only. Ledger time is Redis
TIME, as in production. Local Redis only (EVAL_REDIS_URL, default db 2).
"""

import argparse
import asyncio
import json
import random
import statistics
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from eval.env import bootstrap_env

ENV = bootstrap_env()

import httpx  # noqa: E402
import structlog  # noqa: E402
from asgi_lifespan import LifespanManager  # noqa: E402
from prometheus_client import REGISTRY  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import app  # noqa: E402
from app.services.budget import BudgetKey, BudgetLedger  # noqa: E402
from eval import asgi_driver  # noqa: E402
from eval.meta import run_meta  # noqa: E402
from mocks.mock_llm import app as mock_llm  # noqa: E402
from mocks.streaming_transport import ASGIStreamTransport  # noqa: E402

RESULTS_DIR = Path(__file__).parent / "results"
OVERSHOOT_TOKENS_PER_CHUNK = 8  # see module docstring
PATH = "/v1/llm/chat/completions"
PROMPT = [{"role": "user", "content": "summarise the quarterly report in plain words"}]


def _metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _settlement_counts() -> dict[str, float]:
    out: dict[str, float] = {}
    for outcome in ("completed", "cut", "client_disconnect", "upstream_error"):
        for est in ("true", "false"):
            out[f"{outcome}/estimated={est}"] = _metric(
                "stream_settlements_total", outcome=outcome, estimated=est
            )
    return out


def _token(subject: str) -> str:
    return create_access_token({"sub": subject, "role": "user"})


@asynccontextmanager
async def gateway(cut_enabled: bool = True) -> AsyncIterator[Any]:
    s = get_settings()
    saved = {
        k: getattr(s, k)
        for k in (
            "budget_tokenizer",
            "budget_stream_cut_enabled",
            "budget_default_limit_tokens",
            "rate_limit_requests",
            "scraping_entropy_threshold",
        )
    }
    s.budget_tokenizer = "words"  # count like the mock LLM
    s.budget_stream_cut_enabled = cut_enabled
    s.rate_limit_requests = 10**9
    s.scraping_entropy_threshold = 0.0
    app.state.upstream = httpx.AsyncClient(
        transport=ASGIStreamTransport(mock_llm.app), base_url="http://mock-llm"
    )
    try:
        async with LifespanManager(app):
            structlog.configure(
                wrapper_class=structlog.make_filtering_bound_logger(40)  # errors only
            )
            await app.state.redis.flushdb()
            yield app.state.redis
            await app.state.redis.flushdb()
    finally:
        await app.state.upstream.aclose()
        app.state.upstream = None
        for k, v in saved.items():
            setattr(s, k, v)


# ── Run 1: forced disconnects ─────────────────────────────────────────────────


def _disconnect_case(rng: random.Random) -> tuple[str, dict[str, str], int]:
    output = rng.randint(20, 200)
    base = {"X-Mock-Output-Tokens": str(output), "X-Mock-Token-Delay-Ms": "1"}
    if rng.random() < 0.3:
        base["X-Mock-Mode"] = "no_usage"
    roll = rng.random()
    if roll < 0.70:
        # +3: finish chunk, usage chunk, [DONE]; some clients leave after the end
        return "mid_stream", base, rng.randint(1, output + 3)
    if roll < 0.85:
        stall = {**base, "X-Mock-Mode": "stall", "X-Mock-Stall-Seconds": "3600"}
        return "during_stall", stall, rng.randint(1, max(1, output // 2))
    slow = {
        **base,
        "X-Mock-Mode": "slow_first_byte",
        "X-Mock-First-Byte-Delay-Ms": "3600000",
    }
    return "before_first_byte", slow, 0


async def run_disconnects(
    n: int, users: int, in_flight: int, seed: int
) -> dict[str, Any]:
    rng = random.Random(f"{seed}-disconnects")
    subjects = [f"user-{i}" for i in range(users)]
    tokens = {s: _token(s) for s in subjects}
    cases = []
    for i in range(n):
        kind, headers, after = _disconnect_case(rng)
        subject = subjects[i % users]
        cases.append((kind, subject, headers, after, rng.randint(10, 300)))

    async with gateway() as redis:
        before = _settlement_counts()
        reclaimed_before = _metric("leases_reclaimed_total", meter="tokens")
        sem = asyncio.Semaphore(in_flight)
        kinds: Counter[str] = Counter()
        disconnected = 0
        statuses: Counter[int] = Counter()

        async def one(
            kind: str,
            subject: str,
            headers: dict[str, str],
            after: int,
            max_tokens: int,
        ) -> None:
            nonlocal disconnected
            async with sem:
                result = await asgi_driver.call(
                    app,
                    path=PATH,
                    body={
                        "model": "mock-1",
                        "messages": PROMPT,
                        "max_tokens": max_tokens,
                    },
                    headers={"Authorization": f"Bearer {tokens[subject]}", **headers},
                    disconnect_after_chunks=after,
                    timeout_s=30,
                )
            kinds[kind] += 1
            statuses[result.status or 0] += 1
            disconnected += result.disconnected

        await asyncio.gather(*(one(*c) for c in cases))

        ledger = BudgetLedger(redis)
        leaked_reserved = 0
        leaked_leases = 0
        used_total = 0
        for s in subjects:
            st = await ledger.state(
                BudgetKey(s, "tokens", get_settings().budget_window_seconds)
            )
            leaked_reserved += st.reserved
            leaked_leases += st.active_leases
            used_total += st.used
        after_counts = _settlement_counts()
        reclaimed = _metric("leases_reclaimed_total", meter="tokens") - reclaimed_before

    settlements = {
        k: int(after_counts[k] - before[k])
        for k in before
        if after_counts[k] - before[k]
    }
    return {
        "requests": n,
        "users": users,
        "in_flight": in_flight,
        "disconnect_points": dict(kinds),
        "client_disconnects_delivered": disconnected,
        "http_status": {str(k): v for k, v in statuses.items()},
        "settlements": settlements,
        "settlements_total": sum(settlements.values()),
        "leaked_reserved": leaked_reserved,
        "leaked_leases": leaked_leases,
        "leases_reclaimed_by_ttl": int(reclaimed),
        "used_total_tokens": used_total,
    }


# ── Run 2: overshoot with and without the stream cut ──────────────────────────


async def _drain(
    client: httpx.AsyncClient, conc: int, limit: int, seed: str
) -> dict[str, Any]:
    subject = f"drain-{seed}"
    headers = {"Authorization": f"Bearer {_token(subject)}"}
    calls = 0
    refused = 0

    async def worker(w: int) -> None:
        nonlocal calls, refused
        rng = random.Random(f"{seed}-{w}")
        while True:
            output = rng.randint(50, 1000)
            resp = await client.post(
                PATH,
                json={"model": "mock-1", "messages": PROMPT},  # no max_tokens
                headers={
                    **headers,
                    "X-Mock-Output-Tokens": str(output),
                    "X-Mock-Tokens-Per-Chunk": str(OVERSHOOT_TOKENS_PER_CHUNK),
                },
            )
            if resp.status_code == 429:
                refused += 1
                return
            calls += 1

    await asyncio.gather(*(worker(w) for w in range(conc)))
    state = await BudgetLedger(app.state.redis).state(
        BudgetKey(subject, "tokens", get_settings().budget_window_seconds)
    )
    return {
        "calls": calls,
        "used": state.used,
        "overshoot": max(0, state.used - limit),
        "leaked_reserved": state.reserved,
        "leaked_leases": state.active_leases,
    }


async def run_overshoot(
    conc_levels: list[int], trials: int, limit: int, seed: int
) -> list[dict[str, Any]]:
    rows = []
    for cut in (True, False):
        async with gateway(cut_enabled=cut):
            get_settings().budget_default_limit_tokens = limit
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gw", timeout=60
            ) as client:
                for conc in conc_levels:
                    results = [
                        await _drain(client, conc, limit, f"{seed}-{cut}-{conc}-{t}")
                        for t in range(trials)
                    ]
                    over = [r["overshoot"] for r in results]
                    row = {
                        "stream_cut": cut,
                        "concurrency": conc,
                        "trials": trials,
                        "overshoot_median": statistics.median(over),
                        "overshoot_max": max(over),
                        "overshoot_pct_max": round(100 * max(over) / limit, 2),
                        "leaked_reserved_max": max(
                            r["leaked_reserved"] for r in results
                        ),
                        "leaked_leases_max": max(r["leaked_leases"] for r in results),
                        "calls_median": statistics.median(r["calls"] for r in results),
                    }
                    rows.append(row)
                    print(
                        f"cut={str(cut):5} c={conc:<3} overshoot max={row['overshoot_max']:>8,} "
                        f"({row['overshoot_pct_max']}%) leaked={row['leaked_reserved_max']}"
                    )
    return rows


# ── Reports ───────────────────────────────────────────────────────────────────


def disconnects_md(meta: dict[str, Any], r: dict[str, Any]) -> str:
    rows = "\n".join(f"| {k} | {v} |" for k, v in sorted(r["settlements"].items()))
    points = ", ".join(f"{k} {v}" for k, v in sorted(r["disconnect_points"].items()))
    return f"""# {meta["title"]}

Generated {meta["generated_at"]} from commit `{meta["git_commit"]}`{" (dirty)" if meta["git_dirty"] else ""} on {meta["platform"]}, Redis {meta["redis_version"]}.

{r["requests"]:,} requests from {r["users"]} users, {r["in_flight"]} in flight, through the full gateway to the mock LLM. Disconnect points: {points}. Ledger time: Redis TIME.

| Check | Result |
|---|---|
| Leaked reservation (sum of `reserved` over all budgets) | **{r["leaked_reserved"]}** |
| Live leases left | **{r["leaked_leases"]}** |
| Leases reclaimed by TTL during the run | {r["leases_reclaimed_by_ttl"]} |
| Settlements recorded | {r["settlements_total"]:,} of {r["requests"]:,} requests |
| Disconnects delivered to the gateway | {r["client_disconnects_delivered"]:,} |

Settlements by outcome:

| Outcome | Count |
|---|---|
{rows}

A client that leaves after the last chunk counts as `completed`; one that leaves earlier counts as `client_disconnect`. Every disconnect settles from the gateway's own count (`estimated=true`) unless the provider's usage chunk had already arrived.
"""


def overshoot_md(meta: dict[str, Any], rows: list[dict[str, Any]], limit: int) -> str:
    lines = [
        f"# {meta['title']}",
        "",
        f"Generated {meta['generated_at']} from commit `{meta['git_commit']}`"
        f"{' (dirty)' if meta['git_dirty'] else ''} on {meta['platform']}, "
        f"Redis {meta['redis_version']}.",
        "",
        f"Budget {limit:,} tokens. Clients send no `max_tokens`, so each lease covers the "
        "256-token default output allowance; actual output is 50–1,000 tokens (mock), "
        f"sent {OVERSHOOT_TOKENS_PER_CHUNK} tokens per chunk. Callers repeat until the "
        "budget refuses them. Through the full gateway.",
        "",
        "| Stream cut | Concurrency | Overshoot median | Overshoot max | Max % of limit "
        "| Leaked reserved | Calls (median) |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {'on' if r['stream_cut'] else 'off'} | {r['concurrency']} "
            f"| {r['overshoot_median']:,.0f} | {r['overshoot_max']:,} | {r['overshoot_pct_max']}% "
            f"| {r['leaked_reserved_max']} | {r['calls_median']:g} |"
        )
    lines += [
        "",
        "With the cut on, a stream stops before a chunk would pass its lease's output "
        "allowance; the refused chunk is still counted because the provider generated "
        f"it, so overshoot is at most one chunk ({OVERSHOOT_TOKENS_PER_CHUNK} tokens here) "
        "per call in flight, plus any prompt-estimate error. With the cut off, nothing "
        "stops output beyond the estimate.",
        "",
    ]
    return "\n".join(lines)


async def main(args: argparse.Namespace) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    redis_version = "unknown"
    async with gateway() as redis:
        redis_version = (await redis.info("server")).get("redis_version", "unknown")

    if args.run in ("all", "disconnects"):
        result = await run_disconnects(
            args.requests, args.users, args.in_flight, args.seed
        )
        meta = run_meta("Stage 2: forced client disconnects", redis_version)
        data = {"meta": meta, "seed": args.seed, "result": result}
        (RESULTS_DIR / "stream_disconnects.json").write_text(
            json.dumps(data, indent=2) + "\n"
        )
        (RESULTS_DIR / "stream_disconnects.md").write_text(disconnects_md(meta, result))
        print(
            f"disconnects: leaked_reserved={result['leaked_reserved']} "
            f"leaked_leases={result['leaked_leases']} settlements={result['settlements_total']}"
        )

    if args.run in ("all", "overshoot"):
        levels = [int(c) for c in args.concurrency.split(",")]
        rows = await run_overshoot(levels, args.trials, args.limit, args.seed)
        meta = run_meta(
            "Stage 2: overshoot with and without the stream cut", redis_version
        )
        data = {"meta": meta, "seed": args.seed, "limit": args.limit, "rows": rows}
        (RESULTS_DIR / "stream_overshoot.json").write_text(
            json.dumps(data, indent=2) + "\n"
        )
        (RESULTS_DIR / "stream_overshoot.md").write_text(
            overshoot_md(meta, rows, args.limit)
        )
    print("wrote results to eval/results/")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--run", choices=["all", "disconnects", "overshoot"], default="all")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--requests", type=int, default=1000)
    p.add_argument("--users", type=int, default=20)
    p.add_argument("--in-flight", type=int, default=50)
    p.add_argument("--concurrency", default="10,50,200")
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--limit", type=int, default=200_000)
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
