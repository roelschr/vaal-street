"""Execution rules of the simulator behind the Flips replay, and the Swing rule on the synthetic league."""

from __future__ import annotations

import numpy as np
import pytest

from conftest import ITEM, NEW
from vaalstreet import backtest
from vaalstreet.panel import CORE, LEGS, Panel


def tiny_panel(prices, volume=100.0):
    """One item, Chaos market only, with the given hourly VWAPs."""
    T = len(prices)
    col = np.array(prices, dtype=float)[:, None]
    nan = np.full((T, 1), np.nan)
    data = {c: nan.copy() for c in CORE + LEGS}
    data.update(price=col, value=col * volume, volume=np.full((T, 1), volume), r_price=col.copy(),
                r_volume=np.full((T, 1), volume))
    return Panel("T", np.arange(T) * 3600, ["x"], ["X"], ["Currency"], np.full(T, 100.0), data)


class Script:
    """Posts the given orders for the one item at the given hours and records what it could see.

    A limit of inf is a market buy, a limit of 0 a market sale."""

    def __init__(self, orders):
        self.orders, self.seen = orders, []

    def step(self, ctx):
        self.seen.append(ctx.history("price").shape[0])
        for kind, units, limit in self.orders.get(ctx.t, []):
            quote = ctx.quote_buys if kind == "buy" else ctx.quote_sells
            quote("r", np.array([limit]), np.array([units]))


def test_resting_buy_fills_at_its_limit_only_when_the_average_trades_through():
    sim = backtest.Simulation(tiny_panel([10, 10, 9.6, 9.0, 9.0]), capital=1000, participation=1.0)
    result = sim.run(Script({0: [("buy", 5, 9.5)]}))
    # Hour 1 (10) and hour 2 (9.6) stay above the limit; hour 3 averages 9.0 and fills at 9.5, not 9.0.
    assert list(result.cash) == [1000, 1000, 1000, 1000 - 5 * 9.5, 1000 - 5 * 9.5]
    assert sim.position[0] == 5 and result.fills == 1


def test_orders_meet_the_next_hour_and_strategies_see_only_the_past():
    script = Script({0: [("buy", 1, float("inf"))]})
    sim = backtest.Simulation(tiny_panel([10, 20, 30]), capital=1000, participation=1.0, slippage=0.05)
    result = sim.run(script)
    assert script.seen == [1, 2, 3]
    assert result.cash[0] == 1000, "nothing fills in the hour the order is posted"
    assert result.cash[1] == pytest.approx(1000 - 20 * 1.05), "a market order pays next hour's average plus slippage"


def test_fills_respect_volume_cash_and_inventory():
    sim = backtest.Simulation(tiny_panel([10, 10, 10, 10], volume=100), capital=300, participation=0.1, slippage=0.0)
    result = sim.run(Script({0: [("buy", 1000, float("inf"))], 2: [("sell", 1000, 0.0)]}))
    # 10% of 100 units per hour: 10 units in hour 1, 10 more in hour 2, then cash (300) is spent.
    assert result.cash[1] == pytest.approx(200) and result.cash[2] == pytest.approx(100)
    # The standing buy keeps working in hour 3 alongside the sell: sells go first, capped by volume.
    assert sim.position[0] >= 0 and result.cash.min() >= -1e-9
    assert result.equity[-1] == pytest.approx(300), "no slippage, flat price: nothing gained or lost"


def test_sale_realises_profit_against_average_cost():
    sim = backtest.Simulation(tiny_panel([10, 10, 12, 12, 12]), capital=1000, participation=1.0, slippage=0.0)
    sim.run(Script({0: [("buy", 10, float("inf"))], 2: [("sell", 4, 11.0)]}))
    assert sim.realized[0] == pytest.approx(4 * (11 - 10)), "a resting sale gets its limit, never better"
    assert sim.position[0] == 6


def test_attention_leaves_orders_standing_between_visits():
    calls = []

    class Counter:
        def step(self, ctx):
            calls.append(ctx.t)

    backtest.Simulation(tiny_panel([1] * 10), attention=4).run(Counter())
    assert calls == [0, 4, 8]


def test_swing_earns_the_divine_market_premium(con):
    panel = Panel.load(con, NEW, CORE + LEGS)
    # Only a few items exist here, so let one item take half the bankroll.
    swing = backtest.Simulation(panel, capital=2000).run(backtest.Swing(per_item=0.5))
    assert swing.total_return > 0.2, "buying in the Chaos market and selling in the Divine market pays"
    assert swing.fills > 20
    same = backtest.Simulation(panel, capital=2000).run(backtest.Swing(sell_leg="r", per_item=0.5))
    assert 0 < same.total_return < swing.total_return


def test_cutting_the_league_short_does_not_change_earlier_hours(con):
    """Results up to hour T must not change when the hours after T are removed."""
    full = Panel.load(con, NEW, CORE + LEGS)
    options = dict(capital=600, participation=0.1, attention=2)
    whole = backtest.Simulation(full, **options).run(backtest.Swing(per_item=0.5, warmup=24))
    assert whole.fills > 0 and whole.cash[59] != whole.cash[0], "the shortest cut already traded"
    for cut in (60, 101, 150):
        part = backtest.Simulation(full.window(0, cut), **options).run(backtest.Swing(per_item=0.5, warmup=24))
        for series in ("equity", "cash"):
            np.testing.assert_allclose(getattr(part, series), getattr(whole, series)[:cut], err_msg=series)


def test_a_stake_per_item_stays_causal_and_holds_each_item_to_its_stake(con):
    """The simulator can give each item its own stake through an array of shares; cutting the league short
    must not change the hours before the cut."""
    full = Panel.load(con, NEW, CORE + LEGS)
    shares = np.zeros(len(full.items))
    shares[full.index(ITEM)] = 0.25  # a quarter of the bankroll for the orb, nothing for the rest
    options = dict(capital=400, participation=0.1, attention=4)
    whole_sim = backtest.Simulation(full, **options)
    whole = whole_sim.run(backtest.Swing(per_item=shares, warmup=24))
    assert whole.fills > 0 and whole_sim.peak_cost[full.index(ITEM)] <= 0.25 * 400 * 1.1
    assert np.count_nonzero(whole_sim.peak_cost) == 1, "items without a stake never trade"
    for cut in (60, 150):
        part = backtest.Simulation(full.window(0, cut), **options).run(backtest.Swing(per_item=shares, warmup=24))
        np.testing.assert_allclose(part.equity, whole.equity[:cut])


def queue_panel(prices, volume=100.0, bid=2375.0, ask=250.0):
    """tiny_panel with resting stock: `ask` items on offer and `bid` Chaos bid for the item, every hour."""
    panel = tiny_panel(prices, volume)
    panel.data["r_stock_lo"] = np.full((len(prices), 1), ask)
    panel.data["r_bid_lo"] = np.full((len(prices), 1), bid)
    return panel


def test_a_queued_buy_waits_for_the_stock_ahead_of_it():
    # 2375 Chaos bid at a 9.5 limit is 250 items ahead. Only hours that trade through 9.5 eat into
    # the queue: hour 1 (100 left 150), hour 3 (50 left), hour 4 fills 50 of 80, hour 5 the last 30.
    # participation=1.0 lifts the share cap so that only the queue limits the fills.
    sim = backtest.Simulation(queue_panel([10, 9, 10, 9, 9, 9]), capital=1000, participation=1.0)
    result = sim.run(Script({0: [("buy", 80, 9.5)]}))
    assert list(result.cash) == [1000, 1000, 1000, 1000, 1000 - 50 * 9.5, 1000 - 80 * 9.5]


def test_a_queued_order_in_a_thin_market_still_takes_at_most_the_share():
    # No stock rests ahead (ask=bid=0), so the queue is empty from the start. Uncapped, the buy
    # would take all 100 items traded through 9.5 in hour 1; capped, it takes 10 an hour.
    sim = backtest.Simulation(queue_panel([10, 9, 9, 9], bid=0.0, ask=0.0), capital=1000)
    sim.run(Script({0: [("buy", 80, 9.5)]}))
    assert sim.position[0] == pytest.approx(30)


def test_a_new_price_goes_to_the_back_of_the_queue_and_market_orders_do_not_queue():
    sim = backtest.Simulation(queue_panel([10, 9, 10, 9, 9, 9]), capital=1000, participation=1.0)
    sim.run(Script({0: [("buy", 80, 9.5)], 2: [("buy", 80, 9.6)]}))
    # Re-posted at 9.6 after hour 2: 2375 / 9.6 = 247.4 ahead again, 47.4 left after hours 3 and 4.
    assert sim.position[0] == pytest.approx(100 - (2375 / 9.6 - 200))
    taker = backtest.Simulation(queue_panel([10, 10, 10]), capital=1000, slippage=0.0)
    taker.run(Script({0: [("buy", 1000, float("inf"))]}))
    assert taker.position[0] == pytest.approx(20), "market orders keep the 10% share of each hour"


def test_the_queue_reads_the_published_stock_on_your_side(con):
    sim = backtest.Simulation(Panel.load(con, NEW, CORE + LEGS))
    orb = sim.panel.index("Test Orb")
    # The synthetic digests rest 500 test orbs (lowest stock) and 500 Chaos bid for them, every hour.
    assert sim._queue_at(50, "r", "sell", orb, 11.0) == 500
    assert sim._queue_at(50, "r", "buy", orb, 10.0) == pytest.approx(50)
    assert sim._queue_at(50, "r", "buy", orb, float("inf")) == 0
