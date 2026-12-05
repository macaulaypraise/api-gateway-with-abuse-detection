"""
Leaked-password model for the harness (Stage 4).

The gateway's breached-password check is mocked in evaluation: a password
counts as "in a breach corpus" when it carries the ``lk-`` marker. Rates
come from Cloudflare's published observations (2025): about 95% of login
attempts with leaked passwords came from bots, and about 41% of successful
human logins used a leaked password. So:
- credential stuffers send leaked passwords (that is what stuffing is);
- a person's mistyped password is leaked with probability 0.41 — generous
  to the attacker, since a typo of a leaked password is usually not itself
  in a corpus.
"""

import random

LEAKED_PREFIX = "lk-"
HUMAN_LEAKED_RATE = 0.41


def is_leaked(password: str) -> bool:
    return password.startswith(LEAKED_PREFIX)


def leaked_password(rng: random.Random) -> str:
    return f"{LEAKED_PREFIX}{rng.getrandbits(48):012x}"


def fresh_password(rng: random.Random) -> str:
    return f"pw-{rng.getrandbits(48):012x}"


def human_typo_password(rng: random.Random) -> str:
    return (
        leaked_password(rng)
        if rng.random() < HUMAN_LEAKED_RATE
        else fresh_password(rng)
    )
