# AGAD v1 baseline against adversary models

Generated 2026-12-05T21:21:48+00:00 from commit `51ad384` (dirty). Seed 42. Human timing: synthetic-defaults.

In-process run: every v1 middleware, real Redis and Postgres, simulated time. *Jitter* adds |N(0, σ)| ms of arrival delay per request to model network noise. See `eval/README.md` for method and limits.

- Attacker columns count sessions (for A4 and C0, one session = one source IP). **Blocked** = got a soft block, login stuffing block or Bloom block. **Throttled only** = only ever delayed (v1 adds 2 s and still serves the request). **Any action** also counts the volume rate limiter.
- **Human FP** = human sessions that received any action, rate limiting included.
- **Probe logins OK** = correct-password logins that succeeded during the scenario (collateral damage). About 5% of probe attempts are typos; they are excluded.

## Jitter σ = 0 ms

| Scenario | Attack | Blocked | Throttled only | Any action | Median reqs to first action | Guesses reaching password check | Human FP | Probe logins OK |
|---|---|---|---|---|---|---|---|---|
| H0 | humans and login probes only (false-positive baseline) | n/a | n/a | n/a | n/a | n/a | 0.0% | 100.0% |
| C0 | control: fast stuffing from 5 IPs | 5/5 | 0/5 | 5/5 | 8 | 50/2964 | 0.0% | 90.3% |
| A1 | fixed-interval scraper, 1s gap | 20/20 | 0/20 | 20/20 | 3 | n/a | 0.0% | 100.0% |
| A2 | Poisson-jitter scraper, mean 1s | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3 | human timing (synthetic-defaults), scraper paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3m | full mimic: human timing and human paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A4 | distributed stuffing: 1000 attempts, 100 IPs, 1000 usernames | 0/100 | 100/100 | 100/100 | 8 | 988/988 | 0.0% | 100.0% |
| A5 | runaway agent loop, identical call repeated | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |

## Jitter σ = 1 ms

| Scenario | Attack | Blocked | Throttled only | Any action | Median reqs to first action | Guesses reaching password check | Human FP | Probe logins OK |
|---|---|---|---|---|---|---|---|---|
| H0 | humans and login probes only (false-positive baseline) | n/a | n/a | n/a | n/a | n/a | 0.0% | 100.0% |
| C0 | control: fast stuffing from 5 IPs | 5/5 | 0/5 | 5/5 | 8 | 50/2964 | 0.0% | 91.0% |
| A1 | fixed-interval scraper, 1s gap | 10/20 | 3/20 | 13/20 | 3 | n/a | 0.0% | 100.0% |
| A2 | Poisson-jitter scraper, mean 1s | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3 | human timing (synthetic-defaults), scraper paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3m | full mimic: human timing and human paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A4 | distributed stuffing: 1000 attempts, 100 IPs, 1000 usernames | 0/100 | 100/100 | 100/100 | 8 | 988/988 | 0.0% | 100.0% |
| A5 | runaway agent loop, identical call repeated | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |

## Jitter σ = 5 ms

| Scenario | Attack | Blocked | Throttled only | Any action | Median reqs to first action | Guesses reaching password check | Human FP | Probe logins OK |
|---|---|---|---|---|---|---|---|---|
| H0 | humans and login probes only (false-positive baseline) | n/a | n/a | n/a | n/a | n/a | 0.0% | 100.0% |
| C0 | control: fast stuffing from 5 IPs | 5/5 | 0/5 | 5/5 | 8 | 50/2964 | 0.0% | 91.0% |
| A1 | fixed-interval scraper, 1s gap | 3/20 | 0/20 | 3/20 | 3 | n/a | 0.0% | 100.0% |
| A2 | Poisson-jitter scraper, mean 1s | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3 | human timing (synthetic-defaults), scraper paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A3m | full mimic: human timing and human paths | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |
| A4 | distributed stuffing: 1000 attempts, 100 IPs, 1000 usernames | 0/100 | 100/100 | 100/100 | 8 | 988/988 | 0.0% | 100.0% |
| A5 | runaway agent loop, identical call repeated | 0/20 | 0/20 | 0/20 | – | n/a | 0.0% | 100.0% |

## Limiter under a concurrent burst (service level)

Limit 100, 300 concurrent calls from one client, 5 trials.

- Frozen clock (worst case): admitted [300, 300, 300, 300, 300]
- Real clock: admitted [300, 300, 300, 300, 300]
- Real clock, HTTP through full stack: admitted [300, 300, 300, 300, 300]

Frozen clock is the worst case (all requests in one millisecond). Real-clock numbers depend on machine speed and scheduling: local Redis, one process, in-process ASGI transport.
