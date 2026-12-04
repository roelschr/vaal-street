"""The simulator behind the Flips page's "Last 7 days": a flip rule replayed hour by hour.

`Desk.replay` runs `Swing`, the rule the flip board suggests, over the last week of the live
league, once per kind of plan and patience level. A strategy sees everything published up to
hour t, posts orders, and those orders meet hour t+1's market. There is no order book in the
data, so execution is modelled from what *is* published per market and hour - the average
traded price (VWAP), the volume and the stock resting on each side:

* A resting order at limit L fills, at L, in an hour whose VWAP traded through L
  (VWAP <= L for a buy, >= L for a sell). Volume demonstrably changed hands on the
  far side of the limit, so the fill is plausible; hours that merely touched L at
  the extreme do not count. It never gets a better price than L.
* A resting order first waits behind the stock published on its side when it was posted
  (see `Simulation._queue_at`), and then fills from the volume that trades through its level,
  at most `participation` of the hour's volume in that market.
* A market order (no limit) does not queue: it takes at most the same share and pays the
  hour's VWAP minus `slippage` on a sale (plus on a buy), the taker's cost of crossing the
  spread. `Swing` sells at market what it could not sell for `stop_days`.
* No leverage, no shorting: buys are scaled to cash, sells to inventory.
* Orders are re-posted every `attention` hours; between visits they stand as they were.

Orders live in one of an item's markets: in PoE 1 "r" (against Chaos) or "b" (against
Divine); PoE 2 has three (`games.py`). A market's prices are already in the game's reference
currency (converted at each hour's rate), so the account is kept in that currency throughout:
Chaos in PoE 1, Divines in PoE 2. Fractions of an item fill; whole lots and Gold are
not modelled here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from vaalstreet import pricing
from vaalstreet.panel import Panel, ffill, rolling_weighted_quantiles

LEG_KEYS = ("r", "b", "c")  # every market a game can have; a panel holds the ones its game has


class Strategy(Protocol):
    def step(self, ctx: "Context") -> None: ...


@dataclass
class Book:
    """Standing orders in one market family: per item, at most one buy and one sell."""

    buy_limit: np.ndarray
    buy_units: np.ndarray
    sell_limit: np.ndarray
    sell_units: np.ndarray
    # Units still resting ahead of each order at its level (see `Simulation._queue_at`).
    buy_queue: np.ndarray | None = None
    sell_queue: np.ndarray | None = None

    def __post_init__(self) -> None:
        n = len(self.buy_limit)
        for side in ("buy", "sell"):
            if getattr(self, f"{side}_queue") is None:
                setattr(self, f"{side}_queue", np.zeros(n))

    @classmethod
    def empty(cls, n: int) -> "Book":
        return cls(np.full(n, np.nan), np.zeros(n), np.full(n, np.nan), np.zeros(n))

    def copy(self) -> "Book":
        return Book(*(np.array(getattr(self, f), dtype=float) for f in (
            "buy_limit", "buy_units", "sell_limit", "sell_units", "buy_queue", "sell_queue")))


class Context:
    """What a strategy can see and do at hour `t`. Everything exposed is known at t."""

    def __init__(self, sim: "Simulation") -> None:
        self._sim = sim
        self.t = 0

    # ----- the past
    @property
    def n_items(self) -> int:
        return len(self._sim.panel.items)

    def history(self, column: str, hours: int | None = None) -> np.ndarray:
        """Rows up to and including the current hour of a panel column ([t+1, N] or the last `hours`)."""
        data = self._sim.panel[column]
        start = 0 if hours is None else max(0, self.t + 1 - hours)
        return data[start : self.t + 1]

    @property
    def fair(self) -> np.ndarray:
        """Causal fair value per item at the current hour."""
        return self._sim.fair[self.t]

    def swing(self, leg: str, reach: float) -> np.ndarray:
        """Log distance from fair value below which `reach` of the leg's recent volume traded."""
        return self._sim.swing(leg, reach)[self.t]

    # ----- the account
    @property
    def position(self) -> np.ndarray:
        return self._sim.position

    @property
    def equity(self) -> float:
        return self._sim.equity_now(self.t)

    @property
    def bankroll(self) -> float:
        """Capital to size orders against: the starting stake, or less once equity has fallen below it."""
        return min(self.equity, self._sim.start_capital)

    @property
    def average_cost(self) -> np.ndarray:
        """What each unit currently held was bought for, per item (NaN where nothing is held)."""
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(self._sim.position > 0, self._sim.cost / self._sim.position, np.nan)

    @property
    def state(self) -> dict:
        """Scratch space that persists between steps."""
        return self._sim.state

    # ----- orders (replace whatever was standing on that side of that market)
    def quote_sells(self, leg: str, limit: np.ndarray, units: np.ndarray) -> None:
        """Replace the standing sells in one market family. NaN limit or zero units = no order."""
        book = self._sim.books[leg]
        book.sell_limit = np.asarray(limit, dtype=float)
        book.sell_units = np.nan_to_num(np.asarray(units, dtype=float))

    def quote_buys(self, leg: str, limit: np.ndarray, units: np.ndarray) -> None:
        """Replace the standing buys in one market family. NaN limit or zero units = no order."""
        book = self._sim.books[leg]
        book.buy_limit = np.asarray(limit, dtype=float)
        book.buy_units = np.nan_to_num(np.asarray(units, dtype=float))


@dataclass
class Result:
    """A run hour by hour: what the account was worth (holdings marked at fair value) and its cash."""

    hours: np.ndarray
    equity: np.ndarray
    cash: np.ndarray
    start_capital: float
    fills: int

    @property
    def total_return(self) -> float:
        return float(self.equity[-1] / self.start_capital - 1)


class Simulation:
    """One run of a strategy over a panel's hours, on a fixed stake of `capital` Chaos."""

    def __init__(
        self,
        panel: Panel,
        *,
        capital: float = 10_000.0,
        participation: float = 0.1,
        slippage: float = 0.03,
        attention: int = 1,
        model_from: "Simulation | None" = None,
    ) -> None:
        self.panel = panel
        self.participation = participation
        self.slippage = slippage
        self.attention = max(1, int(attention))
        self.start_capital = capital
        self.cash = float(capital)
        n = len(panel.items)
        self.position = np.zeros(n)
        self.cost = np.zeros(n)  # total cost of the current position, for average-cost P&L
        self.realized = np.zeros(n)
        self.legs = tuple(key for key in LEG_KEYS if f"{key}_price" in panel.data)
        self.books = {key: Book.empty(n) for key in self.legs}
        self.state: dict = {}
        if model_from is not None:  # runs on the same panel fit the model once and share it
            self.fair, self._mark = model_from.fair, model_from._mark
            self._swing = model_from._swing
            self._leg_fair = model_from._leg_fair
            self._resting = model_from._resting
        else:
            self.fair = pricing.fair_value(panel["price"], panel["value"]).fair
            self._mark = ffill(self.fair)
            self._swing: dict[tuple[str, float], np.ndarray] = {}
            self._leg_fair: dict[str, np.ndarray] = {}
            self._resting: dict[tuple[str, str], np.ndarray] = {}
        self.fills = 0
        self.sales = np.zeros(n, dtype=np.int64)  # hours in which each item sold
        self.peak_cost = np.zeros(n)  # the most Chaos each item ever had tied up at cost

    def profit(self, t: int = -1) -> np.ndarray:
        """Profit per item so far: realised, plus what is still held marked at fair value."""
        return self.realized + self.position * np.nan_to_num(self._mark[t]) - self.cost

    def swing(self, leg: str, reach: float, window: int = 48) -> np.ndarray:
        """Causal, volume-weighted rolling quantile of log(leg VWAP / prior fair): [T, N].

        The level below which `reach` of the leg's units traded over the trailing window."""
        if (leg, reach) not in self._swing:
            self.fit_swings(leg, (reach,), window)
        return self._swing[(leg, reach)]

    def fit_swings(self, leg: str, reaches, window: int = 48) -> None:
        """Work out `swing` for several values of `reach` in one go.

        Each level is a quantile of the same trailing windows, and sorting those windows is nearly all
        of the work, so a caller that knows every level it will ask for names them here. The answers
        are the ones `swing` gives one at a time."""
        reaches = [reach for reach in dict.fromkeys(reaches) if (leg, reach) not in self._swing]
        if not reaches:
            return
        # Never more than ~1.5x from that market's own fair value: beyond that the print was an empty book.
        dev = pricing.leg_deviation(self.panel[f"{leg}_price"], self.fair, self.leg_fair(leg))
        levels = rolling_weighted_quantiles(dev, self.panel[f"{leg}_volume"], window, reaches, min_count=12)
        self._swing.update({(leg, reach): level for reach, level in zip(reaches, levels)})

    def leg_fair(self, leg: str) -> np.ndarray:
        """[T, N] one market's own causal fair value (the same model as the item's, on that market's prints)."""
        if leg not in self._leg_fair:
            price = self.panel[f"{leg}_price"]
            self._leg_fair[leg] = pricing.fair_value(price, self.panel[f"{leg}_volume"] * price).fair
        return self._leg_fair[leg]

    def equity_now(self, t: int) -> float:
        return float(self.cash + np.nansum(self.position * np.nan_to_num(self._mark[t])))

    def _execute(self, t: int) -> None:
        """Match the standing orders against hour t's markets."""
        for key in self.legs:
            book = self.books[key]
            vwap = self.panel[f"{key}_price"][t]
            volume = np.nan_to_num(self.panel[f"{key}_volume"][t])
            traded = np.isfinite(vwap) & (self.participation * volume > 0)

            # Sells first: they free up cash for this hour's buys.
            with np.errstate(invalid="ignore"):
                through = traded & ~np.isnan(book.sell_limit) & (vwap >= book.sell_limit)
            market = book.sell_limit <= 0
            cap = self._capacity(t, key, "sell", book, volume, through, market)
            want = np.minimum(np.minimum(book.sell_units, self.position), cap)
            hit = through & (want > 0)
            if hit.any():
                price = np.where(hit, np.where(market, vwap * (1 - self.slippage), book.sell_limit), 0.0)
                units = np.where(hit, want, 0.0)
                self._sold(units, price, hit)
                book.sell_units = book.sell_units - units

            with np.errstate(invalid="ignore"):
                through = traded & ~np.isnan(book.buy_limit) & (vwap <= book.buy_limit)
            market = np.isinf(book.buy_limit)
            cap = self._capacity(t, key, "buy", book, volume, through, market)
            want = np.minimum(book.buy_units, cap)
            hit = through & (want > 0)
            if hit.any():
                price = np.where(hit, np.where(market, vwap * (1 + self.slippage), book.buy_limit), 0.0)
                cost = np.where(hit, want, 0.0) * price
                total = float(cost.sum())
                scale = min(1.0, self.cash / total) if total > 0 else 0.0
                units = np.where(hit, want, 0.0) * scale
                hit &= units > 0  # an order that found no cash left did not fill
                self._bought(units, cost * scale, hit)
                book.buy_units = book.buy_units - units

    def _capacity(
        self, t: int, key: str, side: str, book: Book, volume: np.ndarray, through: np.ndarray, market: np.ndarray
    ) -> np.ndarray:
        """Units one side of one market can fill this hour, per item.

        A resting order first waits for the stock that rested ahead of it when it was posted (see
        `_queue_at`): only volume that traded through its level counts, and the order fills from
        what trades after the queue is gone, at most `participation` of the hour's volume. Market
        orders do not queue and take at most the same share.
        """
        share = self.participation * volume
        queue = getattr(book, f"{side}_queue")
        flow = volume
        resting = through & ~market & (getattr(book, f"{side}_units") > 0)
        # Past the queue an order still takes at most the share: in a thin market with little
        # resting stock, the queue alone would let it take the whole hour's volume.
        room = np.where(market, share, np.where(resting, np.minimum(np.maximum(flow - queue, 0), share), 0.0))
        setattr(book, f"{side}_queue", np.where(resting, np.maximum(queue - flow, 0), queue))
        return room

    def _queue_at(self, t: int, key: str, side: str, item: int, limit: float) -> float:
        """Units resting ahead of an order posted at hour t: the queue it joins at the back of.

        The digest publishes, per market and hour, `lowest_stock` and `highest_stock` for each of
        the two currencies. `ingest` keeps them as `*_stock_lo/_hi`, the item on offer (the
        sellers you queue behind with a sell), and `*_bid_lo/_hi`, the Chaos on offer for it (the
        buyers you queue behind with a buy; divided by your limit to count it in items).

        GGG does not document the fields beyond their names, so two readings here are
        assumptions: that they are the least and the most stock seen on offer during the hour,
        and that they count the whole side of the book, at every price. We take the lowest: on
        that reading it rested through the whole hour, so it was there when you posted, while the
        highest adds orders that came and went. The desk's own displays show the geometric mean
        of the two as a typical level; a queue wants what certainly stood ahead of you.

        Where the guess errs: if the stock spans every price, the queue is too long for an order
        at a sharp price; taking the hour's lowest, and counting unknown stock as empty, can make
        it too short. It is read at hour t (forward-filled up to six hours when the market printed
        nothing), so it is known when the order goes up. Once the queue is gone, the order fills
        from the volume that trades through its level, at most `participation` of the hour's volume.
        """
        if (side == "buy" and math.isinf(limit)) or (side == "sell" and limit <= 0):
            return 0.0  # market orders take liquidity; they do not queue
        column = f"{key}_stock_lo" if side == "sell" else f"{key}_bid_lo"
        if (key, column) not in self._resting:
            self._resting[(key, column)] = ffill(self.panel[column], limit=6)
        stock = float(self._resting[(key, column)][t, item])
        if side == "buy":
            stock = stock / limit if limit > 0 else math.nan
        return stock if math.isfinite(stock) and stock > 0 else 0.0

    def _sold(self, units: np.ndarray, price: np.ndarray, hit: np.ndarray) -> None:
        proceeds = units * price
        with np.errstate(divide="ignore", invalid="ignore"):
            avg_cost = np.where(self.position > 0, self.cost / self.position, 0.0)
        self.realized += proceeds - units * avg_cost
        self.cost -= units * avg_cost
        self.position -= units
        self.cash += float(proceeds.sum())
        self.fills += int(hit.sum())
        self.sales += hit

    def _bought(self, units: np.ndarray, cost: np.ndarray, hit: np.ndarray) -> None:
        self.position += units
        self.cost += cost
        self.peak_cost = np.maximum(self.peak_cost, self.cost)
        self.cash -= float(cost.sum())
        self.fills += int(hit.sum())

    def _post(self, t: int, before: dict[str, Book]) -> None:
        """Turn what the strategy just quoted into standing orders, each with its place in the queue.

        An order whose limit changed is a new order and joins the back of the queue at its price
        (see `_queue_at`); an order left at its price keeps its place.
        """
        for key in self.legs:
            book, old = self.books[key], before[key]
            for side in ("sell", "buy"):
                limit, units = getattr(book, f"{side}_limit"), getattr(book, f"{side}_units")
                old_limit, old_units = getattr(old, f"{side}_limit"), getattr(old, f"{side}_units")
                # quote_buys() and quote_sells() may hand over fresh arrays; take writable copies before changing them.
                limit, units = (np.array(a, dtype=float) for a in (limit, units))
                queue = np.array(getattr(old, f"{side}_queue"), dtype=float)
                live = ~np.isnan(limit) & (units > 0)
                same_limit = (limit == old_limit) | (np.isnan(limit) & np.isnan(old_limit))
                untouched = live & same_limit & (units == old_units)
                queue[~live] = 0.0
                for i in np.flatnonzero(live & ~untouched):
                    # A new price is a new order at the back of the queue. The same order made bigger
                    # keeps its place: the game may well send the extra units to the back, so this flatters.
                    if not same_limit[i]:
                        queue[i] = self._queue_at(t, key, side, i, float(limit[i]))
                setattr(book, f"{side}_limit", limit)
                setattr(book, f"{side}_units", units)
                setattr(book, f"{side}_queue", queue)

    def _visit(self, t: int) -> bool:
        """Whether you are at the desk to re-post orders after hour t's prices come out."""
        return t % self.attention == 0  # between visits the standing orders just sit there

    def _act(self, t: int, strategy: Strategy, ctx: Context) -> None:
        ctx.t = t
        if self._visit(t):
            before = {k: b.copy() for k, b in self.books.items()}
            strategy.step(ctx)
            self._post(t, before)

    def _tape(self, T: int) -> dict[str, np.ndarray]:
        return {k: np.empty(T) for k in ("equity", "cash")}

    def _log(self, tape: dict[str, np.ndarray], t: int) -> None:
        tape["equity"][t] = self.equity_now(t)
        tape["cash"][t] = self.cash

    def run(self, strategy: Strategy) -> Result:
        T = len(self.panel.hours)
        ctx = Context(self)
        tape = self._tape(T)
        for t in range(T):
            if t > 0:
                self._execute(t)
            self._act(t, strategy, ctx)
            self._log(tape, t)
        return Result(self.panel.hours, tape["equity"], tape["cash"], self.start_capital, self.fills)

# ------------------------------------------------------------------ strategies
def _liquid(ctx: Context, top: int, min_active: float = 0.5, window: int = 48) -> np.ndarray:
    """Boolean mask of the `top` items by traded value over the trailing window that print regularly."""
    value = np.nansum(ctx.history("value", window), axis=0)
    active = np.mean(~np.isnan(ctx.history("price", window)), axis=0)
    eligible = (active >= min_active) & (value > 0)
    order = np.argsort(-np.where(eligible, value, -1))[:top]
    mask = np.zeros(ctx.n_items, dtype=bool)
    mask[order] = True
    return mask & eligible


@dataclass
class Swing:
    """Make markets the way the flip board suggests.

    For the most liquid items: rest a buy in the `buy_leg` market at the level
    its hourly average dipped to in `reach` of recent hours, and offer the
    inventory in the `sell_leg` market at the level that market's average rose to
    in `reach` of hours - but never below cost plus `min_margin`. Legs are "r"
    (against Chaos) and "b" (against Divine); the default buys for Chaos and
    sells for Divine. Inventory still unsold after `stop_days` is dumped at market.
    """

    reach: float = 0.25
    top: int = 40
    sell_leg: str = "b"
    buy_leg: str = "r"
    min_margin: float = 0.03
    per_item: float | np.ndarray = 0.05  # max share of the bankroll held in one item (or one share per item)
    stop_days: float = 2.0
    warmup: int = 48

    def step(self, ctx: Context) -> None:
        if ctx.t < self.warmup:
            return
        fair = ctx.fair
        buy = fair * np.exp(ctx.swing(self.buy_leg, self.reach))
        sell = fair * np.exp(ctx.swing(self.sell_leg, 1 - self.reach))
        with np.errstate(divide="ignore", invalid="ignore"):
            margin = sell / buy - 1
        want = _liquid(ctx, self.top) & np.isfinite(margin) & (margin >= self.min_margin)
        with np.errstate(divide="ignore", invalid="ignore"):
            room = np.maximum(self.per_item * ctx.bankroll - ctx.position * np.nan_to_num(fair), 0) / buy
        ctx.quote_buys(self.buy_leg, np.where(want, buy, np.nan), np.where(want, room, 0.0))

        held = ctx.position > 0
        opened = ctx.state.setdefault("opened", np.full(ctx.n_items, -1))
        opened[:] = np.where(held, np.where(opened < 0, ctx.t, opened), -1)
        stale = held & (ctx.t - opened > self.stop_days * 24)
        # Like a human flipper: do not offer below what the inventory cost plus the margin worth having.
        # A position that still has not sold after `stop_days` is cut at market instead.
        floor = np.nan_to_num(ctx.average_cost) * (1 + self.min_margin)
        limit = np.where(held, np.maximum(np.where(np.isfinite(sell), sell, fair), floor), np.nan)
        ctx.quote_sells(self.sell_leg, np.where(stale, 0.0, limit), np.where(held, ctx.position, 0.0))
