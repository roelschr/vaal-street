"""Your own state: trades, orders, recipe checks, watchlist and settings.

Market data is public and reproducible; this one small SQLite file is the only thing
worth backing up.

Positions follow the trades at average cost: a buy adds its units at its price, a sale takes
units out at the average cost of what is held and realises (price - average cost) on each.
A sale is never refused for selling more than the ledger holds: you had the items, or you could
not have sold them. Loot, merged essences and card rewards reach the stash without a recorded
buy. The units sold beyond the holdings have no recorded cost, so their whole price is realised,
and the holding stops at zero; `unbought` says how much such units brought in, for a rehearsal,
where nothing is looted and such a sale is not a result.

The file outlives the code, so the schema only ever grows: new tables are created if
missing and new columns are added if missing (`_migrate`). Nothing is rewritten or dropped.
A table the desk no longer uses stays in an older file as it was: the alerts, events, play
sessions and items made of earlier versions are neither read nor removed.

Gold is recorded where it was paid and nowhere else. A trade typed in by hand may carry
the Gold it cost; an order carries the Gold paid to post it, and the trade its fill creates
carries none, so no Gold is ever counted twice. What you recorded teaches the desk fees
(`gold_fees`), and those win over the fee table fetched from poedb (`fees.py`): an order pays
for the thing it wants, so a buy teaches the item's fee and a sell its market currency's.

The stash is what you say you hold: typed in, pasted, or copied in game by the screen check's
stack check. It is separate from the positions the trades build, and recording a trade never
changes it, so it can value loot you never recorded buying.

A snapshot is a picture of the stash at one hour, valued then and never again (`wealth.py` takes
them), and only when you ask for one. Earlier versions also took one each hour by themselves and kept
the ledger's positions in it; those rows stay as they were and are read like the others.

Each stash line keeps when it was last set (`updated`), and a snapshot when it was taken (`t`):
`wealth.count_round` compares the two to say which lines were counted since the last snapshot.
Both stamps come from the ledger's clock, in whole seconds, so a line set in the same second as a
snapshot could not say which came first. The stamps settle it (`_line_stamp`, `add_snapshot`): a line
set after a snapshot is stamped at least a second later than it, and a snapshot at least as late as
every line it pictures.

Screen-check corrections ("when the recognition reads this text, it means that item") are facts
about your screen and the text recognition, kept once for all leagues like recipe checks. The page no
longer edits them; the ones you saved are still applied by the screen check.

Recipe checks are game facts, not market state, so they are kept once for all leagues. So are
the conversions you enter yourself (`fixed_conversions`): a recipe (N of A, and maybe more inputs,
make M of B) or a vendor price (a vendor sells B for N of A). No public source we may use carries
either, so the desk ships none and only knows the ones you type in.

Baskets (`baskets`) are named lists of items with counts, such as what one map run uses. They are
kept once for all leagues too: a basket is a fact about how you play, and is priced in whichever
league you look at.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
import threading
import time
from pathlib import Path
from typing import Callable

from vaalstreet.games import POE1, Game
from vaalstreet.paths import ledger_file

# Your own assumptions, kept in the ledger. No fee is assumed until you enter one; it is used only
# for an item neither your records nor the fee table know. Minutes per order is a rough guess at your clicking speed.
# `ninja_prices`: 1 lets the desk fetch prices from poe.ninja for card rewards the exchange does
# not trade (uniques, gems, base types); 0 turns that off. On unless you turn it off.
# An older file may also hold `auto_snapshots`, from when the desk took a snapshot each hour; it is no longer read.
SETTINGS = {"assumed_gold_fee": None, "minutes_per_order": 1.0, "ninja_prices": 1.0}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades(
    id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), units REAL NOT NULL CHECK(units > 0),
    price REAL NOT NULL CHECK(price >= 0), note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS trades_league ON trades(league, t, id);
CREATE TABLE IF NOT EXISTS watchlist(league TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY(league, item));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), market TEXT NOT NULL CHECK(market IN ('chaos','divine','exalted')),
    currency_units INTEGER NOT NULL CHECK(currency_units > 0), item_units INTEGER NOT NULL CHECK(item_units > 0),
    units REAL NOT NULL CHECK(units > 0), filled REAL NOT NULL DEFAULT 0, gold REAL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','part-filled','filled','cancelled','closed')),
    created INTEGER NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS orders_league ON orders(league, status, id);
CREATE TABLE IF NOT EXISTS recipe_checks(
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('confirmed','failed')),
    note TEXT NOT NULL DEFAULT '', t INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS recipe_checks_key ON recipe_checks(key, t, id);
CREATE TABLE IF NOT EXISTS stash(
    league TEXT NOT NULL, item TEXT NOT NULL, units REAL NOT NULL CHECK(units > 0), updated INTEGER NOT NULL,
    PRIMARY KEY(league, item));
CREATE TABLE IF NOT EXISTS fixed_conversions(
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('recipe','vendor')),
    inputs TEXT NOT NULL, output TEXT NOT NULL, gives REAL NOT NULL CHECK(gives > 0),
    note TEXT NOT NULL DEFAULT '', t INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS snapshots(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, t INTEGER NOT NULL, hour INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('auto','manual')), note TEXT NOT NULL DEFAULT '', bridge REAL,
    stash TEXT NOT NULL, positions TEXT NOT NULL, known TEXT NOT NULL DEFAULT '{}',
    stash_value REAL, positions_value REAL, stash_unpriced INTEGER NOT NULL DEFAULT 0,
    positions_unpriced INTEGER NOT NULL DEFAULT 0, realized REAL, loot REAL);
CREATE INDEX IF NOT EXISTS snapshots_league ON snapshots(league, t, id);
-- Only the hourly snapshots of earlier versions were 'auto'; the index stays so that old files and new agree.
CREATE UNIQUE INDEX IF NOT EXISTS snapshots_auto ON snapshots(league, hour) WHERE kind = 'auto';
CREATE TABLE IF NOT EXISTS baskets(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, items TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    t INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS screen_corrections(
    key TEXT PRIMARY KEY, text TEXT NOT NULL, item TEXT NOT NULL, t INTEGER NOT NULL);
"""
# Columns added to tables that existed before; `_migrate` adds any that an older file lacks.
_COLUMNS = {"trades": {"gold": "REAL", "order_id": "INTEGER"},
            # The order this one replaced when you cancelled it and posted again at another ratio.
            "orders": {"reposted_from": "INTEGER"},
            # How many of the snapshot's stash lines were carried over without being counted again since the
            # snapshot before it. NULL on snapshots of earlier versions, which did not know.
            "snapshots": {"not_recounted": "INTEGER"}}
ORDER_STATUSES = ("open", "part-filled", "filled", "cancelled", "closed")
# Whole-number ratios never sit exactly on a level, so an order counts as "at the plan" within this.
REPRICE_TOLERANCE = 0.04
# An order is on the wrong side of the market only when it is past that market's price by more than this.
WRONG_SIDE_TOLERANCE = 0.01
# Gold is not refunded on cancel (confirmed in game), so a re-price pays the full fee again. When that
# fee is known, an order is re-priced only when it is this far from the plan; nearer, it is kept.
REPRICE_WITH_GOLD = 0.08


def recipe_key(kind: str, item_ids: list[str]) -> str:
    """A stable name for a recipe or round trip: its kind and the item ids it passes through.

    "set:<input>><reward>" for a conversion, "loop:<a>><b>>..." for a round trip. The kind keeps
    a two-item round trip from colliding with a conversion between the same items.
    """
    return f"{kind}:" + ">".join(item_ids)


def fixed_key(kind: str, inputs: list[tuple[str, float]], output: str, gives: float) -> str:
    """The recipe key of a conversion you entered: "recipe:3*a+1*b>1*c" or "vendor:5*a>1*c".

    The counts are part of the key, so correcting a ratio starts the corrected recipe unchecked
    instead of letting it inherit a check of the wrong one.
    """
    left = "+".join(f"{float(n):g}*{item}" for item, n in inputs)
    return f"{kind}:{left}>{float(gives):g}*{output}"



class Ledger:
    def __init__(self, root: Path, *, path: Path | None = None, clock: Callable[[], float] | None = None,
                 game: Game = POE1) -> None:
        """The game's ledger in `root` (desk.sqlite for PoE 1), or in `path`. `clock` stamps new rows:
        a rehearsal's practice ledger runs on the rehearsal's hour, not the wall clock. `game` says
        which markets an order can be in and which currency every price is stored in: Chaos in PoE 1,
        Divines in PoE 2 (`games.py`)."""
        root.mkdir(parents=True, exist_ok=True)
        self.clock = clock or time.time
        self.game = game
        self.path = path or ledger_file(root, game.realm)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)
            self._migrate()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @property
    def _markets(self) -> tuple[str, ...]:
        return tuple(m.key for m in self.game.markets)

    def _migrate(self) -> None:
        for table, columns in _COLUMNS.items():
            have = {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _run(self, sql: str, args: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, args).lastrowid

    # ------------------------------------------------------------- settings
    def get(self, key: str, default=None):
        rows = self._all("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set(self, key: str, value) -> None:
        self._run("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (key, json.dumps(value)))

    # --------------------------------------------------------------- trades
    def add_trade(self, league: str, item: str, side: str, units: float, price: float,
                  note: str = "", t: int | None = None, gold: float | None = None,
                  order_id: int | None = None, market: str | None = None, bridge: float | None = None) -> int:
        """Record a trade; returns its id. `price` is per item, in the `market`'s currency.

        The ledger counts in Chaos, so a price in the Divine market is converted at `bridge`, the
        Divine price now, which the caller supplies so that this file stays free of market models.
        The two markets of an item are different prices: what is stored is what you paid or got,
        in Chaos at today's Divine price, never the Chaos market's price.
        In PoE 2 the ledger counts in Divines, and `bridge` is what one Exalted or one Chaos Orb, the
        market's currency, is worth in Divines now. With no `market`, the price is in the currency
        the ledger counts in.
        A sale is never refused for selling more than the ledger holds (see the module docstring).
        """
        units, price = float(units), _counted_each(self.game, price, market, bridge)
        gold = _gold(gold)
        if side not in ("buy", "sell") or not units > 0 or not price >= 0 or not item:
            raise ValueError("A trade needs an item, side buy/sell, positive units and a non-negative price.")
        return self._run(
            "INSERT INTO trades(t, league, item, side, units, price, note, gold, order_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (int(t or self.clock()), league, item, side, units, price, str(note)[:200], gold, order_id))

    def edit_trade(self, trade_id: int, **changes) -> None:
        """Correct a recorded trade: its item, side, units, price, Gold or note. Its time stays.

        A trade an order fill created keeps the order's item, side and units, so the order and its
        fills still agree, and its Gold stays with the order.
        """
        fields = ("item", "side", "units", "price", "gold", "note")
        unknown = set(changes) - set(fields)
        if unknown:
            raise ValueError(f"A trade has no field {', '.join(sorted(unknown))}.")
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM trades WHERE id = ?", (int(trade_id),)).fetchone()
            if row is None:
                raise ValueError(f"No trade {trade_id}.")
            new = dict(row) | changes
            new["units"], new["price"], new["gold"] = float(new["units"]), float(new["price"]), _gold(new["gold"])
            new["note"] = str(new["note"] or "")[:200]
            if new["side"] not in ("buy", "sell") or not new["units"] > 0 or new["price"] < 0 or not new["item"]:
                raise ValueError("A trade needs an item, side buy/sell, positive units and a non-negative price.")
            if row["order_id"] is not None:
                if any(new[k] != row[k] for k in ("item", "side", "units")):
                    raise ValueError("This trade came from an order fill: its item, side and units follow the order. "
                                     "Delete it and record the trade by hand instead.")
                new["gold"] = row["gold"]  # the order carries the Gold, never its fill (see the module docstring)
            self._db.execute("UPDATE trades SET item = ?, side = ?, units = ?, price = ?, gold = ?, note = ? WHERE id = ?",
                             (new["item"], new["side"], new["units"], new["price"], new["gold"], new["note"], int(trade_id)))

    def delete_trade(self, trade_id: int) -> None:
        self._run("DELETE FROM trades WHERE id = ?", (int(trade_id),))

    def trades(self, league: str) -> list[dict]:
        return self._all("SELECT * FROM trades WHERE league = ? ORDER BY t, id", (league,))

    def trade(self, trade_id: int) -> dict:
        rows = self._all("SELECT * FROM trades WHERE id = ?", (int(trade_id),))
        if not rows:
            raise ValueError(f"No trade {trade_id}.")
        return rows[0]

    def positions(self, league: str) -> dict[str, dict]:
        """item -> {units, cost, realized, unbought, last}, from the league's trades in the order they happened.

        `cost` is what the units still held were bought for, `realized` the profit of every sale against
        the average cost at its time, `unbought` the part of the sales' takings that came from units sold
        beyond the holdings (see the module docstring), and `last` the time of the item's newest trade.
        """
        out: dict[str, dict] = {}
        for tr in self.trades(league):
            p = out.setdefault(tr["item"], {"units": 0.0, "cost": 0.0, "realized": 0.0, "unbought": 0.0, "last": 0})
            if tr["side"] == "buy":
                p["units"] += tr["units"]
                p["cost"] += tr["units"] * tr["price"]
            else:
                taken = min(tr["units"], p["units"])
                cost = taken * p["cost"] / p["units"] if p["units"] else 0.0
                p["realized"] += tr["units"] * tr["price"] - cost
                p["unbought"] += (tr["units"] - taken) * tr["price"]
                p["units"] -= taken
                p["cost"] -= cost
            p["last"] = tr["t"]
        return out

    def settings(self) -> dict:
        return {key: self.get(key, default) for key, default in SETTINGS.items()}

    def costs(self, league: str, table: dict[str, float] | None = None):
        """Gold fees learned from your records, the fee `table` (item id -> Gold, from `fees.by_item`),
        your assumed fee and minutes per order, as `desk.Costs`.
        Read fresh on every call, so a newly recorded trade counts at once."""
        from vaalstreet.desk import Costs  # desk pulls in duckdb and numpy; the ledger stays light without it

        settings = self.settings()
        return Costs(self.gold_fees(league), settings["assumed_gold_fee"], settings["minutes_per_order"], table or {},
                     currencies={m.key: m.item for m in self.game.markets}, ref=self.game.ref.item)

    def gold_fees(self, league: str) -> dict[str, dict]:
        """thing wanted -> {gold_per_unit, trades}: the median Gold paid per unit over your own records.

        An order pays for what it wants (`desk.Costs`). A buy wants the item, so its Gold over its
        units is the item's fee. A sell order wants its market's currency, so its Gold over the Chaos
        or Divines it asks for is that currency's fee, filed under the Chaos Orb or the Divine Orb.
        A sale typed in by hand does not say which market it was in, so it teaches nothing.
        Both trades and orders count, each once (see the module docstring).
        """
        currency = {m.key: m.item for m in self.game.markets}
        samples: dict[str, list[float]] = {}
        for row in self._all("SELECT item, gold, units FROM trades WHERE league = ? AND gold IS NOT NULL AND side = 'buy'",
                             (league,)):
            samples.setdefault(row["item"], []).append(row["gold"] / row["units"])
        for row in self._all("SELECT item, side, market, currency_units, item_units, gold, units FROM orders "
                             "WHERE league = ? AND gold IS NOT NULL", (league,)):
            if row["side"] == "buy":
                samples.setdefault(row["item"], []).append(row["gold"] / row["units"])
            else:
                asked = row["units"] * row["currency_units"] / row["item_units"]
                samples.setdefault(currency[row["market"]], []).append(row["gold"] / asked)
        return {item: {"gold_per_unit": statistics.median(values), "trades": len(values)}
                for item, values in samples.items()}

    # --------------------------------------------------------------- orders
    def add_order(self, league: str, item: str, side: str, market: str, currency_units: int,
                  item_units: int, units: float, gold: float | None = None, t: int | None = None) -> int:
        """An order as posted: `item_units` items for `currency_units` Chaos or Divine, `units` items in all."""
        if side not in ("buy", "sell") or market not in self._markets:
            raise ValueError(f"An order needs side buy/sell and market {'/'.join(self._markets)}.")
        ratio = _ratio(currency_units, item_units, units)
        now = int(t or self.clock())
        return self._run(
            "INSERT INTO orders(league, item, side, market, currency_units, item_units, units, gold, created, updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (league, item, side, market, *ratio, _gold(gold), now, now))

    def repost_order(self, order_id: int, currency_units: int, item_units: int, units: float,
                     gold: float | None = None, t: int | None = None) -> int:
        """Record that you cancelled an order in game and posted it again; returns the new order's id.

        The new order takes the old one's league, item, side and market, and points back at it
        (`reposted_from`), so the desk can say how long the item has been listed and what all the
        re-posts cost in Gold. Cancelling the old order and writing the new one happen together: if
        the new order is refused, the old one stays exactly as it was.
        """
        ratio, gold = _ratio(currency_units, item_units, units), _gold(gold)
        now = int(t or self.clock())
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
            if row is None:
                raise ValueError("No such order.")
            if row["status"] not in ("open", "part-filled"):
                raise ValueError(f"That order is {row['status']}: only an order still on the exchange can be re-posted.")
            self._db.execute("UPDATE orders SET status = 'cancelled', updated = ? WHERE id = ?", (now, row["id"]))
            return self._db.execute(
                "INSERT INTO orders(league, item, side, market, currency_units, item_units, units, gold, created, updated,"
                " reposted_from) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["league"], row["item"], row["side"], row["market"], *ratio, gold, now, now, row["id"])).lastrowid

    def order_chain(self, order_id: int) -> list[dict]:
        """The orders this one re-posted, oldest first; empty for an order posted fresh.

        The walk stops at an order that was deleted, and at a link it has seen already: a file
        edited by hand could make the links go round, and that must not hang the Ledger page.
        """
        chain, seen = [], {int(order_id)}
        rows = self._all("SELECT reposted_from FROM orders WHERE id = ?", (int(order_id),))
        link = rows[0]["reposted_from"] if rows else None
        while link is not None and link not in seen:
            seen.add(link)
            rows = self._all("SELECT * FROM orders WHERE id = ?", (int(link),))
            if not rows:
                break
            chain.append(rows[0])
            link = rows[0]["reposted_from"]
        return chain[::-1]

    def orders(self, league: str, include_done: bool = False) -> list[dict]:
        done = "" if include_done else " AND status NOT IN ('cancelled','closed')"
        return self._all(f"SELECT * FROM orders WHERE league = ?{done} ORDER BY id", (league,))

    def order(self, order_id: int) -> dict:
        rows = self._all("SELECT * FROM orders WHERE id = ?", (int(order_id),))
        if not rows:
            raise ValueError("No such order.")
        return rows[0]

    def fill_order(self, order_id: int, units: float, bridge: float | None = None,
                   record_trade: bool = True, t: int | None = None) -> int | None:
        """Record that `units` more of an order filled; returns the trade it created, if any.

        The trade's price is Chaos per item. A Divine-market order is converted at `bridge`, the
        Divine price now, which the caller supplies so that this file stays free of market models.
        The trade is written first: if it is refused, the order is left as it was.
        """
        order, units, now = self.order(order_id), float(units), int(t or self.clock())
        if order["status"] not in ("open", "part-filled"):
            raise ValueError("Only an open order can fill.")
        left = order["units"] - order["filled"]
        if not units > 0 or units > left + 1e-9:
            raise ValueError(f"Fill between 0 and the {left:g} units still open.")
        trade_id = None
        if record_trade:
            trade_id = self.add_trade(order["league"], order["item"], order["side"], units,
                                      order["currency_units"] / order["item_units"], note=f"order {order['id']}",
                                      t=now, order_id=order["id"], market=order["market"], bridge=bridge)
        filled = order["filled"] + units
        status = "filled" if filled >= order["units"] - 1e-9 else "part-filled"
        self._run("UPDATE orders SET filled = ?, status = ?, updated = ? WHERE id = ?", (filled, status, now, order["id"]))
        return trade_id

    def set_order_status(self, order_id: int, status: str, t: int | None = None) -> None:
        """Cancel an order, or close one you have collected from the exchange.

        A window that has not heard the news yet (the hideout window, seconds behind the main page) may
        still show the buttons of an order that is finished or filled by now. What was recorded stays:
        a cancelled or collected order keeps its status, and a filled one is collected, not cancelled.
        """
        if status not in ("cancelled", "closed"):
            raise ValueError("An order can only be cancelled or closed by hand; fills go through fill_order.")
        was = self.order(order_id)["status"]
        if was in ("cancelled", "closed"):
            raise ValueError(f"That order is {'collected' if was == 'closed' else 'cancelled'} already.")
        if status == "cancelled" and was == "filled":
            raise ValueError("That order is filled: there is nothing left to cancel. Collect it in game.")
        self._run("UPDATE orders SET status = ?, updated = ? WHERE id = ?", (status, int(t or self.clock()), int(order_id)))

    def delete_order(self, order_id: int) -> None:
        self._run("DELETE FROM orders WHERE id = ?", (int(order_id),))

    def advise_orders(self, league: str, prices: dict[str, dict], plans: dict[str, dict],
                      bridge: float | dict[str, float], costs=None) -> list[dict]:
        """Each open, part-filled or filled order with advice: keep, re-price, cancel or collect.

        `prices` is item -> {"fair": combined fair value, "chaos": Chaos-market price, "divine":
        Divine-market price}, all in Chaos; a market price may be None when that market is quiet.
        `plans` is item -> side -> market -> [{"currency_units", "item_units", "price"}, ...]: where
        each flip plan would post today, the best plan first (one level alone may be given without
        the list). Both come from the desk, so this file stays free of model code. `bridge` is the
        Divine price, or market -> what one of its currency is worth in the currency the ledger
        counts in, for a game with more markets than two. A currency that has no price yet (None, or
        not a number) leaves its market's orders with no price: they are kept, and the reason says so.

        An item can have more than one plan on one side of one market: the Chaos → Divine plan and
        the Divine-market plan both sell for Divines, at different levels. An order belongs to the
        plan whose level is nearest to its price, and is judged against that one. Judged against the
        best plan only, the other plan's own order would be told to re-price or cancel the moment
        it was posted.

        The two markets of an item are different prices, so an order is judged against its own
        market's price, never the combined fair value when the market's own price is known.
        Filled orders say "collect" until you close them.

        `prices` may also carry "two_prices": market -> a sentence, for a market in which sellers get
        one price and buyers pay a far higher one (PoE 2; `Desk.says_two_prices`). The market's price
        and the plan's level are hourly averages, which mix the two, so neither is a price to move an
        order to: an order at what buyers pay would be told to halve its price. Such an order is kept,
        and its reason says the two prices.

        Gold is not refunded on cancel (confirmed in game): re-pricing means cancelling and posting
        again, which pays the Gold fee on every unit still open once more. So an order more than
        `REPRICE_TOLERANCE` from the plan is re-priced only when the fee is unknown or free, or when
        it is more than `REPRICE_WITH_GOLD` off; in between it is kept, and the reason says what a
        re-post would cost. An order on the wrong side of its market is cancelled whatever the Gold:
        every fill would lose money, and the Gold it cost is gone either way.
        """
        costs = costs or self.costs(league)
        rates = bridge if isinstance(bridge, dict) else {m.key: bridge for m in self.game.others}
        out = []
        for order in self.orders(league):
            # A currency has no price until it has traded against the one the game counts in: the Divine
            # in the first hour or so of a PoE 1 league, the Exalted in a PoE 2 league's. The desk gives
            # None for it, and an order in that market then has no price to be judged by.
            rate = 1.0 if order["market"] == self.game.ref.key else rates.get(order["market"])
            priced = rate is not None and math.isfinite(rate)
            price = order["currency_units"] / order["item_units"] * rate if priced else None
            row = dict(order, price=price, advice="keep", reason="", suggest=None)
            out.append(row)
            if order["status"] == "filled":
                row["advice"], row["reason"] = "collect", "It has filled: take what you bought or earned from the exchange, then close it."
                continue
            if not priced:
                row["reason"] = (f"The desk has no price for the {self.game.market(order['market']).name} yet, "
                                 "so it cannot judge this order.")
                continue
            market_name = self.game.market(order["market"]).word
            known = prices.get(order["item"]) or {}
            market = known.get(order["market"]) or known.get("fair")
            levels = ((plans.get(order["item"]) or {}).get(order["side"]) or {}).get(order["market"]) or []
            levels = [lv for lv in ([levels] if isinstance(levels, dict) else levels) if lv and lv.get("price")]
            # The plan this order belongs to: the one posting nearest to it (the first of equals, so the best).
            level = min(levels, key=lambda lv: abs(math.log(price / lv["price"])), default=None)
            near_plan = bool(level and abs(math.log(price / level["price"])) <= REPRICE_TOLERANCE)
            if not market:
                row["reason"] = "The desk has no recent price for this item, so it cannot judge this order."
                continue
            two_prices = (known.get("two_prices") or {}).get(order["market"])
            if two_prices:
                row["reason"] = (f"{two_prices} The desk's own level mixes the two, so it does not judge this "
                                 "order: compare your price with the ratio the game shows.")
                continue
            buying = order["side"] == "buy"
            past = price / market - 1 if buying else 1 - price / market
            open_units = max(float(order["units"]) - float(order["filled"] or 0), 0.0)
            # A re-post is a new order: it pays again for what it wants (the item, or the currency of a sale).
            # It would go up at the plan's level, so a sale asks for that level's currency, not the old order's.
            asks = level if level and level.get("currency_units") and level.get("item_units") else order
            repost = costs.posted(order["item"], order["side"], order["market"], open_units,
                                  asks["currency_units"] / asks["item_units"])
            if past > WRONG_SIDE_TOLERANCE and not near_plan:
                row["advice"] = "cancel"
                row["reason"] = (f"You are {'paying' if buying else 'asking'} {abs(past):.0%} "
                                 f"{'more' if buying else 'less'} than the {market_name} market's price now. "
                                 "The Gold it cost to post is not refunded, but every fill would lose money.")
                continue
            if level and not near_plan:
                off = abs(price / level["price"] - 1)
                row["repost_gold"] = repost
                if repost and off <= REPRICE_WITH_GOLD:
                    row["reason"] = (f"Re-pricing costs about {repost:,.0f} Gold again (Gold is not refunded on "
                                     f"cancel); the order is only {off:.0%} off the plan, so keep it.")
                    continue
                row["advice"], row["suggest"] = "re-price", level
                cost = ("Gold unknown for a re-post" if repost is None
                        else "a re-post costs no Gold" if repost == 0
                        else f"worth the {repost:,.0f} Gold a re-post costs again")
                row["reason"] = (f"The plan would now post {level['item_units']} for {level['currency_units']} "
                                 f"{market_name}, {off:.0%} "
                                 f"{'below' if price > level['price'] else 'above'} your price ({cost}).")
            elif level:
                row["reason"] = "Your price is where the plan would post it."
            else:
                row["reason"] = "No flip plan for this order today; it is on the right side of the market."
        return out

    # -------------------------------------------------------- recipe checks
    def check_recipe(self, key: str, status: str, note: str = "", t: int | None = None) -> int:
        """Record that a recipe worked (or did not) when you tried it in game. Kept for every league."""
        if status not in ("confirmed", "failed") or not key:
            raise ValueError("A recipe check needs a recipe and confirmed or failed.")
        return self._run("INSERT INTO recipe_checks(key, status, note, t) VALUES (?,?,?,?)",
                         (str(key)[:300], status, str(note)[:200], int(t or self.clock())))

    def delete_recipe_check(self, check_id: int) -> None:
        self._run("DELETE FROM recipe_checks WHERE id = ?", (int(check_id),))

    def clear_recipe_check(self, key: str) -> None:
        """Forget every check of a recipe, so it reads as not tried: for a mark set by mistake. Deleting
        only the latest check would bring back an older one."""
        self._run("DELETE FROM recipe_checks WHERE key = ?", (str(key),))

    def recipe_checks(self) -> dict[str, dict]:
        """key -> the latest check of that recipe. Older checks stay in the file as history."""
        out: dict[str, dict] = {}
        for row in self._all("SELECT * FROM recipe_checks ORDER BY t, id"):
            out[row["key"]] = row
        return out

    # ------------------------------------------------- screen-check corrections
    def set_screen_correction(self, key: str, text: str, item: str, t: int | None = None) -> None:
        """When the screen check's recognition reads `text` (normalised to `key`), it means `item` (a name).

        The caller normalises the key, as the screen check does (`screen.correction_key`). One item per
        key: saving a key again replaces its item. Kept for every league.
        """
        if not key or not item:
            raise ValueError("A correction needs the text read and the item it means.")
        self._run("INSERT INTO screen_corrections VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                  "text = excluded.text, item = excluded.item, t = excluded.t",
                  (str(key)[:200], str(text)[:200], str(item)[:200], int(t or self.clock())))

    def screen_corrections(self) -> list[dict]:
        """Your corrections, newest first: key, the text as read, the item it means, when saved."""
        return self._all("SELECT * FROM screen_corrections ORDER BY t DESC, key")

    # ---------------------------------------------------------------- stash
    def stash(self, league: str) -> dict[str, float]:
        """item -> units you entered as held in this league."""
        rows = self._all("SELECT item, units FROM stash WHERE league = ? ORDER BY item", (league,))
        return {r["item"]: r["units"] for r in rows}

    def stash_counted(self, league: str) -> dict[str, int]:
        """item -> when its stash line was last set. Setting a line to the units it already holds counts too:
        you looked and it was still right. A list is only as fresh as its oldest line, and loot since then
        is not in it, so the desk shows this next to every line."""
        return {r["item"]: r["updated"] for r in self._all("SELECT item, updated FROM stash WHERE league = ?", (league,))}

    def set_stash(self, league: str, item: str, units: float, t: int | None = None) -> None:
        """Set how many of an item you hold; zero removes the line."""
        units = float(units)
        if not math.isfinite(units) or units < 0:
            raise ValueError("Units must be zero or more.")
        if units == 0:
            self._run("DELETE FROM stash WHERE league = ? AND item = ?", (league, item))
            return
        self._run("INSERT INTO stash VALUES (?, ?, ?, ?) ON CONFLICT(league, item) DO UPDATE SET "
                  "units = excluded.units, updated = excluded.updated", (league, item, units, self._line_stamp(league, t)))

    def _line_stamp(self, league: str, t: int | None = None) -> int:
        """When a line set now was set: the clock, but at least a second after the league's last snapshot,
        so the line reads as counted after it (see the module docstring). A time given is kept as it is.
        Read before taking the lock: a rehearsal's clock takes a lock of its own."""
        if t:
            return int(t)
        last = self.last_snapshot_time(league)
        return max(int(self.clock()), last["t"] + 1 if last else 0)

    def recount_stash(self, league: str, items: list[str], since: int, *, remove: bool = False,
                      t: int | None = None) -> list[str]:
        """Answer for lines not counted since `since` (the last snapshot's time): still right, or gone.

        Still right stamps the line as counted now and keeps its units; gone removes it. Only lines still
        not counted are touched, in the same step as the check, so a count the stack check writes a moment
        before is never undone. Returns the items acted on. The test `updated <= since` is the one
        `wealth.recounted` makes, written in SQL so that it holds under the lock.
        """
        items = sorted({str(i) for i in items})
        if not items:
            return []
        now = self._line_stamp(league, t)
        marks = ",".join("?" * len(items))
        with self._lock, self._db:
            hit = [r["item"] for r in self._db.execute(
                f"SELECT item FROM stash WHERE league = ? AND updated <= ? AND item IN ({marks})",
                (league, int(since), *items))]
            if hit:
                hit_marks = ",".join("?" * len(hit))
                if remove:
                    self._db.execute(f"DELETE FROM stash WHERE league = ? AND item IN ({hit_marks})", (league, *hit))
                else:
                    self._db.execute(f"UPDATE stash SET updated = ? WHERE league = ? AND item IN ({hit_marks})",
                                     (now, league, *hit))
        return hit

    def clear_stash(self, league: str) -> None:
        self._run("DELETE FROM stash WHERE league = ?", (league,))

    def set_stash_many(self, league: str, holdings: dict[str, float], replace: bool = False,
                       t: int | None = None) -> None:
        """Set many stash lines in one step, for a pasted list: all of them are written, or none.

        Zero units removes a line, as in `set_stash`. With `replace`, the lines the list does not
        name are removed too, so the stash becomes exactly the list.
        """
        clean = {str(item): float(units) for item, units in holdings.items()}
        if any(not math.isfinite(units) or units < 0 for units in clean.values()):
            raise ValueError("Units must be zero or more.")
        now = self._line_stamp(league, t)  # read before taking the lock: a rehearsal's clock takes a lock of its own
        with self._lock, self._db:
            if replace:
                self._db.execute("DELETE FROM stash WHERE league = ?", (league,))
            for item, units in clean.items():
                if units == 0:
                    self._db.execute("DELETE FROM stash WHERE league = ? AND item = ?", (league, item))
                else:
                    self._db.execute("INSERT INTO stash VALUES (?, ?, ?, ?) ON CONFLICT(league, item) DO UPDATE SET "
                                     "units = excluded.units, updated = excluded.updated", (league, item, units, now))

    # ------------------------------------------------------------ snapshots
    def add_snapshot(self, league: str, hour: int, *, stash: dict, known: dict, bridge: float | None,
                     stash_value: float | None, stash_unpriced: int = 0, not_recounted: int | None = None,
                     note: str = "", t: int | None = None) -> int:
        """Store a snapshot of the stash valued at data hour `hour`; returns its id.

        `stash` is {item: [units, price]}, `known` is {item: price} for items held or traded earlier but
        not held now. The ledger's positions are no longer pictured: the column, which may not be empty,
        holds an empty list, and the profit figures of earlier versions stay empty. Without a time given,
        the snapshot is stamped no earlier than the newest line it pictures (see the module docstring).
        """
        if t is None:
            newest = self._all("SELECT max(updated) AS u FROM stash WHERE league = ?", (league,))[0]["u"]
            t = max(int(self.clock()), int(newest or 0))
        return self._run(
            "INSERT INTO snapshots(league, t, hour, kind, note, bridge, stash, positions, known, stash_value,"
            " stash_unpriced, not_recounted) VALUES (?,?,?,'manual',?,?,?,'{}',?,?,?,?)",
            (league, int(t), int(hour), str(note)[:200], bridge, json.dumps(stash), json.dumps(known), stash_value,
             int(stash_unpriced), None if not_recounted is None else int(not_recounted)))

    def snapshots(self, league: str) -> list[dict]:
        """The league's snapshots, oldest first, without the per-item lists (for a chart)."""
        return self._all(
            "SELECT id, league, t, hour, kind, note, bridge, stash_value, stash_unpriced, not_recounted"
            " FROM snapshots WHERE league = ? ORDER BY t, id", (league,))

    def snapshot(self, snapshot_id: int) -> dict:
        """One snapshot with its per-item lists read back."""
        rows = self._all("SELECT * FROM snapshots WHERE id = ?", (int(snapshot_id),))
        if not rows:
            raise LookupError(f"No snapshot {snapshot_id}.")
        row = rows[0]
        for key in ("stash", "positions", "known"):
            row[key] = json.loads(row[key])
        return row

    def last_snapshot_time(self, league: str) -> dict | None:
        """{id, t} of the league's newest snapshot by when it was stored, or None. Light: no lists are read."""
        rows = self._all("SELECT id, t FROM snapshots WHERE league = ? ORDER BY t DESC, id DESC LIMIT 1", (league,))
        return rows[0] if rows else None

    def last_snapshot(self, league: str) -> dict | None:
        """The league's newest snapshot by when it was stored, with its lists, or None."""
        last = self.last_snapshot_time(league)
        return self.snapshot(last["id"]) if last else None

    def delete_snapshot(self, snapshot_id: int) -> None:
        self._run("DELETE FROM snapshots WHERE id = ?", (int(snapshot_id),))

    # ---------------------------------------------------- your conversions
    def add_fixed(self, kind: str, inputs: list, output: str, gives: float = 1, note: str = "",
                  t: int | None = None) -> int:
        """Store a recipe ("recipe") or a vendor price ("vendor") you entered. Kept for every league.

        `inputs` is [[item id, units], ...]; a vendor price has exactly one input, the currency it asks for.
        """
        if kind not in ("recipe", "vendor"):
            raise ValueError("A conversion is a recipe or a vendor price.")
        clean = []
        for item, units in inputs or []:
            units = float(units)
            if not item or not (math.isfinite(units) and units > 0):
                raise ValueError("Every input needs an item and a positive count.")
            clean.append([str(item), units])
        gives = float(gives)
        if not clean or not output or not (math.isfinite(gives) and gives > 0):
            raise ValueError("A conversion needs at least one input, an output and a positive count.")
        if kind == "vendor" and len(clean) != 1:
            raise ValueError("A vendor price takes one currency.")
        if any(item == output for item, _ in clean):
            raise ValueError("The output cannot also be an input.")
        return self._run("INSERT INTO fixed_conversions(kind, inputs, output, gives, note, t) VALUES (?,?,?,?,?,?)",
                         (kind, json.dumps(clean), str(output), gives, str(note)[:200], int(t or self.clock())))

    def delete_fixed(self, fixed_id: int) -> None:
        self._run("DELETE FROM fixed_conversions WHERE id = ?", (int(fixed_id),))

    def fixed_conversions(self) -> list[dict]:
        """Your recipes and vendor prices, oldest first, each with its recipe key."""
        out = []
        for row in self._all("SELECT * FROM fixed_conversions ORDER BY id"):
            row["inputs"] = [(item, units) for item, units in json.loads(row["inputs"])]
            row["key"] = fixed_key(row["kind"], row["inputs"], row["output"], row["gives"])
            out.append(row)
        return out

    # -------------------------------------------------------------- baskets
    def add_basket(self, name: str, items: list, note: str = "", t: int | None = None) -> int:
        """Store a named list of items with counts, [[item id, units], ...]. Kept for every league.

        Two lines for one item are one line with their counts added, as a pasted stash adds them.
        """
        name = str(name or "").strip()
        if not name:
            raise ValueError("A basket needs a name.")
        clean: dict[str, float] = {}
        for item, units in items or []:
            units = float(units)
            if not item or not (math.isfinite(units) and units > 0):
                raise ValueError("Every line of a basket needs an item and a positive count.")
            clean[str(item)] = clean.get(str(item), 0.0) + units
        if not clean:
            raise ValueError("A basket needs at least one item.")
        return self._run("INSERT INTO baskets(name, items, note, t) VALUES (?,?,?,?)",
                         (name[:80], json.dumps([[k, v] for k, v in clean.items()]), str(note)[:200],
                          int(t or self.clock())))

    def delete_basket(self, basket_id: int) -> None:
        self._run("DELETE FROM baskets WHERE id = ?", (int(basket_id),))

    def baskets(self) -> list[dict]:
        """Your baskets, oldest first, with items as [(item id, units), ...]."""
        out = []
        for row in self._all("SELECT * FROM baskets ORDER BY id"):
            row["items"] = [(item, units) for item, units in json.loads(row["items"])]
            out.append(row)
        return out

    # ------------------------------------------------------------ watchlist
    def watchlist(self, league: str) -> list[str]:
        return [r["item"] for r in self._all("SELECT item FROM watchlist WHERE league = ? ORDER BY item", (league,))]

    def watch(self, league: str, item: str, on: bool) -> None:
        if on:
            self._run("INSERT OR IGNORE INTO watchlist VALUES (?, ?)", (league, item))
        else:
            self._run("DELETE FROM watchlist WHERE league = ? AND item = ?", (league, item))


def _gold(value) -> float | None:
    """Gold as recorded: None when not given (unknown, never zero), else a non-negative number."""
    if value in (None, ""):
        return None
    value = float(value)
    if not value >= 0:
        raise ValueError("Gold cannot be negative.")
    return value


def _counted_each(game: Game, price, market: str | None, rate: float | None) -> float:
    """A price per item in one market's currency, in the currency the ledger counts in: Chaos per
    item in PoE 1, where a Divine-market price is turned at the Divine's price in Chaos."""
    price = float(price)
    ref = game.ref
    if market is None or market == ref.key:
        return price
    if market not in {m.key for m in game.markets}:
        raise ValueError(f"The market is {' or '.join(m.key for m in game.markets)}.")
    if not (rate and math.isfinite(rate) and rate > 0):
        word = game.market(market).word
        raise ValueError(f"{'An' if word[0] in 'AEIOU' else 'A'} {word}-market price needs the {word} price "
                         f"to be counted in {ref.plural}.")
    return price * float(rate)


def _ratio(currency_units, item_units, units) -> tuple[int, int, float]:
    """An order's ratio and size as the exchange takes them, or a ValueError that says what is wrong."""
    try:
        cu, iu, n = float(currency_units), float(item_units), float(units)
    except (TypeError, ValueError):
        raise ValueError("An order needs a ratio and a number of items.") from None
    if not (math.isfinite(cu) and math.isfinite(iu)) or int(cu) != cu or int(iu) != iu:
        raise ValueError("The exchange only takes whole-number ratios.")
    if not cu > 0 or not iu > 0 or not (n > 0 and math.isfinite(n)):
        raise ValueError("An order needs a positive ratio and positive units.")
    return int(cu), int(iu), n
