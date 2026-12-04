"""The live desk: one league's market table, flip plans and arbitrage, as plain dicts.

A `Desk` is built once per league and published hour, then answers every question
the UI or CLI asks from memory. All prices are in the game's reference currency: Chaos
in PoE 1, Divines in PoE 2 (`games.py`). Fields named after Chaos (`chaos_per_1000_gold`,
`start_chaos`) are in that reference currency too; they were named when the desk knew one game.

Reading a flip plan
-------------------
The exchange has no public order book; what is published is each hour's average
price (VWAP), volume, executed extremes and resting stock per market. The
extremes are polluted by single-unit rounding and joke trades, so plans are built
from where each market's hourly *average* has traded relative to fair value:
volume demonstrably went through those levels. A plan is evidence about where
patient orders fill - check the in-game book before committing size.
"""

from __future__ import annotations

import dataclasses
import fractions
import functools
import inspect
import json
import math
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

from vaalstreet import items as item_meta
from vaalstreet import pricing
from vaalstreet.games import POE1, Game, game as game_of
from vaalstreet.ledger import fixed_key, recipe_key
from vaalstreet.once import Once
from vaalstreet.panel import CORE, HOUR, Panel, ffill, leg_columns, weighted_quantile
from vaalstreet.paths import data_dir

DAY = 24
SWING_WINDOW = 48  # hours of prints used to learn where each market trades relative to fair value
PATIENCE = (0.15, 0.25, 0.35, 0.5)  # share of a market's volume that trades beyond an order level
# A market's hourly average sometimes prints far from fair value because the book was empty and somebody
# paid a whole Divine for three oils. That is not a level a second seller could count on, so order levels
# are never placed more than this far (in log terms, about 1.5x) from fair value.
REPLAY_DAYS = 7
REPLAY_STAKE = 1000.0  # in PoE 1 Chaos; a game counts it in its own reference currency (`Game.unit`)
SESSION_HOURS = 6  # a sitting; a lot bigger than a quarter of the purse must fill within one
# A fee your own orders taught wins over the fee table once this many records agree on it, or at
# once if it is within `FEE_AGREES` times the table's figure (`Costs.fee`).
CONFIRM_RECORDS = 3
FEE_AGREES = 1.5
# Chaos of stake that one Gold counts as when the session plan ranks plans under a Gold budget:
# 0 is Chaos only, infinity is Gold only, and between them a thousandth to a thousand in half
# decades (plans cost from a tenth of a Gold to tens of Gold per Chaos staked). Every weight is
# tried (`session_plan`). They do not depend on the budget, so a bigger budget tries the same orders.
GOLD_WEIGHTS = (0.0, *(10 ** (k / 2) for k in range(-6, 7)), math.inf)
# Orders fill in whole lots. A plan whose share of the trade needs longer than this to fill one lot is not
# offered: its levels were read off the last SWING_WINDOW hours, and over those hours its share of what
# traded there would not have made a single lot, so nothing says the order ever fills.
LOT_WINDOW = SWING_WINDOW
# A flip order states the smallest whole-number ratio within this of its level.
RATIO_TOLERANCE = pricing.LOT_TOLERANCE
MAX_SWAPS = 4  # longest round trip `loops` walks; the number of paths grows quickly past this
# A round trip is run in whole lots (`whole_trip`): it starts with a number of lots of its first order and
# tries up to this many before giving up on the path.
MAX_TRIP_LOTS = 400
# The smallest whole trip that ends in a profit can leave a few units over at some step. A trip at most
# this many times bigger that leaves nothing over is taken instead: it keeps the whole edge the orders state.
CLEAN_TRIP_FACTOR = 3


def _num(x: Any, digits: int = 6) -> float | None:
    """JSON-safe float: NaN/inf become None, values are rounded to significant digits."""
    if x is None:
        return None
    x = float(x)
    if not math.isfinite(x):
        return None
    if x == 0:
        return 0.0
    return round(x, digits - 1 - int(math.floor(math.log10(abs(x)))))


def _geo(lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    """Typical level between an hour's lowest and highest stock (zero if either is)."""
    with np.errstate(invalid="ignore"):
        return np.sqrt(np.maximum(lo, 0) * np.maximum(hi, 0))


@dataclass
class Leg:
    """Model state for one market of every item: the item against one of the game's currencies."""

    name: str
    fair: np.ndarray  # [T, N] this leg's own filtered VWAP
    dev: np.ndarray  # [W, N] trailing log(leg VWAP / combined fair value); NaN when the leg did not print
    weight: np.ndarray  # [W, N] units traded in those hours
    flow: np.ndarray  # [N] units traded per hour, trailing day
    active: np.ndarray  # [N] share of trailing-day hours with a print
    age: np.ndarray  # [N] hours since the leg last printed
    low: np.ndarray  # [N] typical executed low over the trailing day (median, reference currency)
    high: np.ndarray
    ask_units: np.ndarray  # [N] item units resting on offer (latest known)
    bid_value: np.ndarray  # [N] reference-currency value bidding for the item (latest known)
    sd: np.ndarray | None = None  # [N] latest sd of log(this leg's fair value): how sure its own price is
    value_24h: np.ndarray | None = None  # [N] reference-currency value traded here over the trailing day
    # [N] where the low and the high end of the market's trades stood lately, in the market's own
    # currency, as the game states a ratio: an Exalted market's in Exalted (`_lately`).
    low_own: np.ndarray | None = None
    high_own: np.ndarray | None = None


# A swap rate this many times off what the two items' own prices imply is joke trades in a thin
# market, not an opportunity: on live data, 1 Vaal Orb "fetched" 5 Scours every hour. Ingest uses
# the same bound to drop a joke leg from an item's price.
OUT_OF_LINE = 3.0


def _out_of_line(ratio: float) -> bool:
    return not (1 / OUT_OF_LINE <= ratio <= OUT_OF_LINE)


# A market's lowest and highest traded price are said only where it traded in at least this many
# hours of the trailing day: a median of fewer says little.
TRADED_HOURS = 6
# The latest hour's figure is said as it is when it lies within this factor of the day's median.
LATELY_WITHIN = 2.0


def _lately(extreme: np.ndarray) -> np.ndarray:
    """[N] where one end of a market's trades stood lately, from [W, N] of each hour's published
    lowest (or highest) executed price over the trailing day; NaN with fewer than `TRADED_HOURS`.

    The published extremes hold joke trades, so the desk never reads one hour's on its own: the
    day's median is the robust figure. But a market moves within a day, and a player compares this
    figure with the ratio the game shows now, so the latest hour's is taken when it lies within
    `LATELY_WITHIN` of that median, and the median itself when it does not: a joke, or an hour in
    which only the other side traded and both ends were its price."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        median = np.nanmedian(extreme, axis=0)
    last = ffill(extreme)[-1]
    with np.errstate(invalid="ignore"):
        near = (last >= median / LATELY_WITHIN) & (last <= median * LATELY_WITHIN)
    out = np.where(near, last, median)
    return np.where(np.sum(np.isfinite(extreme), axis=0) >= TRADED_HOURS, out, np.nan)


def _each(price: float, market) -> str:
    """A price per item in a market's own currency, as a player reads a ratio: "7.4 Exalted",
    "1 Divine for 14"."""
    if price >= 0.95:  # 0.96 Chaos each is not "1 Chaos for 1"
        text = f"{price:,.0f}" if price >= 20 else f"{price:.2g}" if price < 10 else f"{price:.3g}"
        return f"{text} {market.word if text == '1' else market.plural}"
    per = 1 / price
    return f"1 {market.word} for {per:,.0f}" if per >= 20 else f"1 {market.word} for {per:.2g}"


def _key_part(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    return repr(value)


def _memo(method):
    """Remember a list-of-rows answer on the Desk, keyed by every argument.

    A Desk is built once per published hour and then asked the same questions by several pages,
    so the walk is done once. Arguments such as your conversions and your Gold fees are part of
    the key, so changing them computes afresh. Each call gets its own copy of the rows, so a
    caller that adds fields to them does not change what the next caller sees. Two callers that
    ask the same question at the same moment share one walk (`once.Once`).
    """
    signature = inspect.signature(method)

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        named = {k: v for k, v in bound.arguments.items() if k != "self"}
        key = (method.__name__, json.dumps(named, sort_keys=True, default=_key_part))
        rows = self._once(self._cache, key, lambda: method(self, *args, **kwargs))
        return [dict(row) for row in rows]

    return wrapper


@dataclass
class Costs:
    """What a plan costs besides Chaos: the Gold its orders take, and your own time.

    The rule. The exchange window has two sides, "I want" and "I have". An order costs
    (how many you want) x (the fee of the thing you want), and nothing for what you give. The fee
    is a fixed number per item, whatever its price: 35 Gold for a Stacked Deck, 15 for a Chaos Orb,
    250 for a Divine Orb. So:
    - buying 13 Stacked Decks with Chaos costs 13 x 35 = 455 Gold (seen in game, as was one
      Eldritch Exalted Orb for 525, and in PoE 2 24 Orbs of Augmentation, 20 Gold each there,
      bought with Exalted Orbs for 480);
    - selling an item for Chaos is an order that wants Chaos: 15 Gold for every Chaos it asks for.
      Selling for Divines costs 250 for every Divine asked for, which per Chaos of proceeds is far
      less. This is the rule applied: every order seen in game was a buy. It is assumed until a
      sell order's Gold is recorded (the ledger then learns the currency's fee from it);
    - a swap of one item for another costs the fee of the item received. Assumed in the same way.
    Nobody published this rule; it is read off those three orders and what players report. One function,
    `order`, holds it, so a correction lands in one place.

    The fee of a thing comes, in this order, from: your own records (`fees`: item id ->
    {"gold_per_unit", "trades"}, see `Ledger.gold_fees`), the fee table fetched from poedb
    (`table`: item id -> Gold, see `fees.py`), the fee you entered as your assumption (`assumed`),
    and otherwise it is unknown. Two guards: fewer than `CONFIRM_RECORDS` records that are more than
    `FEE_AGREES` times away from the table do not replace it (one mistyped sell order would
    otherwise re-price the sale of every plan; the source then says `disputed`), and the assumption
    is a fee per item, so it never stands in for the Chaos Orb or the Divine Orb. When unknown: every Gold figure built from it is None and the plan stays on the
    board. Gold is not rounded: lifeforce costs an eighth of one Gold each, and how the game rounds
    an order's total is not known.

    Time: every order is `minutes_per_order` of your time (an assumption you set; 1 by default).
    A plan is run as one batch of orders per hour of market time, sized to that hour's expected
    fills, so Chaos per hour of your own time = Chaos per market hour x 60 / minutes per batch.
    """

    fees: dict[str, dict] = field(default_factory=dict)
    assumed: float | None = None
    minutes_per_order: float = 1.0
    table: dict[str, float] = field(default_factory=dict)
    # What a sell order in each market wants: market -> its currency's item id. PoE 1's unless given.
    currencies: dict[str, str] = field(default_factory=lambda: {m.key: m.item for m in POE1.markets})
    ref: str = POE1.ref.item  # the reference currency: what a conversion's results are sold for

    def fee(self, item_id: str) -> tuple[float | None, dict]:
        """(Gold per unit wanted or None, where it came from)."""
        learned = self.fees.get(item_id)
        listed = self.table.get(item_id)
        if learned and learned.get("gold_per_unit") is not None:
            paid, trades = float(learned["gold_per_unit"]), int(learned.get("trades", 0))
            if listed is None or trades >= CONFIRM_RECORDS or listed / FEE_AGREES <= paid <= listed * FEE_AGREES:
                return paid, {"source": "your trades", "trades": trades}
            # A record or two far from the table: more likely a typo or a misread than a new fee.
            return float(listed), {"source": "fee table", "disputed": paid, "trades": trades}
        if listed is not None:
            return float(listed), {"source": "fee table"}
        # The assumption is Gold per item. A Chaos Orb or a Divine Orb asked for in a sale is not an
        # item you flip: 20 Gold an item would make selling one 100 Chaos item cost 2,000 Gold.
        if self.assumed is not None and item_id not in self.currencies.values():
            return float(self.assumed), {"source": "your assumption"}
        return None, {"source": "unknown"}

    def order(self, want_id: str, units: float) -> tuple[float | None, dict]:
        """(Gold to post an order that wants `units` of `want_id`, where the fee came from). The rule."""
        fee, source = self.fee(want_id)
        return (None if fee is None else units * fee), {"id": want_id, **source}

    def posted(self, item_id: str, side: str, market: str, units: float, currency_per_item: float) -> float | None:
        """Gold to post an order for `units` of an item as the ledger records one: a buy wants the
        item, a sell wants its market's currency."""
        if side == "buy":
            return self.order(item_id, units)[0]
        return self.order(self.currencies[market], units * currency_per_item)[0]

    @staticmethod
    def _sum(parts: list[tuple[float | None, dict]]) -> tuple[float | None, list[dict]]:
        """Total Gold (None if any part is unknown) and each fee's source, once per item."""
        gold = None if any(g is None for g, _ in parts) else sum(g for g, _ in parts)
        sources: list[dict] = []
        for _, src in parts:
            if src not in sources:
                sources.append(src)
        return gold, sources

    def _fields(self, gold: float | None, profit: float | None, passes_per_hour: float | None,
                orders: int, profit_per_hour: float | None, sources: list[dict]) -> dict:
        """Trailing fields shared by every kind of plan. `gold` and `profit` are per one pass."""
        minutes = orders * self.minutes_per_order
        return {
            "gold": _num(gold, 4),
            "gold_per_hour": (_num(gold * passes_per_hour, 4)
                              if gold is not None and passes_per_hour is not None else None),
            # A zero fee would make this infinite: say nothing rather than something silly.
            "chaos_per_1000_gold": _num(1000 * profit / gold, 4) if gold and profit is not None else None,
            "gold_sources": sources,
            "orders": orders, "minutes": _num(minutes, 3),
            "profit_per_own_hour": (_num(profit_per_hour * 60 / minutes, 4)
                                    if minutes > 0 and profit_per_hour is not None else None),
        }

    def flip(self, plan: dict) -> dict:
        """Gold and time for a flip: one pass buys one unit and sells it; two orders a batch.

        The buy order wants the item: its fee, once. The sell order wants its market's currency: the
        Chaos or Divines one item is sold for, at the order's own whole-number ratio, times that
        currency's fee. `gold_buy` and `gold_sell` keep the two apart.
        """
        buy = self.order(plan["id"], 1.0)
        asked = plan.get("sell_order") or {}
        if asked.get("item_units") and asked.get("currency_units"):
            per_item = asked["currency_units"] / asked["item_units"]
            # A plan says which market it sells in; one written by hand may only name the currency.
            market = plan.get("sell_market") or str(asked["currency"]).lower()
            sell = self.order(self.currencies[market], per_item)
        else:
            sell = (None, {"id": self.ref, "source": "unknown"})
        gold, sources = self._sum([buy, sell])
        edge = (plan["sell"] or 0) - (plan["buy"] or 0)
        # Units flipped per hour, from the same (possibly bankroll-capped) profit the plan shows.
        units = (plan["profit_per_hour"] or 0) / edge if edge > 0 else plan.get("units_per_hour")
        return (plan | self._fields(gold, edge, units, 2, plan["profit_per_hour"], sources)
                | {"gold_buy": _num(buy[0], 4), "gold_sell": _num(sell[0], 4)})

    def conversion(self, row: dict, chaos_id: str) -> dict:
        """Buy `need` inputs, sell `gives` results for the reference currency (`chaos_id`: Chaos in
        PoE 1, Divines in PoE 2); that currency itself needs no order on either side.

        Each input is bought with its own order, which wants that input. The sale wants the reference
        currency: what the results sell for, times that currency's fee. A recipe you entered may take
        several inputs (`inputs`). A result that is one of the game's currencies is not sold: it is money.
        """
        inputs = [(x["id"], x["units"]) for x in row["inputs"]] if row.get("inputs") else [(row["id"], row["need"])]
        parts = [self.order(item_id, units) for item_id, units in inputs if item_id != chaos_id]
        # A reward with no exchange id (priced from stash listings) is sold outside the exchange.
        if row["reward_id"] is not None and row["reward_id"] not in self.currencies.values():
            parts.append(self.order(chaos_id, row["proceeds"] or 0))
        gold, sources = self._sum(parts)
        profit = (row["proceeds"] or 0) - (row["cost"] or 0)
        return row | self._fields(gold, profit, row["sets_per_hour"], len(parts), row["profit_per_hour"], sources)

    def loop(self, row: dict) -> dict:
        """Gold for one whole round trip (`row["trip"]`, see `whole_trip`): every exchange order in it.

        Each step of the trip is one order, and it wants what the step gets: buying the first item
        wants that many of it, each swap wants the units of the next item it brings (a Divine stop is
        two orders like any other: one wants the Divines, the next the item bought with them), and
        the sale wants the Chaos, or the Divines, it brings. A step with a vendor (a price you
        entered) is not an exchange order and costs no Gold, and a trip that starts with Chaos has no
        order to buy them. Per 1,000 Gold is the trip's profit over this Gold, so it counts the
        whole-number orders and the leftovers, as the profit does.
        """
        steps = row["trip"]["steps"]
        parts = [self.order(s["get_id"], s["get"]) for s in steps if s["kind"] != "vendor"]
        gold, sources = self._sum(parts)
        profit, per_day = row["profit_per_trip"], row.get("profit_per_day")
        trips = row["trips_per_day"] / DAY if row.get("trips_per_day") is not None else None
        out = self._fields(gold, profit, trips, len(parts),
                           per_day / DAY if per_day is not None else None, sources)
        out["gold_per_day"] = _num(out["gold_per_hour"] * DAY, 4) if out["gold_per_hour"] is not None else None
        return row | out


def whole_trip(steps: list[dict], worth: dict[str, float], cap: float = math.inf,
               max_lots: int = MAX_TRIP_LOTS) -> dict | None:
    """The smallest round trip a player can really post, in whole lots, or None.

    `steps` are the trip's orders in turn, each {"kind", "give_id", "get_id", "give_n", "get_n", ...}:
    one lot gives `give_n` of one thing and gets `get_n` of the next ("29 Chaos for 3 Test Orbs",
    "14 Test Orbs for 1 Divine"). The first step gives Chaos or Divines and the last gets them;
    `worth` prices those two in Chaos.

    A trip starts with `lots` lots of the first step. At every later step only whole lots trade, and
    what does not make a lot stays behind as a leftover, counted as worth nothing. A size is runnable
    when every step trades at least one lot. The trip taken is the smallest runnable size that ends in
    a profit; if a size at most `CLEAN_TRIP_FACTOR` times bigger leaves nothing over (and so keeps the
    whole edge the orders state), that one is taken instead, and the smallest one that pays is kept
    beside it as `smaller`. Sizes whose start costs more than `cap` Chaos (what the thinnest step
    traded in a day) are not tried, nor sizes past `max_lots`.
    """
    first, last = steps[0], steps[-1]
    start_unit, end_unit = worth[first["give_id"]], worth[last["get_id"]]

    def run(lots: int) -> tuple[list[int], list[int], int] | None:
        held, done, left = lots * first["give_n"], [], []
        for s in steps:
            n = held // s["give_n"]
            if n < 1:
                return None
            done.append(n)
            left.append(held - n * s["give_n"])
            held = n * s["get_n"]
        return done, left, held

    # Leftovers only lose, so a trip can never beat what its orders state with nothing left over.
    if math.prod(s["get_n"] for s in steps) * end_unit <= math.prod(s["give_n"] for s in steps) * start_unit:
        return None
    chosen = smallest = None
    for lots in range(1, max_lots + 1):
        if lots * first["give_n"] * start_unit > cap or (smallest and lots > CLEAN_TRIP_FACTOR * smallest):
            break
        ran = run(lots)
        if ran is None or ran[2] * end_unit - lots * first["give_n"] * start_unit <= 0:
            continue
        smallest = smallest or lots
        chosen = chosen or lots
        if not any(ran[1]):
            chosen = lots
            break
    if chosen is None:
        return None

    def trip(lots: int) -> dict:
        done, left, held = run(lots)
        start, proceeds = lots * first["give_n"] * start_unit, held * end_unit
        out_steps, leftovers = [], []
        for s, n, rest in zip(steps, done, left):
            out_steps.append(s | {"lots": n, "give": n * s["give_n"], "get": n * s["get_n"]})
            if rest:
                leftovers.append({"id": s["give_id"], "name": s.get("give_name"), "units": rest})
        return {"lots": lots, "steps": out_steps, "leftovers": leftovers,
                "start_chaos": start, "start_units": lots * first["give_n"],
                "proceeds_chaos": proceeds, "profit": proceeds - start}

    # The smallest trip that pays rides along when a bigger one with nothing over was preferred: a purse
    # too small for the bigger trip can still run it (`smaller`).
    return trip(chosen) | {"smaller": trip(smallest) if smallest != chosen else None}


def cycle_hours(plan: dict) -> float:
    """Hours one stake takes to buy and sell once under this plan (two if the plan does not say)."""
    return plan.get("cycle_hours") or 2.0


def replayed_rate(replay: dict | None, stake: float, against_divine: bool = True) -> float | None:
    """Chaos an hour a plan's rule made in its replay, scaled to `stake`. None if it was never replayed.

    The replay is measured on another stake (`Desk.replay` uses `REPLAY_STAKE`), so it is scaled:
    profit grows with the stake only up to the most capital the replay ever tied up, and stays flat
    above it. That is rough at small stakes. Against Divines (the default), the whole stake is also
    measured against holding Divines over the same hours, so a rising Divine counts against Chaos
    that sat idle as well as against the flip.
    """
    if not replay or replay.get("return") is None:
        return None
    hours = replay.get("hours") or REPLAY_DAYS * DAY
    measured = replay.get("stake") or REPLAY_STAKE
    profit = replay["return"] * measured
    used = replay.get("capital")
    profit *= min(1.0, stake / used) if used else min(stake, measured) / measured
    if not against_divine:
        return profit / hours
    divines = replay.get("divines") or 0.0
    return ((stake + profit) / (1 + divines) - stake) / hours


def _per_hour(returned: float, divines: float, stake: float, hours: int) -> dict:
    """A replay's result in Chaos per hour on its stake: plain, and against holding Divines.

    A return of +160% sounds like a fortune and is 10 Chaos an hour when the stake was 1,000 Chaos
    and the week had 167 hours. It is the rate on that stake only. A plan's promise
    (`profit_per_hour`) is at whatever capital its markets absorb, which for a deep market is
    hundreds of times the stake, so the two are not the same measure; `replayed_rate` scales a
    replay to a stake.
    """
    return {"per_hour": _num(returned * stake / hours, 4),
            "vs_divine_per_hour": _num(((1 + returned) / (1 + divines) - 1) * stake / hours, 4)}


def lot_hours(plan: dict) -> float:
    """Hours the plan's markets take to fill one whole lot at its share of the flow (inf if it never does)."""
    units = max(plan.get("buy_order", {}).get("item_units") or 1, plan.get("sell_order", {}).get("item_units") or 1)
    per_hour = plan.get("units_per_hour") or 0
    return units / per_hour if per_hour > 0 else math.inf


def session_plan(plans: list[dict], bankroll: float, gold_budget: float | None = None,
                 max_picks: int = 12) -> dict:
    """The flips to run in one sitting with `bankroll` Chaos, one per item.

    Each item gets at most a quarter of the bankroll. A plan whose one whole lot costs more than that
    is eligible only if its markets fill a lot within `SESSION_HOURS` at the plan's share of the
    flow: a lot that takes a day to fill would tie up most of a small purse in one item for the whole
    sitting. Such a pick's stake is that one lot, and it carries `lot_share`, the share of the
    bankroll the lot takes ("one lot is 40% of your purse").

    A plan is eligible if one whole lot fits the bankroll and the same rule, replayed over the last
    week, sold at least twice and, at the stake it would get here, beat holding Divines over the same
    hours (`replayed_rate`; at a league start the Divine rises fast, and a gain in Chaos can still be
    a loss next to it). Plans that made Chaos but trailed Divines are counted in `trailing_divines`,
    and `divines` says what Divines made, so an empty plan can say why. A stake of S earns
    margin x min(flow value, S / cycle hours) an hour: the purse turns over at most once per
    buy-then-sell, and that takes as long as the two markets take to reach the levels.

    Without a Gold budget, plans are taken by Chaos earned per Chaos staked.

    With `gold_budget` (Gold to spend this session) there are two purses, and the plan is the one
    that earns the most Chaos an hour within both. Gold is charged when an order is posted, so a
    plan's Gold against the budget is posting its buy and sell orders once at the size of its
    stake: stake / buy price units, times the Gold per unit flipped (both sides). Two things
    change against the plan without a budget:
    - A stake is no bigger than its markets can turn over (flow value x cycle hours, never less
      than one lot). Chaos beyond that earns nothing, and under a budget it would still cost Gold.
    - Plans are taken by what they earn for what they use of the two purses:
      earnings / (stake + w x Gold), where `w` says how many Chaos of stake one Gold counts as.
      No single weight is right: with plenty of Gold the Chaos is what runs out (w = 0, the rule
      without a budget), with little Gold the Gold is (w large, which is Chaos per 1,000 Gold).
      So the desk builds the plan for each weight in `GOLD_WEIGHTS`, with and without the stake
      limit above, and keeps the one that earns the most. That is a search over a few orders, not
      a proof of the best plan, but it is never worse than either rule alone. Taking plans by
      Chaos per 1,000 Gold alone, as the desk once did, let four cheap-to-post plans use up the
      Chaos while most of the Gold stayed unspent.
    A stake is shrunk to what the remaining Gold pays for (skipped if not even one lot fits).
    Plans whose Gold is unknown cannot be counted against the budget; they are listed in
    `gold_unknown`.
    """
    def earns(r: dict, stake: float) -> float:
        flow = r.get("flow_value")
        return r["margin"] * min(flow if flow is not None else math.inf, stake / cycle_hours(r))

    def per_chaos(r: dict) -> float:
        """Gold to post one Chaos of stake, both orders."""
        return (r.get("gold") or 0) / r["buy"] if r.get("buy") else 0.0

    quarter = bankroll / 4
    eligible = [r for r in plans if (r.get("lot_cost") or 0) > 0 and r["lot_cost"] <= bankroll
                and (r["lot_cost"] <= quarter or lot_hours(r) <= SESSION_HOURS)
                and r.get("margin") is not None and r.get("replay")
                and (r["replay"].get("sales") or 0) >= 2]

    def sizes(useful: bool) -> list[tuple[dict, float, float]]:
        """(plan, stake, Chaos an hour at that stake) for every eligible plan."""
        out = []
        for r in eligible:
            stake = quarter
            if useful and r.get("flow_value") is not None:
                stake = min(stake, r["flow_value"] * cycle_hours(r))
            stake = max(r["lot_cost"], stake)
            out.append((r, stake, earns(r, stake)))
        return out

    def take(order: list[tuple[dict, float, float]]) -> tuple[list[tuple[dict, float, float | None]], float, float | None]:
        """Walk `order`, giving each plan its stake while Chaos and Gold last."""
        chosen, taken = [], set()
        left, gold_left = bankroll, gold_budget
        for r, stake, _ in order:
            if len(chosen) >= max_picks:
                break
            if r["id"] in taken or r["lot_cost"] > left:
                continue
            stake = min(stake, left)
            posted = None
            if gold_left is not None:
                posted = stake * per_chaos(r)
                if posted > gold_left + 1e-9:
                    # Like Chaos running short: shrink the stake to what the Gold left pays to post.
                    stake = gold_left / per_chaos(r)
                    if stake < r["lot_cost"]:
                        continue
                    posted = gold_left
                gold_left -= posted
            taken.add(r["id"])
            left -= stake
            chosen.append((r, stake, posted))
        return chosen, left, gold_left

    # Judged at the stake it would get without a budget: a thin market's replay used only part of
    # its 1,000 Chaos, and the Divine's rise is charged on the whole stake, idle or not.
    full = sizes(False)
    trailing = [r for r, s, _ in full if (r["replay"].get("return") or 0) > 0 and (replayed_rate(r["replay"], s) or 0) <= 0]
    beat = {id(r) for r, s, _ in full if (replayed_rate(r["replay"], s) or 0) > 0}
    unknown: list[dict] = []
    if gold_budget is None:
        sized = [x for x in full if id(x[0]) in beat]
        sized.sort(key=lambda x: (-x[2] / x[1], -x[2]))  # most earned per Chaos tied up
        chosen, left, gold_left = take(sized)
    else:
        unknown = [r for r, _, _ in full if id(r) in beat and r.get("gold") is None]
        best = None
        for useful in (True, False):
            sized = [x for x in sizes(useful) if id(x[0]) in beat and x[0].get("gold") is not None]
            for weight in GOLD_WEIGHTS:
                def worth(x, weight=weight):
                    r, stake, est = x
                    gold = stake * per_chaos(r)
                    if weight == math.inf:
                        return est / gold if gold > 0 else math.inf  # orders that cost no Gold go first
                    return est / (stake + weight * gold)
                tried = take(sorted(sized, key=lambda x: (-worth(x), -x[2], x[0]["id"], x[0]["kind"])))
                total = sum(earns(r, stake) for r, stake, _ in tried[0])
                # The first plan found wins a tie, so the answer does not depend on float noise.
                if best is None or total > best[0] * (1 + 1e-12) + 1e-12:
                    best = (total, tried)
        chosen, left, gold_left = best[1]
    picks = []
    for r, stake, posted in chosen:
        est = earns(r, stake)
        ratio = math.inf if r.get("gold") == 0 else r.get("chaos_per_1000_gold")
        # Informative only: Gold an hour at this stake's expected fills.
        gold_hour = None if ratio is None else 0.0 if ratio == math.inf else est * 1000 / ratio
        picks.append({"id": r["id"], "name": r["name"], "category": r.get("category"), "kind": r["kind"],
                      "buy_order": r["buy_order"], "sell_order": r["sell_order"], "margin": r["margin"],
                      "lot_cost": r["lot_cost"], "replay": r["replay"], "reach": r.get("reach"),
                      "chaos_per_1000_gold": r.get("chaos_per_1000_gold"), "gold_sources": r.get("gold_sources"),
                      "minutes": r.get("minutes"),
                      "stake": stake, "est": est, "gold_to_post": posted, "gold_per_hour": gold_hour,
                      "lot_share": _num(r["lot_cost"] / bankroll, 3) if r["lot_cost"] > quarter else None,
                      # Last week's replay of this rule, scaled to the stake: in Chaos, and against Divines.
                      "replayed_per_hour": _num(replayed_rate(r["replay"], stake, against_divine=False), 4),
                      "replayed_vs_divine_per_hour": _num(replayed_rate(r["replay"], stake), 4),
                      # What the plan says about a market with two prices goes with it (`Desk.two_prices`).
                      **({k: r[k] for k in ("buy_market", "sell_market", "traded", "two_prices")} if "traded" in r else {})})
    return {
        "bankroll": bankroll, "gold_budget": gold_budget, "flips": picks,
        "expected_per_hour": sum(p["est"] for p in picks), "deployed": bankroll - left,
        "replayed_per_hour": sum(p["replayed_per_hour"] or 0 for p in picks),
        "replayed_vs_divine_per_hour": sum(p["replayed_vs_divine_per_hour"] or 0 for p in picks),
        "gold_used": gold_budget - gold_left if gold_budget is not None else None,
        "minutes": sum(p["minutes"] or 0 for p in picks),
        "gold_unknown": [{"id": r["id"], "name": r["name"], "kind": r["kind"]} for r in unknown],
        "trailing_divines": len(trailing),
        "divines": next((r["replay"].get("divines") for r in eligible if r["replay"].get("divines") is not None), None),
    }


def _age(price: np.ndarray) -> np.ndarray:
    """Hours since each column last had a value (a large number if it never did)."""
    printed = ~np.isnan(price)
    return np.where(printed.any(axis=0), np.argmax(printed[::-1], axis=0), 10**6)


# A 24h or 7d change compares with an earlier window; launch prices are wild for about a day, so a
# window that starts less than this many hours after the item's first trade in the league gives no change.
SETTLE_HOURS = 24


@dataclass
class Desk:
    league: str
    realm: str
    panel: Panel
    fv: pricing.FairValue
    legs: dict[str, Leg]  # one per market of the game, by the market's leg ("r" is the reference market)
    # [N] latest trailing-median log(store market / base market): how much more the Divine market pays
    # than the Chaos market in PoE 1, than the Exalted market in PoE 2. `premiums` has every cross.
    premium: np.ndarray
    meta: dict[str, dict] = field(default_factory=dict)
    cross: list[dict] = field(default_factory=list)  # item-vs-item markets, trailing day
    _replays: dict = field(default_factory=dict, repr=False)
    _cache: dict = field(default_factory=dict, repr=False)  # see `_memo`
    # The replay's model for each window length: the window, and a simulation that is never run and
    # only holds the fitted model, which the runs of every share borrow (`replay`).
    _replay_models: dict = field(default_factory=dict, repr=False)
    _once: Once = field(default_factory=Once, repr=False, compare=False)
    premiums: dict[str, np.ndarray] = field(default_factory=dict)  # cross kind -> [N], as `premium`

    @property
    def game(self) -> Game:
        return game_of(self.realm)

    # ------------------------------------------------------------------ build
    @classmethod
    def build(
        cls,
        con: duckdb.DuckDBPyConnection,
        league: str,
        *,
        realm: str = "poe1",
        days: int = 30,
        root: Path | None = None,
        as_of: int | None = None,
    ) -> "Desk":
        """Build the desk from the league's last `days` days. With `as_of` (unix seconds), the desk is the
        one that stood at that hour: nothing published after it is read."""
        if as_of is None:
            last = con.execute("SELECT epoch(max(hour))::BIGINT FROM prices WHERE league = ?", [league]).fetchall()[0][0]
        else:
            last = con.execute("SELECT epoch(max(hour))::BIGINT FROM prices WHERE league = ? AND hour <= to_timestamp(?)",
                               [league, int(as_of)]).fetchall()[0][0]
        if last is None:
            raise LookupError(f"No prices for league {league!r}" + ("" if as_of is None else " by that hour"))
        game = game_of(realm)
        panel = Panel.load(con, league, CORE + leg_columns(game.legs), since=last - days * DAY * HOUR,
                           until=None if as_of is None else last, legs=game.legs)
        fv = pricing.fair_value(panel["price"], panel["value"])
        # A print is compared with the fair value known *before* it, so a leg cannot explain itself.
        legs = {}
        for market in game.markets:
            key, label = market.leg, market.word
            price, lo, hi, vol = panel[f"{key}_price"], panel[f"{key}_lo"], panel[f"{key}_hi"], panel[f"{key}_volume"]
            leg_fv = pricing.fair_value(price, vol * price)
            dev = pricing.leg_deviation(price, fv.fair, leg_fv.fair)[-SWING_WINDOW:]
            # The same two figures in the market's own currency. `prices` holds every market in the
            # reference currency, converted at its hour's rate, so each hour is turned back at that
            # same rate. Turning a day's median back at today's rate would add a day of the rate's own
            # movement to a figure a player compares with the ratio the game shows.
            own = panel.rates[key][:, None]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", category=RuntimeWarning)
                low, high = np.nanmedian(lo[-DAY:], axis=0), np.nanmedian(hi[-DAY:], axis=0)
            low_own, high_own = _lately((lo / own)[-DAY:]), _lately((hi / own)[-DAY:])
            legs[key] = Leg(
                label, leg_fv.fair, dev,
                np.nan_to_num(vol[-SWING_WINDOW:]),
                pricing.trailing_sum(vol, DAY)[-1] / DAY,
                pricing.activity(price, DAY)[-1], _age(price), low, high,
                ffill(_geo(panel[f"{key}_stock_lo"], panel[f"{key}_stock_hi"]), limit=6)[-1],
                ffill(_geo(panel[f"{key}_bid_lo"], panel[f"{key}_bid_hi"]), limit=6)[-1],
                sd=leg_fv.sd[-1], value_24h=np.nansum((vol * price)[-DAY:], axis=0),
                low_own=low_own, high_own=high_own,
            )
        premiums = {
            game.cross_kind(buy, sell): pricing.leg_premium(panel[f"{game.market(buy).leg}_price"][-DAY:],
                                                            panel[f"{game.market(sell).leg}_price"][-DAY:])[-1]
            for buy, sell in game.crosses}
        premium = premiums[game.cross_kind(game.base, game.store)]
        cross = con.execute(
            """
            SELECT item, quote, sum(volume) AS volume, median(volume_quote / volume) AS rate, count(*) AS hours,
                   arg_max(stock_lo, hour) AS item_resting, arg_max(quote_stock_lo, hour) AS quote_resting
            FROM legs
            WHERE league = $league AND hour > to_timestamp($since) AND hour <= to_timestamp($last) AND volume > 0 AND volume_quote > 0
              AND NOT list_contains($money, item) AND NOT list_contains($money, quote) AND item < quote
            GROUP BY item, quote
            HAVING count(*) >= 6
            """,
            {"league": league, "since": last - DAY * HOUR, "last": last, "money": list(game.currencies)},
        ).fetchall()
        root = root or data_dir()
        return cls(
            league, realm, panel, fv, legs, premium, item_meta.load(root, realm),
            [dict(zip(("item", "quote", "volume", "rate", "hours", "item_resting", "quote_resting"), row)) for row in cross],
            premiums=premiums,
        )

    # ------------------------------------------------------------- shortcuts
    @property
    def as_of(self) -> int:
        return int(self.panel.hours[-1])

    @property
    def bridge(self) -> float:
        """The latest rate of the game's second market: the Divine in Chaos in PoE 1, and the Exalted
        in Divines in PoE 2. Code that means a market's currency asks `rate`; code that means the
        Divine's price asks `store_price`."""
        return float(self.panel.bridge[-1])

    def rate(self, market: str) -> float:
        """What one unit of a market's currency is worth in reference currency at the latest hour
        (1 for the reference market itself)."""
        leg = self.game.market(market).leg
        return 1.0 if leg == "r" else float(self.panel.rates[leg][-1])

    @property
    def rates(self) -> dict[str, float | None]:
        """Market -> `rate`, for every market of the game."""
        return {m.key: _num(self.rate(m.key)) for m in self.game.markets}

    @property
    def store_rate(self) -> float:
        """The store currency (the Divine) in reference currency: what a worth is divided by to read
        it in Divines. One in PoE 2, which counts in Divines already."""
        return self.rate(self.game.store)

    @property
    def store_price(self) -> float:
        """The Divine's price in the everyday currency: Chaos in PoE 1, Exalted in PoE 2."""
        return self.rate(self.game.store) / self.rate(self.game.base)

    def _store_series(self, panel: Panel | None = None) -> np.ndarray:
        """[T] `store_price` at every hour of a panel (the desk's own unless one is given)."""
        rates = (panel or self.panel).rates
        with np.errstate(divide="ignore", invalid="ignore"):
            return rates[self.game.market(self.game.store).leg] / rates[self.game.market(self.game.base).leg]

    def leg_of(self, market: str) -> Leg:
        """The model state of one market, by the market's name ("chaos", "divine", "exalted")."""
        return self.legs[self.game.market(market).leg]

    def fair(self, item_id: str) -> float | None:
        """Latest fair value of an item id; the reference currency itself is worth 1."""
        if item_id == self.game.ref.item:
            return 1.0
        try:
            value = float(self.fv.fair[-1, self.panel.index(item_id)])
        except KeyError:
            return None
        return value if math.isfinite(value) else None

    def fair_range(self, item_id: str) -> tuple[float, float, float] | None:
        """Latest (low, fair, high) of an item id: fair value and one sd of its uncertainty either side."""
        if item_id == self.game.ref.item:
            return 1.0, 1.0, 1.0
        try:
            i = self.panel.index(item_id)
        except KeyError:
            return None
        out = tuple(float(a[-1, i]) for a in (self.fv.low, self.fv.fair, self.fv.high))
        return out if all(math.isfinite(x) for x in out) else None

    def _age(self) -> np.ndarray:
        """Hours since each item last printed."""
        return _age(self.panel["price"])

    # ---------------------------------------------------------------- market
    def summary(self) -> dict:
        value = np.nansum(self.panel["value"][-DAY:], axis=0)
        store = self._store_series()
        return {
            "league": self.league,
            "as_of": self.as_of,
            "first_hour": int(self.panel.hours[0]),
            # The Divine's price in the everyday currency (Chaos in PoE 1, Exalted in PoE 2) and its move.
            "bridge": _num(self.store_price),
            "bridge_change_24h": _num(store[-1] / store[max(-DAY - 1, -len(store))] - 1),
            # What one unit of each market's currency is worth in reference currency.
            "rates": self.rates,
            "items": int((self._age() < DAY).sum()),
            "value_24h": _num(value.sum()),
        }

    def market(self) -> list[dict]:
        p, fv = self.panel, self.fv
        T = len(p.hours)
        fair = fv.fair
        fair_low, fair_high = fv.low[-1], fv.high[-1]
        age = self._age()
        value_24h = np.nansum(p["value"][-DAY:], axis=0)
        active = pricing.activity(p["price"], DAY)[-1]

        traded = np.isfinite(p["price"])
        first_print = np.where(traded.any(axis=0), traded.argmax(axis=0), T)

        def change(back: int) -> np.ndarray:
            """Move over `back` hours between two 3-hour medians, so one odd print cannot fake a trend.

            No change when the earlier window starts within SETTLE_HOURS of the item's first trade in
            the league (or before it): launch prices are not a level to compare with, and on Covens
            day 7 they made a 7-day change read +66,700%.
            """
            if T < back + 3:
                return np.full(fair.shape[1], np.nan)
            with warnings.catch_warnings(), np.errstate(divide="ignore", invalid="ignore"):
                warnings.simplefilter("ignore", category=RuntimeWarning)
                out = np.nanmedian(fair[-3:], axis=0) / np.nanmedian(fair[T - 3 - back : T - back], axis=0) - 1
            out[first_print + SETTLE_HOURS > T - 3 - back] = np.nan
            return out

        chg_24, chg_7d = change(DAY), change(7 * DAY)
        spark_rows = np.arange(max(0, T - 72), T, 3)
        r = self.legs["r"]
        markets = [(m.key, self.legs[m.leg]) for m in self.game.markets]
        ask_value = np.nan_to_num(r.ask_units) * fair[-1]
        with np.errstate(divide="ignore", invalid="ignore"):
            imbalance = (r.bid_value - ask_value) / (r.bid_value + ask_value)
        rows = []
        for i, item_id in enumerate(p.items):
            if not math.isfinite(fair[-1, i]):
                continue
            last_row = T - 1 - int(min(age[i], T - 1))
            rows.append({
                "id": item_id,
                "name": p.names[i],
                "category": p.categories[i],
                "price": _num(fair[-1, i]),
                # Fair value one sd either side: where the item's worth plausibly sits right now.
                "fair_low": _num(fair_low[i]), "fair_high": _num(fair_high[i]),
                "last": _num(p["price"][last_row, i]) if age[i] < T else None,
                "age": int(age[i]),
                "z": _num(fv.z[-1, i], 3),
                "change_24h": _num(chg_24[i], 4),
                "change_7d": _num(chg_7d[i], 4),
                "value_24h": _num(value_24h[i]),
                "active": _num(active[i], 3),
                # A market that prints a couple of times a day does not have a price worth quoting.
                **{key: _num(leg.fair[-1, i]) if leg.active[i] >= 0.25 and leg.age[i] < 6 else None
                   for key, leg in markets},
                "premium": _num(self.premium[i], 4),
                "imbalance": _num(imbalance[i], 3),
                # The model's split of hourly returns: real movement vs print-to-print bounce (log sd).
                "move": _num(math.sqrt(fv.q[i]), 3), "noise": _num(math.sqrt(fv.r[i]), 3),
                "spark": [_num(v, 4) for v in fair[spark_rows, i]],
            })
        rows.sort(key=lambda row: -(row["value_24h"] or 0))
        return rows

    def series(self, item: str, hours: int | None = None) -> dict:
        """Chart data for one item from the desk window."""
        i = self.panel.index(item)
        p = self.panel
        rows = slice(-hours if hours else None, None)
        cols = {
            "t": p.hours[rows].tolist(),
            "price": p["price"][rows, i], "fair": self.fv.fair[rows, i],
            "fair_low": self.fv.low[rows, i], "fair_high": self.fv.high[rows, i], "value": p["value"][rows, i],
            "bridge": self._store_series()[rows],
            **{f"{m.key}{suffix}": p[f"{m.leg}_{column}"][rows, i] for m in self.game.markets
               for suffix, column in (("", "price"), ("_lo", "lo"), ("_hi", "hi"))},
            **{f"{m.key}_fair": self.legs[m.leg].fair[rows, i] for m in self.game.markets},
            "ask_units": _geo(p["r_stock_lo"][rows, i], p["r_stock_hi"][rows, i]),
            "bid_value": _geo(p["r_bid_lo"][rows, i], p["r_bid_hi"][rows, i]),
        }
        out = {k: (v if k == "t" else [_num(x) for x in v]) for k, v in cols.items()}
        out.update(id=p.items[i], name=p.names[i], category=p.categories[i], rates=self.rate_series(rows))
        return out

    def rate_series(self, rows=slice(None)) -> dict[str, list]:
        """Market -> what one unit of its currency was worth in reference currency at each hour, for
        the markets that are converted. A chart divides by it to show its figures in that currency."""
        return {m.key: [_num(x) for x in self.panel.rates[m.leg][rows]] for m in self.game.others}

    # ----------------------------------------------------------------- flips
    def _order(self, price: float, market: str, max_currency: float = math.inf,
               max_items: float = math.inf, at_most: bool = False) -> dict | None:
        """The order to post in one market for a level of `price` per item (in reference currency):
        the smallest whole-number ratio within `RATIO_TOLERANCE` of it, in that market's currency.
        The caps are in that currency's units and in items; None when nothing fits them. `at_most`
        asks instead for the highest price the caps can state that is not above the level
        (`pricing.lot_ratio_at_most`)."""
        unit = self.rate(market)
        pair = (pricing.lot_ratio_at_most(price / unit, max_currency, max_items) if at_most
                else pricing.lot_ratio(price / unit, RATIO_TOLERANCE, max_currency, max_items))
        if pair is None:
            return None
        pay, get = pair
        return {"currency": self.game.market(market).word, "currency_units": pay,
                "item_units": get, "price": _num(pay / get * unit), "exact": pay / get * unit}

    def _level(self, leg: Leg, side: str, reach: float) -> tuple[np.ndarray, np.ndarray]:
        """Per item, the price an order on `side` of one market rests at for patience `reach`.

        Returns (log of the level against fair value, the level in reference currency). A buy level is the price
        at or below which `reach` of the market's units traded over the last `SWING_WINDOW` hours, a
        sell level the one at or above which `reach` of them traded. Volume-weighted, so an hour in
        which three units changed hands at a silly ratio cannot set it. Flip plans and the stash's
        sell plan both read their levels here, so the two never disagree about where an order goes.
        """
        dev = weighted_quantile(leg.dev.T, leg.weight.T, reach if side == "buy" else 1 - reach)
        return dev, self.fv.fair[-1] * np.exp(dev)

    def traded(self, market: str, i: int) -> dict | None:
        """Where the two ends of one market's trades of item `i` stood lately, in the market's own
        currency: the hour's lowest executed price, which is what sellers got, and its highest, which
        is what buyers paid (`_lately`). None where the market traded in too few hours to say.

        These are the published extremes behind a trailing median, which is how the desk may use
        them: to describe a market and to warn about one. They set no order level."""
        leg = self.leg_of(market)
        low, high = float(leg.low_own[i]), float(leg.high_own[i])
        if not (math.isfinite(low) and math.isfinite(high) and low > 0):
            return None
        apart = self.game.two_prices
        return {"low": _num(low, 4), "high": _num(high, 4), "two_prices": bool(apart and high >= apart * low)}

    def says_two_prices(self, market: str, i: int) -> str | None:
        """One sentence naming both prices of item `i` in a market that trades at two, else None.
        Flip plans say it, and so does the advice on an order you recorded there (`App._advise`)."""
        span = self.traded(market, i)
        if not (span and span["two_prices"]):
            return None
        m = self.game.market(market)
        return (f"The {m.word} market has two prices here: lately sellers got about "
                f"{_each(span['low'], m)} each and buyers paid about {_each(span['high'], m)}.")

    def two_prices(self, plan: dict) -> dict:
        """What each market of a plan traded at, and a sentence when one of them trades at two prices.

        An order rests until someone takes it, so a market has a price sellers get (the best buy
        order) and a price buyers pay (the best sell order). Where the two are close, the hour's
        average is a price. Where they are far apart, as in many of PoE 2's thinner markets, the
        hour's average is whichever side traded more that hour, or a mix of both: a price nobody
        traded at. A plan's orders are read off hourly averages, so in such a market they can sit far
        from both prices, on either side of them, and from what the game shows. The plan stays on the
        board and says so, with both prices."""
        i = self.panel._by_id[plan["id"]]
        spans = {market: self.traded(market, i) for market in dict.fromkeys((plan["buy_market"], plan["sell_market"]))}
        said = [sentence for market in spans if (sentence := self.says_two_prices(market, i))]
        if said:
            said.append("This plan's orders are read off hourly averages, which mix the two, "
                        "so they can be far from both and from the ratio the game shows.")
        return {"traded": spans, "two_prices": " ".join(said) or None}

    def _fit(self, plan: dict, bankroll: float, min_margin: float) -> dict | None:
        """Re-cut a plan's orders to whole numbers a purse of `bankroll` can actually post.

        The exchange trades whole lots: "64 decks for 1 Divine" cannot be sold by someone holding
        ten decks. Returns the plan with affordable orders, its margin recomputed from the prices
        those orders really state, and the smallest stake that runs it - or None if nothing fits.
        The orders are cut again from the plan's levels, not from its uncut orders, so rounding
        never piles on rounding.
        """
        buy_unit = self.rate(plan["buy_market"])
        buy = self._order(plan["buy_level"], plan["buy_market"], max_currency=bankroll / buy_unit)
        if not buy:
            return None
        buy_price = buy.pop("exact")
        sell = self._order(plan["sell_level"], plan["sell_market"], max_items=bankroll / buy_price)
        if not sell:
            return None
        sell_price = sell.pop("exact")
        margin = sell_price / buy_price - 1
        if margin < min_margin:
            return None
        # The re-cut orders can have other lots than the uncut plan's, so their time is worked out again.
        lot = max(buy["item_units"], sell["item_units"])
        hours_per_lot = lot / plan["units_per_hour"] if plan["units_per_hour"] else math.inf
        if hours_per_lot > LOT_WINDOW:
            return None
        flow_value = plan["units_per_hour"] * buy_price
        fitted = {"lot_units": lot, "hours_per_lot": _num(hours_per_lot, 3)}
        return plan | fitted | {"slow": self._slow(plan | fitted)} | {
            "buy": _num(buy_price), "sell": _num(sell_price), "margin": _num(margin, 4),
            "buy_order": buy, "sell_order": sell,
            # Enough to post the buy order, and to hold a full sell lot.
            "lot_cost": _num(max(buy["currency_units"] * buy_unit, sell["item_units"] * buy_price), 4),
            "flow_value": _num(flow_value, 4),
            "capital": _num(min(plan["capital"], bankroll), 4),
            # The purse turns over at most once per buy-then-sell, which takes as long as it takes
            # the two markets' hourly averages to reach the levels.
            "profit_per_hour": _num(margin * min(flow_value, bankroll / cycle_hours(plan)), 4),
        }

    @_memo
    def flips(self, share: float = 0.1, min_margin: float = 0.02, min_active: float = 0.5,
              bankroll: float | None = None, costs: Costs | None = None) -> list[dict]:
        """Ranked maker plans. `share` is the fraction of a market's flow you expect to capture.

        Each plan buys on one leg and sells on another (or the same) at levels the
        leg's *hourly average* price has actually reached: "`reach` of the units
        traded over the last two days changed hands in hours when the Chaos market
        averaged this low, and `reach` when the Divine market averaged that high".
        Volume went through those levels, which is what makes them better evidence
        than the published extremes. For every item and leg pair the patience level
        with the highest expected profit is kept.

        Each level is posted as the smallest whole-number order within `RATIO_TOLERANCE` of it
        (`buy_order`, `sell_order`), and the plan's `buy`, `sell`, margin and profit are the prices
        those orders state; the unrounded levels stay in `buy_level` and `sell_level`. How fast the
        plan fills is still read at the level: rounding either way moves an order a little more or
        a little less patient, and over the plans that evens out.

        Orders fill in multiples of their ratio, so each plan says how long one lot takes. A
        plan's lot is the larger of its two orders' item counts (`lot_units`: "7 Chaos for 3" is
        three items, "1 Divine for 40" is forty), and `hours_per_lot` is that lot divided by the
        units the plan takes per hour, as `lot_hours` and the session plan count it. A level
        slower than `LOT_WINDOW` is not a plan, and that is decided per patience level, so a more
        patient level cannot win on a margin it has no trade to back. A plan slower than one
        sitting (`SESSION_HOURS`) carries `slow`, a sentence naming its thinner market and what
        that market traded in the last day
        (`slow_market`, `slow_market_value_24h`). The queue of offers ahead of you is shown
        (`ask_queue_hours`) but not counted here: the exchange does not publish at what prices
        that stock rests.

        With `bankroll` set, every plan is re-cut to whole-number orders that purse can post
        (see `_fit`), plans that cannot be run with it are dropped, and profit is capped by how
        fast so little capital can turn over.
        """
        p = self.panel
        fair = self.fv.fair[-1]
        n_obs = {key: np.sum(~np.isnan(leg.dev), axis=0) for key, leg in self.legs.items()}
        best: dict[tuple[str, int], dict] = {}
        replay = self.replay(share)
        for kind, buy_market, sell_market in self.game.plans:
            buy_key, sell_key = self.game.market(buy_market).leg, self.game.market(sell_market).leg
            buy_leg, sell_leg = self.legs[buy_key], self.legs[sell_key]
            usable = (
                (n_obs[buy_key] >= 12) & (n_obs[sell_key] >= 12) & np.isfinite(fair)
                & (buy_leg.active >= min_active) & (sell_leg.active >= min_active)
                & (buy_leg.age < 6) & (sell_leg.age < 6)
            )
            if not usable.any():
                continue
            share_vec = np.full(len(p.items), float(share))
            thin_is_buy = buy_leg.flow < sell_leg.flow
            for reach in PATIENCE:
                low, buy = self._level(buy_leg, "buy", reach)
                high, sell = self._level(sell_leg, "sell", reach)
                # Only the volume that trades beyond a level can fill an order resting there.
                units = share_vec * reach * np.minimum(buy_leg.flow, sell_leg.flow)
                with np.errstate(divide="ignore", invalid="ignore"):
                    margin = sell / buy - 1
                # How long one stake takes to go round: wait for an hour whose average reaches the buy,
                # then for one that reaches the sell. Hours, not volume: a purse smaller than the flow
                # turns over only as often as the levels are reached.
                # (Against the quantile itself: hours clipped onto a level sit exactly on it.)
                with np.errstate(invalid="ignore"):
                    hit_buy = np.mean(buy_leg.dev <= low + 1e-12, axis=0)
                    hit_sell = np.mean(sell_leg.dev >= high - 1e-12, axis=0)
                floor = 1 / len(buy_leg.dev)
                cycle = 1 / np.maximum(hit_buy, floor) + 1 / np.maximum(hit_sell, floor)
                # The patience level is chosen on what the volume shows at the level itself. Choosing on the
                # posted orders would favour whichever level happened to round in your favour, and credit
                # it with the fills of the level it no longer sits at.
                level_profit = margin * units * buy
                ok = usable & np.isfinite(margin) & (margin >= min_margin) & (units > 0)
                for i in np.flatnonzero(ok):
                    current = best.get((kind, i))
                    if current and current["level_profit"] >= level_profit[i]:
                        continue
                    # The orders it would post must clear the margin too, and fill one lot in time. An order
                    # fills in multiples of its ratio, so the larger of the two orders' item counts is one
                    # lot, and a level that cannot fill one within `LOT_WINDOW` is not a plan.
                    buy_order = self._order(float(buy[i]), buy_market)
                    sell_order = self._order(float(sell[i]), sell_market)
                    buy_price, sell_price = buy_order.pop("exact"), sell_order.pop("exact")
                    posted_margin = sell_price / buy_price - 1
                    lot = max(buy_order["item_units"], sell_order["item_units"])
                    hours_per_lot = lot / units[i]
                    if posted_margin < min_margin or hours_per_lot > LOT_WINDOW:
                        continue
                    profit = posted_margin * units[i] * buy_price
                    with np.errstate(divide="ignore", invalid="ignore"):
                        ask_queue = sell_leg.ask_units[i] / sell_leg.flow[i]
                        bid_queue = buy_leg.bid_value[i] / (buy_leg.flow[i] * buy_leg.fair[-1, i])
                    best[(kind, i)] = {
                        "id": p.items[i], "name": p.names[i], "category": p.categories[i], "kind": kind,
                        "buy_market": buy_market, "sell_market": sell_market,
                        "buy": _num(buy_price), "sell": _num(sell_price), "margin": _num(posted_margin, 4),
                        "buy_level": _num(buy[i]), "sell_level": _num(sell[i]),
                        "reach": reach,
                        "buy_order": buy_order, "sell_order": sell_order,
                        "units_per_hour": _num(units[i], 4),
                        "lot_units": lot, "hours_per_lot": _num(hours_per_lot, 3),
                        "slow_market": (buy_leg if thin_is_buy[i] else sell_leg).name,
                        "slow_market_value_24h": _num((buy_leg if thin_is_buy[i] else sell_leg).value_24h[i], 4),
                        "cycle_hours": _num(cycle[i], 3),
                        "profit_per_hour": float(profit), "level_profit": float(level_profit[i]),
                        "share": _num(share_vec[i], 4),
                        "capital": _num(units[i] * buy_price * 6, 4),  # about six hours of buying held as inventory
                        "range_low": _num(buy_leg.low[i]), "range_high": _num(sell_leg.high[i]),
                        "bid_queue_hours": _num(bid_queue, 3), "ask_queue_hours": _num(ask_queue, 3),
                        "replay": replay.get((kind, p.items[i], reach)),
                    }
        plans = list(best.values())
        for plan in plans:
            if plan["buy_market"] != plan["sell_market"]:
                # The two markets are real, but a Divine market far above the Chaos market is a thin
                # crowd paying a lot per lot: the plan fills rarely, and its promise is the least reliable.
                i = p._by_id[plan["id"]]
                low, high = self.leg_of(plan["buy_market"]), self.leg_of(plan["sell_market"])
                with np.errstate(divide="ignore", invalid="ignore"):
                    gap = float(high.fair[-1, i] / low.fair[-1, i])
                plan["divine_gap"] = _num(gap, 3)
                plan["warning"] = (f"The {high.name} market pays {gap:.0f}x the {low.name} market here; it fills rarely."
                                   if math.isfinite(gap) and gap > OUT_OF_LINE else None)
            plan["slow"] = self._slow(plan)
            if self.game.two_prices:
                plan |= self.two_prices(plan)
            del plan["level_profit"]  # chose the patience level; the posted orders' profit is the one shown
            plan["profit_per_hour"] = _num(plan["profit_per_hour"], 4)
            plan["flow_value"] = _num((plan["units_per_hour"] or 0) * (plan["buy"] or 0), 4)
            plan["lot_cost"] = _num(max(
                plan["buy_order"]["currency_units"] * self.rate(plan["buy_market"]),
                plan["sell_order"]["item_units"] * (plan["buy"] or 0)), 4)
        if bankroll:
            plans = [fitted for plan in plans if (fitted := self._fit(plan, bankroll, min_margin))]
        plans = [(costs or self.costs()).flip(plan) for plan in plans]  # after _fit: Gold follows the capped profit
        plans.sort(key=lambda plan: -(plan["profit_per_hour"] or 0))
        return plans

    def _slow(self, plan: dict) -> str | None:
        """A sentence for a plan whose one lot takes longer than a sitting to fill, or None."""
        hours = plan.get("hours_per_lot")
        if hours is None or hours <= SESSION_HOURS:
            return None
        market, value = plan["slow_market"], plan.get("slow_market_value_24h") or 0.0
        money = next(m for m in self.game.markets if m.word == market)
        amount = value / self.rate(money.key)
        traded = f"{amount:,.0f}" if amount >= 9.95 else f"{amount:.2g}"
        unit = money.word if traded == "1" else money.plural
        # Just past a sitting must not read "every 6 hours"; one decimal place under ten hours.
        every = f"{hours:.0f}" if hours >= 9.95 else f"{hours:.1f}"
        return (f"Slow: at your share of the trade, one lot fills about every {every} hours. "
                f"Its {market} market traded about {traded} {unit} in the last day.")

    def replay(self, share: float = 0.1, days: int = REPLAY_DAYS) -> dict[tuple[str, str, float], dict]:
        """How each kind of plan, at each patience level, would have done on each item over the last `days` days.

        The flip rule is replayed through the simulator in `backtest.py` with the same stake on every
        item, visiting every four hours, with orders waiting behind the stock already on offer, at
        the same patience (`reach`) a plan on the board uses. Returns
        {(kind, item id, reach): entry}. An entry holds:

        - `return`: profit as a share of the stake, unsold inventory marked at fair value;
        - `per_hour`: the same profit in Chaos per hour on the stake (not on the capital the
          plan's promise assumes);
        - `realized`: the part of it from sales;
        - `sales`: hours with a sale;
        - `capital`: the most Chaos the item ever had tied up, which says how much of the stake the
          rule could use (a thin market cannot absorb 1,000 Chaos, so a smaller stake earns about
          as much);
        - `hours`: the hours in which orders could fill (the first two days of the window only
          teach the levels, and a young league has fewer than `days` days);
        - `divines`: what holding Divines made over those hours, and `vs_divine`: the return
          against that. At a league start the Divine rises fast, so a flip that holds Chaos or
          items can show a large return in Chaos and still trail plain Divines. `vs_divine` is the
          figure a plan is judged by, and `vs_divine_per_hour` is it in Chaos per hour on the stake.

        A plan that looks good now but lost money all week is telling you something.

        The answer is kept for the desk's hour. So is the model the runs share (fair values, each
        market's levels, the resting stock): none of it depends on `share`, which only sets how much
        of an hour's volume a fill may take. A second share therefore costs the runs alone, about a
        fifth of the first. Replays wait for one another, so the model is never fitted twice.
        """
        key = (round(share, 4), days)
        return self._once(self._replays, key, lambda: self._replay(share, days), lock=("replay", days))

    def _replay(self, share: float, days: int) -> dict[tuple[str, str, float], dict]:
        from vaalstreet import backtest  # backtest imports nothing from here; keep the dependency one-way

        if days not in self._replay_models:
            window = self.panel.window(-(days * DAY + SWING_WINDOW))
            # Never run: it only holds the model. Every level the runs will ask for is fitted here,
            # each market's from one sort of its windows.
            base = backtest.Simulation(window)
            for leg in self.game.legs:
                base.fit_swings(leg, [level for reach in PATIENCE for level in (reach, 1 - reach)])
            self._replay_models[days] = (window, base)
        window, base = self._replay_models[days]
        n, T = len(window.items), len(window.hours)
        start = min(SWING_WINDOW, T - 1)  # Swing's warm-up: it posts its first orders at this hour
        hours = max(T - 1 - start, 1)
        # What holding Divines made over the same hours, in reference currency: the Divine's rise in
        # Chaos in PoE 1, and nothing in PoE 2, whose stake is counted in Divines to begin with.
        held = window.rates[self.game.market(self.game.store).leg]
        b0, b1 = float(held[start]), float(held[-1])
        divines = b1 / b0 - 1 if math.isfinite(b0) and math.isfinite(b1) and b0 > 0 else 0.0
        stake = REPLAY_STAKE * self.game.unit
        out: dict[tuple[str, str, float], dict] = {}
        for kind, buy_market, sell_market in self.game.plans:
            buy_leg, sell_leg = self.game.market(buy_market).leg, self.game.market(sell_market).leg
            for reach in PATIENCE:
                sim = backtest.Simulation(window, capital=stake * n, participation=share, attention=4,
                                          model_from=base)  # one model fit for every run, of this share and of any other
                sim.run(backtest.Swing(top=n, per_item=1 / n, buy_leg=buy_leg, sell_leg=sell_leg, min_margin=0.02,
                                       reach=reach, warmup=start))
                profit = sim.profit()
                for i, item_id in enumerate(window.items):
                    if sim.sales[i] or sim.position[i] > 0:
                        r = profit[i] / stake
                        out[(kind, item_id, reach)] = {
                            "return": _num(r, 3), "sales": int(sim.sales[i]),
                            "realized": _num(sim.realized[i] / stake, 3),
                            "capital": _num(sim.peak_cost[i], 4), "hours": hours, "stake": stake,
                            "divines": _num(divines, 3), "vs_divine": _num((1 + r) / (1 + divines) - 1, 3),
                            **_per_hour(r, divines, stake, hours),
                        }
        return out

    def costs(self, **known) -> "Costs":
        """A `Costs` for this game's currencies. With nothing else known, every Gold figure is unknown."""
        return Costs(currencies={m.key: m.item for m in self.game.markets}, ref=self.game.ref.item, **known)

    # ------------------------------------------------------------- arbitrage
    @staticmethod
    def _quotable(leg: Leg, i: int) -> bool:
        """Whether one of an item's markets trades often and recently enough to quote a price from."""
        return bool(leg.active[i] >= 0.25 and leg.age[i] < 6 and math.isfinite(leg.fair[-1, i]))

    def _recipe_chain(self, item_id: str, by_name: dict[str, int], max_steps: int = 3) -> list[tuple[int, int, int, int]]:
        """Follow an item's recipe, then the reward's own recipe, and so on.

        Returns [(need, gives, reward index or -1 for the reference currency, steps)], one entry per
        chain length: 3 essences make 1 of the next tier, so 9 make 1 of the tier after that.
        """
        ref_name = self.meta.get(self.game.ref.item, {}).get("name", self.game.ref.name)
        chain, need, gives, current = [], 1, 1, item_id
        for step in range(1, max_steps + 1):
            recipe = self.meta.get(current, {}).get("set")
            if not recipe:
                break
            # Scale up until this step consumes a whole number of what the previous steps produced.
            k = math.lcm(gives, recipe["need"])
            need, gives = need * k // gives, k // recipe["need"] * recipe["gives"]
            if recipe["reward"] == ref_name:
                chain.append((need, gives, -1, step))
                break
            if recipe["reward"] not in by_name:
                break
            j = by_name[recipe["reward"]]
            chain.append((need, gives, j, step))
            current = self.panel.items[j]
        return chain

    @_memo
    def conversions(self, share: float = 0.1, fixed: list[dict] | None = None,
                    costs: Costs | None = None) -> list[dict]:
        """Fixed conversions against what they produce: divination card sets, shards and splinters
        that combine into their item, and three-to-one vendor upgrades of essences and oils -
        including chains of them (nine of one tier for one of the tier two above).

        `fixed` is the conversions you entered (`Ledger.fixed_conversions`); its recipes are priced
        the same way. Vendor prices among them are swaps for `loops`, not conversions."""
        p = self.panel
        by_name = {name: i for i, name in enumerate(p.names)}
        r, quick = self._quick_exit, self._quick_entry
        flow = self._flow()
        ref_id = self.game.ref.item
        fair = self.fv.fair[-1]
        value_24h = np.nansum(p["value"][-DAY:], axis=0)
        age = self._age()
        out = []
        for i, item_id in enumerate(p.items):
            if not math.isfinite(fair[i]) or age[i] >= DAY:
                continue
            # Buying through the Divine market is the quick entry; never assume better than fair value.
            buy_now = float(quick.fair[-1, i]) if self._quotable(quick, i) else float(fair[i])
            for need, gives, j, steps in self._recipe_chain(item_id, by_name):
                if j < 0:
                    reward_fair = reward_sell = 1.0
                elif math.isfinite(fair[j]) and age[j] < DAY:
                    reward_fair = float(fair[j])
                    # Selling into the Chaos market is the quick exit.
                    reward_sell = float(r.fair[-1, j]) if self._quotable(r, j) else reward_fair
                else:
                    continue
                cost, out_fair = need * float(fair[i]), gives * reward_fair
                sets = share * flow[i] / need
                recipe = self.meta[item_id]["set"]
                out.append({
                    "id": item_id, "name": p.names[i], "need": need, "gives": gives, "steps": steps,
                    "how": recipe.get("how", "set"),
                    "reward": p.names[j] if j >= 0 else recipe["reward"],
                    "reward_id": p.items[j] if j >= 0 else ref_id,
                    "cost": _num(cost), "proceeds": _num(out_fair),
                    "margin": _num(out_fair / cost - 1, 4),
                    # Pay the richer market for the inputs and dump the reward in the cheaper one.
                    "margin_now": _num(gives * min(reward_sell, reward_fair) / (need * max(buy_now, float(fair[i]))) - 1, 4),
                    "sets_per_hour": _num(sets, 4),
                    "profit_per_hour": _num(sets * (out_fair - cost), 4),
                    "value_24h": _num(value_24h[i]),
                    "reward_value_24h": _num(value_24h[j]) if j >= 0 else None,
                    "recipe_key": recipe_key("set", [item_id, p.items[j] if j >= 0 else ref_id]),
                })
        for recipe in fixed or []:
            if recipe["kind"] == "recipe":
                row = self._your_recipe(recipe, share, value_24h)
                if row:
                    out.append(row)
        out = [(costs or self.costs()).conversion(row, ref_id) for row in out]
        out.sort(key=lambda row: -(row["profit_per_hour"] or 0))
        return out

    def outside_conversions(self, prices: dict[str, dict], share: float = 0.1,
                            costs: Costs | None = None) -> list[dict]:
        """Card sets whose reward does not trade on the exchange - a unique, a gem or a base type -
        against that reward's price from stash listings (`ninja.reward_prices`: card id -> price).

        The cards are priced from the exchange as usual; only the reward comes from outside. Those
        listing prices never enter fair value, and these rows stay out of round trips.
        There is no quick exit on the exchange for the reward, so `margin_now` is left empty.
        """
        from vaalstreet.ninja import CREDIT, NOTE

        p = self.panel
        flow = self._flow()
        fair = self.fv.fair[-1]
        value_24h = np.nansum(p["value"][-DAY:], axis=0)
        age = self._age()
        on_exchange = set(p.names)  # the exchange stays the source wherever it has a price
        out = []
        for item_id, price in prices.items():
            i = p._by_id.get(item_id)
            recipe = self.meta.get(item_id, {}).get("set")
            if (i is None or not recipe or recipe["reward"] in on_exchange
                    or not math.isfinite(fair[i]) or age[i] >= DAY):
                continue
            need, gives = recipe["need"], recipe["gives"]
            cost, proceeds = need * float(fair[i]), gives * price["chaos"]
            sets = share * flow[i] / need
            out.append({
                "id": item_id, "name": p.names[i], "need": need, "gives": gives, "steps": 1, "how": "set",
                "reward": recipe["reward"], "reward_id": None, "reward_kind": recipe["kind"],
                "cost": _num(cost), "proceeds": _num(proceeds), "margin": _num(proceeds / cost - 1, 4),
                "margin_now": None,
                "sets_per_hour": _num(sets, 4), "profit_per_hour": _num(sets * (proceeds - cost), 4),
                "value_24h": _num(value_24h[i]), "reward_value_24h": None,
                "recipe_key": recipe_key("set", [item_id, "poe.ninja:" + recipe["reward"]]),
                "reward_source": "poe.ninja", "reward_note": NOTE, "credit": CREDIT,
                "reward_price": _num(price["chaos"]), "reward_listings": price.get("listings"),
                "reward_fetched": price.get("fetched"), "reward_stale": bool(price.get("stale")),
                "reward_variant": price.get("variant"),
            })
        out = [(costs or self.costs()).conversion(row, self.game.ref.item) for row in out]
        out.sort(key=lambda row: -(row["profit_per_hour"] or 0))
        return out

    @property
    def _quick_entry(self) -> Leg:
        """The market to buy in when in a hurry: the Divine market, which is usually the dearer one."""
        return self.leg_of(self.game.store)

    @property
    def _quick_exit(self) -> Leg:
        """The market to sell into when in a hurry: the everyday currency's, usually the cheaper one."""
        return self.leg_of(self.game.base)

    def _flow(self) -> np.ndarray:
        """[N] units an item trades per hour over all its markets, trailing day."""
        return sum(leg.flow for leg in self.legs.values())

    def _price(self, item_id: str) -> dict | None:
        """One unit's fair value, its quick buy and sell price, and its trade, in reference currency."""
        if item_id == self.game.ref.item:
            return {"fair": 1.0, "buy": 1.0, "sell": 1.0, "flow": math.inf}
        i = self.panel._by_id.get(item_id)
        if i is None:
            return None
        fair = float(self.fv.fair[-1, i])
        if not math.isfinite(fair) or self._age()[i] >= DAY:
            return None
        r, quick = self._quick_exit, self._quick_entry
        # As for the built-in recipes: buy through the Divine market, sell into the Chaos market,
        # and never assume better than fair value.
        buy = float(quick.fair[-1, i]) if self._quotable(quick, i) else fair
        sell = float(r.fair[-1, i]) if self._quotable(r, i) else fair
        return {"fair": fair, "buy": max(buy, fair), "sell": min(sell, fair),
                "flow": float(self._flow()[i])}

    def _your_recipe(self, recipe: dict, share: float, value_24h: np.ndarray) -> dict | None:
        """A recipe you entered, priced like a built-in one. None while any of its items has no price."""
        inputs = [(item_id, float(units), self._price(item_id)) for item_id, units in recipe["inputs"]]
        reward = self._price(recipe["output"])
        if not reward or any(q is None for _, _, q in inputs):
            return None
        gives = float(recipe["gives"])
        cost = sum(units * q["fair"] for _, units, q in inputs)
        cost_now = sum(units * q["buy"] for _, units, q in inputs)
        out_fair = gives * reward["fair"]
        # The thinnest input sets the pace, as for the built-in recipes; a recipe of Chaos alone is
        # paced by its reward instead.
        sets = share * min(q["flow"] / units for _, units, q in inputs)
        if not math.isfinite(sets):
            sets = share * reward["flow"] / gives
        if not math.isfinite(sets):
            sets = 0.0
        first = inputs[0][0]
        i, j = self.panel._by_id.get(first), self.panel._by_id.get(recipe["output"])
        return {
            "id": first, "name": self._name(first), "need": _num(inputs[0][1]), "gives": _num(gives), "steps": 1,
            "how": "yours", "reward": self._name(recipe["output"]), "reward_id": recipe["output"],
            "cost": _num(cost), "proceeds": _num(out_fair), "margin": _num(out_fair / cost - 1, 4),
            "margin_now": _num(gives * reward["sell"] / cost_now - 1, 4),
            "sets_per_hour": _num(sets, 4), "profit_per_hour": _num(sets * (out_fair - cost), 4),
            "value_24h": _num(value_24h[i]) if i is not None else None,
            "reward_value_24h": _num(value_24h[j]) if j is not None else None,
            "recipe_key": fixed_key("recipe", recipe["inputs"], recipe["output"], gives),
            "inputs": [{"id": item_id, "name": self._name(item_id), "units": _num(units)} for item_id, units, _ in inputs],
            "fixed_id": recipe.get("id"), "note": recipe.get("note", ""),
        }

    def loops(self, min_edge: float = 0.03, min_value: float | None = None, chaos_only: bool = False,
              share: float = 0.1, swaps: int = 3, fixed: list[dict] | None = None,
              costs: Costs | None = None) -> list[dict]:
        """Round trips through item-for-item markets: buy A, swap A for B (then B for C, ...), sell.

        Each swap uses that market's typical traded rate over the last day; entry is the cheaper of
        an item's own markets and exit the dearer (with `chaos_only`, both are the everyday
        currency's market - Chaos in PoE 1, Exalted in PoE 2 - for purses too small to deal in Divines). `edge` is what comes back per unit put in at those
        rates, as if fractions could be pushed through every step; `rates`, `buy` and `sell` are the
        same theoretical figures. Side markets are thin, so `value_24h` - what actually went through
        the thinnest step - matters as much as the edge, and `resting_value` says whether orders are
        waiting there to be taken now.

        The trip itself is whole (`trip`, see `whole_trip`): every step is a whole-number order, cut
        as flips cut theirs (the smallest ratio within `RATIO_TOLERANCE`, `pricing.lot_ratio`), and a
        vendor step is the price you entered. The trip is the smallest number of lots of the first
        order that a player can push through every step and that ends in a profit, leftovers counted
        as lost. `start_chaos` is what that first order costs (Divines at the hour's Divine price when
        the trip buys in the Divine market), `profit_per_trip` what the sale brings back less that, and
        `whole_edge` the two's ratio - the edge after whole-number rounding. When a bigger trip that leaves
        nothing over was preferred to the smallest one that pays, `smaller` is the same row with that
        smallest trip, for a purse the bigger one does not fit. A path whose edge clears
        `min_edge` but that has no profitable whole trip within `MAX_TRIP_LOTS` lots, or whose
        smallest one costs more than its thinnest step traded in a day, is not listed;
        `loops_not_whole` counts those. So `min_edge` below zero lists no losing trip: a trip must
        end in a profit whatever the minimum.

        Estimated profit (`profit_per_day`, `profit_per_hour`) assumes you take `share` of what went
        through the thinnest step in the last day, as many trips as that makes, fractions of a trip
        included: it is a rate, not a promise that one trip fills within the hour. It is counted at the
        lower of `whole_edge` and `edge`. Rounding against you lowers it; rounding in your favour never
        raises it, because such orders ask more than the markets' usual rates and fill slower, if at
        all. Those rows carry `asks_more`; their `profit_per_trip` and Chaos per 1,000 Gold stay what
        the orders state, which is what you get if they fill.

        Paths have up to `swaps` swaps (at most MAX_SWAPS). Two more kinds of swap join them:

        - Through Divine: sell A in its Divine market and buy C in C's. Divine is only ever a stop in
          the middle, and an item next to it is bought or sold in its Chaos market, because its Divine
          market is already in use. Choosing the dearer market at each end is what the cross flip
          does already, so a path through Divine is kept only when it beats stopping before Divine.
        - Vendor prices you entered (`fixed`, kind "vendor"): a vendor sells X for N of Y, one way and
          at any volume. They add no depth limit; a path of vendor swaps alone is as deep as the
          markets it buys and sells in.

        A path never visits an item twice and always ends somewhere other than where it started, so
        every row is a different trade (A to B and B to A are both listed: they are different trades).
        Paths through Divine are cut down to the best one per item you start with and per item you buy
        with the Divines, after sorting.
        """
        # The walk is remembered without the Gold fees: they price a trip, they do not choose it.
        costs = costs or self.costs()
        return [costs.loop(row) | {"smaller": costs.loop(row["smaller"]) if row["smaller"] else None}
                for row in self._loop_rows(min_edge, min_value, chaos_only, share, swaps, fixed) if row["trip"]]

    def loops_not_whole(self, min_edge: float = 0.03, min_value: float | None = None, chaos_only: bool = False,
                        share: float = 0.1, swaps: int = 3, fixed: list[dict] | None = None) -> int:
        """How many paths `loops` leaves out because no whole trip of them pays (see `loops`)."""
        return sum(not row["trip"] for row in self._loop_rows(min_edge, min_value, chaos_only, share, swaps, fixed))

    @_memo
    def _loop_rows(self, min_edge: float = 0.03, min_value: float | None = None, chaos_only: bool = False,
                   share: float = 0.1, swaps: int = 3, fixed: list[dict] | None = None) -> list[dict]:
        """Every path `loops` walks, listed or not: a row with `trip` None has no profitable whole trip."""
        swaps = max(1, min(int(swaps), MAX_SWAPS))
        game = self.game
        if min_value is None:
            min_value = 200.0 * game.unit  # a day's trade below 200 PoE 1 Chaos cannot carry a path
        r = self.legs["r"]
        index = self.panel._by_id
        ref = game.ref.item
        # A currency other than the reference is a stop a path can make: sell A for it in A's market
        # against it, buy C with it in C's. PoE 1 has one such stop, the Divine; PoE 2 has the Exalted
        # and the Chaos Orb. `stops` is market -> that currency's item id.
        stops = {m.key: m.item for m in game.others}
        order_of = {m.key: n for n, m in enumerate(game.markets)}
        quotes: dict[tuple[str, str | None], tuple | None] = {}

        def quote(item_id: str, taken: str | None = None) -> tuple | None:
            """(entry cost, exit proceeds) for one unit, in reference currency, the value the market
            you would buy in and the one you would sell in traded over the last day, and the markets
            the sale and the purchase are in. `taken` is a market the path already uses next to this
            item, as a stop; the item's own purchase or sale goes through another."""
            if item_id == ref:
                return (1.0, 1.0, math.inf, math.inf, game.ref.key, game.ref.key)
            key = (item_id, taken)
            if key not in quotes:
                i = index.get(item_id)
                allowed = [m for m in game.markets if m.key != taken and (not chaos_only or m.key == game.base)]
                options = [(float(self.legs[m.leg].fair[-1, i]),
                            float(self.legs[m.leg].flow[i]) * DAY * float(self.legs[m.leg].fair[-1, i]), order_of[m.key], m.key)
                           for m in allowed if i is not None and self._quotable(self.legs[m.leg], i)]
                if options:
                    (buy, buy_value, _, buy_market), (sell, sell_value, _, sell_market) = min(options), max(options)
                    # The last two say which market the sale and the purchase are in: they set their
                    # orders' currency and the sale's Gold.
                    quotes[key] = (buy, sell, buy_value, sell_value, sell_market, buy_market)
                else:
                    quotes[key] = None
            return quotes[key]

        # An edge is (item received, units received per unit given, value traded in a day, hours active,
        # value of the received item resting on offer in the latest hour - what a swap could take at once,
        # what kind of swap it is, the recipe key of a vendor price, and a vendor price's own whole lot:
        # units given, units received). A swap thinner than `min_value` cannot carry a path, so it is
        # left out before the walk.
        edges: dict[str, list[tuple]] = {}
        for m in self.cross:  # both directions of every side market
            pa, pb = self.fair(m["item"]), self.fair(m["quote"])
            if not pa or not pb:
                continue
            value = m["volume"] * pa
            if value < min_value or _out_of_line(m["rate"] * pb / pa):
                continue
            edges.setdefault(m["item"], []).append(
                (m["quote"], m["rate"], value, m["hours"], float(m.get("quote_resting") or 0) * pb, "swap", None, None))
            edges.setdefault(m["quote"], []).append(
                (m["item"], 1 / m["rate"], value, m["hours"], float(m.get("item_resting") or 0) * pa, "swap", None, None))
        for how, stop in ({} if chaos_only else stops).items():
            b, unit = self.leg_of(how), self.rate(how)
            for i, item_id in enumerate(self.panel.items):
                # A currency is where a path stops, never an item on it: a path that began at one
                # would be a cross flip paid for in a roundabout way.
                if item_id in game.currencies or not (self._quotable(b, i) and self._quotable(r, i)):
                    continue
                price = float(b.fair[-1, i])  # reference currency per unit through this market
                value = float(b.flow[i]) * DAY * price
                if value < min_value or _out_of_line(price / float(r.fair[-1, i])):
                    continue
                hours = int(round(float(b.active[i]) * DAY))
                # Rates are in the stop's currency, so a pair of swaps through it comes to the ratio of
                # the two items' markets against it, and the currency's own price cancels.
                edges.setdefault(item_id, []).append(
                    (stop, price / unit, value, hours, float(np.nan_to_num(b.bid_value[i])), how, None, None))
                edges.setdefault(stop, []).append(
                    (item_id, unit / price, value, hours, float(np.nan_to_num(b.ask_units[i])) * price, how, None, None))
        for v in fixed or []:
            if v["kind"] == "vendor" and len(v["inputs"]) == 1:
                pay, units = v["inputs"][0]
                # The vendor's own price is the lot, as entered: "10 Chaos for 2" is not "5 for 1" at a vendor
                # that sells only pairs. A count typed with decimals is scaled to whole units.
                if float(units).is_integer() and float(v["gives"]).is_integer():
                    lot = (int(units), int(v["gives"]))
                else:
                    ratio = (fractions.Fraction(str(float(units))) / fractions.Fraction(str(float(v["gives"])))).limit_denominator(1000)
                    lot = (ratio.numerator, ratio.denominator)
                edges.setdefault(pay, []).append(
                    (v["output"], float(v["gives"]) / float(units), math.inf, DAY, math.inf, "vendor",
                     fixed_key("vendor", v["inputs"], v["output"], v["gives"]), lot))

        out = []
        worth = {m.item: self.rate(m.key) for m in game.markets}

        ratios: dict[float, tuple[int, int]] = {}  # the same step recurs on many paths

        def order_step(kind: str, give: str, get: str, price: float, market: str | None) -> dict:
            """One whole-number order: `price` is units of `give` per unit of `get`."""
            if price not in ratios:
                ratios[price] = pricing.lot_ratio(price, RATIO_TOLERANCE)
            give_n, get_n = ratios[price]
            return {"kind": kind, "give_id": give, "give_name": self._name(give), "give_n": give_n,
                    "get_id": get, "get_name": self._name(get), "get_n": get_n, "market": market}

        def trip_steps(path: list[str], rates: list[float], hows: list[str], lots: list, start, end) -> list[dict]:
            """The orders of a path, in turn: buy the first item, each swap, sell the last."""
            steps = []
            if path[0] != ref:
                market = start[5]
                cur = game.market(market).item
                steps.append(order_step("buy", cur, path[0], start[0] / worth[cur], market))
            for k, rate in enumerate(rates):
                if hows[k] == "vendor":
                    steps.append({"kind": "vendor", "give_id": path[k], "give_name": self._name(path[k]),
                                  "give_n": lots[k][0], "get_id": path[k + 1], "get_name": self._name(path[k + 1]),
                                  "get_n": lots[k][1], "market": None})
                else:
                    steps.append(order_step(hows[k], path[k], path[k + 1], 1 / rate,
                                            hows[k] if hows[k] in stops else None))
            if path[-1] != ref:
                market = end[4]
                cur = game.market(market).item
                # A sale gives items for currency: cut it as the currency's price per item, then turn it round.
                sale = order_step("sell", cur, path[-1], end[1] / worth[cur], market)
                steps.append(sale | {"give_id": sale["get_id"], "give_name": sale["get_name"], "give_n": sale["get_n"],
                                     "get_id": sale["give_id"], "get_name": sale["give_name"], "get_n": sale["give_n"]})
            return steps

        def trip_fields(trip: dict, taken_per_day: float, edge: float) -> dict:
            """A row's fields for one whole trip; `taken_per_day` is your share of the thinnest step, in Chaos,
            and `edge` the edge at the markets' rates."""
            whole_edge = trip["profit"] / trip["start_chaos"]
            # Orders rounded in your favour ask more than the usual rate and fill slower, if at all: the
            # estimate counts no more than the rates give.
            counted = min(whole_edge, edge)
            for leftover in trip["leftovers"]:
                leftover["worth"] = _num(leftover["units"] * (self.fair(leftover["id"]) or math.nan), 4)
            return {
                "trip": trip | {"start_chaos": _num(trip["start_chaos"], 6),
                                "proceeds_chaos": _num(trip["proceeds_chaos"], 6), "profit": _num(trip["profit"], 6)},
                "start_chaos": _num(trip["start_chaos"], 6),
                # What the first order pays, in the currency it pays: Chaos, or Divines.
                "start_units": trip["start_units"],
                "start_currency": (game.by_item(trip["steps"][0]["give_id"]) or game.ref).word,
                "profit_per_trip": _num(trip["profit"], 6), "whole_edge": _num(whole_edge, 4),
                "asks_more": bool(whole_edge > edge + 1e-9),
                # Trips a day at that share: what went through, over what one trip puts in.
                "trips_per_day": _num(taken_per_day / trip["start_chaos"], 4),
                # If you took `share` of what went through the thinnest step, at the edge whole trips keep,
                # but never above the edge at the rates.
                "profit_per_day": _num(taken_per_day * counted, 4),
                "profit_per_hour": _num(taken_per_day * counted / DAY, 4),  # the unit flips and conversions use
            }

        def stops_at(path: list[str], hows: list[str]) -> list[int]:
            """Where a path stops at a currency: the places in it reached by selling for that currency."""
            return [k + 1 for k, how in enumerate(hows) if how in stops and path[k + 1] == stops[how]]

        def emit(path: list[str], rates: list[float], hows: list[str], keys: list[str], lots: list,
                 value: float, hours: int, resting: float) -> None:
            start = quote(path[0], hows[0] if hows[0] in stops else None)
            end = quote(path[-1], hows[-1] if hows[-1] in stops else None)
            if not start or not end:
                return
            if not math.isfinite(value):  # vendor swaps alone
                hours = DAY
            # A trip is as deep as its thinnest market, and that includes the market you buy the first
            # item in and the one you sell the last item in: a swap that trades millions a day does not
            # help when the item you start with trades one unit every few hours.
            value = min(value, start[2], end[3])
            if value < min_value:
                return
            edge = math.prod(rates) * end[1] / start[0] - 1
            if edge < min_edge:
                return
            for k in stops_at(path, hows):
                # Stop at the item before Divine and sell it in its dearer market instead: the Divine
                # stop has to earn more than that, or it is only the cross flip in disguise.
                before, first = quote(path[k - 1]), quote(path[0])
                if not before or not first:
                    return
                cut = math.prod(rates[: k - 1]) * before[1] / first[0] - 1
                if edge <= cut + 1e-9:
                    return
            trip = whole_trip(trip_steps(path, rates, hows, lots, start, end), worth, cap=value)
            row = {
                "path": [{"id": item_id, "name": self._name(item_id)} for item_id in path],
                "rates": [_num(rate) for rate in rates],
                "buy": _num(start[0]), "sell": _num(end[1]), "edge": _num(edge, 4),
                # The markets the first item is bought in and the last item sold in, and the Divine's price.
                "buy_market": start[5], "sell_market": end[4],
                # What a Divine is worth. (`rates` above are the path's own, one per swap; what each
                # currency is worth is in the desk's summary.)
                "divine_price": _num(self.store_rate),
                "value_24h": _num(value), "hours": int(hours),
                # Orders already waiting on the other side of the thinnest swap, at the latest hour's low point.
                "resting_value": _num(resting, 4),
                "swaps": len(rates), "via": list(hows),
                "recipe_key": recipe_key("loop", path), "vendor_keys": [k for k in keys if k],
                "trip": None, "smaller": None, "profit_per_day": None, "profit_per_hour": None,
            }
            if trip:
                smaller = trip.pop("smaller")
                row.update(trip_fields(trip, share * value, edge))
                # The smallest trip that pays, when a bigger one that leaves nothing over was preferred: the
                # same row with that trip, for a purse the bigger one does not fit (`smaller`).
                row["smaller"] = (row | trip_fields(smaller, share * value, edge)) if smaller else None
            out.append(row)

        def walk(path, rates, hows, keys, lots, value, hours, resting) -> None:
            for to, rate, v, h, rest, how, key, lot in edges.get(path[-1], ()):
                if to in path or (how in stops and path[0] == stops[how]):
                    continue
                step = (path + [to], rates + [rate], hows + [how], keys + [key], lots + [lot],
                        min(value, v), min(hours, h), min(resting, rest))
                if not (how in stops and to == stops[how]):  # a currency stop is never where a path ends
                    emit(*step)
                if len(rates) + 1 < swaps:
                    walk(*step)

        for start in list(edges):
            walk([start], [], [], [], [], math.inf, DAY, math.inf)
        # Trips that pay in whole lots first, by what they earn; then the paths that do not.
        out.sort(key=lambda row: (row["trip"] is None, -(row["profit_per_day"] or 0)))
        # Divine markets are deep, and one item that is cheap through Divines pairs with every item
        # that is dear through them, so Divine paths would crowd out everything else. Keep the best
        # one per item you start with and per item you buy with the Divines.
        seen: set[tuple[str, str, str]] = set()
        kept = []
        for row in out:
            ids = [x["id"] for x in row["path"]]
            at = stops_at(ids, row["via"])
            if at:
                stop = ids[at[0]]
                start, bought = ("start", stop, ids[0]), ("bought", stop, ids[at[0] + 1])
                if start in seen or bought in seen:
                    continue
                seen.update((start, bought))
            kept.append(row)
        return kept

    def triangles(self, min_value: float | None = None) -> list[dict]:
        """Item-vs-item markets whose traded rate disagrees with the two items' own prices."""
        if min_value is None:
            min_value = 500.0 * self.game.unit
        out = []
        for m in self.cross:
            pa, pb = self.fair(m["item"]), self.fair(m["quote"])
            if not pa or not pb:
                continue
            rate = m["rate"]  # quote units received per item unit (median hourly VWAP)
            gap = rate * pb / pa - 1  # > 0: the swap market pays more for `item` than it is worth
            value = m["volume"] * pa
            if value < min_value:
                continue
            give, get = (m["item"], m["quote"]) if gap > 0 else (m["quote"], m["item"])
            names = {m["item"]: self._name(m["item"]), m["quote"]: self._name(m["quote"])}
            out.append({
                "give": give, "give_name": names[give], "get": get, "get_name": names[get],
                "rate": _num(rate if gap > 0 else 1 / rate),
                "implied_rate": _num(pa / pb if gap > 0 else pb / pa),
                "edge": _num(abs(gap) if gap > 0 else 1 / (1 + gap) - 1, 4),
                "value_24h": _num(value), "hours": int(m["hours"]),
            })
        out.sort(key=lambda row: -(row["edge"] or 0) * math.sqrt(row["value_24h"] or 0))
        return out

    def _name(self, item_id: str) -> str:
        try:
            return self.panel.names[self.panel.index(item_id)]
        except KeyError:
            return self.meta.get(item_id, {}).get("name") or item_meta.fallback_name(item_id)
