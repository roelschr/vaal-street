"""Ratios and stash valuation: the ratio to type for a price, and answers about what you hold.

The ratio helper
----------------
The exchange takes only whole numbers, so a price the player has in mind has to be turned into the
ratio to type (`ratio_helper`): 9.5 Chaos each is "19 Chaos for 2". It rounds the way flip plans
post their orders, so a price from a plan comes back as that plan's order. `parse_ratio` reads a
ratio typed or recognised with the items first ("64:1"), for the screen check.

Stash
-----
Each holding is valued at the item's fair value with its range, and at each market's own value,
so the player sees which market pays more for it. Its size is compared with that market's
hourly volume: a holding worth many hours of a thin market cannot be sold at that price without
moving it.

A pasted list
-------------
Typing a stash in line by line is slow, so the list can also be pasted or read from a file
(`read_holdings`): one item per line, the count and the name in either order, or rows copied
from a spreadsheet. Reading is kept apart from writing. The caller first shows what every line
was read as, what it would replace and which lines could not be read, and writes only when the
player says so: a wrong guess about a line must be seen before it changes the list.
"""

from __future__ import annotations

import csv
import difflib
import math
import re

from vaalstreet import pricing
from vaalstreet.desk import LOT_WINDOW, PATIENCE, RATIO_TOLERANCE, Desk, _num
# A market is trusted only if it printed in at least this share of the last day's hours and
# within the last few hours; the same bar decides whether the market table quotes it.
MIN_ACTIVE = 0.25
MAX_AGE = 6
# A holding bigger than this many hours of its market's volume moves the price.
THIN_HOURS = 3.0
# The stash's sell plan starts between selling fast and holding out: of the flip plans' patience
# levels, the one nearest the middle of their range.
DEFAULT_REACH = 0.35
# A holding of a few items cannot always state its level in whole numbers. Its sell order may then
# ask up to this much less than the level, and the line says so; a bigger gift than that is no plan.
# It may never ask more than the level beyond the usual rounding: that order would not fill at the
# pace the plan states.
MAX_UNDER = 0.10


def resolve(desk: Desk, item: str) -> str:
    """The item id for an id or a (case-insensitive) name; a LookupError lists close names."""
    item = item.strip()
    ref = desk.game.ref
    # The reference currency has no price of its own in the archive, so it is not in the panel.
    if item == ref.item or item.casefold() == ref.name.casefold():
        return ref.item
    try:
        return desk.panel.items[desk.panel.index(item)]
    except KeyError:
        pass
    close = difflib.get_close_matches(item.casefold(), [n.casefold() for n in desk.panel.names], n=5, cutoff=0.5)
    names = {n.casefold(): n for n in desk.panel.names}
    hint = f" Did you mean: {', '.join(names[c] for c in close)}?" if close else ""
    raise LookupError(f"No item called {item!r} traded in {desk.league}.{hint}")


_RATIO = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(?:items?)?\s*(?:[:=/]|for|per)\s*(\d+(?:\.\d+)?)\s*(chaos|divines?|exalted|exalts?|ex|c|d)?\s*$", re.I)


def parse_ratio(text: str, market: str | None = None) -> tuple[float, float]:
    """(item units, currency units) from text with the item side first.

    Accepts "64:1", "64 = 1 divine", "64 items for 1 divine", "1 item = 140 chaos" and "1 = 30 exalted".
    A currency word that contradicts `market` is an error, so a reversed ratio is caught.
    """
    m = _RATIO.match(text or "")
    if not m:
        raise ValueError(f"Cannot read the ratio {text!r}. Give the items first, e.g. \"64:1\" or \"64 items = 1 divine\".")
    items, currency, word = float(m.group(1)), float(m.group(2)), (m.group(3) or "").lower()
    if items <= 0 or currency <= 0:
        raise ValueError("Both sides of the ratio must be more than zero.")
    named = "divine" if word.startswith("d") else "exalted" if word.startswith("e") else "chaos" if word else None
    if named and market and named != market:
        raise ValueError(f"The ratio names {named.title()} but the market is {market.title()}.")
    return items, currency


def ratio_helper(price: float, currency: str | None = None, max_items: float | None = None,
                 max_currency: float | None = None, currencies: tuple[str, ...] = ("chaos", "divine")) -> dict:
    """The whole-number ratio to type for a price per item, for the Ledger's ratio helper and `vaalstreet ratio`.

    The exchange takes whole numbers on both sides, so 9.5 Chaos each has to be typed as "19 Chaos
    for 2". The rounding is the one flip plans post with (`pricing.ratio_choices`); `price` is in the
    chosen currency, so a Divine price gives a ratio in Divines and needs no Divine price. `max_items`
    (the items you hold) and `max_currency` (what you can pay) cap the ratio, and each choice's
    `max_lots` says how many times it fits them (None without caps). A ValueError is a question that makes no sense; caps too small
    for any ratio are a fair question, answered with no ratio and a `note`. `currencies` are the
    game's markets, the first being the one assumed when none is given.
    """
    def positive(value, what: str) -> float | None:
        if value is None or value == "":
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{what} must be a number, not {value!r}.") from None
        if not (math.isfinite(number) and number > 0):
            raise ValueError(f"{what} must be a number more than zero.")
        return number

    price = positive(price, "The price")
    if price is None:
        raise ValueError("Give a price per item.")
    currency = str(currency or currencies[0]).lower()
    if currency not in currencies:
        raise ValueError(f"The currency must be {' or '.join(currencies)}.")
    max_items, max_currency = positive(max_items, "Items you hold"), positive(max_currency, "What you can pay")
    caps = {"max_items": max_items or math.inf, "max_currency": max_currency or math.inf}
    choices = pricing.ratio_choices(price, **caps)
    capped = bool(max_items or max_currency)
    for c in [choices["ratio"], *choices["alternatives"]]:
        if c is not None:
            lots = min(caps["max_items"] / c["item_units"], caps["max_currency"] / c["currency_units"])
            c.update(currency=currency.title(), price=_num(c["price"], 6), error=_num(c["error"], 6),
                     max_lots=int(lots) if capped else None)
    ratio = choices["ratio"]
    return {"price": price, "currency": currency, "max_items": max_items, "max_currency": max_currency, **choices,
            "max_lots": ratio["max_lots"] if ratio else None,
            "note": None if ratio else "No ratio fits: even the smallest one needs more than you hold or can pay."}


# A count as a player or a spreadsheet writes it: 45, 2.5, or 2,448 with a mark between the thousands.
_COUNT = r"\d{1,3}(?:[,.'\u00a0\u202f]\d{3})+|\d+(?:\.\d+)?"
_NAME = r"[^,;\t]+?"  # a name never holds a comma, so a row of a CSV file is never taken for one name
_COUNT_FIRST = re.compile(rf"^({_COUNT})\s*(?:[x×*]\s*|\s)({_NAME})$", re.I)
_COUNT_LAST = re.compile(rf"^({_NAME})\s*(?:[:=]|\s[x×*]|\s)\s*({_COUNT})$", re.I)
_ONLY_COUNT = re.compile(rf"^(?:{_COUNT})$")


def _count(text: str) -> float:
    """"2,448" and "2.448" are 2448: a mark followed by exactly three digits splits thousands. "2.5" is 2.5."""
    if re.fullmatch(r"\d+(?:\.\d+)?", text) and not re.fullmatch(r"\d{1,3}\.\d{3}", text):
        return float(text)
    return float(re.sub(r"\D", "", text))


def parse_holdings(text: str) -> tuple[list[dict], list[dict]]:
    """A pasted list as (lines read, lines not read), without looking any name up.

    One item per line, the count and the name in either order: "45 Screaming Essence of Greed",
    "Divine Orb 12", "Divine Orb: 12", "Divine Orb x12", "2,448 Portal Scroll". A row copied from a
    spreadsheet or a CSV file works too: its cells are split at tabs, semicolons or commas, the
    first cell that is text is the name and the first that is a number is the count. Empty lines
    and lines that start with # are skipped. A read line is {"line", "text", "name", "units"}; a
    line not read is {"line", "text", "why"}.
    """
    read, unread = [], []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name = units = None
        cells = next((cells for sep in ("\t", ";", ",") if sep in line
                      for cells in [[c.strip() for c in next(csv.reader([line], delimiter=sep))]]
                      if sep != "," or not (_COUNT_FIRST.match(line) or _COUNT_LAST.match(line))), None)
        if cells is not None:
            names = [c for c in cells if c and not _ONLY_COUNT.match(c)]
            counts = [c for c in cells if _ONLY_COUNT.match(c)]
            if names and counts:
                name, units = names[0], _count(counts[0])
        elif match := _COUNT_FIRST.match(line):
            name, units = match[2].strip(), _count(match[1])
        elif match := _COUNT_LAST.match(line):
            name, units = match[1].strip(), _count(match[2])
        if name is None:
            unread.append({"line": number, "text": line[:120], "why": "No count and item name found on this line."})
        else:
            read.append({"line": number, "text": line[:120], "name": name, "units": units})
    return read, unread


def read_holdings(desk: Desk, text: str) -> tuple[dict[str, dict], list[dict]]:
    """A pasted list as holdings: item id -> {"units", "lines"}, and the lines that could not be read.

    Names are looked up as everywhere else on the desk (`resolve`), so a line whose item does not
    trade in the league is not read, and says which names are close. Two lines for one item are
    two stacks of it: their counts add, and `lines` names both.
    """
    read, unread = parse_holdings(text)
    holdings: dict[str, dict] = {}
    for row in read:
        try:
            item = resolve(desk, row["name"])
        except LookupError as err:
            unread.append({"line": row["line"], "text": row["text"], "why": str(err)})
            continue
        entry = holdings.setdefault(item, {"units": 0.0, "lines": []})
        entry["units"] += row["units"]
        entry["lines"].append(row["line"])
    return holdings, sorted(unread, key=lambda row: row["line"])


def stash_value(desk: Desk, holdings: dict[str, float]) -> dict:
    """Value each holding at fair value with a range, per market, and against that market's volume."""
    game = desk.game
    ref = game.ref.item
    rows, unpriced = [], 0
    total = {"value": 0.0, "low": 0.0, "high": 0.0, "best": 0.0}
    for item_id, units in holdings.items():
        units = float(units)
        row = {"id": item_id, "name": desk._name(item_id), "units": _num(units)}
        fr = desk.fair_range(item_id)
        if not fr:
            unpriced += 1
            rows.append(row | {"value": None, "note": f"No price in {desk.league}."})
            continue
        lo, fair, hi = fr
        row.update(fair=_num(fair), value=_num(units * fair), low=_num(units * lo), high=_num(units * hi))
        total["value"] += units * fair
        total["low"] += units * lo
        total["high"] += units * hi
        markets = {}
        if item_id not in (ref,):
            i = desk.panel.index(item_id)
            for name, leg in ((m.key, desk.legs[m.leg]) for m in game.markets):
                if item_id == game.market(name).item:  # a currency has no market against itself
                    continue
                price = float(leg.fair[-1, i])
                if not (math.isfinite(price) and leg.active[i] >= MIN_ACTIVE and leg.age[i] < MAX_AGE):
                    continue
                flow = float(leg.flow[i])
                markets[name] = {"price": _num(price), "value": _num(units * price),
                                 "volume_per_hour": _num(flow), "hours": _num(units / flow, 3) if flow > 0 else None}
        row.update({m.key: markets.get(m.key) for m in game.markets})
        if markets:
            best = max(markets, key=lambda k: markets[k]["price"])
            row["best"] = best
            # Against the next best market: with two markets, the other one.
            other = max((k for k in markets if k != best), key=lambda k: markets[k]["price"], default=None)
            if other:
                row["best_by"] = _num(markets[best]["price"] / markets[other]["price"] - 1, 4)
            row["hours"] = markets[best]["hours"]
            row["thin"] = bool(row["hours"] is None or row["hours"] > THIN_HOURS)
            total["best"] += units * markets[best]["price"]
        else:
            total["best"] += units * fair
        rows.append(row)
    rows.sort(key=lambda r: -(r.get("value") or 0))
    return {
        "league": desk.league, "game": game.realm, "bridge": _num(desk.store_price), "rates": desk.rates,
        "rows": rows, "unpriced": unpriced,
        # Summing every line's low (and every high) treats all the errors as pointing the same way at once.
        # Real errors partly cancel across items, so the true range of the total is narrower: this one is
        # deliberately wide, the safe side for a player deciding what a stash can fund.
        "total": {k: _num(v) for k, v in total.items()},
    }


def _counted_in(ref) -> str:
    """Why the reference currency gets no sell order."""
    if ref.plural == ref.word:
        return f"{ref.word} is what the desk counts in; there is nothing to sell it for."
    return f"{ref.plural} are what the desk counts in; there is nothing to sell them for."


def _sell_in(desk: Desk, i: int, market: str, units: float, reach: float, level: float,
             share: float) -> dict:
    """One line's sell order in one market at one level, or why there is none."""
    leg = desk.leg_of(market)
    word = desk.game.market(market).word
    out: dict = {"market": market}
    if not math.isfinite(level):
        return out | {"why": f"The {word} market has not traded enough in the last two days to set a price."}
    out["level"] = _num(level)
    # As a flip's order: the smallest whole-number ratio near the level, here capped at the units held,
    # since a sell order can never ask for more items than you have.
    held = math.floor(units + 1e-9)
    order = desk._order(level, market, max_items=held)
    if order is not None and order["exact"] > level * (1 + RATIO_TOLERANCE):
        # The nearest ratio these few items can state asks more than the level. Round the price down instead.
        order = desk._order(level, market, max_items=held, at_most=True)
    if order is None:
        need = desk._order(level, market)
        return out | {"why": f"You hold {units:g}; the {word} market's order at this price sells "
                             f"{need['item_units']} at a time." if need else f"Too few to post in the {word} market."}
    if order["exact"] < level * (1 - MAX_UNDER):
        return out | {"why": f"You hold {units:g}: too few to ask this price in the {word} market. The nearest "
                             f"whole-number order would give away {1 - order['exact'] / level:.0%}."}
    exact = order.pop("exact")
    lots = int((units + 1e-9) // order["item_units"])
    posted = lots * order["item_units"]
    # Only the volume that trades at or beyond the level can fill an order resting there, as in a flip plan.
    per_hour = share * reach * float(leg.flow[i])
    hours = posted / per_hour if per_hour > 0 else math.inf
    return out | {
        "order": order, "lots": lots, "units": posted, "left": _num(units - posted),
        # What the order states, not the level: whole-number ratios move it a little either way.
        "value": _num(posted * exact), "currency_total": lots * order["currency_units"],
        "off_level": _num(exact / level - 1, 4),
        "units_per_hour": _num(per_hour, 4), "hours": _num(hours, 3),
        "hours_per_lot": _num(order["item_units"] / per_hour, 3) if per_hour > 0 else None,
        "thin": bool(hours > LOT_WINDOW), "share": _num(share, 4),
    }


def stash_plan(desk: Desk, holdings: dict[str, float], reach: float = DEFAULT_REACH, min_value: float = 0.0,
               share: float = 0.1) -> dict:
    """A sell order for every line of a stash: the market, the whole-number order, and about how long.

    The level is a flip plan's sell level at the same patience (`Desk._level`): the price at or above
    which `reach` of the market's units traded over the last two days. A higher `reach` sells faster
    and for less. Each line is planned in each of its markets apart (Chaos and Divine in PoE 1), since
    those are different prices, and the market whose order brings in more for the whole line is recommended. A
    market that does not trade steadily (the bar `stash_value` uses) gets no order.

    The order is cut to the line: units posted are whole lots of its ratio, and the rest is left over.
    With only a few items the ratio cannot always state the level; then it asks a little less, never
    more (see `MAX_UNDER`), and `off_level` says by how much.
    Time is the units posted over the units per hour your share of the flow gets at the level. Lines
    worth less than `min_value` (in reference currency) at fair value are left out, and counted in
    `skipped` so the page can say so.
    """
    if reach not in PATIENCE:
        raise ValueError(f"reach must be one of {', '.join(f'{r:g}' for r in PATIENCE)}.")
    if not (min_value >= 0 and math.isfinite(min_value)):
        raise ValueError("The minimum must be zero or more.")
    game = desk.game
    ref = game.ref.item
    levels = {m.key: desk._level(desk.legs[m.leg], "sell", reach)[1] for m in game.markets}
    rows, skipped = [], {"lines": 0, "value": 0.0}
    total = {"plan": 0.0, "worth": 0.0, "planned_worth": 0.0}
    for item_id, units in holdings.items():
        units = float(units)
        row: dict = {"id": item_id, "name": desk._name(item_id), "units": _num(units)}
        fair = desk.fair(item_id)
        worth = units * fair if fair is not None else None
        row["worth"] = _num(worth)
        if worth is not None:
            total["worth"] += worth
            if worth < min_value:
                skipped["lines"] += 1
                skipped["value"] += worth
                continue
        if item_id == ref:
            rows.append(row | {"why": _counted_in(game.ref)})
            continue
        if worth is None:
            rows.append(row | {"why": f"No price in {desk.league}, so no level to sell at."})
            continue
        i = desk.panel.index(item_id)
        markets = {}
        for market, leg in ((m.key, desk.legs[m.leg]) for m in game.markets):
            if item_id == game.market(market).item:
                continue
            if not (math.isfinite(float(leg.fair[-1, i])) and leg.active[i] >= MIN_ACTIVE and leg.age[i] < MAX_AGE):
                markets[market] = {"market": market,
                                   "why": f"The {game.market(market).word} market does not trade steadily."}
                continue
            markets[market] = _sell_in(desk, i, market, units, reach, float(levels[market][i]), float(share))
            if game.two_prices:  # what sellers got and buyers paid there, for the page to say (`Desk.traded`)
                markets[market]["traded"] = desk.traded(market, i)
        row.update({m.key: markets.get(m.key) for m in game.markets})
        if game.two_prices:
            # The market recommended is the one whose order brings in most, and an order in a market
            # with two prices can ask far less than buyers pay there. So the line names every such
            # market of the item, also one that was not recommended for that very reason.
            said = [s for market in markets if (s := desk.says_two_prices(market, i))]
            row["two_prices"] = (" ".join(said) + " A sell order here is read off hourly averages, which mix the "
                                 "two, so it can ask far less than buyers pay.") if said else None
        able = [m for m in markets.values() if "order" in m]
        if not able:
            reasons = [m["why"] for m in markets.values()]
            rows.append(row | {"why": " ".join(reasons) or "No market to sell it in."})
            continue
        best = max(able, key=lambda m: m["value"])
        row["best"] = best["market"]
        other = max((m for m in able if m is not best), key=lambda m: m["value"], default=None)
        if other:
            row["other"] = other["market"]
            row["best_by"] = _num(best["value"] / other["value"] - 1, 4) if other["value"] else None
        total["plan"] += best["value"]
        total["planned_worth"] += worth
        rows.append(row)
    # The planned lines first, the largest sale first; then the lines that could not be planned.
    rows.sort(key=lambda r: (0, -r[r["best"]]["value"]) if r.get("best") else (1, -(r.get("worth") or 0)))
    return {
        "league": desk.league, "bridge": _num(desk.store_price), "rates": desk.rates, "reach": reach, "min_value": min_value,
        "rows": rows, "skipped": {"lines": skipped["lines"], "value": _num(skipped["value"])},
        "total": {k: _num(v) for k, v in total.items()},
    }
