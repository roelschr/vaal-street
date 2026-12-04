"""The ledger and the local server."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from conftest import CARD, ITEM, NEW, OTHER, call
from vaalstreet.ledger import Ledger


def test_ledger_average_cost_and_realised_profit(tmp_path):
    ledger = Ledger(tmp_path)
    ledger.add_trade("L", "orb", "buy", 10, 2.0, t=1)
    ledger.add_trade("L", "orb", "buy", 10, 4.0, t=2)
    ledger.add_trade("L", "orb", "sell", 5, 5.0, t=3)
    pos = ledger.positions("L")["orb"]
    assert pos["units"] == 15 and pos["cost"] == pytest.approx(45.0) and pos["realized"] == pytest.approx(10.0)
    with pytest.raises(ValueError):
        ledger.add_trade("L", "orb", "buy", -1, 5.0)
    assert ledger.positions("Other") == {}
    trade_id = ledger.trades("L")[-1]["id"]
    ledger.delete_trade(trade_id)
    assert ledger.positions("L")["orb"]["units"] == 20
    assert Ledger(tmp_path).positions("L")["orb"]["units"] == 20, "survives a restart"


def test_watchlist_and_settings(tmp_path):
    ledger = Ledger(tmp_path)
    ledger.watch("L", "orb", True)
    ledger.watch("L", "orb", True)
    assert ledger.watchlist("L") == ["orb"]
    ledger.watch("L", "orb", False)
    assert ledger.watchlist("L") == []
    ledger.set("league", "L")
    assert ledger.get("league") == "L" and ledger.get("missing", 3) == 3


def test_api_serves_every_desk_page(server):
    status, body = call(f"{server}/api/status")
    assert status == 200 and body["ready"] and body["league"] == NEW, "the live challenge league is the default"
    status, desk = call(f"{server}/api/desk")
    assert status == 200 and desk["summary"]["league_day"] == 7 and len(desk["market"]) == 7  # with the Test Lure and the Test Blade card
    assert call(f"{server}/api/flips?min_margin=0.01")[1]["flips"]
    arb = call(f"{server}/api/arbitrage")[1]
    assert arb["conversions"][0]["reward"] == "Test Orb" and arb["loops"] and not arb["chaos_only"]
    poor = call(f"{server}/api/arbitrage?bankroll=30")[1]
    assert poor["chaos_only"], "a purse smaller than one Divine stays in the Chaos markets"
    small = call(f"{server}/api/flips?min_margin=0.01&bankroll=30")[1]["flips"]
    assert small and {p["kind"] for p in small} == {"chaos"} and all(p["lot_cost"] <= 30 for p in small)
    league = call(f"{server}/api/league?unit=chaos&horizon=3")[1]
    assert league["precedents"] == ["Old"] and league["playbook"]["horizon"] == 3 and "New" in league["divine"]
    item = call(f"{server}/api/item?id=Test%20Orb&hours=24")[1]
    assert item["series"]["id"] == ITEM and {p["kind"] for p in item["flips"]} >= {"cross"}
    assert call(f"{server}/api/item?id=Nope")[0] == 404
    assert call(f"{server}/api/curve?id=Test%20Orb")[1]["curve"]["Old"]


def test_api_ledger_round_trip(server):
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9})[0] == 200
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "sell", "units": 0, "price": 9})[0] == 400
    assert call(f"{server}/api/watch", {"item": ITEM})[0] == 200
    assert call(f"{server}/api/alert", {"item": ITEM, "field": "price", "op": "above", "threshold": 1})[0] == 404, \
        "alerts are gone"
    ledger = call(f"{server}/api/ledger")[1]
    assert ledger["held"] == {ITEM: 10} and ledger["trades"][0]["name"] == "Test Orb"
    # Only what the page and the hideout window use.
    assert set(ledger) == {"league", "bridge", "rates", "held", "orders", "history", "trades"}
    assert next(r for r in call(f"{server}/api/desk")[1]["market"] if r["id"] == ITEM)["watched"]



def test_api_records_a_done_trade_in_either_market(server):
    """A trade in the Chaos market is stored as typed. One in the Divine market is typed in Divines each and
    stored in Chaos at the desk's Divine price now, as an order's fill is: 40 orbs for 2 Divines are
    0.05 Divine each. Selling more than the ledger holds is allowed: it holds 50, and 60 are sold."""
    bridge = call(f"{server}/api/ledger")[1]["bridge"]
    status, answer = call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9})
    assert status == 200 and answer["trade"]["price"] == 9
    status, answer = call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 40, "price": 0.05,
                                                  "market": "divine"})
    assert status == 200 and answer["trade"]["price"] == pytest.approx(0.05 * bridge)
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 1, "price": 1, "market": "gold"})[0] == 400
    assert call(f"{server}/api/ledger")[1]["held"] == {ITEM: 50}
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "sell", "units": 60, "price": 12})[0] == 200
    assert call(f"{server}/api/ledger")[1]["held"] == {}, "the holding stops at zero"
    status, answer = call(f"{server}/api/made", {"inputs": [[CARD, 5]], "output": ITEM})
    assert status == 404, "items you made are gone"


def test_api_edits_a_trade(server):
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9})[0] == 200
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 4, "price": 11})[0] == 200
    wrong = call(f"{server}/api/ledger")[1]["trades"][0]  # newest first
    assert call(f"{server}/api/trade", {"edit": wrong["id"], "side": "sell"})[0] == 200
    ledger = call(f"{server}/api/ledger")[1]
    assert ledger["trades"][0]["side"] == "sell" and ledger["held"] == {ITEM: 6}
    assert call(f"{server}/api/trade", {"edit": wrong["id"], "price": 12.5, "note": "typo"})[0] == 200
    assert call(f"{server}/api/ledger")[1]["trades"][0]["price"] == 12.5
    assert call(f"{server}/api/trade", {"delete": wrong["id"]})[0] == 200
    assert call(f"{server}/api/ledger")[1]["held"] == {ITEM: 10}

def test_server_refuses_other_sites_and_serves_the_app(server):
    assert call(f"{server}/api/status", headers={"Origin": "https://evil.example"})[0] == 403
    assert call(f"{server}/api/trade", {"item": ITEM}, headers={"Origin": "https://evil.example"})[0] == 403
    assert call(f"{server}/api/status", headers={"Host": "evil.example"})[0] == 403, "DNS rebinding"
    with urllib.request.urlopen(f"{server}/") as response:
        assert b"Vaal Street" in response.read()
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{server}/../pyproject.toml")
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{server}/%2e%2e/%2e%2e/pyproject.toml")


def test_api_orders_and_their_history(server):
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9, "gold": 40})[0] == 200
    assert call(f"{server}/api/order", {"item": ITEM, "side": "buy", "market": "divine", "currency_units": 1,
                                        "item_units": 5, "units": 10, "gold": 60})[0] == 200
    ledger = call(f"{server}/api/ledger")[1]
    order = ledger["orders"][0]
    assert order["advice"] in {"keep", "re-price", "cancel"} and order["reason"] and order["name"]
    assert ledger["history"] == []
    status, answer = call(f"{server}/api/order", {"fill": order["id"], "units": 10})
    assert status == 200 and answer["trade"]["id"]
    ledger = call(f"{server}/api/ledger")[1]
    # Filled but not collected: still at the top, saying "collect".
    assert ledger["orders"][0]["advice"] == "collect" and ledger["held"] == {ITEM: 20} and ledger["history"] == []
    assert call(f"{server}/api/order", {"id": order["id"], "status": "closed"})[0] == 200
    ledger = call(f"{server}/api/ledger")[1]
    assert ledger["orders"] == [] and [(o["id"], o["status"], o["name"]) for o in ledger["history"]] == \
        [(order["id"], "closed", "Test Orb")]
    assert call(f"{server}/api/order", {"item": ITEM, "side": "up", "market": "chaos", "currency_units": 1,
                                        "item_units": 1, "units": 1})[0] == 400
    status, answer = call(f"{server}/api/order", {"fill": order["id"], "units": 1})
    assert status == 400

    assert call(f"{server}/api/session", {})[0] == 404, "sessions are gone"


def test_api_flips_filters_by_market_before_it_cuts_the_list(server):
    """The Flips page re-ranks and searches the list it gets, so the server must not cut it to the most
    profitable plans first, and a market filter must apply before any cut a caller asks for."""
    every = call(f"{server}/api/flips?min_margin=0.01")[1]["flips"]
    kinds = [p["kind"] for p in every]
    assert len(set(kinds)) > 1 and kinds[0] != "divine", "the archive ranks another kind of plan first"
    divine = call(f"{server}/api/flips?min_margin=0.01&kind=divine&limit=1")[1]["flips"]
    assert [p["kind"] for p in divine] == ["divine"]
    assert len(call(f"{server}/api/flips?min_margin=0.01&limit=1")[1]["flips"]) == 1


def test_api_gold_fields_settings_and_session_plan(flat_server):
    server = flat_server  # a flat Divine, so some flip beats holding Divines and makes the session plan
    flips = call(f"{server}/api/flips?min_margin=0.01")[1]
    assert flips["settings"] == {"assumed_gold_fee": None, "minutes_per_order": 1.0, "ninja_prices": 1.0}
    assert all(p["gold"] is None and p["minutes"] == 2 for p in flips["flips"]), "no fee until you give one"
    assert "session" not in flips, "no bankroll, no session plan"

    assert call(f"{server}/api/settings", {"assumed_gold_fee": 3, "minutes_per_order": 2})[0] == 200
    assert call(f"{server}/api/settings", {"league": "x"})[0] == 400, "only the desk's own settings"
    assert call(f"{server}/api/settings", {"minutes_per_order": -1})[0] == 400
    assert call(f"{server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9, "gold": 50})[0] == 200
    # Your assumed fee is Gold per item, so it never prices the Chaos or Divines a sale asks for:
    # until an order or the fee table says what those cost, a plan's Gold is unknown.
    blind = call(f"{server}/api/flips?min_margin=0.01")[1]["flips"]
    assert all(p["gold_buy"] is not None and p["gold_sell"] is None and p["gold"] is None for p in blind)
    # Two sell orders teach them: 4 units at 10 Chaos each for 120 Gold is 3 Gold per Chaos asked for,
    # and 60 units at 1 Divine for 30 with 6 Gold is 3 Gold per Divine.
    for market, currency_units, item_units, units, gold in (("chaos", 10, 1, 4, 120), ("divine", 1, 30, 60, 6)):
        assert call(f"{server}/api/order", {"item": OTHER, "side": "sell", "market": market, "currency_units": currency_units,
                                            "item_units": item_units, "units": units, "gold": gold})[0] == 200
    flips = call(f"{server}/api/flips?min_margin=0.01&bankroll=5000&gold_budget=1000000")[1]
    mine = next(p for p in flips["flips"] if p["id"] == ITEM)
    # The buy order wants the item: 5 Gold from your trade, 3 where you only assume. The sell order
    # wants Chaos or Divines, at the 3 Gold each that your sell orders taught.
    assert mine["gold_buy"] == 5 and mine["gold_sources"][0]["source"] == "your trades", "a learned fee beats the assumption"
    asked = mine["sell_order"]["currency_units"] / mine["sell_order"]["item_units"]
    assert mine["gold"] == pytest.approx(5 + 3 * asked, rel=1e-3) and mine["minutes"] == 4
    assert all(p["gold_buy"] == 3 for p in flips["flips"] if p["id"] != ITEM)
    session = flips["session"]
    assert session["gold_budget"] == 1000000 and session["gold_unknown"] == []
    assert session["flips"] and all(p["chaos_per_1000_gold"] for p in session["flips"])
    tight = call(f"{server}/api/flips?min_margin=0.01&bankroll=5000&gold_budget=500")[1]["session"]
    assert tight["gold_used"] <= 500 + 1e-9 and tight["expected_per_hour"] < session["expected_per_hour"]

    arb = call(f"{server}/api/arbitrage")[1]
    assert arb["conversions"][0]["gold"] is not None and arb["loops"][0]["chaos_per_1000_gold"] is not None
    assert call(f"{server}/api/settings", {"assumed_gold_fee": ""})[0] == 200
    assert call(f"{server}/api/flips")[1]["settings"]["assumed_gold_fee"] is None


def test_api_your_recipes_and_vendor_prices_with_their_checks(server):
    from vaalstreet.ingest import CHAOS

    arb = call(f"{server}/api/arbitrage")[1]
    assert arb["fixed"] == [] and arb["swaps"] == 3
    assert all(row["check"] == "unchecked" for row in arb["conversions"] + arb["loops"])
    # Made up: 2 cards and 1 shard make 1 orb; a vendor sells an orb for 5 Chaos.
    assert call(f"{server}/api/recipe", {"kind": "recipe", "inputs": [[CARD, 2], [OTHER, 1]], "output": ITEM,
                                         "note": "try once"})[0] == 200
    assert call(f"{server}/api/recipe", {"kind": "vendor", "inputs": [[CHAOS, 5]], "output": ITEM})[0] == 200
    assert call(f"{server}/api/recipe", {"kind": "vendor", "inputs": [], "output": ITEM})[0] == 400
    arb = call(f"{server}/api/arbitrage")[1]
    assert [f["kind"] for f in arb["fixed"]] == ["recipe", "vendor"]
    assert arb["fixed"][0]["inputs"][0]["name"] == "Test Card" and arb["fixed"][0]["check"] == "unchecked"
    yours = next(r for r in arb["conversions"] if r["how"] == "yours")
    assert yours["check"] == "unchecked" and yours["note"] == "try once"
    vendor_loop = next(r for r in arb["loops"] if r["via"] == ["vendor"])
    assert vendor_loop["vendor_checks"] == {f"vendor:5*{CHAOS}>1*{ITEM}": "unchecked"}

    assert call(f"{server}/api/recipe_check", {"key": yours["recipe_key"], "status": "confirmed"})[0] == 200
    assert call(f"{server}/api/recipe_check", {"key": vendor_loop["recipe_key"], "status": "failed",
                                               "note": "vendor was out"})[0] == 200
    arb = call(f"{server}/api/arbitrage")[1]
    assert next(r for r in arb["conversions"] if r["how"] == "yours")["check"] == "confirmed"
    assert arb["fixed"][0]["check"] == "confirmed"
    failed = next(r for r in arb["loops"] if r["via"] == ["vendor"])
    assert failed["check"] == "failed" and failed["check_note"] == "vendor was out"
    # A wrong mark is cleared from its row: the recipe reads "not tried" again, whatever was marked before.
    assert call(f"{server}/api/recipe_check", {"key": vendor_loop["recipe_key"], "status": "confirmed"})[0] == 200
    assert call(f"{server}/api/recipe_check", {"clear": vendor_loop["recipe_key"]})[0] == 200
    cleared = next(r for r in call(f"{server}/api/arbitrage")[1]["loops"] if r["via"] == ["vendor"])
    assert cleared["check"] == "unchecked" and cleared["check_note"] == ""

    for f in arb["fixed"]:
        assert call(f"{server}/api/recipe", {"delete": f["id"]})[0] == 200
    assert call(f"{server}/api/arbitrage")[1]["fixed"] == []


def test_api_recipe_takes_names_or_ids(server):
    # The desk's form sends names; Chaos Orb never appears in the market list but the item export knows it.
    assert call(f"{server}/api/recipe", {"kind": "vendor", "inputs": [["chaos orb", 12]], "output": "Test Orb"})[0] == 200
    assert call(f"{server}/api/recipe", {"kind": "recipe", "inputs": [[CARD, 5]], "output": ITEM, "gives": 1})[0] == 200
    status, body = call(f"{server}/api/recipe", {"kind": "recipe", "inputs": [["No Such Thing", 1]], "output": "Test Orb"})
    assert status == 400 and "No item called" in body["error"]
    fixed = call(f"{server}/api/arbitrage")[1]["fixed"]
    assert [f["output"] for f in fixed] == [ITEM, ITEM]
    assert fixed[0]["inputs"][0]["name"] == "Chaos Orb" and fixed[0]["check"] == "unchecked"


def test_market_change_is_blank_when_the_window_starts_before_the_item_traded(con, archive_root):
    # New runs 8 days (192 hours), so the 7-day change compares with hours 21-23 and the 24-hour
    # change with hours 165-167. A change needs its window to start SETTLE_HOURS (24) after the
    # item's first trade: the orb trades from hour 0, so 21 < 24 already blanks the 7-day change
    # (the Covens day-7 case), while the 24-hour change stays.
    from vaalstreet.desk import Desk

    def row(desk):
        return next(r for r in desk.market() if r["id"] == ITEM)

    from vaalstreet.desk import SETTLE_HOURS

    desk = Desk.build(con, NEW, root=archive_root)
    T = len(desk.panel.hours)
    assert T - 3 - 7 * 24 == 21 < SETTLE_HOURS == 24
    fresh = row(desk)
    assert fresh["change_7d"] is None and fresh["change_24h"] is not None
    # First trade at hour 142: the 24-hour window (from hour 165) starts 23 hours later, too soon.
    desk = Desk.build(con, NEW, root=archive_root)
    desk.panel["price"][:142, desk.panel.index(ITEM)] = float("nan")
    assert row(desk)["change_24h"] is None
    # First trade at hour 141: exactly 24 hours before the window, so the change is shown.
    desk = Desk.build(con, NEW, root=archive_root)
    desk.panel["price"][:141, desk.panel.index(ITEM)] = float("nan")
    assert row(desk)["change_24h"] is not None


def test_the_sync_thread_warms_the_slow_answers(flat_root, tmp_path):
    """After a rebuild the flip replays are already computed: the Flips page's first request adds
    nothing to the desk's replay cache."""
    from vaalstreet.ledger import Ledger
    from vaalstreet.server import App

    app = App(flat_root, sync=False)
    app.ledger = Ledger(tmp_path)
    app._warm()
    desk = app.desk()
    warmed = set(desk._replays)
    assert (0.1, 7) in warmed
    app.api_flips({})
    assert set(app.desk()._replays) == warmed and app.desk() is desk


def test_a_plan_carries_what_recording_its_order_needs(server):
    """The Flips page records an order you posted from the plan's own row: the item, the side, the ratio and
    the market its currency names. Known answers: both orders then come back with the plan (`orders`), so the
    page can say "posted"; an order at exactly the plan's ratio needs no re-price; a filled or cancelled order
    is no longer on the exchange, so it is no longer listed."""
    flips = call(f"{server}/api/flips")[1]
    assert flips["orders"] == []
    plan = flips["flips"][0]
    for side in ("buy", "sell"):
        order = plan[f"{side}_order"]
        assert call(f"{server}/api/order", {
            "item": plan["id"], "side": side, "market": order["currency"].lower(),
            "currency_units": order["currency_units"], "item_units": order["item_units"],
            "units": 4 * order["item_units"]})[0] == 200
    posted = call(f"{server}/api/flips")[1]["orders"]
    assert [(o["item"], o["side"], o["units"], o["filled"]) for o in posted] == [
        (plan["id"], side, 4 * plan[f"{side}_order"]["item_units"], 0) for side in ("buy", "sell")]
    assert [(o["currency_units"], o["item_units"], o["market"]) for o in posted] == [
        (plan[f"{side}_order"]["currency_units"], plan[f"{side}_order"]["item_units"],
         plan[f"{side}_order"]["currency"].lower()) for side in ("buy", "sell")]
    advice = {o["side"]: o["advice"] for o in call(f"{server}/api/ledger")[1]["orders"]}
    assert advice == {"buy": "keep", "sell": "keep"}
    # The item's panel lists the orders of its own item only.
    assert [o["id"] for o in call(f"{server}/api/item?id={plan['id']}")[1]["orders"]] == [o["id"] for o in posted]
    other = OTHER if plan["id"] != OTHER else ITEM
    assert call(f"{server}/api/item?id={other}")[1]["orders"] == []
    # A part-filled order is still posted; a filled one and a cancelled one are not.
    buy, sell = posted
    assert call(f"{server}/api/order", {"fill": buy["id"], "units": plan["buy_order"]["item_units"]})[0] == 200
    assert call(f"{server}/api/order", {"id": sell["id"], "status": "cancelled"})[0] == 200
    [left] = call(f"{server}/api/flips")[1]["orders"]
    assert left["id"] == buy["id"] and left["filled"] == plan["buy_order"]["item_units"]
    assert call(f"{server}/api/order", {"fill": buy["id"], "units": 3 * plan["buy_order"]["item_units"]})[0] == 200
    assert call(f"{server}/api/flips")[1]["orders"] == []


def test_every_plan_s_own_orders_are_kept_when_two_plans_share_a_market(flat_server):
    """In this archive the Divine-market plan ranks first and sells at 9 for 1 Divine, while the Chaos → Divine
    plan sells for Divines too, at 19 for 2, which is 2% under the Divine market's last price. Known answer:
    an order recorded at any plan's own ratio is where a plan would post it, so the advice is "keep" for all six."""
    flips = call(f"{flat_server}/api/flips")[1]["flips"]
    assert {p["kind"] for p in flips} == {"chaos", "divine", "cross"}
    sells = {(p["sell_order"]["item_units"], p["sell_order"]["currency_units"]) for p in flips if p["kind"] != "chaos"}
    assert len(sells) == 2, "two plans sell for Divines at different ratios"
    for plan in flips:
        for side in ("buy", "sell"):
            order = plan[f"{side}_order"]
            assert call(f"{flat_server}/api/order", {
                "item": plan["id"], "side": side, "market": order["currency"].lower(),
                "currency_units": order["currency_units"], "item_units": order["item_units"],
                "units": 4 * order["item_units"]})[0] == 200
    orders = call(f"{flat_server}/api/ledger")[1]["orders"]
    assert len(orders) == 6 and {o["advice"] for o in orders} == {"keep"}, [(o["side"], o["market"], o["reason"]) for o in orders]
def test_a_buy_order_knows_the_sell_order_its_plan_pairs_it_with(server):
    """A flip is two orders. Known answer: a buy order comes back with the sell order of the best plan that buys
    this item in the order's market, and the market that plan sells in; a sell order has none, and neither has
    a buy of an item no plan covers."""
    flips = call(f"{server}/api/flips")[1]["flips"]
    best = {}
    for plan in flips:  # best first
        buy_market = "divine" if plan["kind"] == "divine" else "chaos"
        best.setdefault((plan["id"], buy_market), plan)
    (item, market), plan = next(iter(best.items()))
    buy = plan["buy_order"]
    assert call(f"{server}/api/order", {"item": item, "side": "buy", "market": market, "currency_units": buy["currency_units"],
                                        "item_units": buy["item_units"], "units": 4 * buy["item_units"]})[0] == 200
    assert call(f"{server}/api/order", {"item": item, "side": "sell", "market": "chaos", "currency_units": 30,
                                        "item_units": 1, "units": 2})[0] == 200
    assert all(p["id"] != CARD for p in flips), "the test card has no flip plan in this archive"
    assert call(f"{server}/api/order", {"item": CARD, "side": "buy", "market": "chaos", "currency_units": 2,
                                        "item_units": 1, "units": 5})[0] == 200
    other, sold, bought = call(f"{server}/api/ledger")[1]["orders"]  # the order posted last comes first
    sell = plan["sell_order"]
    assert bought["then_sell"] == sell | {"market": "chaos" if plan["kind"] == "chaos" else "divine", "kind": plan["kind"]}
    assert sold["then_sell"] is None and other["then_sell"] is None


def test_round_trips_fit_the_chaos_and_gold_budgets(archive_root, tmp_path):
    from vaalstreet.desk import Costs
    from vaalstreet.ingest import CHAOS, DIVINE
    from vaalstreet.server import App

    app = App(archive_root, sync=False)
    app.ledger = Ledger(tmp_path)
    app.costs = lambda league: Costs(assumed=2.0, table={CHAOS: 1.0, DIVINE: 50.0})
    ask = lambda **q: app.api_arbitrage({"league": NEW, **{k: str(v) for k, v in q.items()}})  # noqa: E731
    paths = lambda out: {tuple(x["name"] for x in r["path"]): r for r in out["loops"]}  # noqa: E731
    # Known answers (test_models): shards -> orb starts with 84 Chaos (42 shards, 14 orbs, sold for 1 Divine) and
    # orb -> Divine -> ember with 406 (42 orbs, 3 Divines, 117 embers, sold for 468 Chaos). At 2 Gold an item,
    # 1 a Chaos and 50 a Divine, their Gold is 42x2 + 14x2 + 50 = 162 and 42x2 + 3x50 + 117x2 + 468 = 936.
    everything = ask()
    shard, ember = ("Test Shard", "Test Orb"), ("Test Orb", "Divine Orb", "Test Ember")
    assert {k: (r["start_chaos"], r["gold"]) for k, r in paths(everything).items()} == {shard: (84, 162), ember: (406, 936)}
    assert everything["loops_over_budget"] == 0 and everything["loops_not_whole"] == 0
    out = ask(gold_budget=300)
    assert set(paths(out)) == {shard} and out["loops_over_budget"] == 1
    # Under one Divine the desk stays in the Chaos markets: the shard trip then sells its orbs for Chaos.
    out = ask(bankroll=100)
    assert out["chaos_only"] and {k: r["start_chaos"] for k, r in paths(out).items()} == {shard: 18}
    # The orb trip's smallest size that pays is 5 lots (test_models): 145 Chaos, 15 orbs, 1 Divine, 39 embers
    # sold for 156, with 15x2 + 50 + 39x2 + 156 = 314 Gold. A purse of 200 Chaos or 500 Gold gets that trip.
    for q in ({"bankroll": 200}, {"gold_budget": 500}, {"bankroll": 200, "gold_budget": 500}):
        out = ask(**q)
        small = paths(out)[ember]
        assert (small["start_chaos"], small["gold"], small["profit_per_trip"]) == (145, 314, 11), q
        assert small["for_budget"] and out["loops_over_budget"] == 0 and paths(out)[shard]["start_chaos"] == 84
    out = ask(gold_budget=100)
    assert out["loops"] == [] and out["loops_over_budget"] == 2
    assert set(paths(ask(bankroll=200, gold_budget=100, fit=0))) == {shard, ember}, "the tick box turns the filter off"
    # A trip whose Gold is unknown stays, its Gold empty, as flips do.
    app.costs = lambda league: Costs()
    unknown = ask(gold_budget=100)
    assert len(unknown["loops"]) == 2 and all(r["gold"] is None for r in unknown["loops"])

    # The budgets filter before the list is cut to 80: 90 trips too dear for the bankroll come first, and the
    # five that fit are still there.
    desk = app.desk(NEW)
    row = paths(everything)[shard]
    rows = ([row | {"start_chaos": 1000.0, "recipe_key": f"loop:dear{k}"} for k in range(90)]
            + [row | {"recipe_key": f"loop:cheap{k}"} for k in range(5)])
    desk.loops = lambda **kw: [dict(r) for r in rows]
    out = ask(bankroll=500)
    assert [r["recipe_key"] for r in out["loops"]] == [f"loop:cheap{k}" for k in range(5)] and out["loops_over_budget"] == 90
    assert len(ask(bankroll=500, fit=0)["loops"]) == 80
