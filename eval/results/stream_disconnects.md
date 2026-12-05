# Stage 2: forced client disconnects

Generated 2026-12-05T18:41:07+00:00 from commit `e08cc85` on Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.35, Redis 7.4.8.

1,000 requests from 20 users, 50 in flight, through the full gateway to the mock LLM. Disconnect points: before_first_byte 143, during_stall 142, mid_stream 715. Ledger time: Redis TIME.

| Check | Result |
|---|---|
| Leaked reservation (sum of `reserved` over all budgets) | **0** |
| Live leases left | **0** |
| Leases reclaimed by TTL during the run | 0 |
| Settlements recorded | 1,000 of 1,000 requests |
| Disconnects delivered to the gateway | 870 |

Settlements by outcome:

| Outcome | Count |
|---|---|
| client_disconnect/estimated=false | 9 |
| client_disconnect/estimated=true | 818 |
| completed/estimated=false | 27 |
| completed/estimated=true | 11 |
| cut/estimated=true | 135 |

A client that leaves after the last chunk counts as `completed`; one that leaves earlier counts as `client_disconnect`. Every disconnect settles from the gateway's own count (`estimated=true`) unless the provider's usage chunk had already arrived.
