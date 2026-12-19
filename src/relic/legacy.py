"""The legacy system: an order-entry database in the style of a 1990s AS/400 shop.

Nothing here is meant to be pleasant. Table and column names are cryptic, text
columns are fixed-width and space-padded, dates are ``YYYYMMDD`` integers with
``0`` meaning "none", money is stored in cents, and status is a one-letter code.
That is the point: the MCP server's job is to hide all of it from the model.

The data is generated from a fixed seed, so every checkout gets the same rows
and tests can assert on exact values.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SEED = 1997

SCHEMA = """
CREATE TABLE CUSTMAST (
    CUST_NO   CHAR(6)  PRIMARY KEY,   -- zero-padded, e.g. '004211'
    CUST_NM   CHAR(30) NOT NULL,      -- upper case, right-padded with spaces
    ADDR_1    CHAR(30),
    CITY      CHAR(20),
    ST        CHAR(2),
    ZIP       CHAR(5),
    PHONE     CHAR(10),               -- digits only
    TAX_ID    CHAR(9),                -- sensitive: never leaves the server
    CR_LMT    INTEGER,                -- credit limit in cents
    STAT_CD   CHAR(1),                -- A active, I inactive, H credit hold
    OPEN_DT   INTEGER                 -- YYYYMMDD
);
CREATE TABLE ITEMMAST (
    ITEM_NO   CHAR(8)  PRIMARY KEY,   -- e.g. 'BRG-0042'
    ITEM_DESC CHAR(40) NOT NULL,      -- abbreviated, upper case, padded
    UOM       CHAR(2),                -- EA each, BX box, CS case, FT foot
    LIST_PRC  INTEGER,                -- cents per UOM
    QOH       INTEGER,                -- quantity on hand
    DISC_FLG  CHAR(1)                 -- Y discontinued, N active
);
CREATE TABLE ORDHDR (
    ORD_NO    INTEGER  PRIMARY KEY,
    CUST_NO   CHAR(6)  NOT NULL REFERENCES CUSTMAST(CUST_NO),
    ORD_DT    INTEGER  NOT NULL,      -- YYYYMMDD
    SHIP_DT   INTEGER  NOT NULL,      -- YYYYMMDD, 0 = not shipped
    STAT_CD   CHAR(1)  NOT NULL,      -- O open, S shipped, B backordered, X cancelled, H on hold
    PO_NO     CHAR(15),               -- customer PO, padded, often blank
    SLSREP    CHAR(3)                 -- sales rep initials
);
CREATE TABLE ORDLIN (
    ORD_NO    INTEGER  NOT NULL REFERENCES ORDHDR(ORD_NO),
    LIN_NO    INTEGER  NOT NULL,
    ITEM_NO   CHAR(8)  NOT NULL REFERENCES ITEMMAST(ITEM_NO),
    QTY_ORD   INTEGER  NOT NULL,
    QTY_SHP   INTEGER  NOT NULL,
    UNIT_PRC  INTEGER  NOT NULL,      -- cents, price at time of order
    PRIMARY KEY (ORD_NO, LIN_NO)
);
CREATE INDEX ORDHDR_CUST ON ORDHDR(CUST_NO);
CREATE INDEX ORDHDR_DT ON ORDHDR(ORD_DT);
"""

CUSTOMER_STATUS = {"A": "active", "I": "inactive", "H": "credit_hold"}
ORDER_STATUS = {
    "O": "open",
    "S": "shipped",
    "B": "backordered",
    "X": "cancelled",
    "H": "on_hold",
}
UNITS = {"EA": "each", "BX": "box", "CS": "case", "FT": "foot"}

# Plain-English meaning of every column, served as the data dictionary.
DICTIONARY: dict[str, dict[str, str]] = {
    "CUSTMAST": {
        "_table": "Customer master. One row per customer account.",
        "CUST_NO": "Customer number, 6 digits, zero-padded text.",
        "CUST_NM": "Customer name, upper case, padded to 30 characters.",
        "ADDR_1": "Street address.",
        "CITY": "City.",
        "ST": "Two-letter US state code.",
        "ZIP": "Five-digit ZIP code.",
        "PHONE": "Phone number, 10 digits, no punctuation.",
        "TAX_ID": "Federal tax ID. Restricted: the server refuses to read it.",
        "CR_LMT": "Credit limit in cents.",
        "STAT_CD": "Account status: A active, I inactive, H credit hold.",
        "OPEN_DT": "Date the account was opened, YYYYMMDD integer.",
    },
    "ITEMMAST": {
        "_table": "Item master. One row per stocked part.",
        "ITEM_NO": "Part number, e.g. BRG-0042.",
        "ITEM_DESC": "Abbreviated description, upper case, padded to 40 characters.",
        "UOM": "Unit of measure: EA each, BX box, CS case, FT foot.",
        "LIST_PRC": "List price in cents per unit of measure.",
        "QOH": "Quantity on hand.",
        "DISC_FLG": "Y if the part is discontinued.",
    },
    "ORDHDR": {
        "_table": "Order header. One row per sales order.",
        "ORD_NO": "Order number.",
        "CUST_NO": "Customer number (CUSTMAST.CUST_NO).",
        "ORD_DT": "Order date, YYYYMMDD integer.",
        "SHIP_DT": "Ship date, YYYYMMDD integer. 0 means it has not shipped.",
        "STAT_CD": "O open, S shipped, B backordered, X cancelled, H on hold.",
        "PO_NO": "Customer purchase order number, padded, often blank.",
        "SLSREP": "Sales rep initials.",
    },
    "ORDLIN": {
        "_table": "Order lines. One row per item on an order.",
        "ORD_NO": "Order number (ORDHDR.ORD_NO).",
        "LIN_NO": "Line number within the order, from 1.",
        "ITEM_NO": "Part number (ITEMMAST.ITEM_NO).",
        "QTY_ORD": "Quantity ordered.",
        "QTY_SHP": "Quantity shipped so far.",
        "UNIT_PRC": "Unit price in cents at the time of the order.",
    },
}

# Columns the server will never return, whatever the query looks like.
RESTRICTED_COLUMNS = {("CUSTMAST", "TAX_ID")}

_FIRST = [
    "ACME",
    "BUCKEYE",
    "CARDINAL",
    "DELTA",
    "EAGLE",
    "FORTUNE",
    "GRANITE",
    "HARBOR",
    "IRON CITY",
    "JUNCTION",
    "KEYSTONE",
    "LAKESHORE",
    "MIDWAY",
    "NORTHERN",
    "OHIO VALLEY",
    "PIONEER",
    "QUALITY",
    "RIVERSIDE",
    "SUMMIT",
    "TRI-STATE",
    "UNITED",
    "VALLEY",
    "WESTERN",
    "ALLIED",
    "BLUE RIDGE",
]
_LAST = [
    "MACHINE",
    "TOOL & DIE",
    "FABRICATION",
    "HYDRAULICS",
    "SUPPLY",
    "MFG",
    "WELDING",
    "PUMP & VALVE",
    "CONVEYOR",
    "ELECTRIC MOTOR",
    "PLASTICS",
    "FOUNDRY",
]
_SUFFIX = ["INC", "CO", "LLC", "CORP", "INC", "CO"]
_PLACES = [
    ("COLUMBUS", "OH", "432"),
    ("DAYTON", "OH", "454"),
    ("TOLEDO", "OH", "436"),
    ("AKRON", "OH", "443"),
    ("PITTSBURGH", "PA", "152"),
    ("ERIE", "PA", "165"),
    ("FORT WAYNE", "IN", "468"),
    ("INDIANAPOLIS", "IN", "462"),
    ("DETROIT", "MI", "482"),
    ("GRAND RAPIDS", "MI", "495"),
    ("LOUISVILLE", "KY", "402"),
    ("WHEELING", "WV", "260"),
]
_STREETS = ["INDUSTRIAL PKWY", "MAIN ST", "RIVER RD", "COMMERCE DR", "RAILROAD AVE", "MILL ST"]
_ITEM_FAMILIES = [
    ("BRG", "BRG BALL {n} 2RS", "EA", 380, 2900),
    ("BLT", "BELT V {n} SECT B", "EA", 900, 4100),
    ("HOS", "HOSE HYD 1/2IN {n}PSI", "FT", 210, 960),
    ("FST", "SCREW HEX CAP 3/8-16 X {n}", "BX", 1100, 5200),
    ("FIL", "FILTER HYD RTN {n} MIC", "EA", 1400, 6900),
    ("SEL", "SEAL OIL {n}MM NBR", "EA", 120, 1100),
    ("CHN", "CHAIN ROLLER #{n} 10FT", "EA", 2600, 9800),
    ("LUB", "GREASE EP2 {n}OZ TUBE", "CS", 4200, 11900),
]
_REPS = ["DWK", "JMR", "LTS", "BGH", "RPA"]


def _pad(text: str, width: int) -> str:
    return text[:width].ljust(width)


def _ymd(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def build(path: Path | str) -> Path:
    """Create a fresh database at ``path`` (replacing any existing file)."""

    path = Path(path)
    if path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)
    con = sqlite3.connect(path)
    try:
        con.executescript(SCHEMA)
        _fill(con, rng)
        con.commit()
    finally:
        con.close()
    return path


def _fill(con: sqlite3.Connection, rng: random.Random) -> None:
    customers: list[tuple[object, ...]] = []
    used_names: set[str] = set()
    cust_numbers = sorted(rng.sample(range(1000, 9999), 180))
    for cust in cust_numbers:
        while True:
            name = f"{rng.choice(_FIRST)} {rng.choice(_LAST)} {rng.choice(_SUFFIX)}"
            if name not in used_names:
                used_names.add(name)
                break
        city, state, zip3 = rng.choice(_PLACES)
        status = rng.choices(["A", "I", "H"], weights=[78, 14, 8])[0]
        opened = date(1986, 1, 1) + timedelta(days=rng.randrange(0, 365 * 12))
        customers.append(
            (
                f"{cust:06d}",
                _pad(name, 30),
                _pad(f"{rng.randrange(100, 9999)} {rng.choice(_STREETS)}", 30),
                _pad(city, 20),
                state,
                f"{zip3}{rng.randrange(0, 99):02d}",
                f"{rng.choice([614, 937, 419, 330, 412, 260, 317, 313, 502, 304])}"
                f"{rng.randrange(200, 999)}{rng.randrange(0, 9999):04d}",
                f"{rng.randrange(100, 899)}{rng.randrange(10, 99)}{rng.randrange(1000, 9999)}",
                rng.choice([250000, 500000, 1000000, 2500000, 5000000]),
                status,
                _ymd(opened),
            )
        )
    con.executemany("INSERT INTO CUSTMAST VALUES (?,?,?,?,?,?,?,?,?,?,?)", customers)

    items: list[tuple[object, ...]] = []
    for prefix, template, uom, low, high in _ITEM_FAMILIES:
        for k in range(1, 16):
            size = rng.choice([6204, 6205, 40, 50, 1500, 3000, 2, 3, 10, 25, 60, 80, 14, 16])
            items.append(
                (
                    f"{prefix}-{k * 7:04d}",
                    _pad(template.format(n=size), 40),
                    uom,
                    rng.randrange(low, high),
                    rng.choice([0, 0, 3, 12, 40, 75, 150, 600]),
                    "Y" if rng.random() < 0.08 else "N",
                )
            )
    con.executemany("INSERT INTO ITEMMAST VALUES (?,?,?,?,?,?)", items)

    order_no = 100000
    headers: list[tuple[object, ...]] = []
    lines: list[tuple[object, ...]] = []
    end = date(1998, 6, 30)
    for cust_row in customers:
        cust_no = str(cust_row[0])
        for _ in range(rng.randrange(2, 22)):
            order_no += rng.randrange(1, 4)
            ordered = date(1995, 1, 2) + timedelta(
                days=rng.randrange(0, (end - date(1995, 1, 2)).days)
            )
            status = rng.choices(["S", "O", "B", "X", "H"], weights=[70, 9, 9, 7, 5])[0]
            if cust_row[9] == "H" and status == "O":
                status = "H"
            shipped = _ymd(ordered + timedelta(days=rng.randrange(1, 12))) if status == "S" else 0
            po = rng.choice(
                ["", "", f"PO{rng.randrange(10000, 99999)}", f"{rng.randrange(1000, 9999)}-A"]
            )
            headers.append(
                (order_no, cust_no, _ymd(ordered), shipped, status, _pad(po, 15), rng.choice(_REPS))
            )
            for line_no, item in enumerate(rng.sample(items, rng.randrange(1, 6)), start=1):
                qty = rng.choice([1, 2, 4, 5, 10, 12, 20, 50, 100])
                if status == "S":
                    shipped_qty = qty
                elif status == "B":
                    shipped_qty = rng.randrange(0, qty) if qty > 1 else 0
                else:
                    shipped_qty = 0
                price = int(int(str(item[3])) * rng.choice([1.0, 1.0, 0.95, 0.9, 0.85]))
                lines.append((order_no, line_no, item[0], qty, shipped_qty, price))
    con.executemany("INSERT INTO ORDHDR VALUES (?,?,?,?,?,?,?)", headers)
    con.executemany("INSERT INTO ORDLIN VALUES (?,?,?,?,?,?)", lines)


def connect_readonly(path: Path | str) -> sqlite3.Connection:
    """Open the database read-only at the SQLite level (``mode=ro``).

    This is the first of three layers that keep the model from changing data.
    The other two live in :mod:`relic.sqlguard`.
    """

    uri = f"file:{Path(path).resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def decode_date(value: int | None) -> str | None:
    """``19970314`` -> ``'1997-03-14'``; ``0`` or ``None`` -> ``None``."""

    if not value:
        return None
    text = f"{int(value):08d}"
    return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def encode_date(iso: str) -> int:
    """``'1997-03-14'`` -> ``19970314``. Raises ``ValueError`` on a bad date."""

    return _ymd(date.fromisoformat(iso))


def cents(value: int | None) -> float | None:
    return None if value is None else round(value / 100, 2)
