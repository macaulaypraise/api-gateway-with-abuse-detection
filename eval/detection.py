"""
Stage 4: detection eval for the v2 abuse score.

    poetry run python -m eval.detection            # make eval-detection

1. Capture. Count mode (nothing is enforced), v2 engine, legacy login check
   off. Every scored request's signal components are recorded through
   ``app.state.score_observer`` for legitimate populations and each
   adversary, on tuning seeds (1, 2) and held-out seeds (101, 102).
2. Tune on the tuning seeds only: coordinate ascent over weights for mean
   recall on A1, A2, A3, A4 and C0 at 1% FPR on the primary legitimate
   population (humans browsing plus login probes). block_at is that 1%
   threshold; throttle_at is the 3% threshold.
3. Evaluate on the held-out seeds with those fixed weights and thresholds:
   recall per adversary (A3m and A5 included, though not tuned for), FPR on
   every legitimate population, ROC curves, and the same for timing alone.
4. Enforce. Seed 101 through the Stage 0 scenarios (40 humans, 10 probes,
   attack): v1 as shipped vs v2 with the tuned rules in enforce mode, with
   attacker yield (distinct real items fetched).

Legitimate populations: "primary" uses the timing model A3 mimics (fitted to
your recordings when eval/data/human has them, otherwise the synthetic
defaults); "hard" is fast, regular, exploring people (eval/humans.py
HARD_TIMING, eval/paths.py EXPLORER); "synthetic" is added when the primary
is a recording fit. All network delay is the 5 ms jitter model.

Writes eval/results/detection.{json,md} and detection_roc.png.
"""

import argparse
import asyncio
import json
import random
import time
from pathlib import Path
from typing import Any

from eval.env import bootstrap_env

ENV = bootstrap_env()

# App-dependent imports must follow bootstrap_env().
import numpy as np  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.abuse_score import SIGNALS  # noqa: E402
from app.services.rules import (  # noqa: E402
    ACTIVE_KEY,
    AbuseScoreRule,
    Mode,
    RuleSet,
    Snapshot,
    default_rules,
    install_snapshot,
)
from eval.adversaries import ADVERSARIES, login_probes  # noqa: E402
from eval.detection_analysis import (  # noqa: E402
    Dataset,
    SessionInfo,
    coordinate_ascent,
    rate_at,
    roc,
    session_scores,
    threshold_at_fpr,
    weight_vector,
)
from eval.driver import Harness, Outcome, harness, run_scenario  # noqa: E402
from eval.humans import (  # noqa: E402
    HARD_TIMING,
    HumanTimingModel,
    human_population,
    load_recorded_sessions,
    timing_model,
)
from eval.meta import run_meta  # noqa: E402
from eval.metrics import summarize  # noqa: E402
from eval.model import Role, Scenario  # noqa: E402
from eval.paths import BROWSE, EXPLORER, distinct_existing_items  # noqa: E402
from eval.run_baseline import build_scenario  # noqa: E402

RESULTS_DIR = Path(__file__).parent / "results"
TUNE_SEEDS = (1, 2)
TEST_SEEDS = (101, 102)
ENFORCE_SEED = 101
OBJECTIVE = ("A1", "A2", "A3", "A4", "C0")
FPR = 0.01
THROTTLE_FPR = 0.03
JITTER_MS = 5.0
DURATION_S = 1800.0
PRIMARY = "legit:primary"


def subject_of(scenario: Scenario, session_id: str) -> str:
    s = scenario.sessions[session_id]
    return f"u:{s.username}" if s.authenticated else f"ip:{s.ip}"


def legit_populations(
    seed: int, humans: int, probes: int, model: HumanTimingModel
) -> list[tuple[str, Scenario]]:
    def people(
        tag: str, m: HumanTimingModel, paths: Any, label: str, block: int
    ) -> Scenario:
        return human_population(
            random.Random(f"{seed}-det-{tag}"),
            m,
            count=humans,
            start_window_s=600.0,
            duration_s=DURATION_S,
            path_model=paths,
            label=label,
            ip_block=block,
        )

    primary = people("primary", model, BROWSE, "H", 0)
    primary.merge(
        login_probes(
            random.Random(f"{seed}-det-probes"), count=probes, duration_s=DURATION_S
        )
    )
    out = [
        ("primary", primary),
        ("hard", people("hard", HARD_TIMING, EXPLORER, "HX", 4)),
    ]
    if model.source != HumanTimingModel().source:
        out.append(
            ("synthetic", people("synthetic", HumanTimingModel(), BROWSE, "HS", 6))
        )
    return out


async def capture(
    h: Harness, seeds: tuple[int, ...], humans: int, probes: int
) -> Dataset:
    model = timing_model()
    rows: list[tuple[str, dict[str, float]]] = []
    sessions: list[SessionInfo] = []
    for seed in seeds:
        runs: list[tuple[str, str, Scenario]] = [
            (f"legit:{name}", name, sc)
            for name, sc in legit_populations(seed, humans, probes, model)
        ]
        for name, factory in ADVERSARIES.items():
            runs.append(
                (name, name, factory(random.Random(f"{seed}-det-{name}"), model))
            )

        for group, name, sc in runs:
            by_subject: dict[str, str] = {}
            for sid, s in sc.sessions.items():
                key = f"{seed}/{name}/{sid}"
                suffix = "/P" if s.role is Role.PROBE else ""
                legit = group.startswith("legit")
                sessions.append(SessionInfo(key, group + suffix if legit else group))
                by_subject[subject_of(sc, sid)] = key
            seen: list[tuple[str, dict[str, float]]] = []

            def observe(rec: dict[str, Any], out: list[Any] = seen) -> None:
                out.append((rec["subject"], rec["components"]))

            app.state.score_observer = observe
            started = time.perf_counter()
            res = await run_scenario(h, sc, jitter_ms=JITTER_MS, seed=seed)
            app.state.score_observer = None
            rows.extend((by_subject[s], c) for s, c in seen if s in by_subject)
            print(
                f"capture seed {seed} {name}: {len(res.records)} requests, "
                f"{len(sc.sessions)} sessions, {time.perf_counter() - started:.1f}s"
            )
    return Dataset.build(rows, sessions)


def group_table(
    ds: Dataset, weights: dict[str, float], threshold: float
) -> dict[str, dict[str, Any]]:
    scores = session_scores(ds, weight_vector(weights))
    table: dict[str, dict[str, Any]] = {}
    for g in ds.groups():
        m = ds.group_mask(g)
        table[g] = {
            "sessions": int(m.sum()),
            "flagged_rate": round(rate_at(scores[m], threshold), 4),
        }
    return table


def roc_table(ds: Dataset, weights: dict[str, float]) -> dict[str, Any]:
    scores = session_scores(ds, weight_vector(weights))
    legit = scores[ds.mask(PRIMARY)]
    out: dict[str, Any] = {}
    for name in ADVERSARIES:
        fpr, tpr, auc = roc(legit, scores[ds.group_mask(name)])
        out[name] = {"auc": round(auc, 4), "fpr": fpr.tolist(), "tpr": tpr.tolist()}
    return out


def attacker_yield(res_records: list[Any]) -> float | None:
    paths: dict[str, list[str]] = {}
    for r in res_records:
        if r.role is Role.ATTACKER:
            paths.setdefault(r.session_id, [])
            if r.outcome == Outcome.OK:
                paths[r.session_id].append(r.path)
    if not paths:
        return None
    return round(
        sum(distinct_existing_items(p) for p in paths.values()) / len(paths), 1
    )


async def enforce_runs(h: Harness, rules: RuleSet, seed: int) -> list[dict[str, Any]]:
    s = get_settings()
    out: list[dict[str, Any]] = []
    for engine in ("v1", "v2"):
        s.abuse_engine = engine
        s.legacy_login_check = engine == "v1"
        if engine == "v2":
            store = app.state.rule_store
            install_snapshot(
                app.state, await store.activate(await store.publish(rules, "eval"))
            )
        for name in ["H0", *ADVERSARIES]:
            sc = build_scenario(name, seed, humans=40, probes=10)
            res = await run_scenario(h, sc, jitter_ms=JITTER_MS, seed=seed)
            summary = summarize(res)
            summary["engine"] = engine
            summary["attacker_yield"] = attacker_yield(res.records)
            out.append(summary)
            a = summary["roles"].get("attacker", {})
            print(
                f"enforce {engine} {name}: blocked {a.get('sessions_blocked', '-')}/"
                f"{a.get('sessions', '-')}, yield {summary['attacker_yield']}, human FP "
                f"{summary['roles']['human']['sessions_with_any_action']}"
            )
    install_snapshot(app.state, Snapshot(0, default_rules(s)))
    await h.redis.delete(ACTIVE_KEY)
    return out


def plot_roc(path: Path, tuned: dict[str, Any], timing: dict[str, Any]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ink, muted, grid = "#191919", "#666666", "#e6e6e6"
    blue, orange = "#257de0", "#f47230"  # categorical slots 1 and 2
    names = list(ADVERSARIES)
    fig, axes = plt.subplots(2, 4, figsize=(13, 6.4), sharex=True, sharey=True)
    for ax, name in zip(axes.flat, names, strict=False):
        for data, color, label in (
            (tuned, blue, "tuned score"),
            (timing, orange, "timing only"),
        ):
            d = data[name]
            fpr = np.clip(np.array(d["fpr"]), 1e-3, 1.0)
            ax.step(fpr, d["tpr"], where="post", color=color, linewidth=2, label=label)
        ax.axvline(FPR, color=muted, linewidth=1, linestyle=(0, (3, 3)))
        ax.set_title(
            f"{name}  ·  AUC {tuned[name]['auc']:.2f} vs {timing[name]['auc']:.2f}",
            fontsize=10,
            color=ink,
            loc="left",
        )
        ax.set_xscale("log")
        ax.set_xlim(1e-3, 1)
        ax.set_ylim(0, 1.02)
        ax.grid(True, color=grid, linewidth=0.8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(muted)
        ax.tick_params(colors=muted, labelsize=8)
    legend_ax = axes.flat[-1]
    legend_ax.axis("off")
    handles, labels = axes.flat[0].get_legend_handles_labels()
    legend_ax.legend(handles, labels, loc="center left", frameon=False, fontsize=10)
    legend_ax.text(
        0.0,
        0.2,
        "Held-out seeds. x: share of legitimate\nsessions flagged (log). y: share of\n"
        "attacker sessions flagged. Dashed: 1% FPR.",
        fontsize=8.5,
        color=muted,
        transform=legend_ax.transAxes,
    )
    for ax in axes[1]:
        ax.set_xlabel("false-positive rate", fontsize=9, color=muted)
    for ax in axes[:, 0]:
        ax.set_ylabel("recall", fontsize=9, color=muted)
    fig.suptitle(
        "v2 abuse score vs timing alone, per adversary", x=0.01, ha="left", color=ink
    )
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def pct(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{100 * x:.1f}%"


def render_markdown(data: dict[str, Any]) -> str:
    m, fit = data["meta"], data["fit"]
    test, tune = data["held_out"]["groups"], data["tuning"]["groups"]
    timing = data["timing_only"]
    lines = [
        f"# {m['title']}",
        "",
        f"Generated {m['generated_at']} at commit `{m['git_commit']}`"
        f"{' (dirty)' if m['git_dirty'] else ''} on {m['platform']}, Redis "
        f"{m['redis_version']}. Human timing source: {m['human_timing_source']}. "
        f"Jitter model: {m['jitter_ms']:g} ms. Tuning seeds {m['tuning_seeds']}, "
        f"held-out seeds {m['held_out_seeds']}; {m['humans']} humans and "
        f"{m['probes']} login probes per population per seed.",
        "",
        "## Tuned rule (from tuning seeds only)",
        "",
        "| Signal | " + " | ".join(SIGNALS) + " |",
        "|---|" + "---|" * len(SIGNALS),
        "| Weight | " + " | ".join(f"{fit['weights'][s]:g}" for s in SIGNALS) + " |",
        "",
        f"block_at = {fit['block_at']:.4f} (1% FPR on the primary population), "
        f"throttle_at = {fit['throttle_at']:.4f} (3%). Objective: mean recall on "
        f"{', '.join(OBJECTIVE)} = {fit['objective']:.3f} after "
        f"{fit['evaluations']} weight evaluations.",
        "",
        "## Recall and false positives at block_at",
        "",
        "Session flagged = any of its requests reached block_at. Held-out is the "
        "result; tuning is shown to expose overfitting.",
        "",
        "| Group | Sessions (held-out) | Held-out | Tuning | AUC (held-out) | Timing only, held-out |",
        "|---|---|---|---|---|---|",
    ]
    for g in sorted(test, key=lambda k: (k.startswith("legit"), k)):
        auc = data["held_out"]["roc"].get(g, {}).get("auc")
        lines.append(
            f"| {g} | {test[g]['sessions']} | {pct(test[g]['flagged_rate'])} | "
            f"{pct(tune.get(g, {}).get('flagged_rate'))} | "
            f"{'' if auc is None else f'{auc:.3f}'} | "
            f"{pct(timing['groups'].get(g, {}).get('flagged_rate'))} |"
        )
    lines += [
        "",
        "Rows starting `legit:` are false-positive rates; the rest are recall. "
        "`/P` = login probes. Timing only uses weight 1 on timing and its own 1% "
        f"threshold from the tuning seeds ({timing['threshold']:.4f}).",
        "",
        "![ROC per adversary](detection_roc.png)",
        "",
        f"## Enforced: v1 vs v2 on seed {m['enforce_seed']}",
        "",
        "Stage 0 scenarios (attack + 40 humans + 10 probes). v1 as shipped; v2 = "
        "the tuned rule in enforce mode with the legacy login check off. Yield = "
        "distinct real items an attacker session fetched successfully.",
        "",
        "| Scenario | Engine | Blocked | Any action | Guesses reaching password check | Yield | Human FP | Probe logins OK |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in data["enforce"]:
        a = s["roles"].get("attacker")
        h = s["roles"]["human"]
        p = s["roles"].get("probe", {})
        guesses = (
            f"{a['password_checks_reached']}/{a['requests']}"
            if a and "password_checks_reached" in a
            else "n/a"
        )
        lines.append(
            f"| {s['scenario']} | {s['engine']} | "
            f"{f'{a["sessions_blocked"]}/{a["sessions"]}' if a else 'n/a'} | "
            f"{f'{a["sessions_with_any_action"]}/{a["sessions"]}' if a else 'n/a'} | "
            f"{guesses} | {s['attacker_yield'] if s['attacker_yield'] is not None else 'n/a'} | "
            f"{pct(h['session_any_action_rate'])} | {pct(p.get('login_success_rate'))} |"
        )
    lines += ["", data["notes"].rstrip(), ""]
    return "\n".join(lines)


NOTES = """## Why timing alone fails

Timing regularity separates a bot only when the bot is regular. A1's exact
1 s interval has a coefficient of variation near 0, and stays near 0 under
5 ms of network jitter, which is why a scale-free measure (cv) catches it
where v1's absolute threshold (stdev below 0.5 ms) failed at 1 ms of jitter.
But an attacker only has to draw its gaps from a random distribution:
Poisson gaps (A2) have cv = 1, inside the human range, and replayed human
gaps (A3) are by definition indistinguishable. What an attacker cannot hide
by pacing is what it is there to do. A scraper must request many distinct
items, and a sweep hits every missing id; a stuffer must try many usernames
with leaked passwords. Those goal signals carry A2 and A3 here; timing only
adds weight against the cheapest bots. An attacker that gives up its goal
to look human (A3m) is not caught, and fetches less than half as much.

## Reading this

- **A3m is undetectable by construction**: it browses and paces itself
  exactly like the primary population. Its recall should sit near the FPR.
  What it costs the attacker is the yield column.
- **A5 on generic routes** repeats one cheap read. No signal here targets
  repetition, because people re-open popular items; Stage 3's loop breaker
  on the MCP lane is the control for agent loops.
- The score's signal transforms were set before tuning, but from the same
  assumptions the synthetic traffic was generated from (DESIGN.md §7). The
  hard population and the held-out seeds are the check on that, not a cure.
- The synthetic human model mistypes item ids 1% of the time, so humans see
  few 404s. Real people may hit more; the errors weight is the one to doubt.
"""


async def main(args: argparse.Namespace) -> None:
    s = get_settings()
    saved = (s.abuse_engine, s.legacy_login_check)
    s.abuse_engine, s.legacy_login_check = "v2", False
    model = timing_model()
    try:
        async with harness([f"probe_{i}" for i in range(max(args.probes, 10))]) as h:
            redis_version = (await h.redis.info("server")).get("redis_version", "?")
            tune = await capture(h, TUNE_SEEDS, args.humans, args.probes)
            test = await capture(h, TEST_SEEDS, args.humans, args.probes)

            fit = coordinate_ascent(
                tune, legit_prefix=PRIMARY, targets=OBJECTIVE, fpr=FPR
            )
            tune_scores = session_scores(tune, weight_vector(fit.weights))
            throttle_at = min(
                threshold_at_fpr(tune_scores[tune.mask(PRIMARY)], THROTTLE_FPR),
                fit.threshold,
            )
            timing_w = {"timing": 1.0}
            timing_scores = session_scores(tune, weight_vector(timing_w))
            timing_t = threshold_at_fpr(timing_scores[tune.mask(PRIMARY)], FPR)

            rules = RuleSet(
                description=f"Stage 4 tuned on seeds {TUNE_SEEDS}",
                abuse_score=AbuseScoreRule(
                    mode=Mode.ENFORCE,
                    weights=fit.weights,
                    throttle_at=throttle_at,
                    block_at=fit.threshold,
                ),
            )
            enforce = await enforce_runs(h, rules, ENFORCE_SEED)
    finally:
        s.abuse_engine, s.legacy_login_check = saved

    tuned_roc = roc_table(test, fit.weights)
    timing_roc = roc_table(test, timing_w)
    data = {
        "meta": {
            **run_meta(
                "AGAD v2 detection: multi-signal score vs adversaries", redis_version
            ),
            "tuning_seeds": list(TUNE_SEEDS),
            "held_out_seeds": list(TEST_SEEDS),
            "enforce_seed": ENFORCE_SEED,
            "humans": args.humans,
            "probes": args.probes,
            "jitter_ms": JITTER_MS,
            "human_timing_source": model.source,
            "recorded_sessions": len(load_recorded_sessions()),
        },
        "fit": {
            "weights": fit.weights,
            "block_at": fit.threshold,
            "throttle_at": throttle_at,
            "objective": fit.objective,
            "objective_targets": list(OBJECTIVE),
            "evaluations": fit.evaluations,
        },
        "rules": rules.model_dump(mode="json"),
        "tuning": {"groups": group_table(tune, fit.weights, fit.threshold)},
        "held_out": {
            "groups": group_table(test, fit.weights, fit.threshold),
            "roc": tuned_roc,
        },
        "timing_only": {
            "threshold": timing_t,
            "groups": group_table(test, timing_w, timing_t),
            "roc": timing_roc,
        },
        "enforce": enforce,
        "notes": NOTES,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "detection.json").write_text(json.dumps(data, indent=2) + "\n")
    (RESULTS_DIR / "detection.md").write_text(render_markdown(data))
    plot_roc(RESULTS_DIR / "detection_roc.png", tuned_roc, timing_roc)
    print("wrote eval/results/detection.{json,md} and detection_roc.png")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--humans", type=int, default=250, help="per population per seed")
    p.add_argument("--probes", type=int, default=100, help="per seed")
    p.add_argument(
        "--render",
        action="store_true",
        help="rewrite detection.md and the plot from detection.json, no run",
    )
    return p.parse_args()


def render_only() -> None:
    data = json.loads((RESULTS_DIR / "detection.json").read_text())
    data["notes"] = NOTES
    (RESULTS_DIR / "detection.json").write_text(json.dumps(data, indent=2) + "\n")
    (RESULTS_DIR / "detection.md").write_text(render_markdown(data))
    plot_roc(
        RESULTS_DIR / "detection_roc.png",
        data["held_out"]["roc"],
        data["timing_only"]["roc"],
    )


if __name__ == "__main__":
    cli = parse_args()
    if cli.render:
        render_only()
    else:
        asyncio.run(main(cli))
