from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from relic.protocol import META_VERSION, MCPServer
from relic.transport import serve_http, serve_stdio

META = {META_VERSION: "2026-07-28"}


def test_stdio_answers_requests_and_skips_notifications(server: MCPServer) -> None:
    lines = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        "not json",
    ]
    out = io.StringIO()
    serve_stdio(server, io.StringIO("\n".join(lines) + "\n"), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, None]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert len(replies[1]["result"]["tools"]) == 6
    assert replies[2]["error"]["code"] == -32700


@pytest.fixture()
def url(server: MCPServer) -> Iterator[str]:
    httpd = serve_http(server, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/mcp"
    httpd.shutdown()


def post(url: str, body: Any, **headers: str) -> tuple[int, dict[str, Any] | None]:
    hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    hdrs.update({k.replace("_", "-"): v for k, v in headers.items()})
    req = urllib.request.Request(url, json.dumps(body).encode(), hdrs, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw else None


def test_http_modern_tool_call(url: str) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_order", "arguments": {"order_id": 102038}, "_meta": META},
    }
    status, reply = post(url, body, MCP_Protocol_Version="2026-07-28", Mcp_Method="tools/call")
    assert status == 200 and reply is not None
    assert reply["result"]["structuredContent"]["order_id"] == 102038


def test_http_handshake_era_uses_the_version_header(url: str) -> None:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18"},
    }
    assert post(url, init)[1]["result"]["protocolVersion"] == "2025-06-18"  # type: ignore[index]
    status, reply = post(
        url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, MCP_Protocol_Version="2025-06-18"
    )
    assert status == 200 and reply is not None and "tools" in reply["result"]


def test_http_rejections(url: str) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}
    assert post(url, body, Origin="https://evil.example")[0] == 403
    assert post(url, body, MCP_Protocol_Version="2025-06-18")[0] == 400  # disagrees with _meta
    assert post(url, body, MCP_Protocol_Version="1999-01-01")[0] == 400
    assert post(url, body, Mcp_Method="tools/call")[0] == 400
    assert post(url, body, Accept="text/html")[0] == 406
    assert post(url, body, Origin="http://localhost:3000")[0] == 200


def test_http_notification_is_accepted_without_body(url: str) -> None:
    status, reply = post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202 and reply is None


def test_http_get_is_not_allowed(url: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(url)
    assert info.value.code == 405
