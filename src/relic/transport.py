"""Transports: stdio for local clients, Streamable HTTP for remote ones.

Both are thin. They frame bytes and hand each message to
:class:`relic.protocol.MCPServer`.
"""

from __future__ import annotations

import json
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import IO, Any
from urllib.parse import urlparse

from relic.protocol import (
    HANDSHAKE_VERSIONS,
    INVALID_REQUEST,
    META_VERSION,
    SUPPORTED_VERSIONS,
    MCPServer,
    RPCError,
    Session,
    error_response,
)


def serve_stdio(
    server: MCPServer, stdin: IO[str] | None = None, stdout: IO[str] | None = None
) -> None:
    """Newline-delimited JSON-RPC on stdin/stdout.

    stdout carries protocol messages and nothing else. Anything a human should
    read goes to stderr, or the client would choke on it.
    """

    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    session = Session()
    for line in stdin:
        if not line.strip():
            continue
        reply = server.handle_raw(line, session)
        if reply is not None:
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def make_http_handler(server: MCPServer, path: str = "/mcp") -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "relic"

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write("relic http: " + format % args + "\n")

        def _send(self, status: int, body: dict[str, Any] | None = None) -> None:
            payload = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _reject(self, status: int, message: str) -> None:
            self._send(status, error_response(None, RPCError(INVALID_REQUEST, message)))

        def do_GET(self) -> None:
            # No server-initiated stream: this server never pushes messages.
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_DELETE = do_GET

        def do_POST(self) -> None:
            if urlparse(self.path).path != path:
                self._send(HTTPStatus.NOT_FOUND)
                return
            # DNS-rebinding defence: a browser page on another site must not be able
            # to reach a server bound to localhost.
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).hostname not in _LOCAL_HOSTS:
                self._reject(HTTPStatus.FORBIDDEN, f"origin not allowed: {origin}")
                return
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                self._reject(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json"
                )
                return
            accept = self.headers.get("Accept") or "*/*"
            if "application/json" not in accept and "*/*" not in accept:
                self._reject(HTTPStatus.NOT_ACCEPTABLE, "Accept must include application/json")
                return

            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                message = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(HTTPStatus.BAD_REQUEST, server.handle_raw(raw, Session()))
                return

            header_version = self.headers.get("MCP-Protocol-Version")
            if header_version is not None and header_version not in SUPPORTED_VERSIONS:
                self._reject(
                    HTTPStatus.BAD_REQUEST, f"unsupported MCP-Protocol-Version {header_version}"
                )
                return
            if isinstance(message, dict):
                params = message.get("params")
                meta = params.get("_meta") if isinstance(params, dict) else None
                body_version = meta.get(META_VERSION) if isinstance(meta, dict) else None
                if body_version and header_version and body_version != header_version:
                    self._reject(
                        HTTPStatus.BAD_REQUEST, "MCP-Protocol-Version header and _meta disagree"
                    )
                    return
                header_method = self.headers.get("Mcp-Method")
                if header_method and header_method != message.get("method"):
                    self._reject(
                        HTTPStatus.BAD_REQUEST, "Mcp-Method header does not match the body"
                    )
                    return

            # HTTP is stateless here, so handshake-era clients are recognized by the
            # version header they send on every request after initialize. A request
            # with no header at all is assumed to be 2025-03-26, as that spec says.
            session = Session()
            if header_version in HANDSHAKE_VERSIONS:
                session.handshake_version = header_version
            elif header_version is None:
                session.handshake_version = "2025-03-26"
            session.initialized = session.handshake_version is not None

            reply = server.handle(message, session)
            if reply is None:
                self._send(HTTPStatus.ACCEPTED)
            else:
                self._send(HTTPStatus.OK, reply)

    return Handler


def serve_http(server: MCPServer, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_http_handler(server))
    return httpd
