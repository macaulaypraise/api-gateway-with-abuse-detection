"""
Request path models (Stage 4). Fixed before any detector tuning.

Assumptions, stated plainly so they can be challenged:
- People browse: they open listing pages and items they find there, and
  return to popular items. Interest follows a Zipf-like curve over the
  catalogue's popular items, so revisits are common. About 1% of item views
  are mistyped or stale links (random id, often a 404).
- A scraper's goal is coverage: it sweeps item ids in order from a random
  start and rarely revisits. Sweeping a sparse id space hits missing items,
  so about 12% of its item requests are 404s. It reads a listing page now
  and then.
- An "explorer" person (the hard human variant) opens far more distinct
  items than a typical one, which makes them look more like a scraper.

The gateway's demo catalogue (``app.routers.gateway``) defines which ids
exist; nothing here depends on the detector.
"""

import random
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache

from app.routers.gateway import CATALOG_SIZE, item_exists

ITEMS = "/gateway/items"


@cache
def popular_items(n: int = 2000) -> tuple[int, ...]:
    """The first n existing ids, standing in for the popular part of a catalogue."""
    out: list[int] = []
    i = 1
    while len(out) < n:
        if item_exists(i):
            out.append(i)
        i += 1
    return tuple(out)


def _zipf_index(rng: random.Random, n: int, s: float) -> int:
    # Inverse-CDF sampling on a truncated Zipf; small n keeps this cheap.
    weights = _zipf_weights(n, s)
    return rng.choices(range(n), cum_weights=weights)[0]


@cache
def _zipf_weights(n: int, s: float) -> list[float]:
    total = 0.0
    cum: list[float] = []
    for k in range(1, n + 1):
        total += 1 / k**s
        cum.append(total)
    return cum


@dataclass(frozen=True)
class HumanPathModel:
    listing_prob: float = 0.25
    typo_prob: float = 0.01
    zipf_s: float = 1.1  # higher = more revisits of top items
    pool: int = 2000
    explore_prob: float = 0.0  # chance an item view is a fresh random item
    name: str = "browse"

    def paths(self, rng: random.Random, n: int) -> list[str]:
        items = popular_items(self.pool)
        out: list[str] = []
        for _ in range(n):
            roll = rng.random()
            if roll < self.listing_prob:
                out.append(f"{ITEMS}?page={1 + _zipf_index(rng, 20, 1.2)}")
            elif roll < self.listing_prob + self.typo_prob:
                out.append(f"{ITEMS}/{rng.randint(1, CATALOG_SIZE)}")
            elif rng.random() < self.explore_prob:
                out.append(f"{ITEMS}/{rng.choice(items)}")
            else:
                out.append(
                    f"{ITEMS}/{items[_zipf_index(rng, len(items), self.zipf_s)]}"
                )
        return out


BROWSE = HumanPathModel()
EXPLORER = HumanPathModel(
    listing_prob=0.15, zipf_s=0.8, explore_prob=0.5, name="explorer"
)


def scraper_paths(rng: random.Random, n: int, listing_every: int = 10) -> list[str]:
    """Sequential id sweep from a random start, with a listing page now and then."""
    start = rng.randint(1, CATALOG_SIZE // 2)
    out: list[str] = []
    item = start
    for i in range(n):
        if i % listing_every == listing_every - 1:
            out.append(f"{ITEMS}?page={rng.randint(1, 500)}")
        else:
            out.append(f"{ITEMS}/{item}")
            item = item + 1 if item < CATALOG_SIZE else 1
    return out


def distinct_existing_items(paths: Iterator[str] | list[str]) -> int:
    """Attack yield: how many real items a session fetched."""
    seen = set()
    for p in paths:
        if p.startswith(f"{ITEMS}/"):
            item = int(p.rsplit("/", 1)[1])
            if item_exists(item):
                seen.add(item)
    return len(seen)
