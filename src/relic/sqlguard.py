"""Guardrails for the ``run_sql`` tool.

Letting a model write SQL against a production system is the riskiest thing this
server does, so it is fenced three ways:

1. The connection is opened with ``mode=ro``. SQLite itself refuses writes.
2. An authorizer callback runs on every statement SQLite compiles. It allows
   reads and a short list of functions, and denies everything else, including
   ``ATTACH``, ``PRAGMA`` and any read of a restricted column such as
   ``CUSTMAST.TAX_ID``. This works on the parsed statement, so tricks like
   comments, odd casing or ``SELECT`` wrapped around a CTE do not get past it.
3. A progress handler aborts any query that runs longer than the time budget,
   and results are cut at a row cap.

The text checks at the top of :func:`check_sql` exist only to give the model a
clear error message. Security comes from 1 to 3.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from relic.legacy import RESTRICTED_COLUMNS

MAX_ROWS = 200
TIME_BUDGET_S = 2.0

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
_ALLOWED_FUNCTIONS = {
    "count",
    "sum",
    "avg",
    "min",
    "max",
    "total",
    "group_concat",
    "abs",
    "round",
    "length",
    "lower",
    "upper",
    "trim",
    "rtrim",
    "ltrim",
    "substr",
    "substring",
    "replace",
    "instr",
    "coalesce",
    "ifnull",
    "nullif",
    "cast",
    "printf",
    "format",
    "date",
    "strftime",
    "julianday",
    "like",
    "glob",
    "iif",
}
_LEADING = re.compile(r"^\s*(--[^\n]*\n\s*|/\*.*?\*/\s*)*", re.S)


class SQLRejected(ValueError):
    """The query was refused before or during execution. The message is model-facing."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int


def check_sql(sql: str) -> str:
    """Cheap text checks that produce helpful errors. Returns the stripped query."""

    body = _LEADING.sub("", sql).strip().rstrip(";").strip()
    if not body:
        raise SQLRejected("empty query")
    if ";" in body:
        raise SQLRejected("one statement per call: remove the extra ';'")
    first = body.split(None, 1)[0].upper()
    if first not in {"SELECT", "WITH"}:
        raise SQLRejected(f"only SELECT queries are allowed, got {first}")
    return body


class _Authorizer:
    def __init__(self, restricted: Iterable[tuple[str, str]]) -> None:
        self.restricted = {(t.upper(), c.upper()) for t, c in restricted}
        self.denied: str | None = None

    def __call__(
        self, action: int, arg1: str | None, arg2: str | None, db: str | None, trigger: str | None
    ) -> int:
        if action not in _ALLOWED_ACTIONS:
            self.denied = f"operation not allowed (sqlite action {action})"
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            if (str(arg1).upper(), str(arg2).upper()) in self.restricted:
                self.denied = f"column {arg1}.{arg2} is restricted"
                return sqlite3.SQLITE_DENY
            if db not in ("main", None):
                self.denied = f"database {db!r} is not readable"
                return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() not in _ALLOWED_FUNCTIONS:
            self.denied = f"function {arg2}() is not allowed"
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK


def run_readonly(
    con: sqlite3.Connection,
    sql: str,
    params: Iterable[Any] = (),
    *,
    max_rows: int = MAX_ROWS,
    time_budget_s: float = TIME_BUDGET_S,
    restricted: Iterable[tuple[str, str]] = RESTRICTED_COLUMNS,
) -> QueryResult:
    """Run one guarded SELECT and return at most ``max_rows`` rows."""

    body = check_sql(sql)
    authorizer = _Authorizer(restricted)
    deadline = time.monotonic() + time_budget_s
    started = time.perf_counter()

    def progress() -> int:
        return 1 if time.monotonic() > deadline else 0

    con.set_authorizer(authorizer)
    con.set_progress_handler(progress, 10_000)
    try:
        cursor = con.execute(body, tuple(params))
        fetched = cursor.fetchmany(max_rows + 1)
    except sqlite3.DatabaseError as exc:
        if authorizer.denied:
            raise SQLRejected(authorizer.denied) from exc
        if "interrupted" in str(exc):
            raise SQLRejected(f"query ran longer than {time_budget_s:g}s and was stopped") from exc
        raise SQLRejected(f"SQLite error: {exc}") from exc
    finally:
        con.set_authorizer(None)
        con.set_progress_handler(None, 0)

    columns = [d[0] for d in cursor.description or []]
    truncated = len(fetched) > max_rows
    rows = [list(r) for r in fetched[:max_rows]]
    rows = [[v.rstrip() if isinstance(v, str) else v for v in row] for row in rows]
    return QueryResult(columns, rows, truncated, int((time.perf_counter() - started) * 1000))
