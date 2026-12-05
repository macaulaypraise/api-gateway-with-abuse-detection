"""MCP header/body validation (SEP-2243 conformance cases that apply to a
body-processing intermediary)."""

import pytest
from starlette.datastructures import Headers

from app.core.exceptions import (
    MCP_HEADER_MISMATCH,
    McpHeaderMismatchError,
    McpInvalidRequestError,
)
from app.services.mcp_policy import _key_part, args_hash, parse_call

V_NEW = "2026-07-28"
V_OLD = "2025-11-25"


def tool_call(name: str = "search_docs", **arguments: object) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {"query": "otters"}},
    }


def headers(**h: str) -> Headers:
    return Headers({k.replace("_", "-"): v for k, v in h.items()})


def new_headers(
    method: str = "tools/call", name: str | None = "search_docs"
) -> Headers:
    h = {"MCP-Protocol-Version": V_NEW, "Mcp-Method": method}
    if name is not None:
        h["Mcp-Name"] = name
    return Headers(h)


def test_valid_tool_call() -> None:
    call = parse_call(new_headers(), tool_call())
    assert (call.method, call.name, call.protocol_version, call.request_id) == (
        "tools/call",
        "search_docs",
        V_NEW,
        7,
    )
    assert call.args_hash == args_hash({"query": "otters"})


def test_header_names_are_case_insensitive() -> None:
    h = Headers(
        {
            "mcp-protocol-version": V_NEW,
            "MCP-METHOD": "tools/call",
            "mcp-name": "search_docs",
        }
    )
    assert parse_call(h, tool_call()).name == "search_docs"


@pytest.mark.parametrize(
    ("hdrs", "reason"),
    [
        (
            new_headers(method="TOOLS/CALL"),
            "method_differs",
        ),  # values are case-sensitive
        (new_headers(method="prompts/get"), "method_differs"),
        (new_headers(name="other_tool"), "name_differs"),
        (
            Headers({"MCP-Protocol-Version": V_NEW, "Mcp-Name": "search_docs"}),
            "method_missing",
        ),
        (new_headers(name=None), "name_missing"),
    ],
)
def test_mismatches_are_rejected(hdrs: Headers, reason: str) -> None:
    with pytest.raises(McpHeaderMismatchError) as exc:
        parse_call(hdrs, tool_call())
    assert exc.value.rpc_code == MCP_HEADER_MISMATCH == -32020
    assert exc.value.http_status == 400
    assert exc.value.data["reason"] == reason
    assert exc.value.request_id == 7


def test_surrounding_whitespace_is_trimmed() -> None:
    h = Headers(
        {
            "MCP-Protocol-Version": V_NEW,
            "Mcp-Method": " tools/call ",
            "Mcp-Name": " search_docs ",
        }
    )
    assert parse_call(h, tool_call()).name == "search_docs"


def test_older_version_without_headers_uses_body_values() -> None:
    call = parse_call(headers(MCP_Protocol_Version=V_OLD), tool_call("fetch_page"))
    assert call.name == "fetch_page"


def test_no_version_and_no_headers_uses_body_values() -> None:
    assert parse_call(Headers({}), tool_call()).name == "search_docs"


def test_older_version_with_contradicting_header_is_still_rejected() -> None:
    # We read the body, so any header present must agree with it.
    h = Headers({"MCP-Protocol-Version": V_OLD, "Mcp-Name": "cheap_tool"})
    with pytest.raises(McpHeaderMismatchError):
        parse_call(h, tool_call("generate_report"))


def test_resources_read_mirrors_uri() -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "resources/read",
        "params": {"uri": "file:///a b.txt"},
    }
    call = parse_call(new_headers("resources/read", "file:///a b.txt"), body)
    assert call.name == "file:///a b.txt"
    assert call.args_hash is None


def test_unnamed_methods_need_only_mcp_method() -> None:
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    call = parse_call(new_headers("tools/list", None), body)
    assert (call.method, call.name) == ("tools/list", None)


def test_meta_protocol_version_must_match_header() -> None:
    body = tool_call()
    params = body["params"]
    assert isinstance(params, dict)
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": V_OLD}
    with pytest.raises(McpHeaderMismatchError) as exc:
        parse_call(new_headers(), body)
    assert exc.value.data["reason"] == "version_differs"


@pytest.mark.parametrize(
    "body",
    [
        [tool_call()],  # batch
        {"id": 1, "method": "tools/call"},  # no jsonrpc
        {"jsonrpc": "2.0", "id": 1},  # no method
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []},
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"arguments": {}},
        },
    ],
)
def test_malformed_requests_are_invalid(body: object) -> None:
    with pytest.raises(McpInvalidRequestError):
        parse_call(Headers({}), body)


def test_args_hash_ignores_key_order_and_whitespace() -> None:
    assert args_hash({"a": 1, "b": [1, 2]}) == args_hash({"b": [1, 2], "a": 1})
    assert args_hash({"a": 1}) != args_hash({"a": 2})


def test_key_parts_cannot_change_key_structure() -> None:
    assert _key_part("alice") == "alice"
    for hostile in ("a}b", "x:y", "has space", "{tag}", "z" * 65):
        part = _key_part(hostile)
        assert part.startswith("h:") and not any(c in part[2:] for c in "{}: ")
