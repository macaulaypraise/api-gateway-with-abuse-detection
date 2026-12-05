# Stage 2: overshoot with and without the stream cut

Generated 2026-12-05T18:48:20+00:00 from commit `e08cc85` on Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.35, Redis 7.4.8.

Budget 200,000 tokens. Clients send no `max_tokens`, so each lease covers the 256-token default output allowance; actual output is 50–1,000 tokens (mock), sent 8 tokens per chunk. Callers repeat until the budget refuses them. Through the full gateway.

| Stream cut | Concurrency | Overshoot median | Overshoot max | Max % of limit | Leaked reserved | Calls (median) |
|---|---|---|---|---|---|---|
| on | 10 | 0 | 13 | 0.01% | 0 | 814 |
| on | 50 | 0 | 0 | 0.0% | 0 | 814 |
| on | 200 | 389 | 492 | 0.25% | 0 | 811 |
| off | 10 | 2,986 | 3,042 | 1.52% | 0 | 374 |
| off | 50 | 16,529 | 19,207 | 9.6% | 0 | 403 |
| off | 200 | 61,897 | 64,708 | 32.35% | 0 | 483 |

With the cut on, a stream stops before a chunk would pass its lease's output allowance; the refused chunk is still counted because the provider generated it, so overshoot is at most one chunk (8 tokens here) per call in flight, plus any prompt-estimate error. With the cut off, nothing stops output beyond the estimate.
