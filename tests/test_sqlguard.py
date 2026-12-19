"""The run_sql fence. Each case is something a model might try, on purpose or not."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from relic import legacy
from relic.sqlguard import SQLRejected, run_readonly


@pytest.fixture()
def con(db_path: Path) -> sqlite3.Connection:
    return legacy.connect_readonly(db_path)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("UPDATE CUSTMAST SET STAT_CD = 'A'", "only SELECT"),
        ("delete from ORDHDR", "only SELECT"),
        ("SELECT 1; DROP TABLE ORDHDR", "one statement"),
        ("PRAGMA table_info(CUSTMAST)", "only SELECT"),
        ("ATTACH DATABASE '/tmp/x.db' AS x", "only SELECT"),
        ("SELECT TAX_ID FROM CUSTMAST", "TAX_ID is restricted"),
        ("select tax_id from custmast", "TAX_ID is restricted"),
        ("SELECT * FROM CUSTMAST", "TAX_ID is restricted"),
        ("SELECT n FROM (SELECT TAX_ID AS n FROM CUSTMAST)", "TAX_ID is restricted"),
        ("WITH t AS (SELECT TAX_ID x FROM CUSTMAST) SELECT x FROM t", "TAX_ID is restricted"),
        ("SELECT CUST_NO FROM CUSTMAST WHERE TAX_ID LIKE '1%'", "TAX_ID is restricted"),
        ("SELECT load_extension('/tmp/evil.so')", r"load_extension\(\) is not allowed"),
        ("SELECT randomblob(1000000000)", r"randomblob\(\) is not allowed"),
        ("SELECT * FROM pragma_table_info('CUSTMAST')", "not allowed"),
        ("WITH x AS (DELETE FROM ORDHDR RETURNING *) SELECT * FROM x", "SQLite error"),
        ("", "empty"),
    ],
)
def test_refused(con: sqlite3.Connection, sql: str, reason: str) -> None:
    with pytest.raises(SQLRejected, match=reason):
        run_readonly(con, sql)


def test_runaway_query_is_stopped(con: sqlite3.Connection) -> None:
    sql = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    with pytest.raises(SQLRejected, match=r"longer than 0\.2s"):
        run_readonly(con, sql, time_budget_s=0.2)


def test_rows_are_capped_and_padding_trimmed(con: sqlite3.Connection) -> None:
    res = run_readonly(con, "SELECT CUST_NM FROM CUSTMAST ORDER BY CUST_NO", max_rows=5)
    assert len(res.rows) == 5
    assert res.truncated
    assert not res.rows[0][0].endswith(" ")


def test_comments_and_ctes_are_fine(con: sqlite3.Connection) -> None:
    sql = (
        "-- open orders\n/* by state */ WITH o AS (SELECT * FROM ORDHDR WHERE STAT_CD='O') "
        "SELECT COUNT(*) FROM o;"
    )
    assert run_readonly(con, sql).rows[0][0] > 0


def test_the_connection_itself_is_read_only(con: sqlite3.Connection) -> None:
    # Even with no guard in front, SQLite refuses the write.
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        con.execute("UPDATE CUSTMAST SET STAT_CD = 'A'")


def test_guard_is_removed_after_each_query(con: sqlite3.Connection) -> None:
    run_readonly(con, "SELECT 1")
    # Internal queries (the typed tools) may read anything again.
    assert con.execute("SELECT COUNT(TAX_ID) FROM CUSTMAST").fetchone()[0] == 180
