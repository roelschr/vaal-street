"""The two games the desk serves, and what differs between them.

Path of Exile and Path of Exile 2 publish their exchange in the same format, and almost everything
the desk does with it is the same. What differs is the money, and this module is the one place
that says how.

A game has **markets**: the currencies an item is priced in on the exchange. Each market of an
item is a price of its own (see "Two markets per item" in AGENTS.md; in PoE 2 it is three).

    PoE 1   Chaos, Divine
    PoE 2   Divine, Exalted, Chaos

The first market's currency is the game's **reference**: the unit every price in `prices`, every
fair value and every ledger entry is counted in. A price from another market is converted at that
hour's direct rate between its currency and the reference. PoE 1 counts in Chaos. PoE 2 counts in
Divines, because nothing else there holds still: over the first two weeks of the two league starts
read in December 2026 (Runes of Aldur, Forbidden Rites) the Exalted Orb lost between half and nine
tenths of its worth in Divines, and the Chaos Orb moved against both. The Divine is also the one
currency with a deep direct market against whichever of the other two carries the trade: against
the Exalted on the first days, when the Exalted markets hold 80% of it, and against the Chaos Orb
later, when the Exalted|Chaos market is thin and noisy.

Two more roles are named, because code that says "Chaos" or "Divine" for PoE 1 usually means one
of them:

    base    the everyday currency a league starts on and small prices are paid in
            (Chaos in PoE 1, Exalted in PoE 2). Amounts are shown in it unless you choose another.
    store   the currency players keep their wealth in, and so what a flip is measured against:
            "it made 60% in Chaos while Divines made 40%" (the Divine in both games).

`unit` is how many of the reference currency compare with one Chaos Orb of PoE 1. The desk's
thresholds and stakes ("a 1,000 Chaos stake", "a market that traded 200 Chaos in a day") were set
in PoE 1 Chaos; a game multiplies them by its unit, so in PoE 2 they are 5 Divines and 1 Divine.

`two_prices` is for a game whose thinner markets trade far apart on their two sides: where what
buyers paid is at least that many times what sellers got, a flip plan says both prices
(`Desk.two_prices`). PoE 2 has it; PoE 1 has none, and its plans stay as they were.

**Crosses** are the pairs of markets a flip may buy in one and sell in the other: always from the
cheaper currency's market into the dearer one's, where players pay a premium for not having to
break a big coin. PoE 1 has one (Chaos into Divine) and its plans are of kind "cross"; PoE 2 has
three, named by their two markets ("exalted-divine").
"""

from __future__ import annotations

from dataclasses import dataclass

_CURRENCY = "Metadata/Items/Currency/"
CHAOS = _CURRENCY + "CurrencyRerollRare"
DIVINE = _CURRENCY + "CurrencyModValues"
EXALTED = _CURRENCY + "CurrencyAddModToRare"


@dataclass(frozen=True)
class Market:
    """One currency items are priced in, and the market of an item against it."""

    key: str  # "chaos": its name in the ledger, the API and plan kinds
    leg: str  # "r": the prefix of this market's columns in `prices` ("r" is always the reference)
    item: str  # the currency's item id
    name: str  # "Chaos Orb"
    word: str  # "Chaos": one of them, and the market's name ("the Chaos market")
    plural: str  # "Divines": several of them
    letter: str  # "c": what the page writes after a number until the icon loads


@dataclass(frozen=True)
class Game:
    realm: str  # "poe1": the name in paths, in the archive and on the command line
    name: str  # "Path of Exile 2"
    short: str  # "PoE 2"
    markets: tuple[Market, ...]  # the reference first
    base: str  # key of the everyday currency
    store: str  # key of the currency wealth is kept in
    crosses: tuple[tuple[str, str], ...]  # (market to buy in, market to sell in)
    unit: float  # reference units that compare with one PoE 1 Chaos Orb
    # A market whose typical highest traded price is at least this many times its typical lowest is
    # said to trade at two prices, and a plan in it shows both (`Desk.two_prices`). None: the desk
    # does not say, which is PoE 1, whose page stays as it was.
    two_prices: float | None = None

    @property
    def ref(self) -> Market:
        return self.markets[0]

    @property
    def legs(self) -> tuple[str, ...]:
        return tuple(m.leg for m in self.markets)

    @property
    def order(self) -> tuple[Market, ...]:
        """The markets in the order a table lists them: the everyday one first and the one wealth is
        kept in last. PoE 1 lists Chaos, Divine; PoE 2 Exalted, Chaos, Divine."""
        return tuple(sorted(self.markets, key=lambda m: (m.key != self.base, m.key == self.store)))

    @property
    def others(self) -> tuple[Market, ...]:
        """The markets whose prices are converted: every one but the reference."""
        return self.markets[1:]

    def market(self, key: str) -> Market:
        for m in self.markets:
            if m.key == key:
                return m
        raise KeyError(f"{self.short} has no {key!r} market")

    def by_leg(self, leg: str) -> Market:
        for m in self.markets:
            if m.leg == leg:
                return m
        raise KeyError(f"{self.short} has no market {leg!r}")

    def by_item(self, item_id: str) -> Market | None:
        """The market whose currency this item is, or None for an ordinary item."""
        return next((m for m in self.markets if m.item == item_id), None)

    @property
    def currencies(self) -> tuple[str, ...]:
        """Item ids of the currencies items are priced in."""
        return tuple(m.item for m in self.markets)

    def cross_kind(self, buy: str, sell: str) -> str:
        """The kind of a plan that buys in one market and sells in another."""
        return "cross" if len(self.crosses) == 1 else f"{buy}-{sell}"

    @property
    def plans(self) -> tuple[tuple[str, str, str], ...]:
        """Every kind of flip plan: (kind, market to buy in, market to sell in). A plan within one
        market is of that market's kind."""
        within = tuple((m.key, m.key, m.key) for m in self.markets)
        return within + tuple((self.cross_kind(buy, sell), buy, sell) for buy, sell in self.crosses)

    def kind_markets(self, kind: str) -> tuple[str, str]:
        """(market to buy in, market to sell in) of a plan kind."""
        for name, buy, sell in self.plans:
            if name == kind:
                return buy, sell
        raise KeyError(f"{self.short} has no {kind!r} plans")

    def describe(self) -> dict:
        """What a page needs to know to write this game's amounts."""
        return {
            "realm": self.realm, "name": self.name, "short": self.short,
            "ref": self.ref.key, "base": self.base, "store": self.store, "unit": self.unit,
            "markets": [{"key": m.key, "id": m.item, "name": m.name, "word": m.word, "plural": m.plural,
                         "letter": m.letter} for m in self.markets],
            "kinds": [{"kind": kind, "buy": buy, "sell": sell} for kind, buy, sell in self.plans],
        }


POE1 = Game(
    realm="poe1", name="Path of Exile", short="PoE 1",
    markets=(
        Market("chaos", "r", CHAOS, "Chaos Orb", "Chaos", "Chaos", "c"),
        Market("divine", "b", DIVINE, "Divine Orb", "Divine", "Divines", "d"),
    ),
    base="chaos", store="divine", crosses=(("chaos", "divine"),), unit=1.0,
)

POE2 = Game(
    realm="poe2", name="Path of Exile 2", short="PoE 2",
    markets=(
        Market("divine", "r", DIVINE, "Divine Orb", "Divine", "Divines", "d"),
        Market("exalted", "b", EXALTED, "Exalted Orb", "Exalted", "Exalted", "ex"),
        Market("chaos", "c", CHAOS, "Chaos Orb", "Chaos", "Chaos", "c"),
    ),
    base="exalted", store="divine",
    crosses=(("exalted", "chaos"), ("exalted", "divine"), ("chaos", "divine")),
    # A Divine was about 175 Chaos when PoE 1's thresholds were set. That is rounded to 200, so that an
    # amount set in Chaos stays a round one in Divines: a 1,000 Chaos stake is 5 Divines.
    unit=0.005, two_prices=2.0,
)

GAMES: dict[str, Game] = {g.realm: g for g in (POE1, POE2)}
DEFAULT = "poe1"


def game(realm: str | None = None) -> Game:
    """The game of a realm name; PoE 1 when none is given."""
    try:
        return GAMES[realm or DEFAULT]
    except KeyError:
        raise KeyError(f"Unknown game {realm!r}; the desk knows {', '.join(GAMES)}") from None
