# Budget overshoot under concurrency

Generated 2026-12-05T16:07:29+00:00 from commit `f53792a` (dirty) on Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.35, Redis 7.4.8. Seed 42.

Budget limit 200,000 tokens. Estimates 200–2,000 tokens per call; actual = estimate × U(low, high) per error model (accurate 1–1, under 1–2, mixed 0.5–2). Each call runs 5–25 ms. 5 trials per cell; overshoot = used − limit after all callers stop.

| Strategy | Error model | Concurrency | Overshoot median | Overshoot max | Max % of limit | Leaked reserved | Leaked leases | Calls (median) |
|---|---|---|---|---|---|---|---|---|
| leased | accurate | 10 | 0 | 0 | 0.0% | 0 | 0 | 184 |
| leased | accurate | 50 | 0 | 0 | 0.0% | 0 | 0 | 177 |
| leased | accurate | 200 | 0 | 0 | 0.0% | 0 | 0 | 185 |
| leased | mixed | 10 | 1,002 | 3,054 | 1.53% | 0 | 0 | 147 |
| leased | mixed | 50 | 11,296 | 15,615 | 7.81% | 0 | 0 | 148 |
| leased | mixed | 200 | 43,783 | 54,899 | 27.45% | 0 | 0 | 185 |
| leased | under | 10 | 5,426 | 6,833 | 3.42% | 0 | 0 | 124 |
| leased | under | 50 | 21,797 | 25,997 | 13.0% | 0 | 0 | 135 |
| leased | under | 200 | 99,818 | 110,266 | 55.13% | 0 | 0 | 190 |
| post_hoc | accurate | 10 | 9,554 | 13,753 | 6.88% | n/a | n/a | 192 |
| post_hoc | accurate | 50 | 41,950 | 49,754 | 24.88% | n/a | n/a | 218 |
| post_hoc | accurate | 200 | 87,054 | 125,471 | 62.74% | n/a | n/a | 258 |
| post_hoc | mixed | 10 | 11,599 | 13,318 | 6.66% | n/a | n/a | 155 |
| post_hoc | mixed | 50 | 53,597 | 57,208 | 28.6% | n/a | n/a | 180 |
| post_hoc | mixed | 200 | 119,901 | 151,925 | 75.96% | n/a | n/a | 233 |
| post_hoc | under | 10 | 18,129 | 19,411 | 9.71% | n/a | n/a | 131 |
| post_hoc | under | 50 | 63,178 | 77,786 | 38.89% | n/a | n/a | 165 |
| post_hoc | under | 200 | 192,380 | 201,714 | 100.86% | n/a | n/a | 233 |

Leased overshoot can only come from estimates that were too low, so it is bounded by how wrong the estimates of the calls in flight at the end were. Post-hoc overshoot grows with concurrency because every caller in flight passed the same `used < limit` check.
