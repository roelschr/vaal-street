"""Your worth over time: snapshots of your stash, each valued at its own hour and never again.

The stash list has no history of its own. A snapshot keeps it for one league at one data hour, and only
when you take one: every item's units and its fair value at that hour (None where the desk has none),
the worth of the whole list and that hour's Divine price. The worth is `check.stash_value`'s total, so
it agrees with the Stash page.

Causality. A snapshot is valued with the desk as it stood at its hour, and what it stored is what every
chart, rate and comparison reads later. Later hours, and later corrections of the model, never reach
back into it; that is what makes a chart of snapshots an honest record of what you saw.

The count round. The stash fills one line at a time (a stack copied in game, a typed line, a pasted
list), there is no moment when counting is finished, and a stack you sold out can not be copied at
all. So the desk says which lines were counted since the last snapshot and which were not
(`count_round`, by the one rule in `recounted`), and a snapshot that would carry lines over without a
new count asks first and records how many it carried (`not_recounted`).

Each snapshot also prices the items held at the league's previous snapshot, or traded since it, that
it no longer holds (`known`). Without that, an item you sold between two snapshots would have no price
at the later one, and the comparison of two snapshots could not say what the change is worth.

Two snapshots compare item by item (`compare`), from what they stored and the trades you recorded
between them, and nothing else. The change in worth splits into what you hold more or less, at the
later prices, and how the prices of what you held moved. The first part splits again: the units your
recorded trades explain, and everything else (loot, trades you did not record, things bought outside
the exchange). A trade stores its price in Chaos but not which currency paid, so the Chaos Orb and
Divine Orb lines are not split. Recording a trade never changes the stash.
"""

from __future__ import annotations

from vaalstreet import check
from vaalstreet.desk import Desk, _num
from vaalstreet.games import POE1
from vaalstreet.ledger import Ledger

# Two snapshots closer together than this get no rate per hour: a change of 100 Chaos between two
# snapshots taken four seconds apart is not 90,000 Chaos an hour.
MIN_RATE_HOURS = 0.25
# How a snapshot that would carry lines over without a new count may be taken: the lines kept as they
# are (and counted in `not_recounted`), or removed first.
LEFT = ("keep", "remove")
_EPS = 1e-9


class NotRecounted(ValueError):
    """A snapshot was asked for while lines are not recounted, without saying what to do with them."""

    def __init__(self, items: list[str]) -> None:
        super().__init__(f"{len(items)} stash line{'s are' if len(items) != 1 else ' is'} not recounted since "
                         "the last snapshot. Keep them as they are, remove them, or count them first.")
        self.items = items


# ------------------------------------------------------------------ the count round
def recounted(updated: int, since: int | None) -> bool:
    """The rule: a stash line is counted in this round when it was set after the round's last snapshot.

    `updated` is when the line was last set (setting it to the units it already holds counts), `since`
    the time of the league's last snapshot, None before the first. Both are the ledger's own stamps,
    which never tie (see `ledger.py`).
    """
    return since is None or updated > since


def count_round(ledger: Ledger, league: str) -> dict:
    """Which of the league's stash lines were counted since its last snapshot, from the stored times only.

    `since` and `snapshot` are the last snapshot's time and id (None before the first); `updated` maps
    every line to when it was last set; `stale` lists the lines not recounted, the longest-waiting first.
    During a rehearsal the ledger is the practice ledger, which holds no snapshot: every line is counted.
    """
    last = ledger.last_snapshot_time(league)
    since = last["t"] if last else None
    updated = ledger.stash_counted(league)
    stale = sorted((item for item, t in updated.items() if not recounted(t, since)), key=lambda i: (updated[i], i))
    return {"league": league, "since": since, "snapshot": last["id"] if last else None, "updated": updated,
            "lines": len(updated), "counted": len(updated) - len(stale), "stale": stale}


# ------------------------------------------------------------------ taking one
def _price(desk: Desk, item_id: str) -> float | None:
    """The fair value `check.stash_value` would give the item, rounded as it rounds."""
    fr = desk.fair_range(item_id)
    return _num(fr[1]) if fr else None


def take(ledger: Ledger, desk: Desk, note: str = "", left: str | None = None) -> int | None:
    """Value the stash in `desk.league` at the desk's hour and store it. Returns the new id.

    Lines not recounted since the last snapshot are not carried over silently: without `left` this
    raises `NotRecounted`; "keep" stores them as they are and records how many, "remove" removes them
    first (only those still not recounted at that moment). None when there is nothing to picture: no
    stash line and no snapshot before. An emptied stash after earlier snapshots is a snapshot worth zero,
    since you sold or used everything.
    """
    league = desk.league
    if left is not None and left not in LEFT:
        raise ValueError("left must be keep or remove.")
    state = count_round(ledger, league)
    stale = state["stale"]
    if stale and left is None:
        raise NotRecounted(stale)
    if stale and left == "remove":
        ledger.recount_stash(league, stale, state["since"], remove=True)
        stale = []
    stash = ledger.stash(league)
    previous = ledger.last_snapshot(league)
    if not stash and previous is None:
        return None
    valued = check.stash_value(desk, stash)
    fair = {row["id"]: row.get("fair") for row in valued["rows"]}
    earlier: set[str] = set()
    if previous:
        earlier = set(previous["stash"]) | set(previous["known"])
        earlier |= {tr["item"] for tr in ledger.trades(league) if tr["t"] > previous["t"]}
    known = {item: _price(desk, item) for item in sorted(earlier - set(stash))}
    return ledger.add_snapshot(
        league, desk.as_of, stash={item: [float(n), fair.get(item)] for item, n in stash.items()}, known=known,
        # What one Divine is worth in the currency the worth is counted in: the Divine's price in Chaos
        # in PoE 1, and one in PoE 2, whose worths are in Divines already.
        bridge=_num(desk.store_rate), stash_value=valued["total"]["value"], stash_unpriced=valued["unpriced"],
        not_recounted=len(stale), note=note)


# ------------------------------------------------------------------ reading them
def _prices(snapshot: dict) -> dict[str, float | None]:
    """Every price a snapshot stored: its stash and the items it no longer held. The positions of a
    snapshot from an earlier version are read too, for their prices only."""
    out = dict(snapshot.get("known") or {})
    for key in ("positions", "stash"):
        out.update({item: price for item, (_, price) in (snapshot.get(key) or {}).items()})
    return out


def _between(trades: list[dict], then: dict, now: dict) -> dict[str, float]:
    """item -> units bought minus units sold in the recorded trades after `then` was taken, up to `now`."""
    net: dict[str, float] = {}
    for tr in trades:
        if then["t"] < tr["t"] <= now["t"] and tr["league"] == then["league"]:
            net[tr["item"]] = net.get(tr["item"], 0.0) + (tr["units"] if tr["side"] == "buy" else -tr["units"])
    return net


def compare(a: dict, b: dict, trades: list[dict] = (), currencies: tuple[str, ...] = POE1.currencies) -> dict:
    """What changed between two snapshots of one league, item by item, from their stored values only.

    The earlier of the two is "then", the later "now". For each item: units then and now, the change, and
    what the change is worth at the later snapshot's price. The change in worth splits in two parts that
    add up to it exactly:

      you hold more or less  = (units now - units then) x price now
      prices moved           = units then x (price now - price then)

    `trades` are the league's recorded trades; those after "then" was taken and up to "now" split each
    item's change in units into `traded` (bought minus sold) and `other`, everything else. The game's
    currencies (`currencies`: the Chaos Orb and the Divine Orb in PoE 1) are not split (None): a trade
    does not say which currency paid. So:

      you hold more or less = recorded trades + everything else + the change in Chaos and Divine Orbs

    each at the later prices. An item traded in between that neither snapshot holds (bought and used, say)
    has no change and is listed in `traded_only`.

    An item with no price at one of the hours it needs one is listed apart, in `no_price`, and left out
    of every total: counting it as zero would read as a loss or a gain that never happened. So the totals
    differ from the stored worths by what is set apart there.
    """
    if a["id"] == b["id"]:
        raise ValueError("Pick two different snapshots.")
    if a["league"] != b["league"]:
        raise ValueError("The two snapshots are of different leagues.")
    then, now = sorted((a, b), key=lambda s: (s["t"], s["id"]))
    price_then, price_now = _prices(then), _prices(now)
    net = _between(list(trades), then, now)
    anchors = set(currencies)
    gained, lost, traded_only, unpriced = [], [], [], []
    worth_then = worth_now = held_more = prices_moved = traded_worth = other_worth = anchors_worth = 0.0
    for item in sorted(set(then["stash"]) | set(now["stash"]) | set(net)):
        units_then = float(then["stash"].get(item, [0.0])[0])
        units_now = float(now["stash"].get(item, [0.0])[0])
        change = units_now - units_then
        traded = None if item in anchors else net.get(item, 0.0)
        if abs(change) <= _EPS and units_then <= _EPS and units_now <= _EPS and not traded:
            continue  # bought and sold again in between: nothing held, nothing to split
        p_then, p_now = price_then.get(item), price_now.get(item)
        row = {"id": item, "units_then": units_then, "units_now": units_now, "change": change, "traded": traded,
               "other": None if traded is None else change - traded}
        missing = [word for word, gone in (("then", units_then > _EPS and p_then is None), ("now", p_now is None)) if gone]
        if missing:
            unpriced.append(row | {"missing": " and ".join(missing)})
            continue
        part_held = change * p_now
        part_moved = units_then * (p_now - p_then) if units_then > _EPS else 0.0
        worth_then += units_then * p_then if units_then > _EPS else 0.0
        worth_now += units_now * p_now
        held_more += part_held
        prices_moved += part_moved
        if traded is None:
            anchors_worth += part_held
        else:
            traded_worth += traded * p_now
            other_worth += row["other"] * p_now
        priced = row | {"price_then": p_then if units_then > _EPS else None, "price_now": p_now, "worth": part_held,
                        "traded_worth": None if traded is None else traded * p_now,
                        "other_worth": None if traded is None else row["other"] * p_now}
        if abs(change) > _EPS:
            (gained if change > 0 else lost).append(priced)
        elif traded:
            traded_only.append(priced)
    gained.sort(key=lambda r: -r["worth"])
    lost.sort(key=lambda r: r["worth"])
    hours = (now["t"] - then["t"]) / 3600
    change = worth_now - worth_then

    def side(s: dict) -> dict:
        return {k: s.get(k) for k in ("id", "t", "hour", "kind", "note", "bridge", "not_recounted")} | {
            "worth": s.get("stash_value"), "unpriced": s.get("stash_unpriced")}

    return {
        "league": then["league"], "then": side(then), "now": side(now),
        "hours": hours, "data_hours": (now["hour"] - then["hour"]) / 3600,
        "worth_then": worth_then, "worth_now": worth_now, "change": change,
        "held_more": held_more, "prices_moved": prices_moved,
        "traded_worth": traded_worth, "other_worth": other_worth, "anchors_worth": anchors_worth,
        "trades": sum(1 for tr in trades if then["t"] < tr["t"] <= now["t"] and tr["league"] == then["league"]),
        "per_hour": change / hours if hours >= MIN_RATE_HOURS else None,
        "gained": gained, "gained_total": sum(r["worth"] for r in gained),
        "lost": lost, "lost_total": sum(r["worth"] for r in lost),
        "traded_only": traded_only, "no_price": unpriced,
    }


def interval(a: dict, b: dict) -> dict:
    """The change from point `a` to point `b`, each {t, value, bridge} as stored, in Chaos and in Divines.

    In Divines each end is turned at its own Divine price, so the two rates can differ in sign: a stash
    that gained Chaos while the Divine rose faster lost Divines. No rate under `MIN_RATE_HOURS`.
    """
    hours = (b["t"] - a["t"]) / 3600
    both = a.get("value") is not None and b.get("value") is not None
    change = b["value"] - a["value"] if both else None
    divine = (b["value"] / b["bridge"] - a["value"] / a["bridge"]
              if both and a.get("bridge") and b.get("bridge") else None)
    rate = hours >= MIN_RATE_HOURS
    return {"hours": hours, "change": change, "change_divine": divine,
            "per_hour": change / hours if rate and change is not None else None,
            "per_hour_divine": divine / hours if rate and divine is not None else None}


def chart_rows(ledger: Ledger, league: str) -> list[dict]:
    """The league's snapshots, oldest first: when, the Divine price, the worth, how many lines were carried
    over not recounted, and the change and rate from the snapshot before (None on the first). Read as
    stored; nothing is valued again."""
    out = []
    for r in ledger.snapshots(league):
        row = {"id": r["id"], "t": r["t"], "hour": r["hour"], "kind": r["kind"], "note": r["note"],
               "bridge": r["bridge"], "value": r["stash_value"], "unpriced": r["stash_unpriced"],
               "not_recounted": r["not_recounted"]}
        empty = {"hours": None, "change": None, "change_divine": None, "per_hour": None, "per_hour_divine": None}
        out.append(row | (interval(out[-1], row) if out else empty))
    return out
