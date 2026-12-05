# Stage 2: overshoot with and without the stream cut

Generated 2026-12-05T16:44:02+00:00 from commit `d5f20af` on Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39, Redis 7.0.15.

Budget 200,000 tokens. Clients send no `max_tokens`, so each lease covers the 256-token default output allowance; actual output is 50–1,000 tokens (mock), sent 8 tokens per chunk. Callers repeat until the budget refuses them. Through the full gateway.

| Stream cut | Concurrency | Overshoot median | Overshoot max | Max % of limit | Leaked reserved | Calls (median) |
|---|---|---|---|---|---|---|
| on | 10 | 0 | 13 | 0.01% | 0 | 814 |
| on | 50 | 0 | 0 | 0.0% | 0 | 814 |
| on | 200 | 389 | 436 | 0.22% | 0 | 811 |
| off | 10 | 2,986 | 3,042 | 1.52% | 0 | 374 |
| off | 50 | 16,886 | 19,207 | 9.6% | 0 | 404 |
| off | 200 | 61,545 | 65,442 | 32.72% | 0 | 483 |

With the cut on, a stream stops before a chunk would pass its lease's output allowance; the refused chunk is still counted because the provider generated it, so overshoot is at most one chunk (8 tokens here) per call in flight, plus any prompt-estimate error. With the cut off, nothing stops output beyond the estimate.
