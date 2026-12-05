# app/core/metrics.py
from typing import cast

from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy.engine import Engine
from sqlalchemy.pool import QueuePool

# ── DB pool gauges ────────────────────────────────────────────────────────────
db_pool_checkedout = Gauge(
    "db_pool_checkedout",
    "Number of DB connections currently checked out",
)
db_pool_overflow = Gauge(
    "db_pool_overflow",
    "Number of DB connections above pool_size",
)

# ── Request metrics ───────────────────────────────────────────────────────────
REQUEST_DURATION = Histogram(
    "request_duration_seconds",
    "End-to-end request latency including full middleware chain",
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5],
)

REQUESTS_TOTAL = Counter(
    "requests_total",
    "Total HTTP requests processed",
    labelnames=["status_code", "route"],
)

# ── Abuse detection metrics ───────────────────────────────────────────────────
RATE_LIMIT_REJECTIONS = Counter(
    "rate_limit_rejections_total",
    "Requests rejected by the sliding window rate limiter",
    labelnames=["client_id"],
)

BLOOM_FILTER_HITS = Counter(
    "bloom_filter_hits_total",
    "Requests rejected by Bloom filter (known-bad IP or user-agent)",
    labelnames=["filter_type"],  # "ip" or "agent"
)

ABUSE_DETECTIONS = Counter(
    "abuse_detections_total",
    "Requests flagged by behavioral abuse detector",
    labelnames=["state", "reason_type"],  # state: soft_block/throttled
)

# ── v2 budget ledger ──────────────────────────────────────────────────────────
BUDGET_RESERVATIONS = Counter(
    "budget_reservations_total",
    "Budget reservation attempts",
    labelnames=["meter", "result"],  # result: granted/denied
)

BUDGET_SETTLED_TOKENS = Counter(
    "budget_settled_tokens_total",
    "Amount charged to budgets on settlement",
    labelnames=["meter", "estimated"],  # estimated: gateway-counted, no usage
)

BUDGET_OVERSHOOT_TOKENS = Counter(
    "budget_overshoot_tokens_total",
    "Amount settled beyond what the lease had reserved",
    labelnames=["meter"],
)

BUDGET_LEASES_RECLAIMED = Counter(
    "leases_reclaimed_total",
    "Expired leases reclaimed by a later reserve or settle",
    labelnames=["meter"],
)

BUDGET_LATE_SETTLES = Counter(
    "late_settles_total",
    "Settlements that arrived after their lease expired (charged as debt)",
    labelnames=["meter"],
)

BUDGET_COARSE_ESTIMATES = Counter(
    "budget_coarse_estimates_total",
    "Reservations whose estimate is known to be weak (images, char fallback)",
    labelnames=["tokenizer"],
)

# ── v2 streaming proxy ────────────────────────────────────────────────────────
STREAM_SETTLEMENTS = Counter(
    "stream_settlements_total",
    "Proxied LLM responses settled, by how they ended",
    labelnames=["outcome", "estimated"],
)

STREAM_CUTS = Counter(
    "stream_cuts_total",
    "Streams cut because output reached the lease's output allowance",
)

UPSTREAM_ERRORS = Counter(
    "upstream_errors_total",
    "LLM upstream failures before a stream started",
    labelnames=["phase"],
)

# ── v2 MCP lane ───────────────────────────────────────────────────────────────
MCP_REQUESTS = Counter(
    "mcp_requests_total",
    "MCP requests through the gateway",
    labelnames=["method", "outcome"],
)

MCP_HEADER_MISMATCHES = Counter(
    "mcp_header_mismatches_total",
    "MCP requests rejected because Mcp-* headers were missing or disagreed with the body",
    labelnames=["reason"],
)

MCP_TOOL_QUOTA_REJECTIONS = Counter(
    "mcp_tool_quota_rejections_total",
    "tools/call requests refused by a per-tool quota",
    labelnames=["tool"],
)

MCP_LOOP_TRIPS = Counter(
    "loop_breaker_trips_total",
    "tools/call requests refused as a repeated identical call",
    labelnames=["tool"],
)


def record_pool_stats(engine: Engine) -> None:
    """Call from /health — updates gauges with current pool state."""
    pool = cast(QueuePool, engine.pool)
    db_pool_checkedout.set(pool.checkedout())
    db_pool_overflow.set(pool.overflow())
