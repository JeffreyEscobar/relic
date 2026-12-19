"""MCP over JSON-RPC 2.0, written against the spec without an SDK.

Two eras of the protocol are supported, because real clients speak both:

* **2026-07-28 (stateless).** No handshake. Every request carries its protocol
  version and client info in ``params._meta``. ``server/discover`` advertises
  what the server supports. An unknown version gets error ``-32022`` with the
  list of supported versions so the client can retry.
* **2024-11-05 through 2025-11-25 (handshake).** The client sends
  ``initialize``, the server answers with the version it agrees to, and the
  client confirms with ``notifications/initialized``.

Transport code (stdio, HTTP) only moves bytes. Everything protocol-shaped is
here, so both transports behave the same and the tests can drive this class
directly.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from relic import __version__, legacy
from relic.audit import AuditLog
from relic.schema import validate
from relic.tools import Catalog, ToolError

MODERN_VERSIONS = ("2026-07-28",)
HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
SUPPORTED_VERSIONS = (*HANDSHAKE_VERSIONS, *MODERN_VERSIONS)

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_SERVER = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RESOURCE_NOT_FOUND = -32002
UNSUPPORTED_VERSION = -32022

SERVER_INFO = {"name": "relic", "title": "Relic legacy order system", "version": __version__}
INSTRUCTIONS = (
    "Read-only access to a 1990s order-entry system (customers, items, orders). "
    "Prefer the typed tools; use run_sql only when they can't answer, and call "
    "describe_table first because the raw tables use legacy codes and formats."
)
CAPABILITIES: dict[str, Any] = {
    "tools": {"listChanged": False},
    "resources": {"listChanged": False, "subscribe": False},
    "prompts": {"listChanged": False},
}

# Results that a client may cache, with how long (2026-07-28 cache hints).
_CACHEABLE_MS = {
    "server/discover": 3_600_000,
    "tools/list": 3_600_000,
    "resources/list": 3_600_000,
    "resources/templates/list": 3_600_000,
    "prompts/list": 3_600_000,
    "resources/read": 60_000,
}


class RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_json(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


@dataclass
class Session:
    """Per-connection state. Only the handshake era needs any.

    Over stdio one Session lives as long as the process. Over HTTP each request
    gets a new one, seeded from the ``MCP-Protocol-Version`` header.
    """

    handshake_version: str | None = None
    initialized: bool = False
    client_info: dict[str, Any] = field(default_factory=dict)


def response(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def error_response(msg_id: Any, err: RPCError) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": err.to_json()}


class MCPServer:
    def __init__(self, db_path: str, audit: AuditLog | None = None) -> None:
        self.catalog = Catalog(db_path)
        self.audit = audit or AuditLog(None)
        self._methods = {
            "server/discover": self._discover,
            "initialize": self._initialize,
            "ping": lambda params, s: {},
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
            "resources/list": self._resources_list,
            "resources/templates/list": self._templates_list,
            "resources/read": self._resources_read,
            "prompts/list": self._prompts_list,
            "prompts/get": self._prompts_get,
        }

    # ---- entry point ------------------------------------------------------

    def handle_raw(self, raw: str | bytes, session: Session) -> dict[str, Any] | None:
        """Parse one JSON-RPC message and return the reply (``None`` for notifications)."""

        try:
            message = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return error_response(None, RPCError(PARSE_ERROR, f"parse error: {exc}"))
        return self.handle(message, session)

    def handle(self, message: Any, session: Session) -> dict[str, Any] | None:
        if isinstance(message, list):
            # JSON-RPC batching was removed from MCP in 2025-06-18.
            return error_response(
                None, RPCError(INVALID_REQUEST, "batch requests are not supported")
            )
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error_response(None, RPCError(INVALID_REQUEST, "not a JSON-RPC 2.0 message"))

        method = message.get("method")
        has_id = "id" in message
        msg_id = message.get("id")

        if method is None:
            # A response to something we sent. This server never sends requests.
            return None
        if not isinstance(method, str):
            return error_response(msg_id, RPCError(INVALID_REQUEST, "method must be a string"))
        if not has_id:
            self._notification(method, message.get("params") or {}, session)
            return None
        if not isinstance(msg_id, str | int) or isinstance(msg_id, bool):
            return error_response(None, RPCError(INVALID_REQUEST, "id must be a string or integer"))

        params = message.get("params") or {}
        if not isinstance(params, dict):
            return error_response(msg_id, RPCError(INVALID_PARAMS, "params must be an object"))

        try:
            modern = self._resolve_era(method, params, session)
            handler = self._methods.get(method)
            if handler is None:
                raise RPCError(METHOD_NOT_FOUND, f"method not found: {method}")
            result = handler(params, session)
        except RPCError as err:
            return error_response(msg_id, err)
        except Exception as exc:  # a bug, not the client's fault
            return error_response(msg_id, RPCError(INTERNAL_ERROR, f"internal error: {exc}"))

        if modern:
            result = self._stamp_modern(method, result)
        return response(msg_id, result)

    # ---- era handling -----------------------------------------------------

    def _resolve_era(self, method: str, params: dict[str, Any], session: Session) -> bool:
        """Decide which protocol era this request belongs to. True means 2026-07-28."""

        meta = params.get("_meta") or {}
        version = meta.get(META_VERSION) if isinstance(meta, dict) else None
        if version is not None:
            if version not in MODERN_VERSIONS:
                raise RPCError(
                    UNSUPPORTED_VERSION,
                    f"unsupported protocol version {version}",
                    {"supported": list(MODERN_VERSIONS), "requested": version},
                )
            return True
        if method in ("initialize", "ping"):
            return False
        if method == "server/discover":
            # discover without _meta is still answered, so a probe always learns something.
            return True
        if session.handshake_version is None:
            raise RPCError(
                INVALID_REQUEST,
                "no protocol version: send initialize first, or put "
                f"{META_VERSION} in params._meta",
            )
        return False

    def _stamp_modern(self, method: str, result: dict[str, Any]) -> dict[str, Any]:
        result = dict(result)
        result.setdefault("resultType", "complete")
        meta = dict(result.get("_meta") or {})
        meta[META_SERVER] = SERVER_INFO
        result["_meta"] = meta
        if method in _CACHEABLE_MS:
            result.setdefault("ttlMs", _CACHEABLE_MS[method])
            result.setdefault("cacheScope", "private")
        return result

    def _notification(self, method: str, params: dict[str, Any], session: Session) -> None:
        if method == "notifications/initialized" and session.handshake_version:
            session.initialized = True
        # notifications/cancelled: every request here finishes in milliseconds,
        # so there is nothing to cancel. Unknown notifications are ignored, as
        # JSON-RPC requires.

    # ---- lifecycle --------------------------------------------------------

    def _discover(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        return {
            "supportedVersions": list(SUPPORTED_VERSIONS),
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }

    def _initialize(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise RPCError(INVALID_PARAMS, "initialize needs protocolVersion")
        # Agree to the client's version if we speak it; otherwise counter-offer our
        # newest handshake version and let the client decide whether to continue.
        agreed = requested if requested in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[-1]
        session.handshake_version = agreed
        session.client_info = params.get("clientInfo") or {}
        return {
            "protocolVersion": agreed,
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }

    # ---- tools ------------------------------------------------------------

    def _tools_list(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        _no_cursor(params)
        return {"tools": [t.describe() for t in self.catalog.tools.values()]}

    def _tools_call(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = self.catalog.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise RPCError(INVALID_PARAMS, f"unknown tool: {name}")
        started = time.perf_counter()
        problems = validate(args, tool.input_schema)
        if problems:
            # Bad arguments are reported as a tool error, not a protocol error, so
            # the model reads the message and fixes its call.
            result = _tool_error("invalid arguments: " + "; ".join(problems))
        else:
            try:
                data = self.catalog.call(tool.name, args)
                result = {
                    "content": [{"type": "text", "text": json.dumps(data, indent=1)}],
                    "structuredContent": data,
                    "isError": False,
                }
            except ToolError as exc:
                result = _tool_error(str(exc))
        self.audit.record(
            tool=tool.name,
            arguments=args,
            ok=not result["isError"],
            error=result["content"][0]["text"] if result["isError"] else None,
            ms=round((time.perf_counter() - started) * 1000, 1),
            client=session.client_info.get("name"),
        )
        return result

    # ---- resources --------------------------------------------------------

    def _resources_list(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        _no_cursor(params)
        return {
            "resources": [
                {
                    "uri": "relic://data-dictionary",
                    "name": "data-dictionary",
                    "title": "Data dictionary",
                    "description": "Every table and column in the legacy system, in plain English.",
                    "mimeType": "text/markdown",
                }
            ]
        }

    def _templates_list(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        _no_cursor(params)
        return {
            "resourceTemplates": [
                {
                    "uriTemplate": "relic://tables/{table}",
                    "name": "table",
                    "title": "Table definition",
                    "description": "Column list and meanings for one legacy table.",
                    "mimeType": "application/json",
                }
            ]
        }

    def _resources_read(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise RPCError(INVALID_PARAMS, "resources/read needs a uri")
        if uri == "relic://data-dictionary":
            return {
                "contents": [{"uri": uri, "mimeType": "text/markdown", "text": dictionary_md()}]
            }
        prefix = "relic://tables/"
        if uri.startswith(prefix):
            table = uri[len(prefix) :].upper()
            if table in legacy.DICTIONARY:
                data = self.catalog.describe_table({"table": table})["tables"][0]
                return {
                    "contents": [
                        {"uri": uri, "mimeType": "application/json", "text": json.dumps(data)}
                    ]
                }
        raise RPCError(RESOURCE_NOT_FOUND, "resource not found", {"uri": uri})

    # ---- prompts ----------------------------------------------------------

    def _prompts_list(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        _no_cursor(params)
        return {
            "prompts": [
                {
                    "name": "order_investigation",
                    "title": "Investigate an order",
                    "description": "Check an order's status, what is unshipped and why.",
                    "arguments": [
                        {"name": "order_id", "description": "Order number", "required": True}
                    ],
                }
            ]
        }

    def _prompts_get(self, params: dict[str, Any], session: Session) -> dict[str, Any]:
        if params.get("name") != "order_investigation":
            raise RPCError(INVALID_PARAMS, f"unknown prompt: {params.get('name')}")
        order_id = (params.get("arguments") or {}).get("order_id")
        if not order_id:
            raise RPCError(INVALID_PARAMS, "missing argument: order_id")
        text = (
            f"Look up order {order_id} with get_order. Say what has shipped and what has not. "
            "For any backordered line, check whether the item is in stock now and say whether "
            "the backorder can ship today. Then pull the customer with get_customer and note "
            "if the account is on credit hold, because that blocks shipping."
        )
        return {
            "description": "Investigate an order",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _no_cursor(params: dict[str, Any]) -> None:
    # Every list fits in one page, so the only valid cursor is no cursor.
    if params.get("cursor") is not None:
        raise RPCError(INVALID_PARAMS, "invalid cursor")


def dictionary_md() -> str:
    parts = ["# Legacy order system: data dictionary", ""]
    for table, cols in legacy.DICTIONARY.items():
        parts += [f"## {table}", "", cols["_table"], "", "| column | meaning |", "|---|---|"]
        parts += [f"| {c} | {m} |" for c, m in cols.items() if c != "_table"]
        parts.append("")
    return "\n".join(parts)
