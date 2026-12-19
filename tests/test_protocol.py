"""Protocol behaviour, driven straight through MCPServer.handle."""

from __future__ import annotations

from typing import Any

from relic.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    META_SERVER,
    META_VERSION,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    RESOURCE_NOT_FOUND,
    UNSUPPORTED_VERSION,
    MCPServer,
    Session,
)

MODERN = {META_VERSION: "2026-07-28", "io.modelcontextprotocol/clientInfo": {"name": "t"}}


def call(
    server: MCPServer,
    method: str,
    params: dict[str, Any] | None = None,
    session: Session | None = None,
    modern: bool = True,
) -> dict[str, Any]:
    params = dict(params or {})
    if modern:
        params["_meta"] = MODERN
    reply = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, session or Session()
    )
    assert reply is not None
    return reply


def test_discover_lists_both_eras(server: MCPServer) -> None:
    result = call(server, "server/discover")["result"]
    assert "2026-07-28" in result["supportedVersions"]
    assert "2025-06-18" in result["supportedVersions"]
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["resultType"] == "complete"
    assert result["_meta"][META_SERVER]["name"] == "relic"
    assert result["ttlMs"] > 0 and result["cacheScope"] == "private"


def test_unknown_modern_version_names_the_supported_ones(server: MCPServer) -> None:
    msg = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/list",
        "params": {"_meta": {META_VERSION: "2099-01-01"}},
    }
    reply = server.handle(msg, Session())
    assert reply is not None
    assert reply["id"] == 7
    assert reply["error"]["code"] == UNSUPPORTED_VERSION
    assert reply["error"]["data"] == {"supported": ["2026-07-28"], "requested": "2099-01-01"}


def test_handshake_era_initialize_then_list(server: MCPServer) -> None:
    session = Session()
    init = call(
        server,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "old", "version": "1"},
        },
        session,
        modern=False,
    )["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, session) is None
    assert session.initialized
    tools = call(server, "tools/list", session=session, modern=False)["result"]
    assert len(tools["tools"]) == 6
    # Handshake-era results carry none of the 2026 fields.
    assert "resultType" not in tools and "ttlMs" not in tools


def test_initialize_counter_offers_an_unknown_version(server: MCPServer) -> None:
    init = call(server, "initialize", {"protocolVersion": "2030-01-01"}, modern=False)["result"]
    assert init["protocolVersion"] == "2025-11-25"


def test_request_without_version_or_handshake_is_refused(server: MCPServer) -> None:
    reply = call(server, "tools/list", modern=False)
    assert reply["error"]["code"] == INVALID_REQUEST
    assert "initialize" in reply["error"]["message"]


def test_ping_works_without_anything(server: MCPServer) -> None:
    assert call(server, "ping", modern=False)["result"] == {}


def test_framing_errors(server: MCPServer) -> None:
    assert server.handle_raw("{not json", Session())["error"]["code"] == PARSE_ERROR  # type: ignore[index]
    batch = server.handle([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], Session())
    assert batch is not None and batch["error"]["code"] == INVALID_REQUEST
    wrong = server.handle({"jsonrpc": "1.0", "id": 1, "method": "ping"}, Session())
    assert wrong is not None and wrong["error"]["code"] == INVALID_REQUEST
    bad_id = server.handle({"jsonrpc": "2.0", "id": True, "method": "ping"}, Session())
    assert bad_id is not None and bad_id["error"]["code"] == INVALID_REQUEST
    assert call(server, "tools/destroy")["error"]["code"] == METHOD_NOT_FOUND


def test_notifications_get_no_reply(server: MCPServer) -> None:
    note = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}}
    assert server.handle(note, Session()) is None


def test_tool_call_returns_text_and_structured_content(server: MCPServer) -> None:
    result = call(
        server, "tools/call", {"name": "get_customer", "arguments": {"customer_id": "5150"}}
    )["result"]
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["customer_id"] == "005150"
    assert data["status"] == "credit_hold"
    assert '"customer_id": "005150"' in result["content"][0]["text"]


def test_bad_arguments_are_a_tool_error_the_model_can_read(server: MCPServer) -> None:
    result = call(
        server, "tools/call", {"name": "list_orders", "arguments": {"status": "lost", "colour": 1}}
    )["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "arguments.status must be one of" in text
    assert "arguments.colour is not a known argument" in text


def test_unknown_tool_is_a_protocol_error(server: MCPServer) -> None:
    reply = call(server, "tools/call", {"name": "drop_tables", "arguments": {}})
    assert reply["error"]["code"] == INVALID_PARAMS


def test_every_call_is_audited(server: MCPServer) -> None:
    call(server, "tools/call", {"name": "get_order", "arguments": {"order_id": 1}})
    entry = server.audit.entries[-1]
    assert entry["tool"] == "get_order"
    assert entry["ok"] is False
    assert "no order 1" in entry["error"]


def test_resources(server: MCPServer) -> None:
    listed = call(server, "resources/list")["result"]["resources"]
    assert listed[0]["uri"] == "relic://data-dictionary"
    doc = call(server, "resources/read", {"uri": "relic://data-dictionary"})["result"]
    assert "## ORDHDR" in doc["contents"][0]["text"]
    table = call(server, "resources/read", {"uri": "relic://tables/ordlin"})["result"]
    assert '"table": "ORDLIN"' in table["contents"][0]["text"]
    missing = call(server, "resources/read", {"uri": "relic://tables/payroll"})
    assert missing["error"]["code"] == RESOURCE_NOT_FOUND
    templates = call(server, "resources/templates/list")["result"]
    assert templates["resourceTemplates"][0]["uriTemplate"] == "relic://tables/{table}"


def test_prompts(server: MCPServer) -> None:
    assert call(server, "prompts/list")["result"]["prompts"][0]["name"] == "order_investigation"
    got = call(
        server, "prompts/get", {"name": "order_investigation", "arguments": {"order_id": "102038"}}
    )["result"]
    assert "102038" in got["messages"][0]["content"]["text"]
    assert call(server, "prompts/get", {"name": "x"})["error"]["code"] == INVALID_PARAMS


def test_bogus_cursor_is_rejected(server: MCPServer) -> None:
    assert call(server, "tools/list", {"cursor": "abc"})["error"]["code"] == INVALID_PARAMS
