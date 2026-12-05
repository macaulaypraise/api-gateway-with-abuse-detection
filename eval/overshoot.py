"""
Stage 1: budget overshoot under concurrency, leased vs post-hoc.

    poetry run python -m eval.overshoot          # or: make eval-overshoot

N concurrent callers draw from one budget until it refuses them. Each call
has an estimate and an actual usage drawn from an error model; the call
"runs" for a few milliseconds of real time so calls overlap.

- leased:   reserve(estimate) -> call -> settle(actual)   (BudgetLedger)
- post_hoc: check used < limit -> call -> add actual        (the pattern the
            v2 design argues against: concurrent callers all pass the check)

Overshoot = max(0, used - limit) after every caller stops. For the leased
strategy it can only come from estimates that were too low, so the
"accurate" model must show zero. Leaked reservation = `reserved` left after
every caller has settled; it must be zero.

Local Redis only (EVAL_REDIS_URL, default db 2; flushed). Never Upstash.
"""

import argparse
import asyncio
import json
import random
import statistics
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.env import bootstrap_env

ENV = bootstrap_env()

from redis.asyncio import Redis  # noqa: E402

from app.core.clock import FakeClock  # noqa: E402
from app.services.budget import BudgetKey, BudgetLedger, Lease  # noqa: E402
from eval.meta import run_meta  # noqa: E402

RESULTS_DIR = Path(__file__).parent / "results"

ERROR_MODELS: dict[str, tuple[float, float]] = {
    # actual = estimate * U(low, high)
    "accurate": (1.0, 1.0),
    "under": (1.0, 2.0),  # estimates always too low, by up to half
    "mixed": (0.5, 2.0),  # sometimes high, sometimes low
}


@dataclass
class Cell:
    strategy: str
    error_model: str
    concurrency: int
    trial: int
    limit: int
    calls: int = 0
    used: int = 0
    leaked_reserved: int = 0
    active_leases: int = 0
    max_in_flight: int = 0

    @property
    def overshoot(self) -> int:
        return max(0, self.used - self.limit)


class _Flight:
    def __init__(self) -> None:
        self.now = 0
        self.max = 0

    def __enter__(self) -> None:
        self.now += 1
        self.max = max(self.max, self.now)

    def __exit__(self, *_: object) -> None:
        self.now -= 1


async def _call_duration(rng: random.Random) -> None:
    await asyncio.sleep(rng.uniform(0.005, 0.025))


def _draw(rng: random.Random, model: str) -> tuple[int, int]:
    estimate = rng.randint(200, 2000)
    low, high = ERROR_MODELS[model]
    return estimate, max(0, round(estimate * rng.uniform(low, high)))


async def run_leased(redis: Redis, cell: Cell, seed: str) -> None:
    ledger = BudgetLedger(redis, FakeClock(start=1_800_000_060.0))  # frozen window
    budget = BudgetKey(f"overshoot-{uuid.uuid4().hex[:8]}", "tokens", 3600)
    flight = _Flight()

    async def worker(w: int) -> None:
        rng = random.Random(f"{seed}-{w}")
        while True:
            estimate, actual = _draw(rng, cell.error_model)
            lease = await ledger.reserve(budget, estimate, cell.limit, ttl_s=300)
            if not isinstance(lease, Lease):
                return
            cell.calls += 1
            with flight:
                await _call_duration(rng)
            await ledger.settle(lease, actual, estimated=False)

    await asyncio.gather(*(worker(w) for w in range(cell.concurrency)))
    state = await ledger.state(budget)
    cell.used, cell.leaked_reserved = state.used, state.reserved
    cell.active_leases, cell.max_in_flight = state.active_leases, flight.max


async def run_post_hoc(redis: Redis, cell: Cell, seed: str) -> None:
    key = f"posthoc:{uuid.uuid4().hex[:8]}:used"
    flight = _Flight()

    async def worker(w: int) -> None:
        rng = random.Random(f"{seed}-{w}")
        while True:
            estimate, actual = _draw(rng, cell.error_model)
            used = int(await redis.get(key) or 0)
            if used >= cell.limit:
                return
            cell.calls += 1
            with flight:
                await _call_duration(rng)
            await redis.incrby(key, actual)

    await asyncio.gather(*(worker(w) for w in range(cell.concurrency)))
    cell.used = int(await redis.get(key) or 0)
    cell.max_in_flight = flight.max


def _summary(cells: list[Cell]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, int], list[Cell]] = {}
    for c in cells:
        groups.setdefault((c.strategy, c.error_model, c.concurrency), []).append(c)
    rows = []
    for (strategy, model, conc), group in sorted(groups.items()):
        over = [c.overshoot for c in group]
        limit = group[0].limit
        rows.append(
            {
                "strategy": strategy,
                "error_model": model,
                "concurrency": conc,
                "trials": len(group),
                "overshoot_tokens_median": statistics.median(over),
                "overshoot_tokens_max": max(over),
                "overshoot_pct_max": round(100 * max(over) / limit, 2),
                "leaked_reserved_max": max(c.leaked_reserved for c in group),
                "leaked_leases_max": max(c.active_leases for c in group),
                "calls_median": statistics.median(c.calls for c in group),
                "max_in_flight": max(c.max_in_flight for c in group),
            }
        )
    return rows


def render_markdown(data: dict[str, Any]) -> str:
    meta = data["meta"]
    lines = [
        f"# {meta['title']}",
        "",
        f"Generated {meta['generated_at']} from commit `{meta['git_commit']}`"
        f"{' (dirty)' if meta['git_dirty'] else ''} on {meta['platform']}, "
        f"Redis {meta['redis_version']}. Seed {data['seed']}.",
        "",
        f"Budget limit {data['limit']:,} tokens. Estimates 200–2,000 tokens per "
        "call; actual = estimate × U(low, high) per error model "
        "(accurate 1–1, under 1–2, mixed 0.5–2). Each call runs 5–25 ms. "
        f"{data['trials']} trials per cell; overshoot = used − limit after all "
        "callers stop.",
        "",
        "| Strategy | Error model | Concurrency | Overshoot median | Overshoot max "
        "| Max % of limit | Leaked reserved | Leaked leases | Calls (median) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in data["summary"]:
        leaked = "n/a" if r["strategy"] == "post_hoc" else str(r["leaked_reserved_max"])
        leases = "n/a" if r["strategy"] == "post_hoc" else str(r["leaked_leases_max"])
        lines.append(
            f"| {r['strategy']} | {r['error_model']} | {r['concurrency']} "
            f"| {r['overshoot_tokens_median']:,.0f} | {r['overshoot_tokens_max']:,} "
            f"| {r['overshoot_pct_max']}% | {leaked} | {leases} | {r['calls_median']:g} |"
        )
    lines += [
        "",
        "Leased overshoot can only come from estimates that were too low, so it is "
        "bounded by how wrong the estimates of the calls in flight at the end were. "
        "Post-hoc overshoot grows with concurrency because every caller in flight "
        "passed the same `used < limit` check.",
        "",
    ]
    return "\n".join(lines)


async def main(args: argparse.Namespace) -> None:
    redis = Redis.from_url(ENV["redis_url"], decode_responses=True)
    await redis.flushdb()
    redis_version = (await redis.info("server")).get("redis_version", "unknown")
    concurrency = [int(c) for c in args.concurrency.split(",")]
    cells: list[Cell] = []
    for strategy in ("leased", "post_hoc"):
        for model in ERROR_MODELS:
            for conc in concurrency:
                for trial in range(args.trials):
                    cell = Cell(strategy, model, conc, trial, args.limit)
                    seed = f"{args.seed}-{model}-{conc}-{trial}"
                    runner = run_leased if strategy == "leased" else run_post_hoc
                    await runner(redis, cell, seed)
                    cells.append(cell)
                last = cells[-1]
                print(
                    f"{strategy:8} {model:8} c={conc:<3} overshoot={last.overshoot:>7,} "
                    f"leaked={last.leaked_reserved} calls={last.calls}"
                )
    await redis.flushdb()
    await redis.aclose()

    data = {
        "meta": run_meta(args.title, redis_version),
        "seed": args.seed,
        "limit": args.limit,
        "trials": args.trials,
        "error_models": ERROR_MODELS,
        "summary": _summary(cells),
        "cells": [{**c.__dict__, "overshoot": c.overshoot} for c in cells],
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / f"{args.name}.json").write_text(json.dumps(data, indent=2) + "\n")
    (RESULTS_DIR / f"{args.name}.md").write_text(render_markdown(data))
    print(f"wrote eval/results/{args.name}.json and .md")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--name", default="overshoot")
    p.add_argument("--title", default="Budget overshoot under concurrency")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--limit", type=int, default=200_000)
    p.add_argument("--concurrency", default="10,50,200")
    p.add_argument("--trials", type=int, default=5)
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
