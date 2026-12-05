# Stage 3: agent loop (A5) against the MCP lane

Generated 2026-12-05T19:09:51+00:00 from commit `f3790b9` (dirty) on Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39, Redis 7.0.15.

Simulated 20 minutes through the full gateway to the mock MCP server. Runaway: 20 agents repeating one identical `generate_report` call every 0.5–3 s. Normal: 20 agents with varied tools and skewed (Zipf) argument pools at the same pace. Pollers: 5 legitimate agents fetching the same status page every ~5 s. Loop window 60 s; per-tool quotas at defaults. 5 ms arrival jitter.

| Loop thresholds | Seed | Population | Agents tripped | Calls attempted | Reached upstream | Stopped | Median calls before first stop |
|---|---|---|---|---|---|---|---|
| global 3 | 42 | runaway | 20/20 | 8,000 | 718 | 91.03% | 4 |
| global 3 | 42 | normal | 20/20 | 8,000 | 6,880 | 14.0% | 19 |
| global 3 | 42 | poller | 5/5 | 600 | 150 | 75.0% | 4 |
| global 5 | 42 | runaway | 20/20 | 8,000 | 1,196 | 85.05% | 6 |
| global 5 | 42 | normal | 20/20 | 8,000 | 7,595 | 5.06% | 33 |
| global 5 | 42 | poller | 5/5 | 600 | 250 | 58.33% | 6 |
| global 10 | 42 | runaway | 20/20 | 8,000 | 2,387 | 70.16% | 11 |
| global 10 | 42 | normal | 6/20 | 8,000 | 7,989 | 0.14% | 196.5 |
| global 10 | 42 | poller | 5/5 | 600 | 485 | 19.17% | 11 |
| per-tool | 42 | runaway | 20/20 | 8,000 | 718 | 91.03% | 4 |
| per-tool | 42 | normal | 4/20 | 8,000 | 7,996 | 0.05% | 199 |
| per-tool | 42 | poller | 0/5 | 600 | 600 | 0.0% | – |
| per-tool | 1042 | runaway | 20/20 | 8,000 | 722 | 90.97% | 4 |
| per-tool | 1042 | normal | 2/20 | 8,000 | 7,998 | 0.03% | 308.5 |
| per-tool | 1042 | poller | 0/5 | 600 | 600 | 0.0% | – |

Per-tool = {"generate_report": 3, "search_docs": 20, "fetch_page": 20}, default 10 for other tools. A runaway agent is stopped after `threshold` identical calls and then gets `threshold` more per window, so its upstream calls drop to about threshold ÷ attempts per minute. Pollers are legitimate repeat callers that a (subject, tool, arguments) counter cannot tell apart from a loop: any threshold below their rate stops them too. Exempting known idempotent status tools, or giving them their own threshold, is the fix; it is a policy decision, not something the counter can learn.
