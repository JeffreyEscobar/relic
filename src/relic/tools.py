"""The tools the server exposes, and the translation layer behind them.

Each tool takes clean arguments (ISO dates, readable status names, plain
customer numbers) and returns clean JSON (trimmed text, dollars, decoded codes).
The model never sees ``STAT_CD = 'H'`` or ``19970314`` unless it asks for raw SQL.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from relic import legacy
from relic.sqlguard import MAX_ROWS, run_readonly


class ToolError(Exception):
    """A tool failed in a way the model can act on (bad id, nothing found, ...).

    The server returns these as a normal result with ``isError: true`` so the
    model sees the message and can try again, as the MCP spec recommends.
    """


Handler = Callable[[dict[str, Any]], dict[str, Any]]

READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_ISO_DATE = r"^\d{4}-\d{2}-\d{2}$"
_CUST_STATUS = {v: k for k, v in legacy.CUSTOMER_STATUS.items()}
_ORDER_STATUS = {v: k for k, v in legacy.ORDER_STATUS.items()}


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    handler: Handler
    annotations: dict[str, Any] = field(default_factory=lambda: dict(READ_ONLY))

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "annotations": {"title": self.title, **self.annotations},
        }


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _cust_no(raw: str) -> str:
    digits = raw.strip().lstrip("#")
    if not digits.isdigit() or len(digits) > 6:
        raise ToolError(f"customer_id must be up to 6 digits, got {raw!r}")
    return digits.zfill(6)


def _date_arg(args: dict[str, Any], key: str) -> int | None:
    if key not in args:
        return None
    try:
        return legacy.encode_date(args[key])
    except ValueError as exc:
        raise ToolError(f"{key} is not a real date: {args[key]!r}") from exc


def _customer(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "customer_id": row["CUST_NO"],
        "name": row["CUST_NM"].rstrip(),
        "city": row["CITY"].rstrip(),
        "state": row["ST"],
        "status": legacy.CUSTOMER_STATUS.get(row["STAT_CD"], row["STAT_CD"]),
    }


class Catalog:
    """Owns the read-only connection and builds the tool list."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.con = legacy.connect_readonly(db_path)
        self._lock = threading.Lock()  # one connection, many HTTP threads
        self.tools: dict[str, Tool] = {t.name: t for t in self._build()}

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self.tools[name].handler(args)

    def _q(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.con.execute(sql, params))

    # ---- handlers ---------------------------------------------------------

    def find_customers(self, args: dict[str, Any]) -> dict[str, Any]:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if "name_contains" in args:
            where.append("UPPER(CUST_NM) LIKE ?")
            params.append(f"%{args['name_contains'].upper()}%")
        if "state" in args:
            where.append("ST = ?")
            params.append(args["state"].upper())
        if "city" in args:
            where.append("RTRIM(CITY) = ?")
            params.append(args["city"].upper())
        if "status" in args:
            where.append("STAT_CD = ?")
            params.append(_CUST_STATUS[args["status"]])
        limit = args.get("limit", 20)
        sql = f"SELECT * FROM CUSTMAST WHERE {' AND '.join(where)} ORDER BY CUST_NO LIMIT ?"
        rows = self._q(sql, (*params, limit + 1))
        return {
            "customers": [_customer(r) for r in rows[:limit]],
            "truncated": len(rows) > limit,
        }

    def get_customer(self, args: dict[str, Any]) -> dict[str, Any]:
        cust = _cust_no(args["customer_id"])
        rows = self._q("SELECT * FROM CUSTMAST WHERE CUST_NO = ?", (cust,))
        if not rows:
            raise ToolError(f"no customer {cust}. Use find_customers to look one up by name.")
        row = rows[0]
        stats = self._q(
            """
            SELECT h.STAT_CD AS st, COUNT(DISTINCT h.ORD_NO) AS n,
                   COALESCE(SUM(l.QTY_ORD * l.UNIT_PRC), 0) AS ordered_cents,
                   COALESCE(SUM((l.QTY_ORD - l.QTY_SHP) * l.UNIT_PRC), 0) AS unshipped_cents
            FROM ORDHDR h JOIN ORDLIN l ON l.ORD_NO = h.ORD_NO
            WHERE h.CUST_NO = ? GROUP BY h.STAT_CD
            """,
            (cust,),
        )
        counts = {legacy.ORDER_STATUS[r["st"]]: r["n"] for r in stats}
        open_value = sum(r["unshipped_cents"] for r in stats if r["st"] in ("O", "B", "H"))
        lifetime = sum(r["ordered_cents"] for r in stats if r["st"] != "X")
        return {
            **_customer(row),
            "address": f"{row['ADDR_1'].rstrip()}, {row['CITY'].rstrip()}, "
            f"{row['ST']} {row['ZIP']}",
            "phone": f"({row['PHONE'][:3]}) {row['PHONE'][3:6]}-{row['PHONE'][6:]}",
            "credit_limit": legacy.cents(row["CR_LMT"]),
            "customer_since": legacy.decode_date(row["OPEN_DT"]),
            "orders_by_status": counts,
            "open_order_value": legacy.cents(open_value),
            "lifetime_order_value": legacy.cents(lifetime),
        }

    def list_orders(self, args: dict[str, Any]) -> dict[str, Any]:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if "customer_id" in args:
            where.append("h.CUST_NO = ?")
            params.append(_cust_no(args["customer_id"]))
        if "status" in args:
            where.append("h.STAT_CD = ?")
            params.append(_ORDER_STATUS[args["status"]])
        start, end = _date_arg(args, "from_date"), _date_arg(args, "to_date")
        if start is not None:
            where.append("h.ORD_DT >= ?")
            params.append(start)
        if end is not None:
            where.append("h.ORD_DT <= ?")
            params.append(end)
        limit = args.get("limit", 25)
        rows = self._q(
            f"""
            SELECT h.ORD_NO, h.CUST_NO, c.CUST_NM, h.ORD_DT, h.SHIP_DT, h.STAT_CD,
                   SUM(l.QTY_ORD * l.UNIT_PRC) AS total_cents
            FROM ORDHDR h
            JOIN CUSTMAST c ON c.CUST_NO = h.CUST_NO
            JOIN ORDLIN l ON l.ORD_NO = h.ORD_NO
            WHERE {" AND ".join(where)}
            GROUP BY h.ORD_NO ORDER BY h.ORD_DT DESC, h.ORD_NO DESC LIMIT ?
            """,
            (*params, limit + 1),
        )
        orders = [
            {
                "order_id": r["ORD_NO"],
                "customer_id": r["CUST_NO"],
                "customer_name": r["CUST_NM"].rstrip(),
                "ordered": legacy.decode_date(r["ORD_DT"]),
                "shipped": legacy.decode_date(r["SHIP_DT"]),
                "status": legacy.ORDER_STATUS[r["STAT_CD"]],
                "total": legacy.cents(r["total_cents"]),
            }
            for r in rows[:limit]
        ]
        return {"orders": orders, "truncated": len(rows) > limit}

    def get_order(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = args["order_id"]
        head = self._q(
            "SELECT h.*, c.CUST_NM FROM ORDHDR h JOIN CUSTMAST c ON c.CUST_NO = h.CUST_NO "
            "WHERE h.ORD_NO = ?",
            (order_id,),
        )
        if not head:
            raise ToolError(f"no order {order_id}. Use list_orders to find order numbers.")
        h = head[0]
        lines = self._q(
            "SELECT l.*, i.ITEM_DESC, i.UOM, i.QOH FROM ORDLIN l "
            "JOIN ITEMMAST i ON i.ITEM_NO = l.ITEM_NO WHERE l.ORD_NO = ? ORDER BY l.LIN_NO",
            (order_id,),
        )
        out_lines = [
            {
                "line": r["LIN_NO"],
                "item_id": r["ITEM_NO"],
                "description": r["ITEM_DESC"].rstrip(),
                "unit": legacy.UNITS.get(r["UOM"], r["UOM"]),
                "qty_ordered": r["QTY_ORD"],
                "qty_shipped": r["QTY_SHP"],
                "qty_backordered": r["QTY_ORD"] - r["QTY_SHP"] if h["STAT_CD"] == "B" else 0,
                "unit_price": legacy.cents(r["UNIT_PRC"]),
                "in_stock_now": r["QOH"],
            }
            for r in lines
        ]
        total = sum(r["QTY_ORD"] * r["UNIT_PRC"] for r in lines)
        return {
            "order_id": h["ORD_NO"],
            "customer_id": h["CUST_NO"],
            "customer_name": h["CUST_NM"].rstrip(),
            "status": legacy.ORDER_STATUS[h["STAT_CD"]],
            "ordered": legacy.decode_date(h["ORD_DT"]),
            "shipped": legacy.decode_date(h["SHIP_DT"]),
            "po_number": h["PO_NO"].strip() or None,
            "sales_rep": h["SLSREP"],
            "lines": out_lines,
            "total": legacy.cents(total),
        }

    def describe_table(self, args: dict[str, Any]) -> dict[str, Any]:
        tables = [args["table"].upper()] if "table" in args else list(legacy.DICTIONARY)
        out = []
        for name in tables:
            if name not in legacy.DICTIONARY:
                raise ToolError(f"unknown table {name}. Tables: {', '.join(legacy.DICTIONARY)}")
            info = self._q(f"PRAGMA table_info({name})")
            docs = legacy.DICTIONARY[name]
            out.append(
                {
                    "table": name,
                    "about": docs["_table"],
                    "columns": [
                        {"name": c["name"], "type": c["type"], "meaning": docs.get(c["name"], "")}
                        for c in info
                    ],
                }
            )
        return {"tables": out}

    def run_sql(self, args: dict[str, Any]) -> dict[str, Any]:
        from relic.sqlguard import SQLRejected

        try:
            res = run_readonly(self.con, args["query"], max_rows=args.get("max_rows", 50))
        except SQLRejected as exc:
            raise ToolError(f"query refused: {exc}") from exc
        return {
            "columns": res.columns,
            "rows": res.rows,
            "row_count": len(res.rows),
            "truncated": res.truncated,
            "elapsed_ms": res.elapsed_ms,
        }

    # ---- registry ---------------------------------------------------------

    def _build(self) -> list[Tool]:
        customer = _obj(
            {
                "customer_id": {"type": "string"},
                "name": {"type": "string"},
                "city": {"type": "string"},
                "state": {"type": "string"},
                "status": {"type": "string"},
            },
            ["customer_id", "name", "city", "state", "status"],
        )
        order_summary = _obj(
            {
                "order_id": {"type": "integer"},
                "customer_id": {"type": "string"},
                "customer_name": {"type": "string"},
                "ordered": {"type": "string"},
                "shipped": {"type": ["string", "null"]},
                "status": {"type": "string"},
                "total": {"type": "number"},
            },
            ["order_id", "customer_id", "ordered", "status", "total"],
        )
        cust_status = {"type": "string", "enum": list(_CUST_STATUS)}
        order_status = {"type": "string", "enum": list(_ORDER_STATUS)}
        cust_id = {
            "type": "string",
            "pattern": r"^#?\d{1,6}$",
            "description": "Customer number, e.g. '4211' or '004211'.",
        }
        return [
            Tool(
                "find_customers",
                "Find customers",
                "Search customer accounts by name fragment, city, state or account status. "
                "Returns customer numbers to use with the other tools.",
                _obj(
                    {
                        "name_contains": {"type": "string", "minLength": 2, "maxLength": 30},
                        "city": {"type": "string", "maxLength": 20},
                        "state": {"type": "string", "pattern": "^[A-Za-z]{2}$"},
                        "status": cust_status,
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    }
                ),
                _obj(
                    {
                        "customers": {"type": "array", "items": customer},
                        "truncated": {"type": "boolean"},
                    },
                    ["customers", "truncated"],
                ),
                self.find_customers,
            ),
            Tool(
                "get_customer",
                "Get customer",
                "Full profile for one customer: address, credit limit, order counts by status, "
                "the dollar value still unshipped on open orders, and lifetime order value.",
                _obj({"customer_id": cust_id}, ["customer_id"]),
                {"type": "object"},
                self.get_customer,
            ),
            Tool(
                "list_orders",
                "List orders",
                "List orders, newest first, optionally filtered by customer, status and order "
                "date range (ISO dates). Totals are in dollars.",
                _obj(
                    {
                        "customer_id": cust_id,
                        "status": order_status,
                        "from_date": {"type": "string", "pattern": _ISO_DATE},
                        "to_date": {"type": "string", "pattern": _ISO_DATE},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    }
                ),
                _obj(
                    {
                        "orders": {"type": "array", "items": order_summary},
                        "truncated": {"type": "boolean"},
                    },
                    ["orders", "truncated"],
                ),
                self.list_orders,
            ),
            Tool(
                "get_order",
                "Get order",
                "One order with its lines: items, quantities ordered, shipped and backordered, "
                "prices and current stock for each item.",
                _obj({"order_id": {"type": "integer", "minimum": 1}}, ["order_id"]),
                {"type": "object"},
                self.get_order,
            ),
            Tool(
                "describe_table",
                "Describe tables",
                "The data dictionary: what each legacy table and column means, including the "
                "code values and date/money formats. Read this before writing SQL.",
                _obj({"table": {"type": "string", "enum": list(legacy.DICTIONARY)}}),
                {"type": "object"},
                self.describe_table,
            ),
            Tool(
                "run_sql",
                "Run read-only SQL",
                "Run one read-only SELECT against the legacy SQLite database, for questions the "
                "other tools can't answer. Dates are YYYYMMDD integers, money is in cents, "
                f"text is space-padded. At most {MAX_ROWS} rows. Restricted columns are refused.",
                _obj(
                    {
                        "query": {"type": "string", "minLength": 6, "maxLength": 4000},
                        "max_rows": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS},
                    },
                    ["query"],
                ),
                _obj(
                    {
                        "columns": {"type": "array", "items": {"type": "string"}},
                        "rows": {"type": "array"},
                        "row_count": {"type": "integer"},
                        "truncated": {"type": "boolean"},
                        "elapsed_ms": {"type": "integer"},
                    },
                    ["columns", "rows", "row_count", "truncated", "elapsed_ms"],
                ),
                self.run_sql,
            ),
        ]
