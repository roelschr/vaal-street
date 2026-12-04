"""Gold per plan, the Gold-budgeted session plan, and the time each plan takes."""

from __future__ import annotations

import pytest

from conftest import ITEM, NEW
from vaalstreet.desk import Costs, Desk, session_plan, whole_trip
from vaalstreet.games import EXALTED, POE2
from vaalstreet.ingest import CHAOS, DIVINE


@pytest.fixture()
def desk(con, archive_root):
    return Desk.build(con, NEW, root=archive_root)


def asked(plan):
    """What one item's sell order wants: (the currency's id, how much of it per item)."""
    order = plan["sell_order"]
    return (DIVINE if order["currency"] == "Divine" else CHAOS), order["currency_units"] / order["item_units"]


def test_flip_gold_from_learned_table_assumed_and_unknown_fees(desk):
    learned = {ITEM: {"gold_per_unit": 5.0, "trades": 3}}
    # The table knows the two currencies, and has a number for the orb that your own record must beat.
    table = {CHAOS: 0.5, DIVINE: 20.0, ITEM: 99.0}
    plans = desk.flips(min_margin=0.0, costs=Costs(learned, assumed=2.0, minutes_per_order=1.5, table=table))
    mine = next(p for p in plans if p["id"] == ITEM)
    # Known answer: the buy order wants the orb, 5 Gold from your record. The sell order wants its
    # market's currency: what one orb is sold for, times 0.5 Gold a Chaos or 20 a Divine.
    currency, per_item = asked(mine)
    assert mine["gold_buy"] == 5 and mine["gold_sell"] == pytest.approx(per_item * table[currency], rel=1e-3)
    assert mine["gold"] == pytest.approx(5 + per_item * table[currency], rel=1e-3)
    assert mine["gold_sources"] == [{"id": ITEM, "source": "your trades", "trades": 3},
                                    {"id": currency, "source": "fee table"}]
    assert mine["chaos_per_1000_gold"] == pytest.approx(1000 * (mine["sell"] - mine["buy"]) / mine["gold"], rel=1e-3)
    units = mine["profit_per_hour"] / (mine["sell"] - mine["buy"])
    assert mine["gold_per_hour"] == pytest.approx(mine["gold"] * units, rel=1e-3)
    # Two orders at 1.5 minutes each: three minutes of your time per hour of market time.
    assert mine["orders"] == 2 and mine["minutes"] == 3
    assert mine["profit_per_own_hour"] == pytest.approx(mine["profit_per_hour"] * 20, rel=1e-3)

    # Items neither your records nor the table know fall back to your assumed 2 Gold.
    others = [p for p in plans if p["id"] not in (ITEM, DIVINE)]
    assert others and all(p["gold_buy"] == 2 and p["gold_sources"][0]["source"] == "your assumption" for p in others)

    blind = desk.flips(min_margin=0.0)
    assert len(blind) == len(plans), "an unknown fee never drops a plan"
    assert all(p["gold"] is None and p["chaos_per_1000_gold"] is None and p["gold_per_hour"] is None
               and p["gold_sources"][0]["source"] == "unknown" and p["minutes"] == 2 for p in blind)
    # The item's fee alone is not enough: the sell order's Gold is unknown without the currency's fee.
    half = next(p for p in desk.flips(min_margin=0.0, costs=Costs(learned)) if p["id"] == ITEM)
    assert half["gold_buy"] == 5 and half["gold_sell"] is None and half["gold"] is None


def test_an_order_pays_for_what_it_wants():
    # The two buy orders read off the game in November 2026, at the fees poedb lists (a Stacked Deck
    # 35, an Eldritch Exalted Orb 525), and the same rule applied to an order that wants Chaos (15 each),
    # which is how the desk assumes a sale is charged.
    costs = Costs(table={"deck": 35.0, "eldritch": 525.0, CHAOS: 15.0, DIVINE: 250.0})
    assert costs.order("deck", 13)[0] == 455       # 13 Stacked Decks wanted for 43 Chaos
    assert costs.order("eldritch", 1)[0] == 525    # 1 Eldritch Exalted Orb wanted for 2 Chaos
    assert costs.order(CHAOS, 140)[0] == 2100      # 140 Chaos wanted for 1 Divine
    # As the ledger records orders: a buy wants the item, a sell wants its market's currency.
    assert costs.posted("deck", "buy", "chaos", 13, 43 / 13) == 455
    assert costs.posted("deck", "sell", "chaos", 20, 3.5) == 20 * 3.5 * 15
    assert costs.posted("deck", "sell", "divine", 49, 1 / 49) == pytest.approx(250)
    assert Costs().posted("deck", "sell", "divine", 49, 1 / 49) is None

    # The buy order read off PoE 2 on 4 December 2026: 24 Orbs of Augmentation wanted for 20 Exalted
    # Orbs cost 480 Gold, at the fees poe2db lists (an Orb of Augmentation 20, an Exalted Orb 120).
    # It paid for what it wanted, as in PoE 1, and not for what it gave (20 x 120 = 2,400).
    there = Costs(table={"augmentation": 20.0, EXALTED: 120.0}, ref=POE2.ref.item,
                  currencies={m.key: m.item for m in POE2.markets})
    assert there.order("augmentation", 24)[0] == 480
    assert there.posted("augmentation", "buy", "exalted", 24, 20 / 24) == 480
    assert there.posted("augmentation", "sell", "exalted", 24, 20 / 24) == pytest.approx(20 * 120)  # assumed

    # Known answer for one deck flipped: 35 Gold to buy it. Sold 2 for 7 Chaos, the sell order wants
    # 3.5 Chaos: 52.5 Gold. Sold 49 for 1 Divine, it wants 1/49 Divine: about 5.1 Gold.
    deck = {"id": "deck", "buy": 3.33, "sell": 3.5, "profit_per_hour": 17.0, "units_per_hour": 100.0,
            "buy_order": {"currency": "Chaos", "currency_units": 10, "item_units": 3},
            "sell_order": {"currency": "Chaos", "currency_units": 7, "item_units": 2}}
    in_chaos = costs.flip(deck)
    assert (in_chaos["gold_buy"], in_chaos["gold_sell"], in_chaos["gold"]) == (35, 52.5, 87.5)
    in_divines = costs.flip(deck | {"sell_order": {"currency": "Divine", "currency_units": 1, "item_units": 49}})
    assert in_divines["gold"] == pytest.approx(35 + 250 / 49, rel=1e-3)
    assert [s["id"] for s in in_divines["gold_sources"]] == ["deck", DIVINE]


def test_zero_fee_gives_no_ratio_rather_than_infinity(desk):
    plan = desk.flips(min_margin=0.0, costs=Costs(assumed=0.0, table={CHAOS: 0.0, DIVINE: 0.0}))[0]
    assert plan["gold"] == 0 and plan["chaos_per_1000_gold"] is None


def test_conversion_and_round_trip_gold(desk):
    # The assumed fee is per item and never prices a currency, so the table gives those: 1 Gold each.
    one = Costs(assumed=1.0, table={CHAOS: 1.0, DIVINE: 1.0})
    assert desk.conversions(costs=Costs(assumed=1.0))[0]["gold"] is None, "an assumption alone cannot price the sale"
    rows = desk.conversions(costs=one)
    card = next(r for r in rows if r["reward_id"] != "chaos")
    # At 1 Gold for anything wanted: the cards bought, and the Chaos the reward is sold for.
    assert card["gold"] == pytest.approx(card["need"] + card["proceeds"], rel=1e-3) and card["orders"] == 2
    assert card["chaos_per_1000_gold"] == pytest.approx(1000 * (card["proceeds"] - card["cost"]) / card["gold"], rel=1e-3)
    assert all(r["gold"] is None for r in desk.conversions())

    loops = desk.loops(costs=one)
    trip = next(r for r in loops if r["via"] == ["divine", "divine"])
    # The whole trip of test_models' Divine stop: buy 42 orbs, sell them for 3 Divines, buy 117 embers with
    # those and sell the embers for 468 Chaos. At 1 Gold for anything wanted: 42 + 3 + 117 + 468 = 630 Gold
    # in four orders, for a profit of 468 - 406 = 62 Chaos.
    assert [s["get"] for s in trip["trip"]["steps"]] == [42, 3, 117, 468]
    assert trip["gold"] == 630 and trip["orders"] == 4 and trip["profit_per_trip"] == 62
    assert trip["chaos_per_1000_gold"] == pytest.approx(1000 * 62 / 630, rel=1e-3)
    # Gold an hour: the trips an hour that Est. / hour assumes, times the Gold of one.
    assert trip["gold_per_hour"] == pytest.approx(630 * trip["profit_per_hour"] / 62, rel=1e-3)
    first = trip["path"][0]["id"]
    partial = desk.loops(costs=Costs({first: {"gold_per_unit": 1.0, "trades": 1}}))
    same = next(r for r in partial if r["path"] == trip["path"])
    assert same["gold"] is None, "one item without a fee makes the trip's Gold unknown"


def plan(id, margin, lot, flow, per_1000, kind="chaos", buy=1.0, gold=None):
    """A hand-made flip plan. `gold` is Gold per unit flipped (both orders)."""
    if gold is None and per_1000 is not None:
        gold = 1000 * margin * buy / per_1000
    return {"id": id, "name": id, "kind": kind, "margin": margin, "lot_cost": lot, "flow_value": flow,
            "replay": {"return": 0.1, "sales": 3}, "buy_order": {}, "sell_order": {}, "buy": buy,
            "gold": gold, "chaos_per_1000_gold": per_1000, "minutes": 2}


def test_session_plan_without_budget_matches_the_old_rule():
    plans = [plan("a", 0.10, 10, 1000, 5), plan("b", 0.20, 10, 1000, 1), plan("c", 0.05, 500, 1000, 50),
             plan("a", 0.30, 10, 1000, 9, "cross")]
    out = session_plan(plans, 100)
    # Known answer: stakes are 25 each (a quarter of 100), ranked by margin; one plan per item; "c"'s lot is too big.
    assert [p["id"] for p in out["flips"]] == ["a", "b"] and out["flips"][0]["kind"] == "cross"
    assert out["expected_per_hour"] == pytest.approx(0.3 * 12.5 + 0.2 * 12.5) and out["deployed"] == 50
    assert out["gold_unknown"] == [] and out["gold_used"] is None


def test_a_lot_bigger_than_a_quarter_must_fill_within_the_session():
    # Like Omen of Fortune on Covens: one unit costs 84% of a 3,000 c purse and trades 0.05 an hour,
    # a lot every 20 hours. A lot of the same size that fills in 2 hours stays, flagged.
    slow = plan("slow", 0.50, 2521, 10_000, None) | {"units_per_hour": 0.05, "buy_order": {"item_units": 1}}
    fast = plan("fast", 0.20, 1200, 10_000, None) | {"units_per_hour": 0.5, "buy_order": {"item_units": 1}}
    small = plan("small", 0.10, 50, 10_000, None) | {"units_per_hour": 0.01}
    out = session_plan([slow, fast, small], 3000)
    picks = {p["id"]: p for p in out["flips"]}
    assert set(picks) == {"fast", "small"}
    assert picks["fast"]["stake"] == 1200 and picks["fast"]["lot_share"] == 0.4, "one lot is 40% of your purse"
    assert picks["small"]["stake"] == 750 and picks["small"]["lot_share"] is None, "a quarter, as before"


def test_session_plan_under_a_gold_budget_for_the_session():
    plans = [plan("a", 0.10, 10, 1000, 5), plan("b", 0.20, 10, 1000, 1), plan("d", 0.10, 10, 1000, 20),
             plan("u", 0.50, 10, 1000, None)]
    out = session_plan(plans, 100, gold_budget=300)
    # Known answer: at buy price 1, "d" costs 1000 x 0.1 / 20 = 5 Gold per unit flipped, so posting its
    # 25 c stake once costs 125 Gold. "a" costs 20 Gold a unit: 25 units would be 500, more than the 175
    # left, so its stake shrinks to 175 / 20 = 8.75 - below its lot of 10, so it is skipped. "b" (200 a
    # unit) cannot post one lot either. The plan stops at 125 of 300 Gold.
    assert [p["id"] for p in out["flips"]] == ["d"] and out["gold_used"] == pytest.approx(125)
    assert out["flips"][0]["gold_to_post"] == pytest.approx(125)
    assert out["gold_unknown"] == [{"id": "u", "name": "u", "kind": "chaos"}], "unknown Gold is listed, not included"
    cut = session_plan([plan("a", 0.10, 5, 1000, 5)], 100, gold_budget=300)["flips"][0]
    assert cut["stake"] == pytest.approx(15) and cut["gold_to_post"] == pytest.approx(300), "cut at a known total"


def test_a_gold_budget_buys_the_most_chaos_an_hour_not_the_cheapest_orders():
    # Covens in miniature: four plans that cost little Gold and earn little, and one that earns
    # twenty times as much but is dear to post. With 1,000 Chaos a full stake is 250.
    # - "t1".."t4": margin 2%, 100 c per 1,000 Gold -> 0.2 Gold per Chaos staked, 50 Gold a stake,
    #   and 0.02 x 250 / 2 = 2.5 c an hour each.
    # - "h": margin 40%, 4 c per 1,000 Gold -> 100 Gold per Chaos staked, 25,000 Gold a stake,
    #   and 0.40 x 250 / 2 = 50 c an hour. One lot (10 c) costs 1,000 Gold.
    cheap = [plan(f"t{n}", 0.02, 10, 1000, 100) for n in range(1, 5)]
    plans = cheap + [plan("h", 0.40, 10, 1000, 4)]
    # Known answer, roomy budget: "h" and three cheap plans, 50 + 7.5 c an hour for 25,150 Gold.
    # Taken by Chaos per 1,000 Gold alone, the four cheap plans would use all the Chaos: 10 c an hour.
    roomy = session_plan(plans, 1000, gold_budget=30_000)
    assert sorted(p["id"] for p in roomy["flips"]) == ["h", "t1", "t2", "t3"]
    assert roomy["expected_per_hour"] == pytest.approx(57.5) and roomy["gold_used"] == pytest.approx(25_150)
    # Known answer, tight budget: not even one lot of "h" can be posted, so the four cheap plans.
    tight = session_plan(plans, 1000, gold_budget=500)
    assert sorted(p["id"] for p in tight["flips"]) == ["t1", "t2", "t3", "t4"]
    assert tight["expected_per_hour"] == pytest.approx(10) and tight["gold_used"] == pytest.approx(200)
    # In between, "h" gets the stake the Gold pays for: 10,000 / 100 = 100 c, 20 c an hour.
    between = session_plan(plans, 1000, gold_budget=10_000)
    assert between["expected_per_hour"] == pytest.approx(20) and between["gold_used"] == pytest.approx(10_000)
    # More Gold never earns less here, the budget is never overspent, and enough Gold for everything
    # earns what the plan without a budget earns.
    earned = []
    for budget in (0, 100, 500, 2_000, 10_000, 30_000, 1_000_000):
        out = session_plan(plans, 1000, gold_budget=budget)
        assert out["gold_used"] <= budget + 1e-9
        earned.append(out["expected_per_hour"])
    assert earned == sorted(earned) and earned[0] == 0
    assert earned[-1] == pytest.approx(session_plan(plans, 1000)["expected_per_hour"])


def test_under_a_gold_budget_a_stake_is_no_bigger_than_its_market_turns_over():
    # "thin" trades 20 c an hour and a round takes 2 hours, so 40 c is all it can turn over. Without
    # a budget it still gets a quarter (250 c), as before. Under one, staking 250 c would cost
    # 250 Gold to earn what 40 Gold earns, so it gets 40 c and the rest of the Gold goes to "wide".
    thin, wide = plan("thin", 0.10, 10, 20, 100), plan("wide", 0.05, 10, 1000, 50)
    assert session_plan([thin, wide], 1000)["flips"][0]["stake"] == 250
    out = {p["id"]: p for p in session_plan([thin, wide], 1000, gold_budget=200)["flips"]}
    # Known answer: both cost 1 Gold per Chaos staked. thin: 40 c, 40 Gold, 0.10 x 20 = 2 c an hour.
    # wide: the 160 Gold left pays for 160 c, 0.05 x 80 = 4 c an hour.
    assert out["thin"]["stake"] == pytest.approx(40) and out["thin"]["est"] == pytest.approx(2)
    assert out["wide"]["stake"] == pytest.approx(160) and out["wide"]["est"] == pytest.approx(4)


def test_a_trip_or_recipe_that_ends_in_divines_pays_the_divine_fee():
    # Known fees: 10 Gold an item, half a Gold a Chaos, 50 a Divine.
    costs = Costs(table={"a": 10.0, "b": 10.0, CHAOS: 0.5, DIVINE: 50.0})
    worth = {CHAOS: 1.0, DIVINE: 150.0}

    def step(kind, give, give_n, get, get_n):
        return {"kind": kind, "give_id": give, "give_n": give_n, "get_id": get, "get_n": get_n}

    # Buy "a" at "5 Chaos for 1", swap "1 a for 2 b", sell "1 b for 3 Chaos": one lot of each is a trip,
    # 5 Chaos in and 6 back. Gold: the purchase wants 1 a (10), the swap 2 b (20), the sale 6 Chaos (3).
    steps = [step("buy", CHAOS, 5, "a", 1), step("swap", "a", 1, "b", 2), step("sell", "b", 1, CHAOS, 3)]
    trip = whole_trip(steps, worth)
    assert (trip["lots"], trip["start_chaos"], trip["profit"]) == (1, 5, 1)
    row = costs.loop({"trip": trip, "profit_per_trip": 1.0, "profit_per_day": 24.0, "trips_per_day": 24.0})
    assert row["gold"] == 33 and row["orders"] == 3 and row["chaos_per_1000_gold"] == pytest.approx(1000 / 33, rel=1e-3)
    assert row["gold_per_hour"] == pytest.approx(33), "one trip an hour"
    # Sold for Divines instead, "50 b for 1 Divine": 25 lots to start (125 Chaos, 25 a, 50 b) for one Divine
    # worth 150. The sale asks for 1 Divine, 50 Gold, where 150 Chaos would have cost 75.
    steps[-1] = step("sell", "b", 50, DIVINE, 1)
    trip = whole_trip(steps, worth)
    assert (trip["lots"], trip["start_chaos"], trip["profit"]) == (25, 125, 25)
    assert costs.loop({"trip": trip, "profit_per_trip": 25.0, "profit_per_day": 25.0, "trips_per_day": 1.0})["gold"] == 250 + 500 + 50
    # A vendor step is not an exchange order: a vendor selling "a" for 5 Chaos instead of the purchase.
    steps[0] = step("vendor", CHAOS, 5, "a", 1)
    assert costs.loop({"trip": whole_trip(steps, worth), "profit_per_trip": 25.0, "profit_per_day": 25.0, "trips_per_day": 1.0})["gold"] == 500 + 50
    # A recipe that gives a Divine Orb: the inputs are bought (3 x 10) and nothing is sold.
    row = {"id": "a", "need": 3, "reward_id": DIVINE, "proceeds": 150.0, "cost": 120.0, "sets_per_hour": 1.0,
           "profit_per_hour": 30.0}
    out = costs.conversion(row, CHAOS)
    assert out["gold"] == pytest.approx(30) and out["orders"] == 1
    assert costs.conversion(row | {"reward_id": "b"}, CHAOS)["gold"] == pytest.approx(30 + 75), "any other reward is sold for Chaos"


def test_one_odd_record_does_not_replace_the_fee_table():
    table = {CHAOS: 15.0, "a": 40.0}
    # A sell order of 7 Chaos typed with 1,050 Gold instead of 105 would teach 150 Gold a Chaos.
    typo = Costs({CHAOS: {"gold_per_unit": 150.0, "trades": 1}}, table=table)
    assert typo.fee(CHAOS) == (15.0, {"source": "fee table", "disputed": 150.0, "trades": 1})
    # Three records that agree are your own evidence and win; so does one close to the table.
    assert Costs({CHAOS: {"gold_per_unit": 150.0, "trades": 3}}, table=table).fee(CHAOS)[0] == 150
    assert Costs({"a": {"gold_per_unit": 42.0, "trades": 1}}, table=table).fee("a") == (42.0, {"source": "your trades", "trades": 1})
    # With no table to compare with, a record stands. And the assumed fee, which is per item, never
    # prices a Chaos Orb or a Divine Orb.
    assert Costs({"b": {"gold_per_unit": 9.0, "trades": 1}}).fee("b")[0] == 9
    alone = Costs(assumed=20.0)
    assert alone.fee("a")[0] == 20 and alone.fee(CHAOS) == (None, {"source": "unknown"}) and alone.fee(DIVINE)[0] is None


def test_free_orders_rank_first_not_as_unknown():
    free = plan("f", 0.05, 10, 1000, None, gold=0)
    out = session_plan([plan("a", 0.10, 10, 1000, 5), free], 100, gold_budget=10)
    assert [p["id"] for p in out["flips"]] == ["f"] and out["gold_unknown"] == [] and out["gold_used"] == 0


def test_gold_for_vendor_swaps_divine_stops_and_your_recipes(desk):
    from conftest import CARD, EMBER, OTHER

    fees = {item: {"gold_per_unit": g, "trades": 1} for item, g in
            ((ITEM, 10.0), (OTHER, 2.0), (CARD, 1.0), (EMBER, 3.0), (DIVINE, 50.0), (CHAOS, 0.5))}
    costs = Costs(fees)
    # A made-up vendor sells an orb for 5 Chaos: no order to buy the Chaos, none for the vendor, one
    # to sell the orb, which wants Chaos. Per Chaos handed over: 0.5 Gold for each Chaos the sale brings.
    # The orb sells in its Chaos market as "3 for 29 Chaos", so the trip is 15 Chaos for three orbs, sold for
    # 29: 0.5 x 29 = 14.5 Gold, for a profit of 14.
    vendor = [{"kind": "vendor", "inputs": [(CHAOS, 5)], "output": ITEM, "gives": 1}]
    row = next(r for r in desk.loops(min_value=10, chaos_only=True, fixed=vendor, costs=costs) if r["via"] == ["vendor"])
    assert [(s["kind"], s["give"], s["get"]) for s in row["trip"]["steps"]] == [("vendor", 15, 3), ("sell", 3, 29)]
    assert row["gold"] == 14.5 and row["profit_per_trip"] == 14 and row["start_chaos"] == 15
    assert row["orders"] == 1 and [s["id"] for s in row["gold_sources"]] == [CHAOS]

    # Orb -> Divine -> ember as one whole trip (see test_models): buy 42 orbs (10 each), ask 3 Divines for them
    # (50 each), ask 117 embers for the Divines (3 each), sell the embers for 468 Chaos (0.5 each). Four orders.
    row = next(r for r in desk.loops(min_value=10, costs=costs) if "divine" in r["via"])
    assert row["gold"] == pytest.approx(42 * 10 + 3 * 50 + 117 * 3 + 468 * 0.5)
    assert row["orders"] == 4 and row["gold_per_day"] is not None

    # Your recipe: 2 cards + 1 shard + 4 Chaos make 1 orb. Gold = 2 x 1 + 1 x 2 (no order for Chaos),
    # and 0.5 for each Chaos the orb sells for.
    mine = [{"id": 1, "kind": "recipe", "inputs": [(CARD, 2), (OTHER, 1), (CHAOS, 4)], "output": ITEM, "gives": 1}]
    row = next(r for r in desk.conversions(fixed=mine, costs=costs) if r["how"] == "yours")
    assert row["gold"] == pytest.approx(4 + 0.5 * row["proceeds"], rel=1e-3) and row["orders"] == 3
    assert {s["id"] for s in row["gold_sources"]} == {CARD, OTHER, CHAOS}


def test_a_replay_is_scaled_to_the_stake_up_to_the_capital_it_used():
    from vaalstreet.desk import replayed_rate

    # A 1,000 Chaos replay that only ever used 500 earns the same on 500, and half as much on 250.
    fixed = {"return": 0.5, "capital": 500.0, "hours": 100, "divines": 0.0}
    assert replayed_rate(fixed, 500, against_divine=False) == pytest.approx(5.0)
    assert replayed_rate(fixed, 1000, against_divine=False) == pytest.approx(5.0), "flat above the capital used"
    assert replayed_rate(fixed, 250, against_divine=False) == pytest.approx(2.5)
    # Against Divines that rose 25%: (stake + profit) / 1.25 - stake.
    assert replayed_rate(fixed | {"divines": 0.25}, 500) == pytest.approx(((500 + 500) / 1.25 - 500) / 100)


def test_session_plan_carries_last_weeks_rates(flat_root):
    from vaalstreet.db import connect

    con = connect(flat_root)
    try:
        desk = Desk.build(con, NEW, root=flat_root)
        plan = session_plan(desk.flips(bankroll=1000), 1000)
    finally:
        con.close()
    assert plan["flips"]
    for p in plan["flips"]:
        # The flat archive's Divine does not rise, so the rate against Divines equals the rate in Chaos.
        assert p["replayed_per_hour"] is not None and p["replayed_vs_divine_per_hour"] == pytest.approx(p["replayed_per_hour"])
    assert plan["replayed_per_hour"] == pytest.approx(sum(p["replayed_per_hour"] for p in plan["flips"]))
