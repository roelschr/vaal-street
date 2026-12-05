"""The screen check in Path of Exile 2: orders priced in Exalted, and a copy read only in the game the desk shows.

None of this was tried in the game itself: the tests say what the code does with text shaped like
PoE 1's exchange window and with the two games' window titles.
"""

from __future__ import annotations

import ctypes
import types

import pytest
from conftest import call, exchange
from poe2 import DAWN, RUNE
from test_clipboard import WORTH, FakeClip, FakeDesk, Fn

from vaalstreet import clipboard, screen
from vaalstreet.clipboard import describe_worth, handle_copy
from vaalstreet.games import POE2
from vaalstreet.ledger import Ledger
from vaalstreet.screen import DeskClient, ScreenError, parse_screen

POE2_CURRENCIES = [(m.name, m.key) for m in POE2.markets]  # Divine, Exalted, Chaos: as the desk sends them
NAMES = ["Test Rune", "Test Gem", "Exalted Orb", "Chaos Orb"]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(clipboard, "TICK", 0.0)
    monkeypatch.setattr(clipboard, "WAIT", 0.05)


# ----------------------------------------------------------------- the order
def test_an_order_priced_in_exalted_is_read_as_the_exalted_market():
    r = parse_screen(exchange("TestRune", "ExaltedOrb", "1:30", amounts=(10, 300)), NAMES, None, POE2_CURRENCIES)
    # The amounts typed either side of the ratio are the order's own.
    assert (r.item, r.market, r.side, r.item_units, r.currency_units) == ("Test Rune", "exalted", "buy", 10, 300)
    assert r.describe() == "buy 10 Test Rune for 300 Exalted"
    sold = parse_screen(exchange("DivineOrb", "TestRune", "1:5"), NAMES, None, POE2_CURRENCIES)
    assert (sold.item, sold.market, sold.side) == ("Test Rune", "divine", "sell")


@pytest.mark.parametrize("want, have, item, market, side", [
    # Of two currencies, the one the desk lists first is the market and the other is the item.
    ("ExaltedOrb", "DivineOrb", "Exalted Orb", "divine", "buy"),
    ("DivineOrb", "ExaltedOrb", "Exalted Orb", "divine", "sell"),
    ("ChaosOrb", "DivineOrb", "Chaos Orb", "divine", "buy"),
    ("ChaosOrb", "ExaltedOrb", "Chaos Orb", "exalted", "buy"),
    ("ExaltedOrb", "ChaosOrb", "Chaos Orb", "exalted", "sell"),
])
def test_one_currency_against_another_is_the_later_ones_market(want, have, item, market, side):
    r = parse_screen(exchange(want, have, "3:2"), NAMES, None, POE2_CURRENCIES)
    assert (r.item, r.market, r.side) == (item, market, side)


def test_poe1_reads_as_before_without_being_told_its_currencies():
    r = parse_screen(exchange("DivineOrb", "ChaosOrb", "1:178"), ["Test Orb"])
    assert (r.item, r.market, r.side) == ("Divine Orb", "chaos", "buy")
    # An Exalted Orb is an item in PoE 1, never a market.
    r = parse_screen(exchange("ExaltedOrb", "ChaosOrb", "1:9"), ["Exalted Orb"])
    assert (r.item, r.market) == ("Exalted Orb", "chaos")


def test_an_order_in_neither_currency_names_the_games_three():
    with pytest.raises(ScreenError, match="Neither side is Divine or Exalted or Chaos"):
        parse_screen(exchange("TestRune", "TestGem", "1:5"), NAMES, None, POE2_CURRENCIES)


def test_the_record_key_writes_an_exalted_order_to_poe2s_ledger(both_server, tmp_path):
    """The companion asks the desk for the game's names and currencies, reads the window and records
    the order through the desk's own API, in the ledger of the game the desk shows."""
    call(f"{both_server}/api/game", {"game": "poe2"})
    call(f"{both_server}/api/hideout", {"open": True, "id": "w"})
    desk = DeskClient(both_server)
    lines = exchange("TestRune", "ExaltedOrb", "1:30", amounts=(10, 300))
    reading = screen.handle_press(lambda: "image", lambda image: lines, desk, lambda s: None)
    assert desk.game == "poe2" and desk.currencies == POE2_CURRENCIES and reading.market == "exalted"
    (order,) = Ledger(tmp_path, game=POE2).orders(DAWN)
    assert (order["item"], order["market"], order["side"], order["units"]) == (RUNE, "exalted", "buy", 10)
    assert (order["currency_units"], order["item_units"]) == (30, 1)
    assert Ledger(tmp_path).orders(DAWN) == [], "nothing in PoE 1's ledger"
    (report,) = call(f"{both_server}/api/readings")[1]["readings"]
    assert report["ok"] and "Exalted" in report["message"]


def test_the_record_key_over_the_other_games_window_reads_nothing_and_writes_nothing(both_server, tmp_path):
    """The desk shows PoE 2 and the key is pressed over PoE 1's exchange window. Both games have a
    Chaos Orb and a Divine Orb and many items of one name, so such an order would be read without
    complaint and written into PoE 2's ledger. No screenshot is taken, and the page is told what to do."""
    call(f"{both_server}/api/game", {"game": "poe2"})
    call(f"{both_server}/api/hideout", {"open": True, "id": "w"})
    desk, shots = DeskClient(both_server), []
    lines = exchange("TestRune", "ChaosOrb", "1:4", amounts=(10, 40))
    press = lambda front: screen.handle_press(lambda: shots.append(1) or "image", lambda image: lines, desk,
                                              lambda s: None, front_game=lambda: front)
    assert press("poe1") is None and shots == [], "the desk is asked, the screen is not read"
    assert Ledger(tmp_path, game=POE2).orders(DAWN) == [] and Ledger(tmp_path).orders(DAWN) == []
    (report,) = call(f"{both_server}/api/readings")[1]["readings"]
    assert not report["ok"] and report["message"] == (
        "Not recorded: the desk shows PoE 2, but the game in front is PoE 1. Switch the game on the desk, then "
        "press the key again.")
    # The same press in the game the desk shows is read and recorded.
    assert press("poe2").market == "chaos" and len(shots) == 1
    (order,) = Ledger(tmp_path, game=POE2).orders(DAWN)
    assert (order["item"], order["market"], order["side"], order["units"]) == (RUNE, "chaos", "buy", 10)


@pytest.mark.parametrize("front, shown, read", [("poe2", "poe1", False), ("poe1", "poe2", False), ("poe1", "poe1", True),
                                                (None, "poe2", True), ("poe1", None, True)])
def test_the_record_key_asks_which_games_window_is_in_front_before_the_screenshot(front, shown, read):
    """A title that names neither game, or a desk too old to say its game, does not stop the key."""
    class Desk(GameDesk):
        def names(self):
            return DAWN, NAMES

    desk, shots = Desk(shown), []
    screen.handle_press(lambda: shots.append(1) or "image", lambda image: [], desk, lambda s: None,
                        front_game=lambda: front)
    assert bool(shots) is read and desk.hideout_asks == 1
    (report,) = desk.readings  # an empty screen is a failed reading too, with words of its own
    assert not report["ok"] and ("Switch the game on the desk" in report["message"]) is not read


# ------------------------------------------------------------------ the copy
class GameClip(FakeClip):
    """A clipboard that also knows which game's window is in front."""

    def __init__(self, front, **kwargs):
        super().__init__(**kwargs)
        self.front = front

    def front_game(self):
        return self.front


class GameDesk(FakeDesk):
    def __init__(self, game, **kwargs):
        super().__init__(**kwargs)
        self.game = game


@pytest.mark.parametrize("front, shown", [("poe1", "poe2"), ("poe2", "poe1")])
def test_a_copy_in_the_other_game_is_not_read(front, shown):
    clip, desk, said = GameClip(front), GameDesk(shown), []
    assert handle_copy(clip, 7, desk, said.append) is None
    assert clip.reads == 0 and clip.looks == 0 and desk.asked == [] and desk.kept == [] and desk.readings == []
    assert desk.hideout_asks == 1, "the desk is asked once: its answer says which game it shows"
    assert "so nothing was read" in said[0] and "Switch the game on the desk" in said[0]


@pytest.mark.parametrize("front, shown", [("poe2", "poe2"), ("poe1", "poe1"), (None, "poe2"), ("poe1", None)])
def test_a_copy_in_the_game_the_desk_shows_is_read_once(front, shown):
    """A title that names neither game, or a desk too old to say its game, does not stop the count."""
    clip, desk = GameClip(front), GameDesk(shown)
    assert handle_copy(clip, 7, desk, lambda s: None) is not None and clip.reads == 1


def windows(title, window_class="POEWindowClass"):
    def class_name(hwnd, buffer, size):
        buffer.value = window_class
        return len(window_class)

    def window_text(hwnd, buffer, size):
        buffer.value = title
        return len(title)

    held = ctypes.create_unicode_buffer("")
    user32 = types.SimpleNamespace(
        GetClipboardSequenceNumber=Fn(41), GetForegroundWindow=Fn(1234), GetClassNameW=Fn(class_name),
        GetWindowTextW=Fn(window_text), OpenClipboard=Fn(True), GetClipboardData=Fn(0), CloseClipboard=Fn(1))
    kernel32 = types.SimpleNamespace(GlobalLock=Fn(ctypes.addressof(held)), GlobalUnlock=Fn(1), held=held)
    return clipboard.WindowsClipboard(user32, kernel32), user32


@pytest.mark.parametrize("title, game", [("Path of Exile", "poe1"), ("Path of Exile 2", "poe2"), ("Something else", None)])
def test_the_game_windows_title_says_which_game_it_is(title, game):
    clip, _ = windows(title)
    assert clip.front_game() == game


def test_only_the_games_own_window_is_asked_for_its_title():
    clip, user32 = windows("Path of Exile 2 - a browser tab", window_class="Chrome_WidgetWin_1")
    assert clip.front_game() is None and user32.GetWindowTextW.calls == 0


# ------------------------------------------------------------------- wording
def test_a_poe2_stack_is_worded_in_divines_or_in_exalted_under_one():
    """2.5 Divines of runes, and 0.137 Divine of bones: 20 Exalted while an Exalted is 1/145.5 Divine."""
    told = {"game": "poe2", "rates": {"divine": 1.0, "exalted": 1 / 145.5, "chaos": 0.05}, "bridge": 145.5}
    market = lambda value: {"price": 1.0, "value": value, "volume_per_hour": 5000.0, "hours": 0.02}
    runes = WORTH | told | {"value": 2.5, "low": 2.4, "high": 2.6, "exalted": market(2.3), "chaos": market(2.4),
                            "divine": market(2.6), "best": "divine", "best_by": 0.083}
    lines = describe_worth(runes)
    assert lines[0] == "Worth 2.5 Divine at fair value (2.4 Divine to 2.6 Divine)."
    # Against the next best of the other two markets, the Chaos one.
    assert lines[1] == "The Divine market pays 8% more: 2.6 Divine against 2.4 Divine."
    bones = WORTH | told | {"value": 20 / 145.5, "low": 19 / 145.5, "high": 21 / 145.5, "exalted": market(20 / 145.5),
                            "chaos": None, "divine": None, "best": "exalted", "best_by": None}
    lines = describe_worth(bones)
    assert lines[0] == "Worth 20 Exalted at fair value (19 Exalted to 21 Exalted)."
    assert lines[1] == "Only its Exalted market trades steadily: 20 Exalted there."


def test_poe1_wording_is_as_it_was():
    assert describe_worth(WORTH)[:2] == [
        "Worth 6.67 Divine (1,000 Chaos) at fair value (6.4 Divine (960 Chaos) to 6.93 Divine (1,040 Chaos)).",
        "The Divine market pays 10% more: 7.33 Divine (1,100 Chaos) against 6.67 Divine (1,000 Chaos).",
    ]


def test_a_switch_between_the_reading_and_the_write_records_nothing(both_server, tmp_path):
    """The companion names the game it read for. If the player switches the desk in between, the desk
    refuses the write, so an order read in PoE 2 never lands in PoE 1's ledger."""
    from vaalstreet import server

    assert screen.GAME_HEADER == server.GAME_HEADER
    call(f"{both_server}/api/game", {"game": "poe2"})
    call(f"{both_server}/api/hideout", {"open": True, "id": "w"})
    desk = DeskClient(both_server)
    league, _names = desk.names()
    assert desk.game == "poe2"
    call(f"{both_server}/api/game", {"game": "poe1"})
    reading = parse_screen(exchange("TestRune", "ExaltedOrb", "1:30", amounts=(10, 300)), NAMES, None, desk.currencies)
    with pytest.raises(RuntimeError, match="The desk now shows PoE 1"):
        desk.order(reading, league)
    with pytest.raises(RuntimeError, match="The desk now shows PoE 1"):
        desk.set_stash("Test Rune", 40, league)
    assert Ledger(tmp_path).orders(league) == [] and Ledger(tmp_path, game=POE2).orders(DAWN) == []
    assert Ledger(tmp_path).stash(league) == {} and Ledger(tmp_path, game=POE2).stash(DAWN) == {}


RUNES = "Item Class: Stackable Currency\nRarity: Currency\nTest Rune\n--------\nStack Size: 15/20\n--------\n"


def test_a_companion_started_on_poe1_reads_poe2_after_the_switch(both_server, tmp_path):
    """The app opens on the game it showed last, and the companion learns that game's names when it
    starts. After the player switches the desk, the next copy and the next press of the record key ask
    the desk again, so they are read with PoE 2's names and currencies and land in PoE 2's ledger."""
    desk = DeskClient(both_server)
    desk.names()
    assert desk.game == "poe1" and desk.currencies == [("Chaos Orb", "chaos"), ("Divine Orb", "divine")]
    call(f"{both_server}/api/game", {"game": "poe2"})
    call(f"{both_server}/api/hideout", {"open": True, "id": "w"})

    clip = GameClip("poe2", text=RUNES)
    worth = handle_copy(clip, 7, desk, lambda s: None, clipboard.Tally())
    assert clip.reads == 1 and desk.game == "poe2" and worth["league"] == DAWN
    assert Ledger(tmp_path, game=POE2).stash(DAWN) == {RUNE: 15}

    lines = exchange("TestRune", "ExaltedOrb", "1:30", amounts=(10, 300))
    reading = screen.handle_press(lambda: "image", lambda image: lines, desk, lambda s: None)
    assert reading.market == "exalted" and desk.currencies == POE2_CURRENCIES
    (order,) = Ledger(tmp_path, game=POE2).orders(DAWN)
    assert (order["item"], order["market"], order["units"]) == (RUNE, "exalted", 10)

    one = Ledger(tmp_path)
    assert one.orders(DAWN) == [] and not one.stash(DAWN) and not one.stash("New"), "nothing in PoE 1's ledger"
