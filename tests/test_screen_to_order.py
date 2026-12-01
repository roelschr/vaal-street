"""Recording the order you are placing from a screen reading.

How the amounts are read off the window is tested in tests/test_screen_real_layout.py; what the desk
is told about each press, in tests/test_screen_readings.py.
"""

from __future__ import annotations

import pytest

from conftest import call, exchange
from vaalstreet import screen
from vaalstreet.screen import parse_screen

NAMES = ["Orb of Alteration", "Orb of Augmentation", "Exalted Orb", "Divine Orb", "Test Orb", "Tier 2 Thing"]

def test_a_number_in_the_items_own_name_is_never_an_amount():
    r = parse_screen(exchange("Tier 2 Thing", "Chaos Orb", "1:5"), NAMES)
    assert (r.item, r.want_amount, r.have_amount) == ("Tier 2 Thing", None, None)


def test_a_ratio_the_ratio_rules_refuse_still_reaches_the_page():
    # Found while finishing an earlier branch: "0:1" (a misread "O:1") is refused by the ratio rules
    # (`check.parse_ratio`) with a plain ValueError, not a ScreenError, and was not posted to the desk.
    from test_screen_readings import TellingDesk

    desk = TellingDesk()
    lines = exchange("OrbofAlteration", "DivineOrb", "0:1")
    with pytest.raises(ValueError, match="more than zero"):
        screen.handle_press(lambda: "image", lambda image: lines, desk, lambda s: None)
    (report,) = desk.readings
    assert report == {"kind": "screen", "ok": False, "league": "New",
                      "message": f"Couldn't read the ratio; {screen.TRY_AGAIN}"}
    assert desk.orders == []


def test_every_ledger_write_is_counted_so_other_windows_can_redraw(server):
    # A second window of the desk, and the page when the record key wrote an order, see only the
    # desk's status: its count of writes must move with each one, and the writer is told the new count.
    before = call(f"{server}/api/status")[1]["writes"]
    status, out = call(f"{server}/api/order", {"league": "New", "item": "Test Orb", "side": "buy", "market": "chaos",
                                               "currency_units": 19, "item_units": 2, "units": 4})
    assert status == 200 and out["writes"] == before + 1
    assert call(f"{server}/api/status")[1]["writes"] == before + 1
    assert call(f"{server}/api/order", {"league": "New", "item": "Test Orb", "side": "sideways"})[0] == 400
    assert call(f"{server}/api/status")[1]["writes"] == before + 1  # a refused write is not one


def test_the_ledger_lists_the_order_posted_last_first(server):
    # The order just recorded is the one the player looks for, so it leads the Orders table.
    for units in (3, 5, 7):
        assert call(f"{server}/api/order", {"league": "New", "item": "Test Orb", "side": "buy", "market": "chaos",
                                            "currency_units": 19, "item_units": 2, "units": units})[0] == 200
    orders = call(f"{server}/api/ledger?league=New")[1]["orders"]
    assert [o["units"] for o in orders[:3]] == [7, 5, 3]
    assert [o["id"] for o in orders] == sorted((o["id"] for o in orders), reverse=True)
