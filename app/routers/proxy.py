"""
LLM proxy route with leased budgets (v2 Stage 2).

POST /v1/llm/{path} → upstream /v1/{path}

1. Estimate tokens (prompt + output allowance) and reserve them on the
   caller's budget. Refused → 429 with Retry-After; the upstream is not called.
2. Send the request upstream. Connection failure or a non-200 answer →
   release the whole lease and relay the error.
3. 200 with an event stream → relay it through the stream meter, which cuts
   at the output allowance. JSON → relay it whole.
4. Settle exactly once on every exit path: completion, cut, upstream error or
   client disconnect. Settlement uses the provider's usage when it arrived and
   the gateway's own count otherwise (flagged ``estimated``).

Settlement lives in the response's own ``__call__`` (not in the body
generator, and not in a background task), because a client can disconnect
before the generator first runs. It is shielded from cancellation: a plain
client disconnect is absorbed by Starlette's own task group, but an outer
anyio cancellation (shutdown, an enclosing timeout) is level-triggered and
would otherwise cancel the settle call too (test_outer_cancellation_still_
settles fails without the shield). Lease expiry is the backstop if the
process itself dies.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import httpx
import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.config import get_settings
from app.core.exceptions import BudgetExceededError
from app.core.metrics import (
    BUDGET_COARSE_ESTIMATES,
    STREAM_CUTS,
    STREAM_SETTLEMENTS,
    UPSTREAM_ERRORS,
)
from app.core.upstream import forward_headers, upstream_from
from app.services.budget import BudgetKey, BudgetLedger, Denied, Lease
from app.services.estimator import Estimate, estimate_request, get_tokenizer
from app.services.stream_meter import StreamMeter, StreamOutcome

logger = structlog.get_logger()
router = APIRouter(prefix="/v1/llm", tags=["llm-proxy"])

UNLIMITED = 2**62


class SettlingStreamingResponse(StreamingResponse):
    """StreamingResponse that runs ``on_close`` however the response ends."""

    def __init__(self, *args: Any, on_close: Callable[[], Awaitable[None]], **kw: Any):
        super().__init__(*args, **kw)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._on_close()


async def _release(ledger: BudgetLedger, lease: Lease, reason: str) -> None:
    with anyio.CancelScope(shield=True):
        try:
            await ledger.release(lease)
        except Exception as exc:  # Redis down: the lease expires instead
            logger.error(
                "budget_release_failed", lease=lease.id, reason=reason, error=str(exc)
            )


def _usage_total(payload: Any) -> int | None:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, int):
        return total
    return int(usage.get("prompt_tokens") or 0) + int(
        usage.get("completion_tokens") or 0
    )


@router.post("/{path:path}")
async def proxy_llm(path: str, request: Request) -> Response:
    settings = get_settings()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"detail": "Request body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"detail": "Request body must be a JSON object"}, status_code=400
        )

    tokenizer = get_tokenizer(settings.budget_tokenizer)
    estimate = estimate_request(body, tokenizer, settings.budget_default_output_tokens)
    if estimate.coarse:
        BUDGET_COARSE_ESTIMATES.labels(tokenizer=estimate.tokenizer).inc()

    subject = str(getattr(request.state, "client_id", "anonymous"))
    ledger = BudgetLedger(request.app.state.redis)  # Redis TIME in production
    budget = BudgetKey(subject, "tokens", settings.budget_window_seconds)
    lease = await ledger.reserve(
        budget,
        estimate.total,
        settings.budget_default_limit_tokens,
        ttl_s=settings.budget_lease_ttl_seconds,
    )
    if isinstance(lease, Denied):
        raise BudgetExceededError(retry_after=lease.retry_after_s, meter="tokens")

    # From here until a response object owns the lease, any exit releases it.
    client = upstream_from(request.app)
    try:
        upstream = await client.send(
            client.build_request(
                "POST",
                f"/v1/{path}",
                content=json.dumps(body).encode(),
                headers=forward_headers(request, settings),
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        UPSTREAM_ERRORS.labels(phase="connect").inc()
        await _release(ledger, lease, "upstream_connect")
        return JSONResponse(
            {"detail": f"Upstream unavailable: {type(exc).__name__}"}, status_code=502
        )
    except BaseException:
        await _release(ledger, lease, "cancelled_before_upstream")
        raise

    try:
        if upstream.status_code != 200:
            UPSTREAM_ERRORS.labels(phase=f"status_{upstream.status_code}").inc()
            content = await upstream.aread()
            await upstream.aclose()
            await _release(ledger, lease, f"upstream_{upstream.status_code}")
            passthrough = {
                k: v for k, v in upstream.headers.items() if k.lower() == "retry-after"
            }
            return Response(
                content,
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type"),
                headers=passthrough,
            )

        if "text/event-stream" not in upstream.headers.get("content-type", ""):
            return await _relay_json(ledger, lease, estimate, upstream, tokenizer)
    except BaseException:
        with anyio.CancelScope(shield=True):
            await upstream.aclose()
        await _release(ledger, lease, "error_before_stream")
        raise

    allowance = (
        estimate.output_tokens + settings.budget_ceiling_grace_tokens
        if settings.budget_stream_cut_enabled
        else UNLIMITED
    )
    meter = StreamMeter(tokenizer, output_allowance=allowance)
    settled = False

    async def on_close() -> None:
        nonlocal settled
        if settled:
            return
        settled = True
        await upstream.aclose()
        outcome = meter.final_outcome()
        settlement = meter.settlement(estimate.prompt_tokens)
        try:
            result = await ledger.settle(
                lease, settlement.actual, estimated=settlement.estimated
            )
        except Exception as exc:
            logger.error("budget_settle_failed", lease=lease.id, error=str(exc))
            return
        STREAM_SETTLEMENTS.labels(
            outcome=outcome.value, estimated=str(settlement.estimated).lower()
        ).inc()
        if outcome is StreamOutcome.CUT:
            STREAM_CUTS.inc()
        logger.info(
            "stream_settled",
            lease=lease.id,
            outcome=outcome.value,
            reserved=lease.amount,
            actual=settlement.actual,
            estimated=settlement.estimated,
            status=result.status.value,
        )

    return SettlingStreamingResponse(
        meter.relay(upstream.aiter_raw()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        on_close=on_close,
    )


async def _relay_json(
    ledger: BudgetLedger,
    lease: Lease,
    estimate: Estimate,
    upstream: httpx.Response,
    tokenizer: Any,
) -> Response:
    try:
        content = await upstream.aread()
    finally:
        with anyio.CancelScope(shield=True):
            await upstream.aclose()
    try:
        payload = json.loads(content)
    except ValueError:
        payload = None
    total = _usage_total(payload)
    estimated = total is None
    if total is None:
        text = ""
        for choice in (payload or {}).get("choices") or []:
            message = choice.get("message") if isinstance(choice, dict) else None
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                text += message["content"]
        total = estimate.prompt_tokens + tokenizer.count(text)
    with anyio.CancelScope(shield=True):
        await ledger.settle(lease, total, estimated=estimated)
    STREAM_SETTLEMENTS.labels(outcome="json", estimated=str(estimated).lower()).inc()
    return Response(content, status_code=200, media_type="application/json")
