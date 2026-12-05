"""
v2 abuse scoring for one request (called from AbuseDetectorMiddleware when
``abuse_engine`` is v2; one middleware layer, not two, because each
BaseHTTPMiddleware layer costs a full relay of the response).

Flow: existing block? → record the request and read the subject's features →
score → decide → count or enforce → record the response status.

Machine lanes are not scored: ``/v1/llm`` is governed by budgets and
``/v1/mcp`` by quotas and the loop breaker. Agents are machines by
definition, so timing signals would flag every one of them; identity lanes
(Stage 6) are where verified agents get their own limits.
"""

from collections.abc import Callable
from typing import Any

from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import get_settings
from app.core.client_ip import get_client_ip
from app.core.clock import clock_from
from app.core.metrics import ABUSE_SCORE, RULE_ACTIONS, RULE_COUNT_MODE_HITS
from app.core.redis_client import is_shadow_mode_enabled
from app.services.abuse_score import Action, components, decide, score
from app.services.graduated_response import THROTTLE_DELAY_SECONDS
from app.services.rules import Mode, current_rules, effective_mode
from app.services.signals import SignalStore, subject_for

UNSCORED_PREFIXES = ("/health", "/metrics", "/v1/llm", "/v1/mcp")
RULE_NAME = "abuse_score"
BLOCK_DETAIL = "Too many requests — temporary block applied"

# Called as observer(record) with one dict per scored request. The eval
# harness installs one on app.state to capture features without parsing logs.
ScoreObserver = Callable[[dict[str, Any]], None]


def block_key(subject: str) -> str:
    return f"abuse_block:{{{subject}}}"


def _path_with_query(request: Request) -> str:
    query = request.url.query
    return f"{request.url.path}?{query}" if query else request.url.path


async def score_dispatch(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    path = request.url.path
    if path.startswith(UNSCORED_PREFIXES):
        return await call_next(request)

    settings = get_settings()
    app = request.app
    redis = app.state.redis
    clock = clock_from(app)
    rule = current_rules(app.state, settings).abuse_score
    shadow = await is_shadow_mode_enabled(redis, fallback=settings.shadow_mode_enabled)
    mode = effective_mode(rule.mode, shadow)

    subject = subject_for(
        getattr(request.state, "client_id", None),
        get_client_ip(request),
    )
    if mode is Mode.ENFORCE and await redis.exists(block_key(subject)):
        return JSONResponse(
            status_code=429,
            content={"detail": BLOCK_DETAIL},
            headers={"Retry-After": str(rule.block_ttl_s)},
        )

    store = SignalStore(redis, clock)
    features = await store.observe_request(subject, _path_with_query(request))
    comps = components(features)
    value = score(comps, rule.weights)
    action = decide(value, rule.throttle_at, rule.block_at)
    ABUSE_SCORE.observe(value)

    observer: ScoreObserver | None = getattr(app.state, "score_observer", None)
    if observer is not None:
        observer(
            {
                "subject": subject,
                "t": clock.now(),
                "path": path,
                "features": features.as_dict(),
                "components": comps,
                "score": value,
                "action": action.value,
                "mode": mode.value,
            }
        )

    if action is not Action.ALLOW:
        RULE_ACTIONS.labels(rule=RULE_NAME, action=action.value, mode=mode.value).inc()
        if mode is Mode.COUNT:
            RULE_COUNT_MODE_HITS.labels(rule=RULE_NAME, action=action.value).inc()
            if shadow:  # keep v1's shadow log working for the admin stats view
                request.state.shadow_rule = f"{RULE_NAME}:{action.value}"
                request.state.shadow_reason = f"score:{value:.2f}"

    if mode is Mode.ENFORCE and action is Action.BLOCK:
        await redis.set(block_key(subject), "1", ex=rule.block_ttl_s)
        return JSONResponse(
            status_code=429,
            content={"detail": BLOCK_DETAIL},
            headers={"Retry-After": str(rule.block_ttl_s)},
        )
    if mode is Mode.ENFORCE and action is Action.THROTTLE:
        await clock.sleep(THROTTLE_DELAY_SECONDS)
        response = await call_next(request)
        response.headers["Retry-After"] = str(THROTTLE_DELAY_SECONDS)
    else:
        response = await call_next(request)

    await store.record_status(subject, response.status_code)
    return response
