"""Snapshots of your stash, taken when you ask, valued at their own hour and kept as they were.

Known answers come from the synthetic archive (tests/conftest.py). In the New league the test orb's
price swings 5% on a 12-hour cycle, so its fair value two days before the last hour differs from the
one at the last hour; the Divine price rises a quarter Chaos an hour, so it differs too.
"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from conftest import CARD, HOUR, ITEM, NEW, OLD, call
from vaalstreet import check, wealth
from vaalstreet.desk import Desk
from vaalstreet.ledger import _SCHEMA, Ledger

DAY = 24 * HOUR


@pytest.fixture(scope="module")
def desks(archive_root):
    """The New league's desk at its last hour, and the one that stood 50 hours before."""
    from vaalstreet.db import connect

    con = connect(archive_root)
    late = Desk.build(con, NEW, root=archive_root)
    early = Desk.build(con, NEW, root=archive_root, as_of=late.as_of - 50 * HOUR)
    yield early, late
    con.close()


def _app(archive_root, tmp_path, clock=None):
    from vaalstreet.server import App

    app = App(archive_root, sync=False)
    app.ledger = Ledger(tmp_path, clock=clock)
    return app


def test_a_snapshot_is_valued_at_its_own_hour_and_never_again(desks, tmp_path):
    early, late = desks
    assert early.fair(ITEM) != pytest.approx(late.fair(ITEM), rel=1e-3) and early.bridge < late.bridge
    ledger = Ledger(tmp_path)
    ledger.set_stash(NEW, ITEM, 100)
    ledger.add_trade(NEW, ITEM, "buy", 10, 9.0)
    first = wealth.take(ledger, early, "before the map")
    stored = ledger.snapshot(first)
    # Valued with the desk as it stood at its hour, and with the Stash page's own numbers.
    assert stored["hour"] == early.as_of and stored["bridge"] == pytest.approx(early.bridge, rel=1e-5)
    assert stored["stash"] == {ITEM: [100.0, pytest.approx(early.fair(ITEM), rel=1e-5)]}
    assert stored["stash_value"] == check.stash_value(early, {ITEM: 100})["total"]["value"]
    assert stored["kind"] == "manual" and stored["note"] == "before the map" and stored["not_recounted"] == 0
    # The stash is the one picture: no positions, no profit figures.
    assert stored["positions"] == {} and stored["positions_value"] is None
    assert stored["realized"] is None and stored["loot"] is None

    # Later hours, new prices and a changed stash change nothing that was stored.
    ledger.set_stash(NEW, ITEM, 50)
    ledger.add_trade(NEW, ITEM, "sell", 6, 20.0)
    second = wealth.take(ledger, late)
    assert ledger.snapshot(first) == stored
    again = ledger.snapshot(second)
    assert again["stash"][ITEM][1] == pytest.approx(late.fair(ITEM), rel=1e-5)
    assert again["known"] == {} and again["stash_value"] == pytest.approx(50 * late.fair(ITEM), rel=1e-4)
    rows = wealth.chart_rows(ledger, NEW)
    assert [r["id"] for r in rows] == [first, second] and rows[0]["value"] == stored["stash_value"]
    assert rows[0]["change"] is None and rows[1]["change"] == pytest.approx(again["stash_value"] - stored["stash_value"])


def test_the_rate_between_two_snapshots_uses_only_what_they_stored(tmp_path):
    """Known answers with a clock the test sets. 1,000 Chaos at a Divine of 100 (10 Divines), then four hours
    later 1,200 Chaos at a Divine of 150 (8 Divines): +200 Chaos is +50 Chaos an hour, but -2 Divines is -0.5
    Divines an hour; the rate in Divines turns each end at its own Divine price, so the two can disagree. A
    third ten minutes later gets no rate: under a quarter of an hour."""
    now = [0]
    ledger = Ledger(tmp_path, clock=lambda: now[0])

    def add(t, value, bridge):
        now[0] = t
        return ledger.add_snapshot("L", t, stash={"orb": [1, value]}, known={}, bridge=bridge, stash_value=value)

    add(HOUR, 1000.0, 100.0)
    add(5 * HOUR, 1200.0, 150.0)
    add(5 * HOUR + 600, 1210.0, 150.0)
    first, second, third = wealth.chart_rows(ledger, "L")
    assert first["per_hour"] is None and first["hours"] is None
    assert second["hours"] == 4 and second["change"] == 200 and second["per_hour"] == 50
    assert second["change_divine"] == pytest.approx(-2) and second["per_hour_divine"] == pytest.approx(-0.5)
    assert third["change"] == 10 and third["per_hour"] is None and third["per_hour_divine"] is None
    # A snapshot of an earlier version with no Divine price has a change in Chaos and none in Divines.
    now[0] = 9 * HOUR
    ledger.add_snapshot("L", 9 * HOUR, stash={}, known={}, bridge=None, stash_value=1300.0)
    last = wealth.chart_rows(ledger, "L")[-1]
    assert last["per_hour"] == pytest.approx(90 / (4 - 1 / 6)) and last["per_hour_divine"] is None


def test_items_no_longer_held_keep_a_price(desks, tmp_path):
    """A card held at the first snapshot and gone by the second is priced at the second (in `known`)."""
    early, late = desks
    ledger = Ledger(tmp_path)
    ledger.set_stash_many(NEW, {ITEM: 10, CARD: 3})
    wealth.take(ledger, early)
    ledger.set_stash(NEW, CARD, 0)
    second = ledger.snapshot(wealth.take(ledger, late, left="keep"))
    assert set(second["stash"]) == {ITEM} and second["not_recounted"] == 1, "the orb was carried over"
    assert second["known"] == {CARD: pytest.approx(late.fair(CARD), rel=1e-5)}


def test_snapshots_are_taken_only_when_you_ask(archive_root, tmp_path):
    """No hourly snapshot any more: no setting for it, and nothing the sync runs after a new hour takes one."""
    from vaalstreet import ledger as ledger_module

    app = _app(archive_root, tmp_path)
    app.ledger.set_stash(NEW, ITEM, 100)
    assert "auto_snapshots" not in ledger_module.SETTINGS and "auto_snapshots" not in app.settings()
    assert not hasattr(app, "_auto_snapshots") and not hasattr(app, "_after_refresh")
    app._warm()  # what the sync runs after a new hour
    assert app.ledger.snapshots(NEW) == []
    with pytest.raises(Exception, match="unknown setting"):
        app.api_post("/api/settings", {"auto_snapshots": 1})


def test_no_snapshot_during_a_rehearsal_and_the_real_file_is_unchanged(archive_root, tmp_path):
    app = _app(archive_root, tmp_path)
    real = app.ledger
    real.set_stash(NEW, ITEM, 100)
    wealth.take(real, app.desk(NEW))
    app.start_rehearsal({"league": NEW, "start_day": 1})
    digest = hashlib.sha256(real.path.read_bytes()).hexdigest()
    app.api_stash_post({"league": NEW, "item": ITEM, "units": 7})  # a practice stash: it has no wealth to chart
    with pytest.raises(Exception, match="pause during a practice run"):
        app.api_post("/api/snapshot", {"league": NEW})
    assert app.api_snapshots({})["paused"] is True and app.api_snapshots({})["rows"] == []
    stash = app.api_stash({"league": NEW})
    # The practice ledger has no snapshot, so its round has nothing to recount and there is no "last snapshot".
    assert stash["round"]["paused"] is True and stash["round"]["not_recounted"] == 0 and stash["last"] is None
    assert app.ledger.practice.snapshots(NEW) == []
    app.stop_rehearsal()
    assert hashlib.sha256(real.path.read_bytes()).hexdigest() == digest
    assert len(real.snapshots(NEW)) == 1 and real.stash(NEW) == {ITEM: 100}


def test_an_older_ledger_file_opens_and_takes_snapshots(desks, tmp_path):
    # A ledger file from before snapshots existed: today's schema without their table.
    old = _SCHEMA.split("CREATE TABLE IF NOT EXISTS snapshots")[0]
    db = sqlite3.connect(tmp_path / "desk.sqlite")
    db.executescript(old)
    db.execute("INSERT INTO stash VALUES (?, ?, 4, 1)", (NEW, ITEM))
    db.commit()
    db.close()
    ledger = Ledger(tmp_path)
    assert ledger.stash(NEW) == {ITEM: 4} and ledger.snapshots(NEW) == []
    new = wealth.take(ledger, desks[1])
    assert Ledger(tmp_path).snapshot(new)["stash"][ITEM][0] == 4


def test_snapshots_of_earlier_versions_stay_as_they_were(archive_root, desks, tmp_path):
    """A file from the version before: hourly automatic snapshots with the ledger's positions and profit in
    them, one taken by hand, and the hourly setting stored. Opening it adds the new column and changes no
    row; the snapshots are listed and compared like new ones, and a new one can be taken after them."""
    early, late = desks
    db = sqlite3.connect(tmp_path / "desk.sqlite")
    db.executescript(_SCHEMA)  # the base schema has the snapshots table without `not_recounted`
    insert = ("INSERT INTO snapshots(league, t, hour, kind, note, bridge, stash, positions, known, stash_value,"
              " positions_value, stash_unpriced, positions_unpriced, realized, loot) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    db.execute(insert, (NEW, 1000, early.as_of - HOUR, "auto", "", 150.0, f'{{"{ITEM}": [10, 9.5]}}',
                        f'{{"{CARD}": [2, 40.0]}}', "{}", 95.0, 80.0, 0, 0, 12.5, 3.0))
    db.execute(insert, (NEW, 1000 + HOUR, early.as_of, "auto", "", 151.0, f'{{"{ITEM}": [12, 9.6]}}',
                        "{}", f'{{"{CARD}": 41.0}}', 115.2, 0.0, 0, 0, 20.0, 3.0))
    db.execute(insert, (NEW, 1000 + 2 * HOUR, early.as_of, "manual", "by hand", 151.0, f'{{"{ITEM}": [12, 9.6]}}',
                        "{}", "{}", 115.2, None, 0, 0, None, None))
    db.execute("INSERT INTO settings VALUES ('auto_snapshots', '1.0')")
    db.commit()
    before = db.execute("SELECT * FROM snapshots ORDER BY id").fetchall()
    db.close()

    app = _app(archive_root, tmp_path)
    rows = app.api_snapshots({"league": NEW})["rows"]
    assert [r["kind"] for r in rows] == ["auto", "auto", "manual"] and [r["value"] for r in rows] == [95.0, 115.2, 115.2]
    assert all(r["not_recounted"] is None for r in rows), "earlier versions did not know: unknown, not zero"
    assert rows[1]["per_hour"] == pytest.approx(20.2) and rows[2]["per_hour"] == 0
    out = app.api_snapshot_diff({"a": rows[0]["id"], "b": rows[1]["id"]})
    assert out["gained"][0]["change"] == 2 and out["then"]["kind"] == "auto"
    app.ledger.set_stash(NEW, ITEM, 3)
    assert wealth.take(app.ledger, late) is not None and len(app.ledger.snapshots(NEW)) == 4
    assert "auto_snapshots" not in app.settings()
    app.ledger.close()

    db = sqlite3.connect(tmp_path / "desk.sqlite")
    after = db.execute("SELECT * FROM snapshots ORDER BY id").fetchall()
    assert [row[:-1] for row in after[:3]] == before and [row[-1] for row in after[:3]] == [None] * 3
    assert db.execute("SELECT value FROM settings WHERE key = 'auto_snapshots'").fetchone() == ("1.0",)
    db.close()


def test_snapshots_over_the_api(server):
    status, body = call(server + "/api/snapshot", {"league": NEW, "note": "x"})
    assert status == 400 and "nothing to picture" in body["error"]
    call(server + "/api/stash", {"league": NEW, "item": ITEM, "units": 100})
    status, body = call(server + "/api/snapshot", {"league": NEW, "note": "after a map"})
    assert status == 200 and body["snapshot"]
    status, got = call(server + f"/api/snapshots?league={NEW}")
    assert status == 200 and got["paused"] is False and set(got) == {"league", "paused", "rows"}
    [row] = got["rows"]
    assert row["note"] == "after a map" and row["kind"] == "manual" and row["value"] > 0 and row["bridge"] > 100
    assert row["not_recounted"] == 0 and row["per_hour"] is None
    assert "stash" not in row and "positions" not in row, "the chart rows carry no per-item lists"
    # The orb was not counted again: the next snapshot asks first, then does what it is told.
    status, body = call(server + "/api/snapshot", {"league": NEW})
    assert status == 409 and "not recounted" in body["error"]
    assert call(server + "/api/snapshot", {"league": NEW, "left": "nope"})[0] == 400
    status, body = call(server + "/api/snapshot", {"league": NEW, "left": "keep"})
    assert status == 200 and call(server + f"/api/snapshots?league={NEW}")[1]["rows"][-1]["not_recounted"] == 1
    status, _ = call(server + "/api/snapshot", {"delete": row["id"]})
    assert status == 200 and len(call(server + f"/api/snapshots?league={NEW}")[1]["rows"]) == 1
