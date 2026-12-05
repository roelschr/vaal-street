"""A currency that has no price yet, and an order recorded in its market.

A currency is priced once it has traded against the one its game counts in. In the first hours of a
league that has not happened yet: nobody sells a Divine in a PoE 1 league's first hour, and in PoE 2,
which counts in Divines, the Exalted Orb everybody trades in has no price until a Divine has changed
hands. The desk must go on answering then, because those are the hours it is built for.

The archives here are the synthetic ones with the currency's own markets left out, built for each test.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import conftest
import poe2
import pytest
from conftest import ITEM, NEW, NEW_ONLY, build_archive, call, serve
from poe2 import DAWN, RUNE, build_poe2

from vaalstreet.games import CHAOS, DIVINE, EXALTED


def without(digest, drop):
    """`digest` with the markets `drop` says yes to left out of every hour."""
    def made(hour, *args, **kwargs):
        answer = digest(hour, *args, **kwargs)
        answer["markets"] = [m for m in answer["markets"] if not drop(set(m["market_id"].split("|")))]
        return answer
    return made


def raw(url: str) -> tuple[int, str]:
    """The answer as the browser gets it. `call` reads it with Python, which accepts a NaN that a
    browser's own reader refuses."""
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()


def order(server: str, league: str, item: str, market: str, currency_units: int, item_units: int) -> None:
    status, answer = call(f"{server}/api/order", {"league": league, "item": item, "side": "buy", "market": market,
                                                  "item_units": item_units, "currency_units": currency_units,
                                                  "units": item_units})
    assert status == 200, answer


def advice(server: str) -> dict[str, dict]:
    """The Ledger's orders by market. The Desk page and the hideout window list them from this same answer."""
    status, text = raw(f"{server}/api/ledger")
    assert status == 200, text
    assert "NaN" not in text and "Infinity" not in text, "a browser cannot read either"
    return {o["market"]: o for o in json.loads(text)["orders"]}


@pytest.fixture()
def no_divine(tmp_path, monkeypatch):
    """PoE 1's New league in which nothing trades for Divines, so the Divine has no price in Chaos."""
    monkeypatch.setattr(conftest, "digest", without(conftest.digest, lambda pair: DIVINE in pair))
    yield from serve(build_archive(tmp_path / "data", NEW_ONLY), tmp_path, monkeypatch)


def poe2_without(drop, tmp_path, monkeypatch):
    monkeypatch.setattr(poe2, "digest", without(poe2.digest, drop))
    (tmp_path / "data").mkdir()
    for server in serve(build_poe2(tmp_path / "data"), tmp_path, monkeypatch):
        assert call(f"{server}/api/game", {"game": "poe2"})[0] == 200
        yield server


@pytest.fixture()
def no_exalted(tmp_path, monkeypatch):
    """PoE 2's leagues in which the Exalted Orb trades against no other currency, as in a league's
    first hour: it has no price in Divines, and neither has anything sold for it."""
    yield from poe2_without(lambda pair: EXALTED in pair and pair & {DIVINE, CHAOS}, tmp_path, monkeypatch)


@pytest.fixture()
def no_chaos(tmp_path, monkeypatch):
    """PoE 2's leagues in which the Chaos Orb trades against no other currency."""
    yield from poe2_without(lambda pair: CHAOS in pair and pair & {DIVINE, EXALTED}, tmp_path, monkeypatch)


def test_poe1_an_order_in_the_divine_market_before_the_divine_has_a_price(no_divine):
    order(no_divine, NEW, ITEM, "divine", 1, 100)
    order(no_divine, NEW, ITEM, "chaos", 3, 1)
    orders = advice(no_divine)
    assert orders["divine"]["price"] is None and orders["divine"]["advice"] == "keep"
    assert orders["divine"]["reason"] == "The desk has no price for the Divine Orb yet, so it cannot judge this order."
    assert orders["chaos"]["price"] == 3, "the Chaos market needs no rate and is judged as ever"
    assert "no price for" not in orders["chaos"]["reason"]


def test_poe2_an_order_in_the_exalted_market_before_the_exalted_has_a_price(no_exalted):
    """The launch hour: orders are posted in Exalted before any Divine has traded."""
    order(no_exalted, DAWN, RUNE, "exalted", 30, 1)
    order(no_exalted, DAWN, RUNE, "divine", 1, 5)
    orders = advice(no_exalted)
    assert orders["exalted"]["price"] is None and orders["exalted"]["advice"] == "keep"
    assert orders["exalted"]["reason"] == "The desk has no price for the Exalted Orb yet, so it cannot judge this order."
    assert orders["divine"]["price"] == 0.2, "PoE 2 counts in Divines: its Divine market needs no rate"


def test_poe2_an_order_in_the_chaos_market_before_the_chaos_orb_has_a_price(no_chaos):
    order(no_chaos, DAWN, RUNE, "chaos", 4, 1)
    orders = advice(no_chaos)
    assert orders["chaos"]["price"] is None and orders["chaos"]["advice"] == "keep"
    assert orders["chaos"]["reason"] == "The desk has no price for the Chaos Orb yet, so it cannot judge this order."
