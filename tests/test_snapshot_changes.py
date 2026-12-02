"""What changed between two snapshots, item by item: the change in worth split in two honest parts, and the
change in units split into what your recorded trades explain and everything else."""

from __future__ import annotations

import pytest

from conftest import CARD, HOUR, ITEM, NEW, OTHER, call
from vaalstreet import wealth
from vaalstreet.desk import Desk
from vaalstreet.ingest import CHAOS, DIVINE
from vaalstreet.ledger import Ledger


def snap(sid, t, stash, known=None, league="L"):
    """A stored snapshot as `Ledger.snapshot` reads it back, with the stash worth the Stash page would show."""
    worth = sum(u * p for u, p in stash.values() if p is not None)
    return {"id": sid, "league": league, "t": t, "hour": t - HOUR, "kind": "manual", "note": "", "bridge": 100.0,
            "stash": stash, "positions": {}, "known": known or {}, "stash_value": worth,
            "stash_unpriced": sum(p is None for _, p in stash.values()), "not_recounted": 0}


def trade(t, item, side, units, league="L"):
    return {"t": t, "league": league, "item": item, "side": side, "units": units, "price": 1.0}


# Then: 10 orbs at 2, 4 cards at 5, 3 shards with no price. Six hours later: 15 orbs at 2.5, 2 essences at
# 10, the same 3 shards now priced at 1, and the cards sold, still priced at 6 (kept in `known`).
THEN = snap(1, 0, {"orb": [10, 2.0], "card": [4, 5.0], "shard": [3, None]})
NOW = snap(2, 6 * HOUR, {"orb": [15, 2.5], "ess": [2, 10.0], "shard": [3, 1.0]}, known={"card": 6.0})


def test_the_two_parts_add_up_to_the_change_in_worth():
    """Known answers. Orb: +5 held at 2.5 = 12.5, prices moved 10 x 0.5 = 5. Card: -4 held at 6 = -24, prices
    moved 4 x 1 = 4. Essence: +2 at 10 = 20, no earlier units so prices moved nothing. Shard: no price then,
    set apart. Worth then 20 + 20 = 40, now 37.5 + 20 = 57.5: a change of 17.5 = 8.5 held + 9 moved."""
    out = wealth.compare(THEN, NOW)
    assert out["worth_then"] == pytest.approx(40) and out["worth_now"] == pytest.approx(57.5)
    assert out["held_more"] == pytest.approx(8.5) and out["prices_moved"] == pytest.approx(9)
    assert out["held_more"] + out["prices_moved"] == pytest.approx(out["change"]) == pytest.approx(17.5)
    assert [(r["id"], r["change"], r["worth"]) for r in out["gained"]] == [("ess", 2, 20), ("orb", 5, 12.5)]
    assert [(r["id"], r["change"], r["worth"]) for r in out["lost"]] == [("card", -4, -24)]
    assert out["gained_total"] == pytest.approx(32.5) and out["lost_total"] == pytest.approx(-24)
    assert out["gained_total"] + out["lost_total"] == pytest.approx(out["held_more"])
    # The shard is listed apart, not counted as zero. Against the stored worths (40 then, 60.5 now) the
    # difference is the 17.5 counted plus the shard's 3 at its later price, which has no earlier one.
    assert out["no_price"] == [{"id": "shard", "units_then": 3, "units_now": 3, "change": 0, "traded": 0, "other": 0,
                                "missing": "then"}]
    assert NOW["stash_value"] - THEN["stash_value"] == pytest.approx(out["change"] + 3 * 1.0)
    assert out["hours"] == 6 and out["per_hour"] == pytest.approx(17.5 / 6)
    # No trade recorded: everything else is all of it.
    assert out["traded_worth"] == 0 and out["other_worth"] == pytest.approx(out["held_more"]) and out["trades"] == 0


def test_the_order_of_the_two_does_not_matter_and_bad_pairs_are_refused():
    assert wealth.compare(NOW, THEN) == wealth.compare(THEN, NOW)
    with pytest.raises(ValueError, match="two different"):
        wealth.compare(THEN, THEN)
    with pytest.raises(ValueError, match="different leagues"):
        wealth.compare(THEN, snap(3, HOUR, {}, league="M"))


def test_an_item_sold_with_no_later_price_is_set_apart():
    """The cards were sold and the later snapshot has no price for them: 'no price now', not a loss of 20."""
    out = wealth.compare(THEN, snap(2, 6 * HOUR, {"orb": [10, 2.0]}))
    assert [r["id"] for r in out["no_price"]] == ["card", "shard"] and out["no_price"][0]["missing"] == "now"
    assert out["change"] == 0 and out["lost"] == []


def test_a_farming_session_in_one_data_hour():
    """Two snapshots of the stash taken an hour apart within the same prices: all of the change is loot you hold.
    Known answer: 20 more orbs at 2 = +40 in one hour."""
    before = snap(1, 10 * HOUR, {"orb": [10, 2.0]})
    after = snap(2, 11 * HOUR, {"orb": [30, 2.0]}) | {"hour": before["hour"]}
    out = wealth.compare(before, after)
    assert out["held_more"] == 40 and out["prices_moved"] == 0 and out["per_hour"] == 40 and out["data_hours"] == 0
    assert wealth.compare(before, after | {"t": before["t"]})["per_hour"] is None, "no time passed: no rate"
    # Under a quarter of an hour apart there is no rate either: 40 in four seconds is not 36,000 an hour.
    assert wealth.compare(before, after | {"t": before["t"] + 4})["per_hour"] is None
    assert wealth.compare(before, after | {"t": before["t"] + 900})["per_hour"] == pytest.approx(160)


def test_recorded_trades_explain_part_of_the_change():
    """Known answers, at the later prices. Orbs +5: you recorded buying 8 and selling 1 between the two, so
    trades explain +7 (17.5) and everything else is -2 (-5: used, or sold without recording it). Essences +2,
    none traded: all of it is everything else (20). Cards -4, sold 4 on record: all trades (-24). An ember
    bought 3 and gone again by the later snapshot (priced at 4 in `known`): trades +3 (12), everything else
    -3 (-12). Chaos Orbs +50 at 1 and Divine Orbs -1 at 100 are not split: a trade does not say which
    currency paid. A trade at the earlier snapshot's own second came before it, and one after the later
    snapshot after it: neither counts."""
    then = snap(1, 0, {"orb": [10, 2.0], "card": [4, 5.0], CHAOS: [100, 1.0], DIVINE: [3, 100.0]})
    now = snap(2, 6 * HOUR, {"orb": [15, 2.5], "ess": [2, 10.0], CHAOS: [150, 1.0], DIVINE: [2, 100.0]},
               known={"card": 6.0, "ember": 4.0})
    trades = [trade(0, "orb", "buy", 99), trade(HOUR, "orb", "buy", 8), trade(2 * HOUR, "orb", "sell", 1),
              trade(3 * HOUR, "card", "sell", 4), trade(4 * HOUR, "ember", "buy", 3),
              trade(5 * HOUR, CHAOS, "buy", 7), trade(6 * HOUR, "ess", "buy", 0.5) | {"league": "M"},
              trade(6 * HOUR + 1, "orb", "buy", 1000)]
    out = wealth.compare(then, now, trades)
    rows = {r["id"]: r for r in out["gained"] + out["lost"] + out["traded_only"]}
    assert (rows["orb"]["traded"], rows["orb"]["other"]) == (7, -2)
    assert (rows["orb"]["traded_worth"], rows["orb"]["other_worth"]) == (17.5, -5)
    assert (rows["ess"]["traded"], rows["ess"]["other"]) == (0, 2)
    assert (rows["card"]["traded"], rows["card"]["other"]) == (-4, 0)
    assert [r["id"] for r in out["traded_only"]] == ["ember"] and rows["ember"]["change"] == 0
    assert (rows["ember"]["traded_worth"], rows["ember"]["other_worth"]) == (12, -12)
    assert rows[CHAOS]["traded"] is None and rows[DIVINE]["other"] is None
    assert out["traded_worth"] == pytest.approx(17.5 - 24 + 12)
    assert out["other_worth"] == pytest.approx(-5 + 20 - 12)
    assert out["anchors_worth"] == pytest.approx(50 - 100)
    # The identity the page relies on: trades + everything else + the two currencies = what you hold more or less.
    assert out["traded_worth"] + out["other_worth"] + out["anchors_worth"] == pytest.approx(out["held_more"])
    assert out["trades"] == 5, "the five inside the interval, in this league"


def test_a_trade_after_the_later_snapshot_changes_nothing():
    trades = [trade(HOUR, "orb", "buy", 3)]
    before = wealth.compare(THEN, NOW, trades)
    later = trades + [trade(6 * HOUR + 1, "orb", "sell", 50), trade(7 * HOUR, "ess", "buy", 9)]
    assert wealth.compare(THEN, NOW, later) == before


@pytest.fixture(scope="module")
def desks(archive_root):
    from vaalstreet.db import connect

    con = connect(archive_root)
    late = Desk.build(con, NEW, root=archive_root)
    yield Desk.build(con, NEW, root=archive_root, as_of=late.as_of - 50 * HOUR), late
    con.close()


def test_two_stored_snapshots_add_up_to_their_stored_worths(desks, tmp_path):
    """Every item priced at both hours: the two parts add up to the change in the stored worths, which are the
    Stash page's totals. Those and the stored prices are rounded to six significant figures: worths near
    1,000 to 1,500 Chaos are within 0.005 each, hence a tolerance of 0.02."""
    early, late = desks
    ledger = Ledger(tmp_path)
    ledger.set_stash_many(NEW, {ITEM: 100, CARD: 6})
    a = wealth.take(ledger, early)
    ledger.set_stash_many(NEW, {ITEM: 140, CARD: 0, OTHER: 5})
    b = wealth.take(ledger, late)
    sa, sb = ledger.snapshot(a), ledger.snapshot(b)
    out = wealth.compare(sa, sb)
    assert out["no_price"] == []
    assert out["held_more"] + out["prices_moved"] == pytest.approx(sb["stash_value"] - sa["stash_value"], abs=0.02)
    assert [r["id"] for r in out["lost"]] == [CARD] and {r["id"] for r in out["gained"]} == {ITEM, OTHER}
    assert out["lost"][0]["worth"] == pytest.approx(-6 * late.fair(CARD), rel=1e-5), "at the later hour's price"


def test_an_item_traded_between_two_snapshots_is_priced_at_the_later_one(desks, tmp_path):
    """Bought and used up between two snapshots, the card is in neither stash; the later snapshot still prices
    it (in `known`), so the comparison can say what the trade and its disappearance were worth."""
    early, late = desks
    now = [1_000_000]
    ledger = Ledger(tmp_path, clock=lambda: now[0])
    ledger.set_stash(NEW, ITEM, 10)
    a = wealth.take(ledger, early)
    now[0] += HOUR
    ledger.add_trade(NEW, CARD, "buy", 2, 30.0)
    ledger.set_stash(NEW, ITEM, 10)
    b = ledger.snapshot(wealth.take(ledger, late))
    assert b["known"] == {CARD: pytest.approx(late.fair(CARD), rel=1e-5)}
    out = wealth.compare(ledger.snapshot(a), b, ledger.trades(NEW))
    [row] = out["traded_only"]
    assert row["id"] == CARD and row["traded"] == 2 and row["other"] == -2 and out["no_price"] == []


def test_snapshot_changes_over_the_api(server):
    call(server + "/api/stash", {"league": NEW, "item": ITEM, "units": 100})
    a = call(server + "/api/snapshot", {"league": NEW})[1]["snapshot"]
    call(server + "/api/stash", {"league": NEW, "item": ITEM, "units": 130})
    b = call(server + "/api/snapshot", {"league": NEW, "note": "after a map"})[1]["snapshot"]
    status, out = call(server + f"/api/snapshot_diff?a={b}&b={a}")
    assert status == 200 and out["then"]["id"] == a and out["now"]["note"] == "after a map"
    [row] = out["gained"]
    assert row["name"] == "Test Orb" and row["change"] == 30 and out["prices_moved"] == 0
    assert (row["traded"], row["other"]) == (0, 30) and out["trades"] == 0
    assert call(server + f"/api/snapshot_diff?a={a}&b={a}")[0] == 400
    assert call(server + f"/api/snapshot_diff?a={a}&b=999")[0] == 404
    assert call(server + f"/api/snapshot_diff?a={a}")[0] == 400


def test_the_api_splits_out_the_trades_you_recorded(archive_root, tmp_path):
    """With a clock the test sets: 100 orbs, a snapshot, a buy of 10 recorded an hour later, 130 orbs counted,
    a second snapshot. Trades explain 10 of the 30 more; recording the trade did not touch the stash."""
    from vaalstreet.server import App

    now = [1_000_000]
    app = App(archive_root, sync=False)
    app.ledger = Ledger(tmp_path, clock=lambda: now[0])
    app.api_stash_post({"league": NEW, "item": ITEM, "units": 100})
    a = app.api_post("/api/snapshot", {"league": NEW})["snapshot"]
    now[0] += HOUR
    app.api_post("/api/trade", {"league": NEW, "item": ITEM, "side": "buy", "units": 10, "price": 9})
    assert app.ledger.stash(NEW) == {ITEM: 100}, "recording a trade never changes the stash"
    app.api_stash_post({"league": NEW, "item": ITEM, "units": 130})
    now[0] += HOUR
    b = app.api_post("/api/snapshot", {"league": NEW})["snapshot"]
    out = app.api_snapshot_diff({"a": a, "b": b})
    [row] = out["gained"]
    assert (row["traded"], row["other"]) == (10, 20) and out["trades"] == 1 and out["per_hour"] is not None
