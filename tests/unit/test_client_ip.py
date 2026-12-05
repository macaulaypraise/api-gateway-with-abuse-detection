"""Trusted-proxy client IP resolution."""

import pytest

from app.core.client_ip import UNKNOWN, parse_trusted_proxies, resolve_client_ip

LB = parse_trusted_proxies("10.0.0.0/8, 127.0.0.1")


def test_no_trusted_proxies_uses_peer_even_with_header() -> None:
    assert resolve_client_ip("10.1.2.3", "203.0.113.9", ()) == "10.1.2.3"


def test_untrusted_peer_header_is_ignored() -> None:
    # A client connecting directly cannot choose its IP via the header
    assert resolve_client_ip("198.51.100.7", "203.0.113.9", LB) == "198.51.100.7"


def test_trusted_peer_uses_last_untrusted_hop() -> None:
    assert resolve_client_ip("10.0.0.5", "203.0.113.9", LB) == "203.0.113.9"


def test_client_supplied_prefix_is_never_used() -> None:
    # Client sent "1.1.1.1"; the trusted LB appended the real peer 203.0.113.9
    xff = "1.1.1.1, 203.0.113.9"
    assert resolve_client_ip("10.0.0.5", xff, LB) == "203.0.113.9"


def test_skips_chained_trusted_proxies() -> None:
    xff = "203.0.113.9, 10.0.0.7, 10.0.0.8"
    assert resolve_client_ip("10.0.0.5", xff, LB) == "203.0.113.9"


def test_all_hops_trusted_returns_leftmost() -> None:
    assert resolve_client_ip("10.0.0.5", "10.0.0.9, 10.0.0.8", LB) == "10.0.0.9"


def test_malformed_hop_falls_back_to_peer() -> None:
    assert resolve_client_ip("10.0.0.5", "203.0.113.9, garbage", LB) == "10.0.0.5"


def test_trusted_peer_without_header_uses_peer() -> None:
    assert resolve_client_ip("10.0.0.5", None, LB) == "10.0.0.5"


def test_missing_peer_is_unknown() -> None:
    assert resolve_client_ip(None, "203.0.113.9", LB) == UNKNOWN


def test_ipv6_supported() -> None:
    trusted = parse_trusted_proxies("::1")
    assert resolve_client_ip("::1", "2001:db8::42", trusted) == "2001:db8::42"


def test_invalid_trusted_spec_raises() -> None:
    with pytest.raises(ValueError):
        parse_trusted_proxies("not-an-ip")


def test_empty_spec_trusts_nothing() -> None:
    assert parse_trusted_proxies("") == ()
    assert parse_trusted_proxies(" , ") == ()
