# Evaluation harness

Measures how the gateway treats known traffic: six adversary models (A1–A5
and the full mimic A3m), one control attack, a human population and
legitimate login probes. Stage 0 runs it against v1 to set the baseline; later
stages rerun it against v2.

```bash
make dev            # or your own local Redis + Postgres; never Upstash
make eval-baseline  # writes eval/results/v1_baseline.{json,md}
```

Options: `poetry run python -m eval.run_baseline --help` (seed, jitter levels,
population sizes, scenario subset, output name).

## Method

- **In-process.** Requests go through the real ASGI app (every middleware),
  real Redis and real Postgres, via httpx's `ASGITransport`. No network.
- **Simulated time.** All sessions of a scenario share one timeline. Before
  each request the driver moves the app's `FakeClock` to the request's time.
  A 30-minute campaign runs in seconds, and the same seed gives the same
  result.
- **Redis TTLs are compressed to match.** Redis expires keys on its own wall
  clock, so the driver shifts every TTL by simulated minus real elapsed time
  once per simulated second (`redis_time.py`). Without this, v1's 300 s
  failure window would never expire and v1 would look stronger on slow
  attacks than it is. Each result records the worst lag (`max_ttl_lag_s`);
  it should stay at 0.
- **One request at a time.** Detection is about the order and timing of
  requests, not concurrency. Concurrency is measured separately (limiter
  burst).
- **Jitter model.** With σ = 0 the gateway sees scheduled times exactly. Real
  networks add delay, so each run is repeated with |N(0, σ)| ms added per
  request. That shows how sensitive a timing detector is to noise; it is a
  model, not a measurement of any particular network.
- **Every scenario includes the same humans and probes.** 40 authenticated
  human sessions and 10 users logging in correctly about once a minute, so
  false positives and collateral damage are measured under attack, not only
  in isolation (H0).

## Adversaries

| Id | Model | Target |
|---|---|---|
| C0 | control: 5 IPs, 5 logins/s each, random usernames, leaked passwords | `/auth/login` |
| A1 | 20 scrapers, exact 1.0 s interval, sweeping item ids | `/gateway/items/{id}` |
| A2 | 20 scrapers, Poisson gaps, mean 1.0 s, sweeping item ids | `/gateway/items/{id}` |
| A3 | 20 scrapers with human timing, sweeping item ids | `/gateway/items/{id}` |
| A3m | 20 full mimics: human timing and human browsing | `/gateway/items…` |
| A4 | 1,000 logins from 100 IPs, 1,000 usernames, over 30 min, leaked passwords | `/auth/login` |
| A5 | 20 agents repeating one identical call, 0.5–3 s apart | `/gateway/items/42` |

Scrapers and agents stay under v1's request limit (100 per 60 s) on purpose,
so the results measure behavioural detection, not volume limiting. A5 has no
MCP target yet; Stage 3 reruns it against the mock MCP server.

## Traffic content (Stage 4)

Fixed in one commit before any detector was written or tuned, so the
detection results cannot have been fitted to the traffic.

- **Catalogue.** `/gateway/items/{id}` serves a demo catalogue of 50,000 ids,
  12% of which are missing (404), chosen by a fixed hash. `/gateway/items`
  lists pages of 20.
- **Humans browse** (`eval/paths.py`): a quarter of requests are listings,
  item views follow a Zipf distribution over 2,000 popular items (so people
  re-open the same items), 1% are typo'd ids. A harder "explorer" variant
  (more exploration, flatter Zipf) is used for the false-positive range.
- **Scrapers sweep** ids sequentially from a random start, with a listing
  every tenth request. A3 keeps scraper paths with human timing, because
  extracting the catalogue is the point of scraping.
- **A3m** browses exactly like a person. No behavioural detector can separate
  it, by construction; its row is there to show what full mimicry costs the
  attacker. **Yield** (distinct existing items fetched per session, seed 5):
  A1 239, A2 237, A3 217, A3m 103 out of roughly 270–300 requests.
- **Passwords** (`eval/breach.py`): stuffers send passwords from a leaked
  list. Probes mistype about 5% of attempts, and a typo is itself a leaked
  password 41% of the time. 41% is Cloudflare's reported share of human
  login attempts that use previously leaked credentials; applying it to typos
  is a modelling assumption, and it makes the breached-password signal look
  weaker, not stronger. Leakage is marked by a prefix the mock
  breach checker recognises; no real breach data is used.

The v1 baseline was rerun on this traffic. Everything matched the earlier run
except A1 under jitter: 5/20 → 13/20 blocked at 1 ms and 0/20 → 3/20 at 5 ms.
v1 ignores paths, so this is the same attack with different random draws
(start times and jitter assignment shift). v1's timing check sits on its
threshold at that noise level; read its jittered A1 rows as a coin toss, not a
detection rate. Probe success is now measured on correct-password attempts
only.

## Humans

`humans.py` has a synthetic timing model: log-normal think time (median 4 s),
occasional bursts of quick follow-up requests, occasional long pauses. **These
defaults are assumptions, not fitted values.** No verified public labelled
dataset of human vs bot API traffic was found.

Record your own sessions to replace them:

```bash
make dev
make record-human user=<your username> name=s1
```

Recordings land in `eval/data/human/*.jsonl`. Once there are at least 20
gaps, every run refits the model from them and A3 replays them. The result
file names the timing source it used. If A3 replays the same distribution the
humans are drawn from, no timing-only detector can separate the two. That is
the point of A3.

## Metrics

- **Blocked**: attacker sessions that got a soft block, login stuffing block
  or Bloom block. For A4 and C0, one session = one source IP.
- **Throttled only**: sessions only ever delayed (v1 waits 2 s and still
  serves the request).
- **Any action**: blocked, throttled or rate limited.
- **Guesses reaching password check**: login attempts that were evaluated
  rather than refused. This is what a credential stuffer actually gets.
- **Human FP**: human sessions that got any action, rate limiting included.
- **Probe logins OK**: share of correct-password logins that succeeded.
  Probes mistype about 5% of the time (Stage 4); those attempts are excluded.

## Known limits

- No network, TLS or proxy effects; the jitter model stands in for them.
- The synthetic human model is a guess until recordings replace it, and even
  then it is one person's behaviour.
- Results describe the configured thresholds (in each result's `settings`),
  not every possible tuning.
- Real-clock limiter burst numbers depend on the machine.

## Stage 2 runs (`make eval-stream`)

`eval/stream_runs.py` drives the full gateway in-process, with the mock LLM
behind a streaming transport (`mocks/streaming_transport.py`; httpx's own
ASGI transport buffers whole responses, so stalls and drops could not be
tested through it). Ledger time is Redis TIME, as in production. The request
limiter and the v1 timing check are raised out of reach for these runs: they
measure the budget path only.

- **Disconnects** (`stream_disconnects.{json,md}`): 1,000 requests from 20
  users, 50 in flight; clients leave mid-stream, during an upstream stall or
  before the first byte (`eval/asgi_driver.py` delivers `http.disconnect`
  like uvicorn). Pass = no `reserved` left, no live leases, and no lease
  reclaimed by TTL during the run.
- **Overshoot with the stream cut** (`stream_overshoot.{json,md}`): clients
  send no `max_tokens`, so each lease covers the 256-token default while
  output is 50–1,000 tokens; cut on vs off at 10, 50 and 200 callers. The mock
  sends 8 tokens per chunk in this run: at one token per event, relaying
  through six `BaseHTTPMiddleware` layers made c=200 take tens of minutes
  (profiled: about two thirds of CPU in Starlette's per-chunk relay). The
  cut's granularity is therefore 8 tokens here.

Result metadata ignores `eval/results/` when deciding whether the tree is
dirty, because results are always written before they are committed.

## Stage 3 run (`make eval-mcp`)

`eval/mcp_runs.py` reuses the Stage 0 harness (simulated time, TTL
compression) with the mock MCP server upstream. Three populations share one
timeline: runaway agents (A5: one identical `generate_report` call every
0.5–3 s), normal agents (varied tools, Zipf-skewed argument pools, so popular
queries repeat), and pollers (the same status page every ~5 s, legitimately).

It runs one global loop threshold (3, 5, 10) and per-tool thresholds set by
cost class (`generate_report` 3, cheap reads 20), the latter also on a
held-out seed. The normal-agent model is synthetic, like the human model:
its repetition rate decides how many false trips a threshold causes, so treat
those numbers as sensitivity, not as a measured property of real agents.

## Stage 4 run (`make eval-detection`)

`eval/detection.py`, about 25 minutes on a laptop. Read the result in
`detection.md`; the method is in the module docstring. In short:

1. **Capture in count mode** (nothing enforced), v2 engine, legacy login
   check off, 5 ms jitter. The score observer records every scored
   request's signal components, for 250 humans per legitimate population
   and 100 login probes per seed, plus every adversary.
2. **Tune on seeds 1 and 2 only**: coordinate ascent over the six weights
   for mean recall on A1, A2, A3, A4 and C0 at 1% FPR on the primary
   population. A3m and A5 are reported but not tuned for.
3. **Report on held-out seeds 101 and 102** at the tuned threshold: recall,
   FPR per legitimate population, AUC, ROC (`detection_roc.png`), and timing
   alone for comparison.
4. **Enforce on seed 101**: v1 as shipped against the tuned v2 rule, on the
   Stage 0 scenarios, with attacker yield.

Legitimate populations: **primary** uses the timing model A3 mimics (your
recordings when present, otherwise the synthetic defaults); **hard** is
fast, regular, exploring people; **synthetic** is added when the primary is
fitted to recordings. The false-positive rate is therefore a range, not a
number. The hard population is where the score struggles.

`--render` rewrites the markdown and plot from `detection.json` without a
run. `--humans` and `--probes` scale the populations (smaller is faster and
noisier: at 1% FPR, a population of 100 has one session of slack).

The workflow `.github/workflows/eval.yml` (manual dispatch) reruns any
simulated-time eval on a clean runner and uploads the result files.
Latency and other real-clock runs stay local.
