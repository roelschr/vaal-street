"""The ledger's trades, positions, Gold, orders and recipe checks, and its additive migration."""

from __future__ import annotations

import sqlite3

import pytest

from vaalstreet.ingest import CHAOS, DIVINE
from vaalstreet.ledger import Ledger, recipe_key
from vaalstreet.paths import ledger_file

# The schema as it shipped before Gold, orders, sessions and recipe checks; copied verbatim.
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), units REAL NOT NULL CHECK(units > 0),
    price REAL NOT NULL CHECK(price >= 0), note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS trades_league ON trades(league, t, id);
CREATE TABLE IF NOT EXISTS watchlist(league TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY(league, item));
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, item TEXT NOT NULL,
    field TEXT NOT NULL, op TEXT NOT NULL CHECK(op IN ('above','below')), threshold REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, hot INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def test_old_ledger_file_keeps_its_rows_and_gains_the_new_features(tmp_path):
    db = sqlite3.connect(ledger_file(tmp_path))
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO trades(t, league, item, side, units, price, note) VALUES (1,'L','orb','buy',10,2,'old')")
    db.execute("INSERT INTO trades(t, league, item, side, units, price, note) VALUES (2,'L','orb','sell',4,3,'')")
    db.execute("INSERT INTO watchlist VALUES ('L','orb')")
    db.execute("INSERT INTO alerts(league, item, field, op, threshold) VALUES ('L','orb','price','above',5)")
    db.execute("INSERT INTO settings VALUES ('league', '\"L\"')")
    db.commit()
    db.close()

    Ledger(tmp_path)  # opening twice proves the migration can run again safely
    ledger = Ledger(tmp_path)
    trades = ledger.trades("L")
    assert [t["note"] for t in trades] == ["old", ""] and all(t["gold"] is None for t in trades)
    pos = ledger.positions("L")["orb"]
    assert pos["units"] == 6 and pos["realized"] == pytest.approx(4)
    assert ledger.watchlist("L") == ["orb"] and ledger.get("league") == "L"
    assert ledger.gold_fees("L") == {}, "old trades carry no Gold, so the fee stays unknown"

    ledger.add_trade("L", "orb", "buy", 5, 2, gold=50)
    order = ledger.add_order("L", "orb", "sell", "chaos", 3, 1, 5)
    ledger.fill_order(order, 5)
    ledger.check_recipe(recipe_key("set", ["a", "b"]), "confirmed")
    assert ledger.gold_fees("L")["orb"]["gold_per_unit"] == 10
    assert ledger.recipe_checks()


def test_a_ledger_from_before_alerts_were_removed_opens_and_keeps_them_untouched(tmp_path):
    """The desk no longer has alerts or events, but a user's file made before may hold both, with the
    columns `_migrate` once added to alerts. The file outlives the code: those tables and their rows
    stay exactly as they were, and everything else works around them. A new file gets neither."""
    db = sqlite3.connect(ledger_file(tmp_path))
    db.executescript(OLD_SCHEMA + """
        ALTER TABLE alerts ADD COLUMN kind TEXT NOT NULL DEFAULT 'price';
        ALTER TABLE alerts ADD COLUMN params TEXT NOT NULL DEFAULT '{}';
        ALTER TABLE alerts ADD COLUMN state TEXT NOT NULL DEFAULT '{}';
    """)
    db.execute("INSERT INTO alerts(league, item, field, op, threshold, hot) VALUES ('L','orb','price','above',5,1)")
    db.execute("INSERT INTO alerts(league, item, field, op, threshold, kind, params, state) "
               "VALUES ('L','','plan','above',0,'plan','{\"min_margin\": 2}','{\"hot\": [\"orb:chaos\"]}')")
    db.execute("INSERT INTO events(t, league, title, body) VALUES (7,'L','Orb price above 5','Now 6')")
    db.execute("INSERT INTO events(t, league, title, body) VALUES (8,'L','Go: Orb at 9','Read: buy 1 Orb for 9 Chaos.')")
    db.execute("INSERT INTO trades(t, league, item, side, units, price) VALUES (1,'L','orb','buy',10,2)")
    db.commit()

    def kept(con):
        tables = {n: sql for n, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE name IN ('alerts','events')")}
        return tables, con.execute("SELECT * FROM alerts ORDER BY id").fetchall(), \
            con.execute("SELECT * FROM events ORDER BY id").fetchall()

    before = kept(db)
    db.close()
    assert set(before[0]) == {"alerts", "events"} and len(before[1]) == 2 and len(before[2]) == 2

    Ledger(tmp_path).close()  # opened twice: the migration runs again
    ledger = Ledger(tmp_path)
    assert ledger.positions("L")["orb"]["units"] == 10
    ledger.add_trade("L", "orb", "sell", 4, 3)
    ledger.watch("L", "orb", True)
    ledger.add_order("L", "orb", "sell", "chaos", 3, 1, 3)
    ledger.close()

    db = sqlite3.connect(ledger_file(tmp_path))
    assert kept(db) == before, "the alerts and events tables and their rows are untouched"
    db.close()

    fresh = tmp_path / "fresh"
    Ledger(fresh).close()
    db = sqlite3.connect(ledger_file(fresh))
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    db.close()
    assert "alerts" not in names and "events" not in names and "trades" in names


def test_gold_fees_are_learned_from_records_and_never_counted_twice(tmp_path):
    ledger = Ledger(tmp_path)
    assert ledger.gold_fees("L") == {}
    ledger.add_trade("L", "orb", "buy", 10, 1, gold=100)  # 10 Gold per unit
    ledger.add_trade("L", "orb", "buy", 10, 1, gold=120)  # 12
    ledger.add_trade("L", "orb", "buy", 10, 1, gold=5000)  # a typo: the median shrugs it off
    ledger.add_trade("L", "orb", "buy", 10, 1)  # no Gold given: unknown, not zero
    ledger.add_trade("L", "gem", "buy", 1, 1, gold=0)  # a real zero is kept
    ledger.add_trade("L", "orb", "sell", 10, 1, gold=70)  # a sale typed by hand names no market: teaches nothing
    order = ledger.add_order("L", "orb", "sell", "chaos", 2, 1, 10, gold=110)  # asks 20 Chaos: 5.5 a Chaos
    ledger.fill_order(order, 10)
    bought = ledger.add_order("L", "orb", "buy", "divine", 1, 5, 10, gold=140)  # wants 10 orbs: 14 each
    sold = ledger.add_order("L", "orb", "sell", "divine", 1, 5, 10, gold=500)  # asks 2 Divines: 250 a Divine
    fees = ledger.gold_fees("L")
    # An order pays for what it wants. The orb's samples are the buys: 10, 12, 500 and 14.
    assert fees["orb"] == {"gold_per_unit": pytest.approx(13), "trades": 4}
    # The sell orders teach their currency's fee; the fill's trade carries no Gold of its own.
    assert fees[CHAOS] == {"gold_per_unit": pytest.approx(5.5), "trades": 1}
    assert fees[DIVINE] == {"gold_per_unit": pytest.approx(250), "trades": 1} and bought and sold
    assert fees["gem"]["gold_per_unit"] == 0 and "chaos" not in fees
    assert ledger.trades("L")[-1]["gold"] is None and ledger.trades("L")[-1]["order_id"] == order
    with pytest.raises(ValueError):
        ledger.add_trade("L", "orb", "buy", 1, 1, gold=-1)


def test_order_fills_create_trades_at_the_right_price(tmp_path):
    ledger = Ledger(tmp_path)
    buy = ledger.add_order("L", "orb", "buy", "divine", 1, 64, 128, t=10)  # 64 orbs for 1 Divine
    with pytest.raises(ValueError):
        ledger.fill_order(buy, 64)  # a Divine fill needs the Divine price
    ledger.fill_order(buy, 64, bridge=200, t=11)
    assert ledger.order(buy)["status"] == "part-filled"
    trade = ledger.trades("L")[-1]
    assert trade["price"] == pytest.approx(200 / 64) and trade["units"] == 64
    with pytest.raises(ValueError):
        ledger.fill_order(buy, 65, bridge=200)  # more than is still open
    ledger.fill_order(buy, 64, bridge=200, t=12)
    assert ledger.order(buy)["status"] == "filled" and ledger.positions("L")["orb"]["units"] == 128

    sell = ledger.add_order("L", "orb", "sell", "chaos", 4, 1, 500)
    with pytest.raises(ValueError):
        ledger.fill_order(sell, 501)  # more than the order holds
    assert ledger.order(sell)["status"] == "open" and ledger.order(sell)["filled"] == 0, "a refused fill changes nothing"
    # The ledger holds 128 at 200/64 = 3.125 each. A fill of 200 sold them all, so 72 came from somewhere the
    # ledger never saw: they cost nothing. Known answer: 128 × (4 − 3.125) + 72 × 4 = 112 + 288 = 400.
    ledger.fill_order(sell, 200, t=13)
    orb = ledger.positions("L")["orb"]
    assert orb["realized"] == pytest.approx(400) and orb["unbought"] == pytest.approx(288) and orb["units"] == 0
    ledger.fill_order(sell, 10, record_trade=False)
    assert len(ledger.trades("L")) == 3
    ledger.set_order_status(sell, "cancelled")
    assert [o["id"] for o in ledger.orders("L")] == [buy]
    with pytest.raises(ValueError):
        ledger.add_order("L", "orb", "buy", "chaos", 1.5, 1, 1)  # the exchange takes whole numbers only
    with pytest.raises(ValueError):
        ledger.set_order_status(buy, "filled")



def test_a_trade_on_the_wrong_side_can_be_corrected(tmp_path):
    ledger = Ledger(tmp_path)
    buy = ledger.add_trade("L", "orb", "buy", 10, 2, t=1)
    wrong = ledger.add_trade("L", "orb", "buy", 4, 3, note="meant to sell", gold=8, t=2)
    assert ledger.positions("L")["orb"]["units"] == 14
    ledger.edit_trade(wrong, side="sell")
    orb = ledger.positions("L")["orb"]
    # 10 bought at 2, 4 sold at 3: 6 left at cost 12, and 4 x (3 - 2) realised.
    assert orb["units"] == 6 and orb["cost"] == pytest.approx(12) and orb["realized"] == pytest.approx(4)
    edited = ledger.trades("L")[-1]
    assert (edited["t"], edited["note"], edited["gold"]) == (2, "meant to sell", 8), "only what was changed changes"

    ledger.edit_trade(wrong, units=5, price=2.5, gold=None, note="")
    edited = ledger.trades("L")[-1]
    assert (edited["units"], edited["price"], edited["gold"], edited["note"]) == (5, 2.5, None, "")
    ledger.edit_trade(wrong, item="gem", side="buy")
    assert ledger.positions("L")["gem"]["units"] == 5 and ledger.positions("L")["orb"]["units"] == 10


def test_a_sale_beyond_the_holdings_is_allowed_and_holdings_stop_at_zero(tmp_path):
    """Known answers. 10 orbs bought at 2 cost 20. 14 sold at 5: the 10 held realise 10 x (5 - 2) = 30, and the
    4 the ledger never saw bought cost nothing and realise 4 x 5 = 20, all of which `unbought` names. The
    holding stops at zero, never below, so a later buy of 3 at 4 is held at 4 each."""
    ledger = Ledger(tmp_path)
    ledger.add_trade("L", "orb", "buy", 10, 2, t=100)
    ledger.add_trade("L", "orb", "sell", 14, 5, t=200)
    orb = ledger.positions("L")["orb"]
    assert orb["units"] == 0 and orb["cost"] == pytest.approx(0)
    assert orb["realized"] == pytest.approx(50) and orb["unbought"] == pytest.approx(20) and orb["last"] == 200
    ledger.add_trade("L", "orb", "buy", 3, 4, t=300)
    orb = ledger.positions("L")["orb"]
    assert orb["units"] == 3 and orb["cost"] == pytest.approx(12)
    ledger.add_trade("L", "gem", "sell", 2, 7, t=400)  # never bought: 14, all of it unbought
    gem = ledger.positions("L")["gem"]
    assert gem["units"] == 0 and gem["realized"] == pytest.approx(14) and gem["unbought"] == pytest.approx(14)


def test_edits_and_deletes_are_never_refused_for_what_was_held(tmp_path):
    """Selling more than the ledger holds is allowed, so turning a buy into a sale or deleting the buy a sale
    relied on is allowed too: the sale then sells units with no recorded cost. Known answers after the
    buy of 10 at 2 is deleted: the sale of 8 at 3 realises 24, all unbought, and 50 bought at 2 stay."""
    ledger = Ledger(tmp_path)
    buy = ledger.add_trade("L", "orb", "buy", 10, 2, t=1)
    sale = ledger.add_trade("L", "orb", "sell", 8, 3, t=2)
    ledger.add_trade("L", "orb", "buy", 50, 2, t=3)
    ledger.edit_trade(buy, units=5)
    assert ledger.positions("L")["orb"]["unbought"] == pytest.approx(9)
    with pytest.raises(ValueError):
        ledger.edit_trade(sale, units=0)
    with pytest.raises(ValueError):
        ledger.edit_trade(sale, t=5)  # the time is not editable
    with pytest.raises(ValueError):
        ledger.edit_trade(999, price=1)
    ledger.delete_trade(buy)
    orb = ledger.positions("L")["orb"]
    assert orb["realized"] == pytest.approx(24) and orb["unbought"] == pytest.approx(24)
    assert orb["units"] == 50 and orb["cost"] == pytest.approx(100)
    ledger.delete_trade(999)  # no such trade: nothing to do
    assert [t["id"] for t in ledger.trades("L")] == [sale, sale + 1]


def test_a_done_trade_in_the_divine_market_is_stored_in_chaos_at_the_divine_price(tmp_path):
    """The ledger counts in Chaos. 40 orbs bought for 3 Divines, with the Divine at 200 Chaos: 0.075 Divine
    each, stored as 15 Chaos each, as an order's fill is. It is never the Chaos market's price."""
    ledger = Ledger(tmp_path)
    trade = ledger.add_trade("L", "orb", "buy", 40, 3 / 40, market="divine", bridge=200, t=1)
    assert ledger.trade(trade)["price"] == pytest.approx(15)
    assert ledger.positions("L")["orb"]["cost"] == pytest.approx(600)
    for bad in ({"bridge": None}, {"bridge": 0}, {"bridge": float("nan")}):
        with pytest.raises(ValueError, match="Divine price"):
            ledger.add_trade("L", "orb", "buy", 1, 1, market="divine", **bad)
    with pytest.raises(ValueError, match="market"):
        ledger.add_trade("L", "orb", "buy", 1, 1, market="exalted")
    assert len(ledger.trades("L")) == 1, "a refused trade writes nothing"


def test_a_trade_from_an_order_fill_keeps_the_orders_side_and_units(tmp_path):
    ledger = Ledger(tmp_path)
    order = ledger.add_order("L", "orb", "buy", "chaos", 2, 1, 10, gold=50)
    fill = ledger.fill_order(order, 10)
    for change in ({"side": "sell"}, {"units": 4}, {"item": "gem"}):
        with pytest.raises(ValueError, match="order fill"):
            ledger.edit_trade(fill, **change)
    ledger.edit_trade(fill, price=1.9, note="rounded in game", gold=99)
    trade = ledger.trades("L")[0]
    assert trade["price"] == 1.9 and trade["note"] == "rounded in game"
    assert trade["gold"] is None and ledger.gold_fees("L")["orb"]["gold_per_unit"] == 5, "the order keeps the Gold"

def test_order_advice(tmp_path):
    ledger = Ledger(tmp_path)
    bridge = 100.0
    # Orb: combined fair value 10 c, Chaos market 9.8 c, Divine market 10.6 c (the Divine market is dearer).
    prices = {"orb": {"fair": 10.0, "chaos": 9.8, "divine": 10.6}, "gem": {"fair": None, "chaos": None, "divine": None}}
    plans = {"orb": {"buy": {"chaos": {"currency_units": 19, "item_units": 2, "price": 9.5}},
                     "sell": {"divine": {"currency_units": 1, "item_units": 9, "price": bridge / 9}}}}
    keep = ledger.add_order("L", "orb", "buy", "chaos", 19, 2, 10)  # exactly the plan's buy order
    plan_sell = ledger.add_order("L", "orb", "sell", "divine", 1, 9, 9)  # 11.1 c: above fair, as planned
    stale = ledger.add_order("L", "orb", "buy", "chaos", 8, 1, 10)  # 8 c: far under the plan's 9.5
    wrong = ledger.add_order("L", "orb", "buy", "chaos", 11, 1, 10)  # paying 11 c in a 9.8 c market
    cheap_sell = ledger.add_order("L", "orb", "sell", "chaos", 9, 1, 10)  # asking 9 c in a 9.8 c market
    unknown = ledger.add_order("L", "gem", "buy", "chaos", 1, 1, 1)
    done = ledger.add_order("L", "orb", "buy", "chaos", 9, 1, 1)
    ledger.fill_order(done, 1)
    gone = ledger.add_order("L", "orb", "buy", "chaos", 9, 1, 1)
    ledger.set_order_status(gone, "cancelled")

    advice = {o["id"]: o for o in ledger.advise_orders("L", prices, plans, bridge)}
    assert gone not in advice
    assert advice[keep]["advice"] == "keep" and advice[plan_sell]["advice"] == "keep"
    assert advice[stale]["advice"] == "re-price" and advice[stale]["suggest"]["currency_units"] == 19
    assert advice[wrong]["advice"] == "cancel" and advice[cheap_sell]["advice"] == "cancel"
    assert advice[unknown]["advice"] == "keep" and "no recent price" in advice[unknown]["reason"]
    assert advice[done]["advice"] == "collect"
    assert all(o["reason"] for o in advice.values())
    ledger.set_order_status(done, "closed")
    assert done not in {o["id"] for o in ledger.advise_orders("L", prices, plans, bridge)}
    assert "Gold unknown" in advice[stale]["reason"], "no fee on record: re-price, and say the Gold is unknown"


@pytest.mark.parametrize("missing", [None, float("nan")])
def test_an_order_in_a_currency_with_no_price_yet_is_kept_and_says_so(tmp_path, missing):
    """In a league's first hour or so nobody has traded a Divine, so the desk has no price for it
    (None from `Desk.rates`, not a number from a panel). An order in the Divine market then has no
    price in Chaos: it is kept, its reason names the currency, and the Chaos-market order beside it
    is judged as ever. A filled order still says collect."""
    ledger = Ledger(tmp_path)
    prices = {"orb": {"fair": 10.0, "chaos": 9.8, "divine": None}}
    plans = {"orb": {"buy": {"chaos": {"currency_units": 19, "item_units": 2, "price": 9.5}}}}
    waiting = ledger.add_order("L", "orb", "sell", "divine", 1, 9, 9)
    priced = ledger.add_order("L", "orb", "buy", "chaos", 19, 2, 10)
    done = ledger.add_order("L", "orb", "buy", "divine", 1, 9, 9)
    ledger.fill_order(done, 9, bridge=100.0)  # it filled while the Divine still had a price
    for bridge in (missing, {"chaos": 1.0, "divine": missing}, {"chaos": 1.0}):
        advice = {o["id"]: o for o in ledger.advise_orders("L", prices, plans, bridge)}
        assert advice[waiting]["price"] is None and advice[waiting]["advice"] == "keep"
        assert advice[waiting]["reason"] == "The desk has no price for the Divine Orb yet, so it cannot judge this order."
        assert advice[priced]["price"] == 9.5 and advice[priced]["reason"] == "Your price is where the plan would post it."
        assert advice[done]["price"] is None and advice[done]["advice"] == "collect"


def test_order_advice_weighs_the_gold_a_repost_costs(tmp_path):
    """Gold is not refunded on cancel (confirmed in game). Known answer at 3 Gold a unit: a 10-unit buy
    at 9 c against the plan's 9.5 c is 5% off; re-posting costs 30 Gold again, so keep it. At 8 c it is
    16% off: re-price. On the wrong side of the market, cancel whatever the Gold."""
    ledger = Ledger(tmp_path)
    ledger.set("assumed_gold_fee", 3)
    prices = {"orb": {"fair": 10.0, "chaos": 9.8, "divine": 10.6}}
    plans = {"orb": {"buy": {"chaos": {"currency_units": 19, "item_units": 2, "price": 9.5}}}}
    near = ledger.add_order("L", "orb", "buy", "chaos", 9, 1, 10)
    far = ledger.add_order("L", "orb", "buy", "chaos", 8, 1, 10)
    wrong = ledger.add_order("L", "orb", "buy", "chaos", 11, 1, 10)
    advice = {o["id"]: o for o in ledger.advise_orders("L", prices, plans, 100.0)}
    assert advice[near]["advice"] == "keep" and advice[near]["repost_gold"] == 30
    assert "costs about 30 Gold again" in advice[near]["reason"] and "5% off" in advice[near]["reason"]
    assert advice[far]["advice"] == "re-price" and "30 Gold" in advice[far]["reason"]
    assert advice[wrong]["advice"] == "cancel" and "not refunded" in advice[wrong]["reason"]


def test_recipe_checks_are_shared_across_leagues_and_keep_the_latest(tmp_path):
    ledger = Ledger(tmp_path)
    key = recipe_key("set", ["shard", "orb"])
    assert key == "set:shard>orb" and recipe_key("loop", ["shard", "orb"]) != key
    ledger.check_recipe(key, "failed", "wrong count", t=1)
    ledger.check_recipe(key, "confirmed", "20 for 1", t=2)
    checks = ledger.recipe_checks()
    assert checks[key]["status"] == "confirmed" and checks[key]["note"] == "20 for 1"
    with pytest.raises(ValueError):
        ledger.check_recipe(key, "maybe")


# The schema as it shipped with Gold, orders, sessions and recipe checks (wave 1), with the
# columns `_migrate` added to trades; copied verbatim, before your own conversions existed.
WAVE1_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), units REAL NOT NULL CHECK(units > 0),
    price REAL NOT NULL CHECK(price >= 0), note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS trades_league ON trades(league, t, id);
CREATE TABLE IF NOT EXISTS watchlist(league TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY(league, item));
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, item TEXT NOT NULL,
    field TEXT NOT NULL, op TEXT NOT NULL CHECK(op IN ('above','below')), threshold REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, hot INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), market TEXT NOT NULL CHECK(market IN ('chaos','divine')),
    currency_units INTEGER NOT NULL CHECK(currency_units > 0), item_units INTEGER NOT NULL CHECK(item_units > 0),
    units REAL NOT NULL CHECK(units > 0), filled REAL NOT NULL DEFAULT 0, gold REAL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','part-filled','filled','cancelled','closed')),
    created INTEGER NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS orders_league ON orders(league, status, id);
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, started INTEGER NOT NULL, stopped INTEGER,
    expected_per_hour REAL, plan TEXT NOT NULL DEFAULT '{}', gold_earned REAL);
CREATE TABLE IF NOT EXISTS recipe_checks(
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('confirmed','failed')),
    note TEXT NOT NULL DEFAULT '', t INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS recipe_checks_key ON recipe_checks(key, t, id);
ALTER TABLE trades ADD COLUMN gold REAL;
ALTER TABLE trades ADD COLUMN order_id INTEGER;
"""


def test_wave1_ledger_file_keeps_its_rows_and_gains_your_conversions(tmp_path):
    db = sqlite3.connect(ledger_file(tmp_path))
    db.executescript(WAVE1_SCHEMA)
    db.execute("INSERT INTO trades(t, league, item, side, units, price, gold) VALUES (1,'L','orb','buy',10,2,30)")
    db.execute("INSERT INTO recipe_checks(key, status, note, t) VALUES ('set:a>b','confirmed','',1)")
    db.commit()
    db.close()

    Ledger(tmp_path)
    ledger = Ledger(tmp_path)
    assert ledger.trades("L")[0]["gold"] == 30 and ledger.recipe_checks()["set:a>b"]["status"] == "confirmed"
    assert ledger.fixed_conversions() == []
    ledger.add_fixed("vendor", [["chaos", 5]], "orb", note="town vendor")
    assert ledger.fixed_conversions()[0]["key"] == "vendor:5*chaos>1*orb"


# The `made` table as it shipped before items you made were removed, with the column `_migrate` once added.
MADE_SCHEMA = """
CREATE TABLE IF NOT EXISTS made(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, inputs TEXT NOT NULL,
    output TEXT NOT NULL, gives REAL NOT NULL CHECK(gives > 0), note TEXT NOT NULL DEFAULT '',
    after_trade INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS made_league ON made(league, t, id);
ALTER TABLE made ADD COLUMN sale INTEGER;
"""


def test_a_ledger_from_before_merges_and_sessions_were_removed_opens_and_keeps_them_untouched(tmp_path):
    """The desk no longer records items you made or play sessions, but a user's file made before holds both:
    a merge you recorded, and a merge the ledger worked out for a sale (`sale` points at it). The file
    outlives the code: both tables and every row stay exactly as they were, even when the sale is deleted.

    Known answers, now that merges are not read: 9 small bought at 2 (18), 3 of them once merged into 1 big,
    and 1 big sold at 40 that the ledger had merged from the small ones. Read as trades alone, the 9 small are
    all still held at 18, and the sale of 1 big sold a unit the ledger never saw bought: 40 realised, all of it
    unbought."""
    db = sqlite3.connect(ledger_file(tmp_path))
    db.executescript(WAVE1_SCHEMA + MADE_SCHEMA)
    db.execute("INSERT INTO trades(id, t, league, item, side, units, price) VALUES (1,1,'L','small','buy',9,2)")
    db.execute("INSERT INTO trades(id, t, league, item, side, units, price) VALUES (2,3,'L','big','sell',1,40)")
    db.execute("INSERT INTO made(t, league, inputs, output, gives, note, after_trade) "
               "VALUES (2,'L','[[\"small\", 3.0]]','big',1,'kept it',1)")
    db.execute("INSERT INTO made(t, league, inputs, output, gives, note, after_trade, sale) "
               "VALUES (3,'L','[[\"small\", 3.0]]','big',1,'',1,2)")
    db.execute("INSERT INTO orders(league, item, side, market, currency_units, item_units, units, created, updated) "
               "VALUES ('L','small','buy','chaos',2,1,10,1,1)")
    db.execute("INSERT INTO sessions(league, started, stopped, expected_per_hour, plan, gold_earned) "
               "VALUES ('L',1,7201,12.5,'{\"flips\": 3}',1000)")
    db.execute("INSERT INTO sessions(league, started) VALUES ('L',9000)")
    db.commit()

    def kept(con):
        tables = {n: sql for n, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE name IN ('made','sessions')")}
        return tables, con.execute("SELECT * FROM made ORDER BY id").fetchall(), \
            con.execute("SELECT * FROM sessions ORDER BY id").fetchall()

    before = kept(db)
    db.close()
    assert set(before[0]) == {"made", "sessions"} and len(before[1]) == 2 and len(before[2]) == 2

    Ledger(tmp_path).close()  # opened twice: the migration runs again
    ledger = Ledger(tmp_path)
    assert [(t["item"], t["side"]) for t in ledger.trades("L")] == [("small", "buy"), ("big", "sell")]
    assert [o["item"] for o in ledger.orders("L")] == ["small"]
    positions = ledger.positions("L")
    assert positions["small"]["units"] == 9 and positions["small"]["cost"] == pytest.approx(18)
    assert positions["big"]["units"] == 0 and positions["big"]["realized"] == pytest.approx(40)
    assert positions["big"]["unbought"] == pytest.approx(40)
    ledger.add_trade("L", "big", "buy", 1, 30)
    ledger.delete_trade(2)  # the sale the ledger once recorded a merge for: the merge's row stays
    ledger.close()

    db = sqlite3.connect(ledger_file(tmp_path))
    assert kept(db) == before, "the made and sessions tables and their rows are untouched"
    db.close()

    fresh = tmp_path / "fresh"
    Ledger(fresh).close()
    db = sqlite3.connect(ledger_file(fresh))
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    db.close()
    assert "made" not in names and "sessions" not in names and "trades" in names


def test_your_recipes_and_vendor_prices_are_kept_for_every_league(tmp_path):
    ledger = Ledger(tmp_path)
    recipe = ledger.add_fixed("recipe", [["a", 3], ["b", 1]], "c", 2, "made up")
    ledger.add_fixed("vendor", [["chaos", 5]], "orb")
    rows = ledger.fixed_conversions()
    assert [r["kind"] for r in rows] == ["recipe", "vendor"]
    assert rows[0]["inputs"] == [("a", 3.0), ("b", 1.0)] and rows[0]["gives"] == 2 and rows[0]["note"] == "made up"
    assert rows[0]["key"] == "recipe:3*a+1*b>2*c"
    # Correcting a count gives a new key, so the corrected recipe starts unchecked.
    assert rows[0]["key"] != recipe_key("set", ["a", "c"])
    ledger.delete_fixed(recipe)
    assert [r["kind"] for r in ledger.fixed_conversions()] == ["vendor"]
    for bad in (("trade", [["a", 1]], "c"), ("recipe", [], "c"), ("recipe", [["a", 0]], "c"),
                ("vendor", [["a", 1], ["b", 1]], "c"), ("recipe", [["c", 1]], "c")):
        with pytest.raises(ValueError):
            ledger.add_fixed(*bad)


def test_an_order_is_judged_against_the_plan_it_was_posted_from(tmp_path):
    """Two plans sell the orb for Divines: the better one at 9 for 1 Divine (11.11 c), the other at 19 for 2
    (10.53 c), and the Divine market stands at 10.7 c. Known answers: an order at either plan's own ratio is
    kept. Judged against the better plan only, the second would be cancelled for asking 2% under the market.
    An order near neither (12 for 1, 8.33 c) is still cancelled, and one 6% over the nearer plan (17 for 2,
    11.76 c) is re-priced to that plan's ratio, not the other's."""
    ledger = Ledger(tmp_path)
    bridge = 100.0
    prices = {"orb": {"fair": 10.5, "chaos": 9.8, "divine": 10.7}}
    first = {"currency_units": 1, "item_units": 9, "price": bridge / 9}
    second = {"currency_units": 2, "item_units": 19, "price": 2 * bridge / 19}
    plans = {"orb": {"sell": {"divine": [first, second]}}}
    at_first = ledger.add_order("L", "orb", "sell", "divine", 1, 9, 9)
    at_second = ledger.add_order("L", "orb", "sell", "divine", 2, 19, 19)
    far_under = ledger.add_order("L", "orb", "sell", "divine", 1, 12, 12)
    over = ledger.add_order("L", "orb", "sell", "divine", 2, 17, 17)
    advice = {o["id"]: o for o in ledger.advise_orders("L", prices, plans, bridge)}
    assert advice[at_first]["advice"] == "keep" and advice[at_second]["advice"] == "keep"
    assert advice[at_second]["reason"] == "Your price is where the plan would post it."
    assert advice[far_under]["advice"] == "cancel"
    assert advice[over]["advice"] == "re-price" and advice[over]["suggest"] == first
    # The best plan alone, as before this rule: the second plan's own order is told to cancel.
    alone = {o["id"]: o for o in ledger.advise_orders("L", prices, {"orb": {"sell": {"divine": first}}}, bridge)}
    assert alone[at_second]["advice"] == "cancel"


def test_a_finished_order_keeps_its_status(tmp_path):
    """A window a few seconds behind may still show an order's buttons after another window finished
    it. A cancelled or collected order stays as it was recorded, and a filled order is not cancelled."""
    ledger = Ledger(tmp_path)
    collected = ledger.add_order("L", "orb", "buy", "chaos", 9, 1, 4)
    ledger.fill_order(collected, 4)
    with pytest.raises(ValueError, match="filled: there is nothing left to cancel"):
        ledger.set_order_status(collected, "cancelled")
    assert ledger.order(collected)["status"] == "filled"
    ledger.set_order_status(collected, "closed")
    for status in ("cancelled", "closed"):
        with pytest.raises(ValueError, match="collected already"):
            ledger.set_order_status(collected, status)
    assert ledger.order(collected)["status"] == "closed"

    gone = ledger.add_order("L", "orb", "sell", "chaos", 12, 1, 4)
    ledger.fill_order(gone, 1)  # a part-filled order can still be cancelled: the rest comes off the exchange
    ledger.set_order_status(gone, "cancelled")
    for status in ("cancelled", "closed"):
        with pytest.raises(ValueError, match="cancelled already"):
            ledger.set_order_status(gone, status)
    assert ledger.order(gone)["status"] == "cancelled" and len(ledger.trades("L")) == 2
