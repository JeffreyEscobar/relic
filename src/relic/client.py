"""A minimal MCP client for stdio servers, speaking the 2026-07-28 protocol.

``relic ask`` and ``relic tour`` use it to drive the server as a subprocess, the
same way a desktop client would. It has no SDK dependency either.
"""

from __future__ import annotations

import itertools
import json
import subprocess
from collections.abc import Callable
from typing import Any

from relic import __version__
from relic.protocol import META_CLIENT, META_VERSION, MODERN_VERSIONS

Tap = Callable[[str, dict[str, Any]], None]


class MCPClientError(RuntimeError):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(f"{error.get('code')}: {error.get('message')}")
        self.error = error


class StdioClient:
    def __init__(self, command: list[str], tap: Tap | None = None) -> None:
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,  # inherit: server log lines go to our stderr
            text=True,
            bufsize=1,
        )
        self._ids = itertools.count(1)
        self.version = MODERN_VERSIONS[-1]
        self.tap = tap
        self.discovered: dict[str, Any] = {}

    def __enter__(self) -> StdioClient:
        self.discovered = self.request("server/discover")
        if self.version not in self.discovered.get("supportedVersions", []):
            raise RuntimeError(f"server does not speak {self.version}")
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        params["_meta"] = {
            META_VERSION: self.version,
            META_CLIENT: {"name": "relic-client", "version": __version__},
        }
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        if self.tap:
            self.tap("send", msg)
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed the connection")
        reply = json.loads(line)
        if self.tap:
            self.tap("recv", reply)
        if "error" in reply:
            raise MCPClientError(reply["error"])
        result: dict[str, Any] = reply["result"]
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = self.request("tools/list")["tools"]
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments})
