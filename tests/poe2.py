"""A small synthetic Path of Exile 2 archive with known structure: three markets per item.

PoE 2 prices an item in Exalted Orbs, Chaos Orbs and Divine Orbs, and the desk counts it in Divines
(`vaalstreet/games.py`). Known answers, with h the league hour:

- Dusk trades hours 0-287 (12 days) and has ended when Dawn starts at hour 480; Dawn trades 192 hours
  (8 days). Dusk is Dawn's only precedent.
- A Divine costs 20 Chaos in every hour, so a Chaos Orb is 0.05 Divine. In Dawn it costs 50 + h/2
  Exalted: 50 at the start and 145.5 in the last hour (h = 191), so the Exalted loses two thirds of
  its worth in Divines. In Dusk it costs 60 + 10 * |day - 1.5| Exalted: cheapest on league day 1.
  The Chaos|Exalted market agrees with the other two, so the three rates close without a gap.
- The Test Rune is worth 0.2 Divine (+-5% every 12 hours) in its Exalted market, 4% more in its Chaos
  market and 10% more in its Divine market. Its markets trade 40,000, 10,000 and 20,000 units an hour,
  so its price is (40 x 0.2 + 10 x 0.208 + 20 x 0.22) / 70 = 0.206857 Divine times the swing.
  Buying it for Exalted and selling it for Divines makes 10%; for Chaos, 4%; Chaos into Divines, 5.8%.
- At Dawn's hour 100 the rune's Chaos market prints a joke trade at five times its price. That is more
  than three times the Exalted market's, which leads, so the hour's price leaves the Chaos market out:
  (40 x 0.2 + 20 x 0.22) / 60 = 0.206667 Divine times the swing, on 60,000 units.
- The Test Gem costs 1 Divine in its Divine market and 5% more in its Exalted market; it has no Chaos
  market. Selling a gem for Exalted (5% dear) and buying runes with them, to sell for Divines (10%
  dear), is a round trip with a stop at the Exalted Orb: 1.05 x 1.10 - 1 = 15.5%.
- The Test Bone trades only for Exalted, at 2 Exalted each: 2 / 145.5 = 0.01375 Divine in Dawn's last
  hour, and falling in Divines all league while it stands still in Exalted.
"""

from __future__ import annotations

import gzip
import json
import math

from conftest import HOUR, market

from vaalstreet import items
from vaalstreet.archive import FIRST_HOUR, hour_path
from vaalstreet.games import CHAOS, DIVINE, EXALTED
from vaalstreet.ingest import ingest

H0 = FIRST_HOUR["poe2"]
RUNE = "Metadata/Items/Currency/CurrencyTestRune"
GEM = "Metadata/Items/Currency/CurrencyTestGem"
BONE = "Metadata/Items/Currency/CurrencyTestBone"
DUSK, DAWN = "Dusk", "Dawn"
DUSK_HOURS, DAWN_START, DAWN_HOURS = 12 * 24, 20 * 24, 8 * 24
CHAOS_PER_DIVINE = 20
RUNE_PRICE = 0.2  # Divines, in its Exalted market
RUNE_CHAOS, RUNE_DIVINE = 1.04, 1.10  # its Chaos and Divine markets against its Exalted market
GEM_EXALTED = 1.05  # its Exalted market against its Divine market
BONE_EXALTED = 2
JOKE_HOUR, JOKE = 100, 5.0
RUNE_UNITS = {"exalted": 40_000, "chaos": 10_000, "divine": 20_000}


def exalted_per_divine(league: str, h: int) -> float:
    return 60 + 10 * abs(h / 24 - 1.5) if league == DUSK else 50 + h / 2


def swing(h: int) -> float:
    return 1 + 0.05 * math.sin(2 * math.pi * h / 12)


def rune_price(h: int, joke: bool = False) -> float:
    """The rune's price in Divines at league hour h, over the markets that agree."""
    units = dict(RUNE_UNITS)
    if joke:
        del units["chaos"]
    premium = {"exalted": 1.0, "chaos": RUNE_CHAOS, "divine": RUNE_DIVINE}
    return RUNE_PRICE * swing(h) * sum(n * premium[m] for m, n in units.items()) / sum(units.values())


def digest(hour: int) -> dict:
    markets = []
    for league, start, length in ((DUSK, 0, DUSK_HOURS), (DAWN, DAWN_START, DAWN_HOURS)):
        h = (hour - H0) // HOUR - start
        if not 0 <= h < length:
            continue
        ex, p = exalted_per_divine(league, h), RUNE_PRICE * swing(h)
        joke = JOKE if league == DAWN and h == JOKE_HOUR else 1.0
        markets += [
            market(league, DIVINE, EXALTED, 400, round(400 * ex)),
            market(league, DIVINE, CHAOS, 400, 400 * CHAOS_PER_DIVINE),
            market(league, CHAOS, EXALTED, 20_000, round(20_000 * ex / CHAOS_PER_DIVINE)),
            market(league, RUNE, EXALTED, RUNE_UNITS["exalted"], round(RUNE_UNITS["exalted"] * p * ex)),
            market(league, RUNE, CHAOS, RUNE_UNITS["chaos"],
                   round(RUNE_UNITS["chaos"] * p * RUNE_CHAOS * CHAOS_PER_DIVINE * joke)),
            market(league, RUNE, DIVINE, RUNE_UNITS["divine"], round(RUNE_UNITS["divine"] * p * RUNE_DIVINE)),
            market(league, GEM, DIVINE, 500, 500),
            market(league, GEM, EXALTED, 500, round(500 * GEM_EXALTED * ex)),
            market(league, BONE, EXALTED, 3000, 3000 * BONE_EXALTED),
        ]
    return {"next_change_id": hour + HOUR, "markets": markets}


def all_hours() -> list[int]:
    return [H0 + h * HOUR for h in list(range(DUSK_HOURS)) + list(range(DAWN_START, DAWN_START + DAWN_HOURS))]


def build_poe2(root, hours=None):
    """Write the PoE 2 archive into `root`, beside whatever PoE 1 archive is already there."""
    for hour in all_hours() if hours is None else hours:
        path = hour_path(root, "poe2", hour)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(digest(hour)).encode()))
    orb = {"item_class": "StackableCurrency", "tags": ["currency"], "properties": {"stack_size": 20}}
    meta = items.build({
        EXALTED: {"name": "Exalted Orb", **orb}, CHAOS: {"name": "Chaos Orb", **orb},
        DIVINE: {"name": "Divine Orb", **orb}, RUNE: {"name": "Test Rune", **orb},
        GEM: {"name": "Test Gem", **orb}, BONE: {"name": "Test Bone", **orb},
    })
    target = root / "items" / "poe2.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"version": items.VERSION, "items": meta}))
    items.load.cache_clear()
    ingest(root, log=None)
    return root
