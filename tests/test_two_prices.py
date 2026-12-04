"""A market that trades at two prices: what sellers get and what buyers pay, far apart.

An order rests until someone takes it, so every market has a price sellers get and a price buyers
pay. In PoE 2's thinner markets the two can be ten times apart, and an hour's average is then
whichever side traded more, or a mix: a price nobody traded at. The desk reads a plan's orders off
hourly averages, so they can be far from both prices; such a plan says so and shows both
(`Desk.two_prices`).

The archive here is written for these tests (tests/poe2.py's known answers stay as they are). One
league, Twin, of 72 hours. A Divine costs 20 Chaos, and 50 + h/2 Exalted at league hour h, so the
Exalted loses two fifths of its worth in Divines over the three days. Known answers:

- The Test Shard's Exalted market trades at exactly two prices every hour: sellers get 3 Exalted and
  buyers pay 30. In even hours 20 are sold and 1 bought (the hour averages 4.29), in odd hours 1 is
  sold and 20 bought (28.71). Its Divine market trades at one price.
- The Test Rune's Exalted market trades at one price, 10 Exalted, with the highest ratio 2% above
  the lowest.
- The Test Dust trades in 3 of every 24 hours only, also at 3 and 30 Exalted.
"""

from __future__ import annotations

import gzip
import json

import pytest

from conftest import HOUR, NEW, market
from vaalstreet import check, db, items
from vaalstreet.archive import FIRST_HOUR, hour_path
from vaalstreet.desk import LATELY_WITHIN, TRADED_HOURS, Desk, _each, session_plan
from vaalstreet.games import CHAOS, DIVINE, EXALTED, POE1, POE2
from vaalstreet.ingest import ingest
from vaalstreet.ledger import Ledger

TWIN = "Twin"
H0 = FIRST_HOUR["poe2"]
HOURS = 72
SHARD = "Metadata/Items/Currency/CurrencyTestShard"
RUNE = "Metadata/Items/Currency/CurrencyTestRune"
DUST = "Metadata/Items/Currency/CurrencyTestDust"
LOW, HIGH = 3, 30


def exalted_per_divine(h: int) -> float:
    return 50 + h / 2


def two_sided(item: str, sold: int, bought: int, low: int = LOW, high: int = HIGH) -> dict:
    """One hour of a market in which `sold` units went to resting buy orders at `low` Exalted each
    and `bought` units came from resting sell orders at `high`."""
    units, paid = sold + bought, sold * low + bought * high
    return {
        "league": TWIN, "market_id": f"{EXALTED}|{item}",
        "volume_traded": {EXALTED: paid, item: units},
        "lowest_stock": {EXALTED: 5000, item: 20}, "highest_stock": {EXALTED: 6000, item: 40},
        "lowest_ratio": {EXALTED: low if sold else high, item: 1},
        "highest_ratio": {EXALTED: high if bought else low, item: 1},
    }


def digest(h: int, last: str | None, high_from: dict[int, int]) -> dict:
    ex = exalted_per_divine(h)
    high = next((level for start, level in sorted(high_from.items(), reverse=True) if h >= start), HIGH)
    sold, bought = (20, 1) if h % 2 == 0 else (1, 20)
    shard = two_sided(SHARD, sold, bought, high=high)
    if h == HOURS - 1 and last == "joke":  # someone paid 3,000 Exalted for one
        shard = two_sided(SHARD, sold, bought, high=3000)
    if h == HOURS - 1 and last == "sellers":  # nobody bought: both ends of the hour are the sellers' price
        shard = two_sided(SHARD, 20, 0)
    markets = [
        market(TWIN, DIVINE, EXALTED, 400, round(400 * ex)),
        market(TWIN, DIVINE, CHAOS, 400, 400 * 20),
        market(TWIN, CHAOS, EXALTED, 20_000, round(20_000 * ex / 20)),
        shard,
        market(TWIN, SHARD, DIVINE, 2000, 400),  # 0.2 Divine each, at one price
        market(TWIN, RUNE, EXALTED, 5000, 50_000),
    ]
    if h % 24 < 3:
        markets.append(two_sided(DUST, 5, 5))
    return {"next_change_id": H0 + (h + 1) * HOUR, "markets": markets}


def build(root, last: str | None = None, high_from: dict[int, int] | None = None, hours: int = HOURS):
    for h in range(hours):
        path = hour_path(root, "poe2", H0 + h * HOUR)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(digest(h, last, high_from or {})).encode()))
    orb = {"item_class": "StackableCurrency", "tags": ["currency"], "properties": {"stack_size": 20}}
    names = {EXALTED: "Exalted Orb", CHAOS: "Chaos Orb", DIVINE: "Divine Orb", SHARD: "Test Shard",
             RUNE: "Test Rune", DUST: "Test Dust"}
    target = root / "items" / "poe2.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"version": items.VERSION,
                                  "items": items.build({k: {"name": v, **orb} for k, v in names.items()})}))
    items.load.cache_clear()
    ingest(root, log=None)
    return root


def desk_of(root, as_of: int | None = None) -> Desk:
    return Desk.build(db.connect(root, "poe2"), TWIN, realm="poe2", root=root, as_of=as_of)


@pytest.fixture(scope="module")
def twin_root(tmp_path_factory):
    return build(tmp_path_factory.mktemp("twin"))


@pytest.fixture(scope="module")
def twin(twin_root):
    return desk_of(twin_root)


def test_both_prices_are_said_in_the_markets_own_currency(twin):
    """Sellers got 3 Exalted and buyers paid 30 in every hour, while the Exalted went from 50 to 85.5
    for a Divine. The archive keeps every market in Divines at its hour's rate; turned back at that
    same rate, the two prices are the round numbers the game showed, not a day's median moved by a
    day of the rate."""
    i = twin.panel.index(SHARD)
    assert twin.traded("exalted", i) == {"low": 3.0, "high": 30.0, "two_prices": True}
    # Its Divine market, and the rune's Exalted market, have one price.
    assert twin.traded("divine", i) == {"low": pytest.approx(0.2, rel=0.03), "high": pytest.approx(0.2, rel=0.03),
                                        "two_prices": False}
    rune = twin.traded("exalted", twin.panel.index(RUNE))
    assert rune["low"] == pytest.approx(10, rel=0.03) and rune["high"] / rune["low"] == pytest.approx(1.02, abs=0.005)


def test_a_plan_in_such_a_market_says_so_and_names_both_prices(twin):
    plans = [p for p in twin.flips(min_margin=0.0) if p["id"] == SHARD]
    within = [p for p in plans if p["kind"] == "exalted"]
    assert within, "the hour's average swings between 4.29 and 28.71 Exalted, so the desk does plan a flip"
    for plan in within:
        assert plan["traded"] == {"exalted": {"low": 3.0, "high": 30.0, "two_prices": True}}
        assert plan["two_prices"] == (
            "The Exalted market has two prices here: lately sellers got about 3 Exalted each and buyers paid "
            "about 30 Exalted. This plan's orders are read off hourly averages, which mix the two, "
            "so they can be far from both and from the ratio the game shows.")
        # It only describes: the orders are still the ones read off the hourly averages, which here
        # lie between the two prices. (On real history some lie beyond one of them.)
        buy, sell = plan["buy_order"], plan["sell_order"]
        assert LOW < buy["currency_units"] / buy["item_units"] < sell["currency_units"] / sell["item_units"] < HIGH
    # A plan cut to a purse is the same plan with smaller orders: it keeps what it says.
    fitted = [p for p in twin.flips(min_margin=0.0, bankroll=2.0) if p["id"] == SHARD and p["kind"] == "exalted"]
    assert fitted and all(p["two_prices"] == within[0]["two_prices"] and p["traded"] == within[0]["traded"] for p in fitted)
    # A plan across two markets names the market that has two prices, and shows each market's own.
    for plan in plans:
        assert set(plan["traded"]) == {plan["buy_market"], plan["sell_market"]}
        assert ("The Exalted market has two prices" in (plan["two_prices"] or "")) == ("exalted" in plan["traded"])
        assert "The Divine market" not in (plan["two_prices"] or "")


def test_a_session_pick_keeps_what_its_plan_says(twin):
    """A session plan lists picks, each a plan at a stake, and the page draws them like plans. The test
    league is too short for a replay with two sales, so the plan gets a stand-in for last week."""
    plan = next(p for p in twin.flips(min_margin=0.0) if p["id"] == SHARD and p["kind"] == "exalted")
    sold = {"return": 0.5, "sales": 4, "hours": 168, "stake": 5.0, "divines": 0.0}
    purse = 10 * plan["lot_cost"]
    (pick,) = session_plan([plan | {"replay": sold}], purse)["flips"]
    assert pick["two_prices"] == plan["two_prices"] and pick["traded"] == plan["traded"]
    assert (pick["buy_market"], pick["sell_market"]) == ("exalted", "exalted")
    # A plan that says nothing of the kind, as every PoE 1 plan, makes a pick with the fields it had.
    plain = {k: v for k, v in plan.items() if k not in ("traded", "two_prices")} | {"replay": sold}
    (pick,) = session_plan([plain], purse)["flips"]
    assert not {"traded", "two_prices", "buy_market", "sell_market"} & set(pick)


SAID = ("The Exalted market has two prices here: lately sellers got about 3 Exalted each and buyers paid "
        "about 30 Exalted.")


def test_the_advice_does_not_move_an_order_to_a_level_that_is_no_price(tmp_path):
    """A sell order at 29 Exalted stands where buyers pay 30. The plan's level, read off hourly averages,
    is 14. Told nothing, the advice is to re-price to 14, which halves the sale. Told that this market
    has two prices, it keeps the order and says them."""
    ledger = Ledger(tmp_path, game=POE2)
    ledger.add_order(TWIN, SHARD, "sell", "exalted", 29, 1, 100)
    rates = {"exalted": 0.02, "chaos": 0.05}
    prices = {SHARD: {"fair": 0.3, "exalted": 0.3, "chaos": None, "divine": None}}
    plans = {SHARD: {"sell": {"exalted": [{"currency_units": 14, "item_units": 1, "price": 0.28}]}}}
    (row,) = ledger.advise_orders(TWIN, prices, plans, rates)
    assert row["advice"] == "re-price" and row["suggest"]["currency_units"] == 14
    # Two prices in another market of the item say nothing about this order.
    prices[SHARD]["two_prices"] = {"divine": "The Divine market has two prices here."}
    assert ledger.advise_orders(TWIN, prices, plans, rates)[0]["advice"] == "re-price"
    prices[SHARD]["two_prices"] = {"exalted": SAID}
    (row,) = ledger.advise_orders(TWIN, prices, plans, rates)
    assert row["advice"] == "keep" and row["suggest"] is None
    assert row["reason"] == (f"{SAID} The desk's own level mixes the two, so it does not judge this order: "
                             "compare your price with the ratio the game shows.")


def test_the_ledger_page_keeps_an_order_posted_at_what_buyers_pay(twin_root, tmp_path):
    from vaalstreet.server import App

    app = App(twin_root, sync=False)
    release = app.on("poe2")
    try:
        app.ledger = Ledger(tmp_path, game=POE2)
        end = app.desk(TWIN).as_of + HOUR
        shard = app.ledger.add_order(TWIN, SHARD, "sell", "exalted", 29, 1, 100)
        rune = app.ledger.add_order(TWIN, RUNE, "sell", "exalted", 11, 1, 100)
        # Posted ten hours ago, under every hour's average since: each hour's whole volume "traded through".
        old_shard = app.ledger.add_order(TWIN, SHARD, "sell", "exalted", 4, 1, 100, t=end - 10 * HOUR)
        old_rune = app.ledger.add_order(TWIN, RUNE, "sell", "exalted", 9, 1, 100, t=end - 10 * HOUR)
        rows = {o["id"]: o for o in app.api_ledger({"league": TWIN})["orders"]}
    finally:
        release()
    assert rows[shard]["advice"] == "keep" and rows[shard]["suggest"] is None and rows[shard]["reason"].startswith(SAID)
    # The rune's Exalted market has one price: its order is judged as it always was.
    assert "two prices" not in rows[rune]["reason"]
    # A fill is proposed from hours whose average passed the order's price. In a market with two prices
    # the average is a mix, so the desk proposes nothing there; the rune's order gets its proposal.
    assert rows[old_shard]["proposed_fill"] is None and "traded_through" not in rows[old_shard]
    assert rows[old_rune]["traded_through"] == pytest.approx(10 * 5000) and rows[old_rune]["proposed_fill"] == 100


def test_the_stash_sell_plan_says_what_buyers_pay(twin, con, archive_root):
    """The stash's sell orders rest at a flip plan's sell level, so a line in such a market says both
    prices too. The order itself is the one the level gives."""
    (row,) = check.stash_plan(twin, {SHARD: 40})["rows"]
    assert row["exalted"]["traded"] == {"low": 3.0, "high": 30.0, "two_prices": True}
    assert row["divine"]["traded"]["two_prices"] is False
    # The line names the market with two prices whichever market it recommends.
    assert row["two_prices"] == (f"{SAID} A sell order here is read off hourly averages, which mix the two, "
                                 "so it can ask far less than buyers pay.")
    (rune,) = check.stash_plan(twin, {RUNE: 40})["rows"]
    assert rune["two_prices"] is None
    # PoE 1's sell plan has no such field.
    desk = Desk.build(con, NEW, root=archive_root)
    item = next(p["id"] for p in desk.flips(min_margin=0.0))
    (row,) = check.stash_plan(desk, {item: 40})["rows"]
    assert all("traded" not in (row.get(m.key) or {}) for m in POE1.markets) and "two_prices" not in row


def test_a_market_with_one_price_is_not_marked(twin):
    i = twin.panel.index(RUNE)
    assert twin.two_prices({"id": RUNE, "buy_market": "exalted", "sell_market": "exalted"}) == {
        "traded": {"exalted": twin.traded("exalted", i)}, "two_prices": None}
    assert twin.traded("exalted", i)["high"] < POE2.two_prices * twin.traded("exalted", i)["low"]
    assert twin.traded("exalted", i)["two_prices"] is False


def test_a_market_that_hardly_traded_says_nothing(twin):
    """The dust traded in 3 of the last 24 hours. A median of three hours says little, so the desk says
    neither price and does not mark the market."""
    assert 3 < TRADED_HOURS
    assert twin.traded("exalted", twin.panel.index(DUST)) is None
    assert twin.two_prices({"id": DUST, "buy_market": "exalted", "sell_market": "exalted"}) == {
        "traded": {"exalted": None}, "two_prices": None}


@pytest.mark.parametrize("last, why", [
    ("joke", "one hour's 3,000 Exalted for one is not what buyers pay"),
    ("sellers", "an hour in which nobody bought does not say what buyers pay"),
])
def test_the_latest_hour_is_believed_only_near_the_days_median(tmp_path, last, why):
    desk = desk_of(build(tmp_path, last=last))
    assert desk.traded("exalted", desk.panel.index(SHARD)) == {"low": 3.0, "high": 30.0, "two_prices": True}, why


def test_the_price_shown_follows_a_market_that_moved(tmp_path):
    """Buyers paid 30 for most of the last day and 50 in its last five hours. The day's median still
    says 30; the game shows 50 now, and 50 is within a factor of two of the median, so the desk says 50."""
    assert 50 <= LATELY_WITHIN * HIGH
    desk = desk_of(build(tmp_path, high_from={HOURS - 5: 50}))
    assert desk.traded("exalted", desk.panel.index(SHARD)) == {"low": 3.0, "high": 50.0, "two_prices": True}


def test_the_two_prices_at_an_hour_read_nothing_after_it(tmp_path):
    """Buyers pay 55 from hour 48 on. The desk as it stood at hour 47 says 30, whatever came later."""
    root = build(tmp_path, high_from={48: 55})
    then, now = desk_of(root, as_of=H0 + 47 * HOUR), desk_of(root)
    assert then.traded("exalted", then.panel.index(SHARD)) == {"low": 3.0, "high": 30.0, "two_prices": True}
    assert now.traded("exalted", now.panel.index(SHARD)) == {"low": 3.0, "high": 55.0, "two_prices": True}
    # And it is the same answer as a desk on an archive that ends at that hour.
    short = desk_of(build(tmp_path / "short", hours=48))
    plan = {"id": SHARD, "buy_market": "exalted", "sell_market": "divine"}
    assert then.two_prices(plan) == short.two_prices(plan)


def test_poe1s_plans_are_as_they_were(con, archive_root):
    """The desk says this for PoE 2. PoE 1's plans carry no new field, so its page is unchanged."""
    assert POE1.two_prices is None and POE2.two_prices == 2.0
    plans = Desk.build(con, NEW, root=archive_root).flips(min_margin=0.0)
    assert plans and not any("traded" in plan or "two_prices" in plan for plan in plans)
    # Asked directly, a PoE 1 desk states the two prices and marks nothing.
    desk = Desk.build(con, NEW, root=archive_root)
    spans = [desk.traded("chaos", i) for i in range(len(desk.panel.items))]
    assert any(spans) and not any(span["two_prices"] for span in spans if span)


def test_a_price_is_written_as_a_player_reads_a_ratio():
    exalted, divine = POE2.market("exalted"), POE2.market("divine")
    assert _each(3, exalted) == "3 Exalted" and _each(7.4, exalted) == "7.4 Exalted"
    assert _each(89, exalted) == "89 Exalted" and _each(1234.4, exalted) == "1,234 Exalted"
    assert _each(1, divine) == "1 Divine" and _each(2.5, divine) == "2.5 Divines"
    assert _each(1 / 14, divine) == "1 Divine for 14" and _each(0.02, divine) == "1 Divine for 50"
    assert _each(0.4, divine) == "1 Divine for 2.5"
    # Just under one each is a price, not "1 Chaos for 1".
    assert _each(0.9545, POE2.market("chaos")) == "0.95 Chaos"
