"""The official MCP Python SDK, used only as a client, talks to this server.

If the SDK can connect over stdio in both protocol eras, list tools, call one and
read a resource, the from-scratch implementation is speaking real MCP.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest

mcp = pytest.importorskip("mcp")
from mcp import Client, StdioServerParameters  # noqa: E402


def _params(db: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable, args=["-m", "relic", "serve", "--db", str(db)]
    )


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_sdk_client_round_trip(db_path: Path, mode: str) -> None:
    async def run() -> None:
        async with Client(_params(db_path), mode=mode) as client:
            assert client.server_info is not None
            assert client.server_info.name == "relic"
            if mode == "auto":
                assert client.protocol_version == "2026-07-28"
            else:
                assert client.protocol_version == "2025-11-25"

            tools = await client.list_tools()
            assert {t.name for t in tools.tools} >= {"get_order", "run_sql"}

            result = await client.call_tool("get_order", {"order_id": 102038})
            assert not result.is_error
            assert result.structured_content is not None
            assert result.structured_content["status"] == "backordered"

            refused = await client.call_tool("run_sql", {"query": "DELETE FROM ORDHDR"})
            assert refused.is_error

            doc = await client.read_resource("relic://data-dictionary")
            assert "CUSTMAST" in doc.contents[0].text  # type: ignore[union-attr]

            prompt = await client.get_prompt("order_investigation", {"order_id": "102038"})
            assert prompt.messages

    anyio.run(run)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_sdk_client_over_streamable_http(db_path: Path, mode: str) -> None:
    import threading

    from relic.protocol import MCPServer
    from relic.transport import serve_http

    httpd = serve_http(MCPServer(str(db_path)), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/mcp"

    async def run() -> None:
        async with Client(url, mode=mode) as client:
            expected = "2026-07-28" if mode == "auto" else "2025-11-25"
            assert client.protocol_version == expected
            result = await client.call_tool("list_orders", {"status": "on_hold", "limit": 2})
            assert result.structured_content is not None
            assert len(result.structured_content["orders"]) == 2

    try:
        anyio.run(run)
    finally:
        httpd.shutdown()
