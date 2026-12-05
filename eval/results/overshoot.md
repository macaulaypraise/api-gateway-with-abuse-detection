# Budget overshoot under concurrency

Generated 2026-12-05T14:38:27+00:00 from commit `8ed5ec5` (dirty) on Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39, Redis 7.0.15. Seed 42.

Budget limit 200,000 tokens. Estimates 200–2,000 tokens per call; actual = estimate × U(low, high) per error model (accurate 1–1, under 1–2, mixed 0.5–2). Each call runs 5–25 ms. 5 trials per cell; overshoot = used − limit after all callers stop.

| Strategy | Error model | Concurrency | Overshoot median | Overshoot max | Max % of limit | Leaked reserved | Leaked leases | Calls (median) |
|---|---|---|---|---|---|---|---|---|
| leased | accurate | 10 | 0 | 0 | 0.0% | 0 | 0 | 185 |
| leased | accurate | 50 | 0 | 0 | 0.0% | 0 | 0 | 180 |
| leased | accurate | 200 | 0 | 0 | 0.0% | 0 | 0 | 184 |
| leased | mixed | 10 | 1,880 | 2,946 | 1.47% | 0 | 0 | 147 |
| leased | mixed | 50 | 15,258 | 16,029 | 8.01% | 0 | 0 | 152 |
| leased | mixed | 200 | 43,229 | 55,533 | 27.77% | 0 | 0 | 186 |
| leased | under | 10 | 5,426 | 6,833 | 3.42% | 0 | 0 | 124 |
| leased | under | 50 | 23,093 | 28,596 | 14.3% | 0 | 0 | 136 |
| leased | under | 200 | 100,757 | 110,564 | 55.28% | 0 | 0 | 189 |
| post_hoc | accurate | 10 | 9,048 | 10,952 | 5.48% | n/a | n/a | 192 |
| post_hoc | accurate | 50 | 53,084 | 63,140 | 31.57% | n/a | n/a | 229 |
| post_hoc | accurate | 200 | 182,246 | 200,019 | 100.01% | n/a | n/a | 354 |
| post_hoc | mixed | 10 | 11,220 | 15,339 | 7.67% | n/a | n/a | 154 |
| post_hoc | mixed | 50 | 64,031 | 70,753 | 35.38% | n/a | n/a | 189 |
| post_hoc | mixed | 200 | 225,454 | 259,421 | 129.71% | n/a | n/a | 326 |
| post_hoc | under | 10 | 15,996 | 18,082 | 9.04% | n/a | n/a | 131 |
| post_hoc | under | 50 | 86,030 | 91,565 | 45.78% | n/a | n/a | 171 |
| post_hoc | under | 200 | 305,017 | 312,757 | 156.38% | n/a | n/a | 305 |

Leased overshoot can only come from estimates that were too low, so it is bounded by how wrong the estimates of the calls in flight at the end were. Post-hoc overshoot grows with concurrency because every caller in flight passed the same `used < limit` check.
