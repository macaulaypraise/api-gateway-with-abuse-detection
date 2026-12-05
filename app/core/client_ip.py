"""
Client IP resolution behind trusted proxies.

v1 used ``request.client.host`` everywhere. Behind a load balancer that is the
balancer's address, so every user shares one IP for the per-IP failure
counters, soft blocks and the Bloom filter. Uvicorn only honours
X-Forwarded-For from 127.0.0.1 by default.

Rule: X-Forwarded-For is read only when the direct peer is a trusted proxy.
The chain is then walked right to left, skipping trusted hops; the first
untrusted hop is the client. Entries left of it are client-supplied and are
never used, so a client cannot pick its own IP by sending the header.

Configure with TRUSTED_PROXIES (comma-separated IPs or CIDRs). Empty means
no proxy is trusted, which is exactly v1 behaviour.
"""

from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network

from starlette.requests import Request

from app.config import get_settings

Network = IPv4Network | IPv6Network

UNKNOWN = "unknown"
_SCOPE_KEY = "agad.client_ip"


@lru_cache(maxsize=8)
def parse_trusted_proxies(spec: str) -> tuple[Network, ...]:
    """Parse 'a.b.c.d, 10.0.0.0/8, ::1' into networks. Raises on bad input."""
    return tuple(
        ip_network(part.strip(), strict=False)
        for part in spec.split(",")
        if part.strip()
    )


def _is_trusted(addr: str, trusted: tuple[Network, ...]) -> bool:
    try:
        ip = ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in trusted)


def resolve_client_ip(
    peer: str | None,
    forwarded_for: str | None,
    trusted: tuple[Network, ...],
) -> str:
    """Return the client IP given the socket peer and X-Forwarded-For."""
    if not peer:
        return UNKNOWN
    if not trusted or not forwarded_for or not _is_trusted(peer, trusted):
        return peer

    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    for hop in reversed(hops):
        try:
            ip_address(hop)
        except ValueError:
            # A malformed hop before any untrusted one means the proxy chain
            # is misconfigured. Fall back to the peer rather than trust it.
            return peer
        if not _is_trusted(hop, trusted):
            return hop
    # Every hop is a trusted proxy: the leftmost is the best we have.
    return hops[0] if hops else peer


def get_client_ip(request: Request) -> str:
    """Resolve once per request and cache in the ASGI scope.

    Cached in the scope, not request.state: some ASGI hosts share one state
    dict across requests (asgi-lifespan 2.1 does), which would leak one
    client's IP into the next request.
    """
    cached = request.scope.get(_SCOPE_KEY)
    if isinstance(cached, str):
        return cached
    ip = resolve_client_ip(
        request.client.host if request.client else None,
        request.headers.get("x-forwarded-for"),
        parse_trusted_proxies(get_settings().trusted_proxies),
    )
    request.scope[_SCOPE_KEY] = ip
    return ip
