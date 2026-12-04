"""A small synthetic exchange archive with known structure, written the way the real one is."""

from __future__ import annotations

import gzip
import json
import math
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from vaalstreet import items
from vaalstreet.archive import FIRST_HOUR, hour_path
from vaalstreet.ingest import CHAOS, DIVINE, ingest

HOUR = 3600
H0 = FIRST_HOUR["poe1"]
ITEM = "Metadata/Items/Currency/CurrencyTestOrb"
CARD = "Metadata/Items/DivinationCards/DivinationCardTestCard"
# A card whose reward, the unique "Test Blade", does not trade on the exchange. Known answer: the card
# costs 5 Chaos (400 for 2000), four make one blade, and the poe.ninja fixture in tests/test_ninja.py
# lists the blade at 30 Chaos, so a set costs 20 and is worth 30: a 50% margin.
BLADE_CARD = "Metadata/Items/DivinationCards/DivinationCardTestBlade"
OTHER = "Metadata/Items/Currency/CurrencyTestShard"
EMBER = "Metadata/Items/Currency/CurrencyTestEmber"
EMBER_PREMIUM = 0.95  # unlike the orb, the ember's Divine market is 5% cheaper than its Chaos market
SCRAP = "Metadata/Items/Currency/CurrencyTestScrap"
# A cheap item whose Divine market trades at 2.8 times its Chaos market, as cheap items do on live data
# (Tainted Armourer's Scrap: about 6.4 c through Divines against 2.1 c for Chaos). Flip levels in its
# Divine market must sit near 2.8 x 2 = 5.6 Chaos, not be capped at 1.5x the blended value.
SCRAP_PREMIUM = 2.8
OLD, NEW = "Old", "New"
OLD_HOURS, NEW_START, NEW_HOURS = 20 * 24, 30 * 24, 8 * 24
PREMIUM = 1.10  # the Divine market pays 10% more than the Chaos market

# Side leagues for the league-start analytics. Known answers:
# - Flash and Blitz start on hours 200 and 210, while Old (hours 0-480) runs, and end before it: both are
#   events (family "event"), so Old stays New's only precedent. Each lasts 11 days; Flash is Blitz's precedent.
# - Hardcore New and Standard trade over New's hours. The test orb is 20% dearer in Hardcore New every
#   hour (a structural gap); the ember is 10% dearer on even days and 10% cheaper on odd ones (noise).
#   In Standard the orb is at half its New price. Divine and Chaos prices match New's.
# - The Test Lure (3 Chaos) first trades at league hour 5 in every league. In the events its price climbs
#   3 * (1 + h/72), so it rises first and is up about 67% at hour 72 from its first-day value. In New its
#   traded units grow with the league day, (1 + h/24) times the start, while Old trades it flat: by day 7
#   it is a meta-shift candidate, growing about 3x against Old's 1x.
# - In the events the Divine costs 100 + 5 * |day - 2.5| Chaos: cheapest on league day 2.
LURE = "Metadata/Items/Currency/CurrencyTestLure"
FLASH, BLITZ, HC_NEW, STANDARD = "Flash", "Blitz", "Hardcore New", "Standard"
EVENTS = ((FLASH, 200), (BLITZ, 210))
EVENT_HOURS = 11 * 24
HC_GAP = 1.20
STANDARD_GAP = 0.5
LURE_WAKE = 5


def item_price(league: str, h: int) -> float:
    """Chaos-market price of the test orb at league hour h."""
    swing = 1 + 0.05 * math.sin(2 * math.pi * h / 12)
    trend = 1 + (h / 24) / 10 if league == OLD else 1.0
    return 10 * trend * swing


def divine_price(h: int, slope: float = 0.25) -> float:
    return 100 + slope * h


def market(league, a, b, vol_a, vol_b, stock_a=500, stock_b=500):
    if vol_a and vol_b:
        lo, hi = sorted([(vol_a, vol_b), (max(1, int(vol_a * 1.02)), vol_b)], key=lambda r: r[0] / r[1])
    else:
        lo = hi = (0, 0)
    return {
        "league": league, "market_id": f"{a}|{b}",
        "volume_traded": {a: vol_a, b: vol_b},
        "lowest_stock": {a: stock_a, b: stock_b}, "highest_stock": {a: stock_a * 2, b: stock_b * 2},
        "lowest_ratio": {a: lo[0], b: lo[1]}, "highest_ratio": {a: hi[0], b: hi[1]},
    }


def lure_units(league: str, h: int) -> int:
    if h < LURE_WAKE:
        return 0
    return round(200 * (1 + h / 24)) if league == NEW else 200


def event_divine(h: int) -> float:
    return 100 + 5 * abs(h / 24 - 2.5)


def side_markets(hour: int) -> list[dict]:
    markets = []
    for league, start in EVENTS:
        h = (hour - H0) // HOUR - start
        if not 0 <= h < EVENT_HOURS:
            continue
        div, units = event_divine(h), lure_units(league, h)
        markets += [
            market(league, CHAOS, DIVINE, round(div * 40), 40),
            market(league, ITEM, CHAOS, 1000, 10000),
            market(league, LURE, CHAOS, units, round(units * 3 * (1 + h / 72))),
        ]
    h = (hour - H0) // HOUR - NEW_START
    if 0 <= h < NEW_HOURS:
        div, p = divine_price(h), item_price(NEW, h)
        ember = 1.1 if (h // 24) % 2 == 0 else 0.9
        for league, gap, ember_gap in ((HC_NEW, HC_GAP, ember), (STANDARD, STANDARD_GAP, 1.0)):
            markets += [
                market(league, CHAOS, DIVINE, round(div * 40), 40),
                market(league, ITEM, CHAOS, 1000, round(1000 * p * gap)),
                market(league, ITEM, DIVINE, 4000, round(4000 * p * gap * PREMIUM / div)),
                market(league, EMBER, CHAOS, 2000, round(8000 * ember_gap)),
            ]
    return markets


def digest(hour: int, scrap: bool = False, divine_slope: float = 0.25) -> dict:
    markets = side_markets(hour)
    for league, start, length in ((OLD, 0, OLD_HOURS), (NEW, NEW_START, NEW_HOURS)):
        h = (hour - H0) // HOUR - start
        if not 0 <= h < length:
            continue
        div, p = divine_price(h, divine_slope), item_price(league, h)
        markets += [
            market(league, CHAOS, DIVINE, round(div * 40), 40),
            market(league, ITEM, CHAOS, 1000, round(1000 * p)),
            market(league, ITEM, DIVINE, 4000, round(4000 * p * PREMIUM / div)),
            market(league, CARD, CHAOS, 600, 900),  # 1.5 Chaos each; five make one test orb
            market(league, BLADE_CARD, CHAOS, 400, 2000),  # 5 Chaos each; four make one Test Blade
            market(league, ITEM, OTHER, 100, 300),  # side market: 3 shards per orb
            market(league, OTHER, CHAOS, 3000, 6000),  # ...but a shard is worth 2 Chaos
            # 4 Chaos each, 5% cheaper through Divines. Selling an orb for Divines (10% dear) and buying
            # embers with them (5% cheap) is a round trip through Divine: 1.10 / 0.95 - 1 = 15.8%.
            market(league, EMBER, CHAOS, 2000, 8000),
            market(league, EMBER, DIVINE, 20000, round(20000 * 4 * EMBER_PREMIUM / div)),
            market(league, LURE, CHAOS, lure_units(league, h), 3 * lure_units(league, h)),
            market("Dead (PL1)", ITEM, CHAOS, 0, 0),
        ]
        if scrap:  # 2 Chaos each (+-5% every 12 hours, like the orb), and 2.8 times that through Divines
            markets += [market(league, SCRAP, CHAOS, 3000, round(3000 * 2 * p / item_price(league, 0))),
                        market(league, SCRAP, DIVINE, 300, round(300 * 2 * SCRAP_PREMIUM * p / item_price(league, 0) / div))]
    return {"next_change_id": hour + HOUR, "markets": markets}


def all_hours() -> list[int]:
    # Old's hours already cover both events.
    return [H0 + h * HOUR for h in list(range(OLD_HOURS)) + list(range(NEW_START, NEW_START + NEW_HOURS))]


def write_raw(root, hours, scrap: bool = False, divine_slope: float = 0.25) -> None:
    for hour in hours:
        path = hour_path(root, "poe1", hour)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(digest(hour, scrap, divine_slope)).encode()))


def build_archive(root, hours, scrap: bool = False, divine_slope: float = 0.25):
    write_raw(root, hours, scrap, divine_slope)
    meta = items.build({
        CHAOS: {"name": "Chaos Orb", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {"stack_size": 20}},
        DIVINE: {"name": "Divine Orb", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {"stack_size": 20}},
        ITEM: {"name": "Test Orb", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {"stack_size": 20}},
        OTHER: {"name": "Test Shard", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {}},
        SCRAP: {"name": "Test Scrap", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {}},
        LURE: {"name": "Test Lure", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {}},
        EMBER: {"name": "Test Ember", "item_class": "StackableCurrency", "tags": ["currency"], "properties": {}},
        CARD: {"name": "Test Card", "item_class": "DivinationCard", "tags": ["divination_card"],
               "properties": {"stack_size": 5, "description": "<currencyitem>{Test Orb}"}},
        BLADE_CARD: {"name": "The Test Blade", "item_class": "DivinationCard", "tags": ["divination_card"],
                     "properties": {"stack_size": 4, "description": "<uniqueitem>{Test Blade}"}},
    })
    target = root / "items" / "poe1.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"version": items.VERSION, "items": meta}))
    items.load.cache_clear()
    ingest(root, log=None)
    return root


@pytest.fixture(autouse=True)
def no_real_picture_address(monkeypatch):
    """Point both games' picture addresses at a local port nothing listens on, for every test.

    The shared archives name no art, so no test asks for a picture unless it gives an item one; a
    test that does sets an address of its own (tests/test_icons.py). This makes sure that a test which
    forgets to can never ask GGG or poe2db."""
    monkeypatch.setattr(items, "ICON_URLS", {realm: "http://127.0.0.1:9/image/{art}" + Path(url).suffix
                                             for realm, url in items.ICON_URLS.items()})


@pytest.fixture(scope="session", autouse=True)
def no_default_data_dir(tmp_path_factory):
    """Point VAAL_DATA_DIR at an empty directory for the whole session.

    Without it, code that falls back to `data_dir()` reads `data/` in the checkout: the user's live
    archive, possibly mid-sync. Tests that need data set VAAL_DATA_DIR themselves or pass a root."""
    previous = os.environ.get("VAAL_DATA_DIR")
    os.environ["VAAL_DATA_DIR"] = str(tmp_path_factory.mktemp("no-data"))
    yield
    if previous is None:
        os.environ.pop("VAAL_DATA_DIR", None)
    else:
        os.environ["VAAL_DATA_DIR"] = previous


@pytest.fixture(scope="session")
def archive_root(tmp_path_factory):
    return build_archive(tmp_path_factory.mktemp("data"), all_hours())


@pytest.fixture(scope="session")
def scrap_root(tmp_path_factory):
    """The New league alone, plus Test Scrap, whose Divine market is 2.8 times its Chaos market."""
    return build_archive(tmp_path_factory.mktemp("scrap"), NEW_ONLY, scrap=True)


NEW_ONLY = [H0 + h * HOUR for h in range(NEW_START, NEW_START + NEW_HOURS)]


@pytest.fixture(scope="session")
def flat_root(tmp_path_factory):
    """The New league alone with the Divine steady at 100 Chaos.

    In `archive_root` the Divine rises from 112 to 148 Chaos over the hours a flip replay trades
    (+32%), more than any test-orb flip makes (+15% to +25%), so no flip beats holding Divines and
    session plans are empty. Here holding Divines makes nothing, so the test orb's flips qualify.
    """
    return build_archive(tmp_path_factory.mktemp("flat"), NEW_ONLY, divine_slope=0.0)


@pytest.fixture(scope="session")
def poe2_root(tmp_path_factory):
    """A Path of Exile 2 archive alone: three markets per item, counted in Divines (tests/poe2.py)."""
    from poe2 import build_poe2

    return build_poe2(tmp_path_factory.mktemp("poe2"))


@pytest.fixture(scope="session")
def both_root(tmp_path_factory):
    """One data folder with both games: PoE 1's New league and the PoE 2 archive."""
    from poe2 import build_poe2

    return build_poe2(build_archive(tmp_path_factory.mktemp("both"), NEW_ONLY))


@pytest.fixture()
def con(archive_root):
    from vaalstreet.db import connect

    connection = connect(archive_root)
    yield connection
    connection.close()


def serve(root, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from vaalstreet.ledger import Ledger
    from vaalstreet.server import App, make_handler

    from vaalstreet.games import POE2

    app = App(root, sync=False)
    app.ledger = Ledger(tmp_path)  # keep the shared fixture clean
    app._ledgers["poe2"] = Ledger(tmp_path, game=POE2)  # ...whichever game a test switches to
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


@pytest.fixture()
def server(archive_root, tmp_path, monkeypatch):
    yield from serve(archive_root, tmp_path, monkeypatch)


@pytest.fixture()
def flat_server(flat_root, tmp_path, monkeypatch):
    yield from serve(flat_root, tmp_path, monkeypatch)


@pytest.fixture()
def both_server(both_root, tmp_path, monkeypatch):
    yield from serve(both_root, tmp_path, monkeypatch)


def call(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def exchange(want: str, have: str, ratio: str, amounts: tuple | None = None, gold: str | None = None,
             market: str | None = None) -> list[str]:
    """The game's exchange window as text recognition returns it for a whole screen (seen in game,
    November 2026): the labels with the market's ratio between them, minimap text, then one row with
    the wanted item, its amount, the ratio, the other amount and the offered item, then the Gold."""
    row = [want, *([str(amounts[0])] if amounts else []), ratio, *([str(amounts[1])] if amounts else []), have]
    return ["MARKET RATIO", "I WANT", market or ratio, "I HAVE", "Kir", *row, *([gold] if gold else []),
            "PLACE ORDER", "0/10"]
