"""Path of Exile 2: three markets per item, counted in Divines. The known answers are in tests/poe2.py."""

from __future__ import annotations

import math

import pytest
from conftest import HOUR
from poe2 import (BONE, BONE_EXALTED, CHAOS_PER_DIVINE, DAWN, DAWN_HOURS, DAWN_START, DUSK, GEM, H0, JOKE, JOKE_HOUR,
                  RUNE, RUNE_CHAOS, RUNE_DIVINE, RUNE_PRICE, exalted_per_divine, rune_price, swing)

from vaalstreet import basket, calibrate, check
from vaalstreet.db import connect
from vaalstreet.desk import Desk
from vaalstreet.games import CHAOS, DIVINE, EXALTED, POE1, POE2
from vaalstreet.leagues import LeagueBook
from vaalstreet.ledger import Ledger
from vaalstreet.paths import ledger_file

LAST = DAWN_HOURS - 1  # Dawn's last league hour: a Divine costs 145.5 Exalted
KINDS = {"divine", "exalted", "chaos", "exalted-chaos", "exalted-divine", "chaos-divine"}


@pytest.fixture()
def con2(poe2_root):
    connection = connect(poe2_root, "poe2")
    yield connection
    connection.close()


@pytest.fixture(scope="module")
def desk2(poe2_root):
    connection = connect(poe2_root, "poe2")
    yield Desk.build(connection.cursor(), DAWN, realm="poe2", root=poe2_root)
    connection.close()


def hour_of(h: int) -> int:
    return H0 + (DAWN_START + h) * HOUR


def price_row(con, item: str, h: int) -> dict:
    cur = con.execute("SELECT * FROM prices WHERE league = ? AND item = ? AND epoch(hour) = ?", [DAWN, item, hour_of(h)])
    return dict(zip([c[0] for c in cur.description], cur.fetchone()))


# ------------------------------------------------------------------ prices
def test_each_market_is_priced_in_divines_at_its_own_hours_rate(con2):
    """At Dawn's hour 50 a Divine costs 75 Exalted and 20 Chaos. The rune's Exalted market prints
    0.2 x swing Divines' worth of Exalted, its Chaos market 4% more and its Divine market 10% more."""
    row, p = price_row(con2, RUNE, 50), RUNE_PRICE * swing(50)
    assert row["bridge"] == pytest.approx(1 / 75) and row["c_rate"] == pytest.approx(1 / CHAOS_PER_DIVINE)
    # Volumes are whole numbers, so a market's price is exact to a few parts in ten thousand.
    assert row["r_price"] == pytest.approx(p * RUNE_DIVINE, rel=5e-4)
    assert row["b_price"] == pytest.approx(p, rel=5e-4)
    assert row["c_price"] == pytest.approx(p * RUNE_CHAOS, rel=5e-4)
    assert (row["r_volume"], row["b_volume"], row["c_volume"], row["volume"]) == (20_000, 40_000, 10_000, 70_000)
    assert row["price"] == pytest.approx(rune_price(50), rel=5e-4)


def test_a_joke_trade_in_one_market_is_left_out_of_the_price(con2):
    """At hour 100 the Chaos market prints five times the rune's price: more than three times the
    Exalted market's, which moved the most units and leads. The price is the other two markets'."""
    row = price_row(con2, RUNE, JOKE_HOUR)
    assert row["c_price"] == pytest.approx(RUNE_PRICE * swing(JOKE_HOUR) * RUNE_CHAOS * JOKE, rel=5e-4)
    assert row["volume"] == 60_000
    assert row["price"] == pytest.approx(rune_price(JOKE_HOUR, joke=True), rel=5e-4)


def test_a_currency_is_priced_in_the_other_markets_never_in_its_own(con2):
    exalted, chaos = price_row(con2, EXALTED, 50), price_row(con2, CHAOS, 50)
    assert exalted["b_price"] is None and chaos["c_price"] is None
    assert exalted["r_price"] == pytest.approx(1 / 75) and exalted["c_price"] == pytest.approx(1 / 75, rel=1e-3)
    assert chaos["r_price"] == pytest.approx(0.05) and chaos["b_price"] == pytest.approx(0.05, rel=1e-3)
    # The Divine is what everything is counted in, so the archive has no price for it.
    assert con2.execute("SELECT count(*) FROM prices WHERE item = ?", [DIVINE]).fetchone()[0] == 0


def test_poe1_prices_are_not_rebuilt_for_poe2s_version(poe2_root):
    """Each game stamps its own price version, so adding PoE 2 never rebuilds a PoE 1 archive."""
    from vaalstreet.ingest import PRICES_VERSIONS
    from vaalstreet.paths import prices_dir

    assert (prices_dir(poe2_root) / "VERSION.poe2").read_text() == PRICES_VERSIONS["poe2"]
    assert not (prices_dir(poe2_root) / "VERSION").exists()


# -------------------------------------------------------------------- desk
def test_the_desk_counts_in_divines(desk2):
    assert desk2.game is POE2
    rate = 1 / exalted_per_divine(DAWN, LAST)
    assert desk2.rates == pytest.approx({"divine": 1.0, "exalted": rate, "chaos": 0.05}, rel=1e-4)
    # A Divine is worth one of what the desk counts in, and 145.5 of the everyday currency.
    assert desk2.store_rate == 1.0 and desk2.store_price == pytest.approx(145.5)
    assert desk2.summary()["bridge"] == pytest.approx(145.5)
    # The bone stands still at 2 Exalted, so in Divines it is worth what 2 Exalted are now.
    assert desk2.fair(BONE) == pytest.approx(BONE_EXALTED * rate, rel=0.01)
    assert desk2.fair(DIVINE) == 1.0


def test_every_pair_of_markets_has_its_own_premium(desk2):
    i = desk2.panel.index(RUNE)
    assert set(desk2.premiums) == {"exalted-chaos", "exalted-divine", "chaos-divine"}
    assert desk2.premiums["exalted-chaos"][i] == pytest.approx(math.log(RUNE_CHAOS), abs=0.005)
    assert desk2.premiums["exalted-divine"][i] == pytest.approx(math.log(RUNE_DIVINE), abs=0.005)
    assert desk2.premiums["chaos-divine"][i] == pytest.approx(math.log(RUNE_DIVINE / RUNE_CHAOS), abs=0.005)


def test_the_market_table_has_a_price_for_each_market(desk2):
    rows = {r["id"]: r for r in desk2.market()}
    rune = rows[RUNE]
    assert rune["chaos"] / rune["exalted"] == pytest.approx(RUNE_CHAOS, rel=0.005)
    assert rune["divine"] / rune["exalted"] == pytest.approx(RUNE_DIVINE, rel=0.005)
    assert rows[GEM]["chaos"] is None and rows[BONE]["divine"] is None and rows[BONE]["chaos"] is None
    assert rows[EXALTED]["exalted"] is None and rows[CHAOS]["chaos"] is None


def test_flip_plans_post_in_their_markets_currency(desk2):
    plans = {f["kind"]: f for f in desk2.flips() if f["id"] == RUNE}
    assert set(plans) == KINDS
    cross = plans["exalted-divine"]
    assert (cross["buy_market"], cross["sell_market"]) == ("exalted", "divine")
    buy, sell = cross["buy_order"], cross["sell_order"]
    assert (buy["currency"], sell["currency"]) == ("Exalted", "Divine")
    # An order's price is in Divines: its whole-number ratio at the currency's rate now.
    assert buy["price"] == pytest.approx(buy["currency_units"] / buy["item_units"] * desk2.rate("exalted"), rel=1e-4)
    assert sell["price"] == pytest.approx(sell["currency_units"] / sell["item_units"], rel=1e-4)
    # Buying in the Exalted market and selling in the Divine market, 10% dearer, plus the swing between the levels.
    assert 0.08 < cross["margin"] < 0.16
    assert plans["exalted"]["buy_order"]["currency"] == plans["exalted"]["sell_order"]["currency"] == "Exalted"


def test_a_round_trip_stops_at_the_exalted_orb(desk2):
    """Sell a gem for Exalted (5% dear), buy runes with them and sell those for Divines (10% dear)."""
    (trip,) = desk2.loops()
    assert [x["id"] for x in trip["path"]] == [GEM, EXALTED, RUNE] and trip["via"] == ["exalted", "exalted"]
    assert trip["edge"] == pytest.approx(1.05 * 1.10 - 1, abs=0.005)
    assert (trip["buy_market"], trip["sell_market"], trip["start_currency"]) == ("divine", "divine", "Divine")
    steps = trip["trip"]["steps"]
    assert [s["kind"] for s in steps] == ["buy", "exalted", "exalted", "sell"]
    assert steps[0]["give_id"] == steps[-1]["get_id"] == DIVINE and steps[1]["get_id"] == steps[2]["give_id"] == EXALTED
    # A purse too small for Divines stays in the everyday currency's market, where there is no stop to make.
    assert desk2.loops(chaos_only=True) == []


def test_a_round_trips_rates_are_its_own_one_per_swap(desk2, archive_root, con):
    """Found by comparing the answers on real PoE 1 history with the released desk's: a round trip's
    `rates` (what each swap gives per unit) had been overwritten with the currencies' prices."""
    from conftest import NEW

    for d in (desk2, Desk.build(con, NEW, root=archive_root)):
        rows = d.loops()
        assert rows
        for row in rows:
            assert isinstance(row["rates"], list) and len(row["rates"]) == row["swaps"]
            assert all(isinstance(rate, float) and rate > 0 for rate in row["rates"])


def test_the_replay_measures_against_divines_which_stand_still(desk2):
    """PoE 2's stake is in Divines, so holding Divines makes nothing; the stake is 1,000 PoE 1 Chaos' worth."""
    replay = desk2.replay()
    assert {kind for kind, _, _ in replay} == KINDS
    assert all(row["divines"] == 0 and row["stake"] == 5.0 and row["vs_divine"] == row["return"] for row in replay.values())


@pytest.mark.parametrize("h", [40, 110, 160])
def test_the_desk_at_an_hour_reads_nothing_after_it(desk2, poe2_root, h):
    """A desk as it stood at league hour h agrees with the last one on every hour both have: each
    market's price and fair value, the two rates, and the fair value they make together."""
    cut = connect(poe2_root, "poe2", until=hour_of(h))
    try:
        then = Desk.build(cut, DAWN, realm="poe2", root=poe2_root)
        assert then.as_of == hour_of(h) and len(then.panel.hours) == h + 1
        early, full = then.series(RUNE), desk2.series(RUNE)
        assert then.rates == pytest.approx({"divine": 1.0, "exalted": 1 / exalted_per_divine(DAWN, h), "chaos": 0.05}, rel=1e-4)
    finally:
        cut.close()
    n = len(early["t"])
    assert early["t"] == full["t"][:n] and n == h + 1
    for key in ("fair", "fair_low", "fair_high", "price", "divine", "exalted", "chaos", "divine_fair", "exalted_fair",
                "chaos_fair"):
        assert early[key] == full[key][:n], key
    assert early["rates"] == {market: series[:n] for market, series in full["rates"].items()}


# ------------------------------------------------------------- stash, fills
def test_a_stash_is_valued_in_divines_and_planned_in_each_market(desk2):
    valued = check.stash_value(desk2, {RUNE: 100, DIVINE: 3, BONE: 10})
    rows = {r["id"]: r for r in valued["rows"]}
    assert rows[DIVINE]["value"] == 3.0 and rows[RUNE]["best"] == "divine" and rows[BONE]["best"] == "exalted"
    # Against the next best market, the Chaos one: 1.10 / 1.04 - 1.
    assert rows[RUNE]["best_by"] == pytest.approx(RUNE_DIVINE / RUNE_CHAOS - 1, abs=0.003)
    plan = {r["id"]: r for r in check.stash_plan(desk2, {RUNE: 100, DIVINE: 3, BONE: 10})["rows"]}
    assert plan[RUNE]["best"] == "divine" and plan[RUNE]["divine"]["order"]["currency"] == "Divine"
    assert plan[BONE]["exalted"]["order"] == {"currency": "Exalted", "currency_units": 2, "item_units": 1,
                                             "price": pytest.approx(2 / 145.5, rel=1e-4)}
    assert plan[DIVINE]["why"] == "Divines are what the desk counts in; there is nothing to sell them for."
    assert check.resolve(desk2, "divine orb") == DIVINE


def test_a_basket_costs_what_its_cheapest_markets_ask(desk2):
    out = basket.cost(desk2, [(RUNE, 10), (DIVINE, 1)])
    rune = next(r for r in out["items"] if r["id"] == RUNE)
    assert rune["market"] == "exalted" and out["cost"] == pytest.approx(1 + 10 * desk2.fair(RUNE), rel=1e-5)
    assert set(out["series"]["rates"]) == {"exalted", "chaos"} and len(out["series"]["rates"]["exalted"]) == len(out["series"]["t"])


def test_an_exalted_order_is_compared_at_each_hours_exalted_rate(desk2):
    """A buy order of 1 rune for 16 Exalted, posted at hour 100 and read ten hours later. A Divine costs
    100 Exalted at hour 100, so the order bids 0.16 Divine: under the rune's lowest price there (0.19),
    and nothing trades through it. At 30 Exalted it bids 0.3 and every unit of those hours does: the
    hour it was posted in and ten more, 40,000 runes each in the Exalted market."""
    t = hour_of(100)
    order = {"item": RUNE, "market": "exalted", "side": "buy", "currency_units": 16, "item_units": 1, "units": 10 ** 9,
             "filled": 0, "created": t}
    assert calibrate.traded_through(order, desk2.panel, t, t + 11 * HOUR, game=POE2) == 0
    assert calibrate.traded_through(order | {"currency_units": 30}, desk2.panel, t, t + 11 * HOUR, game=POE2) == 11 * 40_000


# ------------------------------------------------------------------ ledger
def test_each_game_has_a_ledger_of_its_own(tmp_path):
    assert ledger_file(tmp_path).name == "desk.sqlite" and ledger_file(tmp_path, "poe2").name == "desk.poe2.sqlite"
    one, two = Ledger(tmp_path), Ledger(tmp_path, game=POE2)
    one.add_trade("L", "orb", "buy", 10, 2)
    assert two.trades("L") == [] and one.path != two.path


def test_the_poe2_ledger_counts_in_divines(tmp_path):
    ledger = Ledger(tmp_path, game=POE2)
    # 10 runes for 30 Exalted each while an Exalted is 0.01 Divine: 0.3 Divine each.
    ledger.add_trade(DAWN, RUNE, "buy", 10, 30, market="exalted", bridge=0.01)
    ledger.add_trade(DAWN, RUNE, "sell", 10, 0.4, market="divine")
    assert sorted(t["price"] for t in ledger.trades(DAWN)) == pytest.approx([0.3, 0.4])
    assert ledger.positions(DAWN)[RUNE]["realized"] == pytest.approx(1.0)
    with pytest.raises(ValueError, match="An Exalted-market price needs the Exalted price"):
        ledger.add_trade(DAWN, RUNE, "buy", 1, 30, market="exalted")
    order = ledger.add_order(DAWN, RUNE, "buy", "exalted", 30, 1, 10, gold=1200)
    ledger.fill_order(order, 10, bridge=0.01)
    # A buy pays the item's fee; a sale for Exalted would be filed under the Exalted Orb.
    assert ledger.gold_fees(DAWN)[RUNE]["gold_per_unit"] == 120
    sale = ledger.add_order(DAWN, RUNE, "sell", "exalted", 40, 1, 10, gold=48000)
    assert ledger.gold_fees(DAWN)[EXALTED]["gold_per_unit"] == 120 and sale


def test_the_poe1_ledger_has_no_exalted_market(tmp_path):
    ledger = Ledger(tmp_path)
    assert ledger.game is POE1
    with pytest.raises(ValueError, match="market chaos/divine"):
        ledger.add_order("L", "orb", "buy", "exalted", 30, 1, 10)
    with pytest.raises(ValueError, match="The market is chaos or divine"):
        ledger.add_trade("L", "orb", "buy", 1, 30, market="exalted", bridge=0.01)


# ----------------------------------------------------------------- leagues
def test_league_prices_read_in_exalted_or_in_divines(con2):
    book = LeagueBook(con2.cursor(), "poe2")
    assert book.precedents(DAWN) == [DUSK]
    # The archive has no price for the Divine, so its price in Exalted comes from the Exalted's own.
    days = {r["day"]: r for r in book.divine_curve()[DUSK]}
    assert days[1]["price"] == pytest.approx(62.5, rel=1e-3) and days[1]["price_div"] == 1.0
    assert book.divine_timing(DAWN)["advice"].startswith(
        "In the one past challenge league on disk (Dusk), the Divine was cheapest in Exalted on day 1 ")


def test_a_currency_has_no_row_in_its_own_unit(con2):
    book = LeagueBook(con2.cursor(), "poe2")
    in_exalted = {r["id"]: r for r in book.playbook(DAWN, 3, unit="exalted", min_leagues=1)["items"]}
    in_divines = {r["id"]: r for r in book.playbook(DAWN, 3, unit="divine", min_leagues=1)["items"]}
    assert EXALTED not in in_exalted and DIVINE in in_exalted
    assert DIVINE not in in_divines and EXALTED in in_divines
    # The bone stands still in Exalted and falls with the Exalted in Divines.
    assert in_exalted[BONE]["median"] == pytest.approx(0, abs=1e-3)
    assert in_divines[BONE]["median"] == pytest.approx(in_divines[EXALTED]["median"], abs=1e-3) and in_divines[BONE]["median"] < -0.2
    # Today's price is in Divines whatever the unit: it is what the page turns into the unit shown.
    assert in_exalted[BONE]["chaos_now"] == pytest.approx(in_divines[BONE]["price_now"])


def test_a_league_start_is_read_in_exalted_with_a_row_for_the_divine(con2):
    launch = LeagueBook(con2.cursor(), "poe2").launch(DAWN)
    rows = {r["id"]: r for r in launch["items"]}
    assert launch["unit"] == "exalted" and DIVINE in rows and EXALTED not in rows
    # Dusk's Divine falls from 75 Exalted to 60 over the first 36 hours and climbs back after.
    assert rows[DIVINE]["first"] == "fall" and rows[BONE]["first"] == "flat"
    in_divines = {r["id"] for r in LeagueBook(con2.cursor(), "poe2").launch(DAWN, unit="divine")["items"]}
    assert EXALTED in in_divines and DIVINE not in in_divines


def test_league_analytics_in_poe2_ignore_later_hours(poe2_root):
    """A book opened at Dawn's hour 60 gives the same launch and Divine timing as the last one: both
    read only Dusk, which had ended, and neither knows Dawn's later days."""
    def answers(until=None):
        con = connect(poe2_root, "poe2", until=until)
        try:
            book = LeagueBook(con.cursor(), "poe2")
            return book.launch(DAWN)["items"], book.divine_timing(DAWN)["by_league"], book.day_of(DAWN)
        finally:
            con.close()

    early, late = answers(hour_of(60)), answers()
    assert early[:2] == late[:2] and early[2] == 2 and late[2] == 7



def test_a_poe2_stash_changes_in_divines_since_its_last_snapshot(both_server):
    """A PoE 2 snapshot's worth is in Divines, so its change is the same number counted either way:
    nothing is divided by the Exalted's price. 100 runes are worth 20.69 Divines at Dawn's last hour;
    100 more double that."""
    from conftest import call

    call(f"{both_server}/api/game", {"game": "poe2"})
    call(f"{both_server}/api/stash", {"league": DAWN, "item": RUNE, "units": 100})
    call(f"{both_server}/api/snapshot", {"league": DAWN})
    call(f"{both_server}/api/stash", {"league": DAWN, "item": RUNE, "units": 200})
    out = call(f"{both_server}/api/stash?league={DAWN}")[1]
    worth = 100 * rune_price(DAWN_HOURS - 1)
    assert out["last"]["bridge"] == 1.0 and out["last"]["value"] == pytest.approx(worth, rel=2e-2)
    since = out["since_last"]
    assert since["change"] == pytest.approx(out["total"]["value"] - out["last"]["value"])
    assert since["change_divine"] == pytest.approx(since["change"])


def test_the_ledger_page_proposes_a_fill_for_an_exalted_order(both_root, tmp_path):
    """A buy at 40 Exalted each is above the rune's Exalted market in every one of Dawn's last 10 hours
    (about 29 Exalted), which trade 40,000 an hour: 400,000 traded through, and at a tenth of the flow
    40,000 likely filled. A buy at 16 Exalted was never reached."""
    from vaalstreet.server import App

    app = App(both_root, sync=False)
    release = app.on("poe2")
    try:
        app.ledger = Ledger(tmp_path, game=POE2)
        end = app.desk(DAWN).as_of + HOUR
        dear = app.ledger.add_order(DAWN, RUNE, "buy", "exalted", 40, 1, 10 ** 6, t=end - 10 * HOUR)
        cheap = app.ledger.add_order(DAWN, RUNE, "buy", "exalted", 16, 1, 10 ** 6, t=end - 10 * HOUR)
        answer = app.api_ledger({"league": DAWN})
        rows = {o["id"]: o for o in answer["orders"]}
    finally:
        release()
    # The page writes the Ledger's amounts at the rates of the answer itself: 145.5 Exalted a Divine.
    assert 1 / answer["rates"]["exalted"] == pytest.approx(145.5) and answer["bridge"] == pytest.approx(145.5)
    assert rows[dear]["traded_through"] == pytest.approx(400_000)
    assert rows[dear]["likely_filled"] == 40_000 and rows[dear]["proposed_fill"] == 40_000
    assert rows[cheap]["traded_through"] == 0 and not rows[cheap]["proposed_fill"]
