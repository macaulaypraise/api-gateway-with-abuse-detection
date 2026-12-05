# AGAD v2 detection: multi-signal score vs adversaries

Generated 2026-12-05T22:01:28+00:00 at commit `a80476a` on Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39, Redis 7.0.15. Human timing source: synthetic-defaults. Jitter model: 5 ms. Tuning seeds [1, 2], held-out seeds [101, 102]; 250 humans and 100 login probes per population per seed.

## Tuned rule (from tuning seeds only)

| Signal | timing | rate | novelty | errors | fail_spread | breached |
|---|---|---|---|---|---|---|
| Weight | 0.25 | 1 | 1 | 1 | 1 | 1 |

block_at = 0.5118 (1% FPR on the primary population), throttle_at = 0.3548 (3%). Objective: mean recall on A1, A2, A3, A4, C0 = 1.000 after 74 weight evaluations.

## Recall and false positives at block_at

Session flagged = any of its requests reached block_at. Held-out is the result; tuning is shown to expose overfitting.

| Group | Sessions (held-out) | Held-out | Tuning | AUC (held-out) | Timing only, held-out |
|---|---|---|---|---|---|
| A1 | 40 | 100.0% | 100.0% | 1.000 | 100.0% |
| A2 | 40 | 100.0% | 100.0% | 1.000 | 5.0% |
| A3 | 40 | 100.0% | 100.0% | 0.993 | 0.0% |
| A3m | 40 | 0.0% | 5.0% | 0.614 | 2.5% |
| A4 | 200 | 100.0% | 100.0% | 1.000 | 100.0% |
| A5 | 40 | 12.5% | 7.5% | 0.962 | 100.0% |
| C0 | 10 | 100.0% | 100.0% | 1.000 | 90.0% |
| legit:hard | 500 | 12.4% | 11.4% |  | 49.2% |
| legit:primary | 500 | 1.6% | 1.4% |  | 0.4% |
| legit:primary/P | 200 | 0.0% | 0.0% |  | 2.5% |

Rows starting `legit:` are false-positive rates; the rest are recall. `/P` = login probes. Timing only uses weight 1 on timing and its own 1% threshold from the tuning seeds (0.1280).

![ROC per adversary](detection_roc.png)

## Enforced: v1 vs v2 on seed 101

Stage 0 scenarios (attack + 40 humans + 10 probes). v1 as shipped; v2 = the tuned rule in enforce mode with the legacy login check off. Yield = distinct real items an attacker session fetched successfully.

| Scenario | Engine | Blocked | Any action | Guesses reaching password check | Yield | Human FP | Probe logins OK |
|---|---|---|---|---|---|---|---|
| H0 | v1 | n/a | n/a | n/a | n/a | 0.0% | 100.0% |
| C0 | v1 | 5/5 | 5/5 | 50/2914 | 0.0 | 0.0% | 92.5% |
| A1 | v1 | 0/20 | 0/20 | n/a | 238.1 | 0.0% | 100.0% |
| A2 | v1 | 0/20 | 0/20 | n/a | 237.3 | 0.0% | 100.0% |
| A3 | v1 | 0/20 | 0/20 | n/a | 220.9 | 0.0% | 100.0% |
| A3m | v1 | 0/20 | 0/20 | n/a | 103.9 | 0.0% | 100.0% |
| A4 | v1 | 0/100 | 100/100 | 1000/1000 | 0.0 | 0.0% | 100.0% |
| A5 | v1 | 0/20 | 0/20 | n/a | 1.0 | 0.0% | 100.0% |
| H0 | v2 | n/a | n/a | n/a | n/a | 7.5% | 100.0% |
| C0 | v2 | 5/5 | 5/5 | 10/2914 | 0.0 | 7.5% | 92.5% |
| A1 | v2 | 20/20 | 20/20 | n/a | 6.8 | 7.5% | 100.0% |
| A2 | v2 | 20/20 | 20/20 | n/a | 9.4 | 7.5% | 100.0% |
| A3 | v2 | 20/20 | 20/20 | n/a | 38.8 | 7.5% | 100.0% |
| A3m | v2 | 0/20 | 0/20 | n/a | 103.9 | 7.5% | 100.0% |
| A4 | v2 | 100/100 | 100/100 | 400/1000 | 0.0 | 7.5% | 100.0% |
| A5 | v2 | 1/20 | 14/20 | n/a | 1.0 | 7.5% | 100.0% |

## Why timing alone fails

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
