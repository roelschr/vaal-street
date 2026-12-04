"""Proposed fills: how much of an order still on the exchange has probably filled.

The desk cannot see your fills. It can count the units of the order's market that traded at or
beyond the order's price since you posted it (`traded_through`): an hour counts when its average
price was at or beyond your price, at or below it for a buy and at or above it for a sell, which
is how a flip plan counts the volume that went through a level. Hours the order stood only part
of count in proportion. An order in a market other than the reference one (the Divine market in
PoE 1) is compared at that hour's rate of its currency, since an item's markets are different prices.

The order has likely taken the share of that flow you set on the Flips page, in whole lots and
never more than its size (`likely_filled`). The Ledger proposes that, less what you already
recorded, and records nothing until you confirm it. It counts only hours published up to the
desk's last one, so a proposal at hour t never uses volume from a later hour.
"""

from __future__ import annotations

import math

import numpy as np

from vaalstreet.games import POE1, Game
from vaalstreet.panel import HOUR, Panel


def traded_through(order: dict, panel: Panel, start: int, end: int, i: int | None = None,
                   game: Game = POE1) -> float:
    """Units of the order's market that traded at or beyond its price between `start` and `end`.

    An hour counts when its average price was at or beyond the order's price (at or below it for a
    buy, at or above it for a sell), in proportion to the part of the hour inside the window. A
    Divine-market price is compared at that hour's Divine price. Only hours that begin before `end`
    can count, so nothing at or after `end` is used. `i` is the item's column, when the caller has it.
    """
    if i is None:
        try:
            i = panel.index(order["item"])
        except KeyError:
            return 0.0
    hours = panel.hours.astype(np.int64)
    overlap = np.clip(np.minimum(hours + HOUR, end) - np.maximum(hours, start), 0, None) / HOUR
    rows = np.flatnonzero(overlap > 0)
    leg = game.market(order["market"]).leg
    price = panel[f"{leg}_price"][rows, i]
    volume = np.nan_to_num(panel[f"{leg}_volume"][rows, i])
    level = order["currency_units"] / order["item_units"]
    if leg != "r":
        level = level * panel.rates[leg][rows]
    with np.errstate(invalid="ignore"):
        through = price <= level if order["side"] == "buy" else price >= level
    return float(np.sum(volume * overlap[rows] * np.nan_to_num(through)))


def likely_filled(order: dict, panel: Panel, share: float, as_of: int, game: Game = POE1) -> dict:
    """How much of an open order has probably filled by `as_of`, which the player has not recorded yet.

    The desk cannot see fills. The order has likely taken `share` of the units that traded through its
    price since it was posted (`traded_through`, up to `as_of`), never more than its size, and in whole
    lots: an order fills
    in multiples of its ratio. `more` is that, less what is already recorded, and never below zero.
    `as_of` is a unix time: give the end of the desk's last published hour, so nothing later is used.
    """
    start = int(order["created"])
    through = traded_through(order, panel, start, as_of, game=game) if start < as_of else 0.0
    lot = float(order["item_units"])
    likely = min(max(share, 0.0) * through, float(order["units"]))
    likely = math.floor(likely / lot + 1e-9) * lot  # whole lots only, rounded down
    return {"through": through, "likely": likely, "more": max(0.0, likely - float(order["filled"] or 0))}
