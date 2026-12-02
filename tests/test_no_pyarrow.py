"""The desk reads its archive with DuckDB and numpy alone.

pyarrow used to carry two small tables into DuckDB and a panel's rows out of it. It was 84 MB of the
Windows app for that. A developer's environment may still have it installed, so these tests take it
away, and one reads the package's source for the calls that would bring it back.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np

import vaalstreet
from vaalstreet import db
from vaalstreet.panel import CORE, LEGS, Panel


def test_no_module_of_the_package_asks_for_arrow():
    asks = re.compile(r"pyarrow|to_arrow|fetch_arrow|\.arrow\(|record_batch|\.df\(\)|\.pl\(\)")
    found = [f"{path.name}:{n}" for path in sorted(Path(vaalstreet.__file__).parent.glob("*.py"))
             for n, line in enumerate(path.read_text().splitlines(), 1) if asks.search(line)]
    assert not found, f"these lines need pyarrow (or pandas, or polars) in the frozen app: {found}"


def test_a_connection_and_a_panel_need_no_pyarrow(archive_root, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyarrow", None)  # `import pyarrow` fails from here on
    con = db.connect(archive_root, "poe1")
    assert con.execute("SELECT count(*) FROM known_items").fetchone()[0] > 0
    assert con.execute("SELECT count(*) FROM leagues WHERE family IS NOT NULL").fetchone()[0] > 0
    panel = Panel.load(con, "New", CORE + LEGS)
    assert np.isfinite(panel.data["price"]).any() and np.isfinite(panel.bridge).all()


def test_a_panel_lists_items_in_the_order_the_archive_first_names_them(archive_root):
    """The order of a panel's items decides every tie between equal figures further on, so it must
    not depend on how the rows are fetched: it is the order in which the archive first names them.

    The loader reads each row's item as a hash and sorts by it on the way, so the order it must not
    fall back to is the order of the hashes, which this checks. (In this small archive every item
    trades from the first hour, so the archive's order is also the alphabet's; on a real archive it is
    not, and the two loaders were compared there array by array when pyarrow was removed.)"""
    con = db.connect(archive_root, "poe1")
    for league in ("New", "Standard"):
        rows = con.execute("SELECT item FROM prices WHERE league = ?", [league]).fetchall()
        first_named = list(dict.fromkeys(r[0] for r in rows))
        by_hash = [r[0] for r in con.execute(
            "SELECT item FROM (SELECT DISTINCT item FROM prices WHERE league = ?) ORDER BY hash(item)", [league]
        ).fetchall()]
        assert len(first_named) >= 3 and first_named != by_hash, "the check needs the two orders to differ"
        assert Panel.load(con, league).items == first_named
        # Leaving items out keeps the others in their order.
        some = Panel.load(con, league, min_value=1.0).items
        assert some == [i for i in first_named if i in set(some)]


def test_a_missing_price_is_nan_not_a_number(archive_root):
    """NULL in the archive (no print in that market that hour) must stay "no price" in the arrays."""
    con = db.connect(archive_root, "poe1")
    nulls = con.execute("SELECT count(*) FROM prices WHERE league = 'New' AND b_price IS NULL").fetchone()[0]
    total = con.execute("SELECT count(*) FROM prices WHERE league = 'New'").fetchone()[0]
    panel = Panel.load(con, "New", ("price", "b_price"))
    cells = panel.data["b_price"].size
    # Every cell without a row, and every row with a NULL, is NaN; nothing else is.
    assert int(np.isnan(panel.data["b_price"]).sum()) == (cells - total) + nulls
