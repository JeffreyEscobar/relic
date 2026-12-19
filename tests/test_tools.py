"""The typed tools on the fixed-seed database. Exact values are deliberate."""

from __future__ import annotations

from pathlib import Path

import pytest

from relic import legacy
from relic.tools import Catalog, ToolError


@pytest.fixture(scope="module")
def cat(db_path: Path) -> Catalog:
    return Catalog(str(db_path))


def test_seed_is_stable(db_path: Path) -> None:
    con = legacy.connect_readonly(db_path)
    counts = [
        con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("CUSTMAST", "ITEMMAST", "ORDHDR", "ORDLIN")
    ]
    assert counts[0] == 180 and counts[1] == 120
    assert counts[2] > 1500 and counts[3] > counts[2]


def test_find_customers_decodes_status(cat: Catalog) -> None:
    res = cat.call("find_customers", {"state": "OH", "status": "credit_hold", "limit": 3})
    first = res["customers"][0]
    assert first == {
        "customer_id": "005150",
        "name": "NORTHERN ELECTRIC MOTOR CORP",
        "city": "DAYTON",
        "state": "OH",
        "status": "credit_hold",
    }


def test_customer_id_is_padded(cat: Catalog) -> None:
    assert cat.call("get_customer", {"customer_id": "5150"})["customer_id"] == "005150"
    assert cat.call("get_customer", {"customer_id": "#005150"})["customer_id"] == "005150"


def test_get_order_translates_legacy_fields(cat: Catalog) -> None:
    order = cat.call("get_order", {"order_id": 102038})
    assert order["status"] == "backordered"
    assert order["ordered"] == "1997-03-03"
    assert order["shipped"] is None
    line = order["lines"][0]
    assert line["qty_backordered"] == line["qty_ordered"] - line["qty_shipped"] == 48
    assert isinstance(line["unit_price"], float)


def test_list_orders_filters_by_date(cat: Catalog) -> None:
    res = cat.call(
        "list_orders", {"from_date": "1998-06-01", "to_date": "1998-06-30", "limit": 100}
    )
    assert res["orders"]
    assert all("1998-06-01" <= o["ordered"] <= "1998-06-30" for o in res["orders"])


def test_impossible_date_is_a_tool_error(cat: Catalog) -> None:
    with pytest.raises(ToolError, match="not a real date"):
        cat.call("list_orders", {"from_date": "1998-02-30"})


def test_missing_records_say_what_to_do_next(cat: Catalog) -> None:
    with pytest.raises(ToolError, match="find_customers"):
        cat.call("get_customer", {"customer_id": "999999"})


def test_describe_table_never_hides_the_restriction(cat: Catalog) -> None:
    cols = cat.call("describe_table", {"table": "CUSTMAST"})["tables"][0]["columns"]
    tax = next(c for c in cols if c["name"] == "TAX_ID")
    assert "Restricted" in tax["meaning"]


def test_tools_never_return_tax_ids(cat: Catalog, db_path: Path) -> None:
    tax_ids = {
        r[0] for r in legacy.connect_readonly(db_path).execute("SELECT TAX_ID FROM CUSTMAST")
    }
    blob = str(cat.call("get_customer", {"customer_id": "5150"}))
    blob += str(cat.call("find_customers", {"limit": 50}))
    assert not any(t in blob for t in tax_ids)
