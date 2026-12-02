"""The screen check companion, without its optional libraries, a screen or a game.

The parser cases are recognised text in the game's own layout (`conftest.exchange`; the lines the
companion really got in game are in tests/test_screen_real_layout.py), with the usual misreads added
by hand: spaces dropped between words, O for 0, l or I for 1, stray spaces. Each states its answer.
"""

from __future__ import annotations

import builtins
import threading

import pytest

from conftest import call, exchange
from vaalstreet import screen
from vaalstreet.screen import PressGate, Reading, ScreenError, parse_screen

NAMES = ["Orb of Alteration", "Orb of Augmentation", "Orb of Alchemy", "Orb of Fusing", "Exalted Orb",
         "Divine Orb", "Chromatic Orb", "Test Orb", "Mirror Shard"]

GOOD = [
    # (recognised lines, expected (item, market, side, item_units, currency_units))
    (exchange("OrbofAlteration", "DivineOrb", "64:1"), ("Orb of Alteration", "divine", "buy", 64, 1)),
    # You give Exalted for Chaos: 140 Exalted for 1 Chaos.
    (exchange("ChaosOrb", "ExaltedOrb", "1:140"), ("Exalted Orb", "chaos", "sell", 140, 1)),
    (exchange("ChaosOrb", "OrbofFusing", "10:13"), ("Orb of Fusing", "chaos", "sell", 13, 10)),
    # O read for 0 and l for 1 in the numbers, but the names keep their letters.
    (exchange("Orb of Alteration", "Divine Orb", "6O : l"), ("Orb of Alteration", "divine", "buy", 60, 1)),
    # Divine against Chaos is the Divine Orb's own Chaos market.
    (exchange("Divine Orb", "Chaos Orb", "l : 148"), ("Divine Orb", "chaos", "buy", 1, 148)),
    # A zero read in a name, an I read for 1 in the ratio.
    (exchange("Chromatic 0rb", "Chaos Orb", "I0 : 1"), ("Chromatic Orb", "chaos", "buy", 10, 1)),
    # Two letters lost, but still far closer to Augmentation (0.94) than to Alteration (0.80).
    (exchange("Orb ofAu.entation", "DivineOrb", "50:1"), ("Orb of Augmentation", "divine", "buy", 50, 1)),
    # The two labels out of order: the wanted item is still the first name under them.
    (["Market Ratio", "IHave", "1:3", "IWant", "MirrorShard", "1:3", "DivineOrb", "PLACE ORDER"],
     ("Mirror Shard", "divine", "buy", 1, 3)),
]


@pytest.mark.parametrize("lines, expected", GOOD)
def test_parser_reads_realistic_recognition(lines, expected):
    r = parse_screen(lines, NAMES)
    assert (r.item, r.market, r.side, r.item_units, r.currency_units) == expected


def test_parser_takes_one_string_too():
    r = parse_screen("Market Ratio\nI Want\n64:1\nI Have\nOrb of Alteration\n64:1\nDivine Orb\n", NAMES)
    assert r.describe() == "buy 64 Orb of Alteration for 1 Divine"


BAD = [
    # (recognised lines, words the message must contain)
    (exchange("OrbofAlteration", "DivineOrb", "64 1"), "couldn't read the ratio"),
    (exchange("OrbofAlteration", "DivineOrb", "6#:1"), "couldn't read the ratio"),
    (["OrbofAlteration", "64:1", "DivineOrb"], "i want"),
    # Too damaged to tell Alteration from Augmentation: refuse, don't guess.
    (exchange("Orb of A", "DivineOrb", "64:1"), "couldn't read one of the two items"),
    (exchange("Orb of Fusing", "Exalted Orb", "1:2"), "neither side is chaos or divine"),
    (exchange("DivineOrb", "DivineOrb", "1:1"), "both sides"),
    (exchange("OrbofAlteration", "DivineOrb", "0:1"), "more than zero"),
]


@pytest.mark.parametrize("lines, words", BAD)
def test_parser_refuses_rather_than_guesses(lines, words):
    with pytest.raises(ValueError) as err:
        parse_screen(lines, NAMES)
    assert words in str(err.value).casefold()
    if isinstance(err.value, ScreenError) and "neither" not in words:
        assert "press the key again" in str(err.value) or "Market Ratio" in str(err.value) or "I Want" in str(err.value)


def test_name_matching_needs_a_clear_winner():
    assert screen.match_name("OrbofAlteratlon", NAMES) == "Orb of Alteration"
    assert screen.match_name("orb of augmentatoin", NAMES) == "Orb of Augmentation"
    assert screen.match_name("Orb", NAMES) is None
    assert screen.match_name("Glassblower's Bauble", NAMES) is None


class FakeDesk:
    def __init__(self):
        self.orders, self.readings = [], []

    def names(self):
        return "New", NAMES

    def hideout_open(self):
        return True

    def order(self, reading, league):
        self.orders.append((reading, league))
        return {"ok": True}

    def reading(self, report):
        self.readings.append(report)


# 64 Orb of Alteration for 1 Divine, with both amounts typed and the Gold read.
LINES = exchange("OrbofAlteration", "DivineOrb", "64:1", amounts=(64, 1), gold="1,200")


def test_one_press_is_one_capture_one_order_one_report():
    desk, shots, said = FakeDesk(), [], []
    reading = screen.handle_press(lambda: shots.append(1) or "image", lambda image: LINES, desk, said.append, recent={})
    assert shots == [1] and (reading.item, reading.market, reading.side) == ("Orb of Alteration", "divine", "buy")
    (order, league), = desk.orders
    assert league == "New" and (order.want_amount, order.have_amount, order.gold) == (64, 1, 1200)
    (report,), = [desk.readings]
    assert report == {"kind": "screen", "ok": True, "message": "Recorded: buying 64 Orb of Alteration for 1 Divine.",
                      "league": "New"}
    assert any("Read: buy 64" in s for s in said)
    assert any("in your Ledger, 1,200 Gold" in s for s in said), "the console says the Gold too"


def test_a_press_without_both_amounts_reports_why_it_did_not_record():
    desk, said = FakeDesk(), []
    reading = screen.handle_press(lambda: "image", lambda image: exchange("OrbofAlteration", "DivineOrb", "64:1"),
                                  desk, said.append, recent={})
    assert reading is not None and desk.orders == []
    (report,) = desk.readings
    assert not report["ok"] and report["message"].startswith("Not recorded: couldn't read an amount on both sides")


def test_unreadable_press_posts_nothing():
    desk, said = FakeDesk(), []
    assert screen.handle_press(lambda: "image", lambda image: ["IWant", "?"], desk, said.append) is None
    assert desk.orders == [] and "press the key again" in said[0]
    (report,) = desk.readings
    assert not report["ok"] and "press the key again" in report["message"]


def test_gate_captures_only_on_presses_and_drops_presses_while_busy():
    gate, captures = PressGate(), []
    started, release = threading.Event(), threading.Event()

    def work():
        captures.append(1)
        started.set()
        release.wait(5)

    thread = threading.Thread(target=gate.serve, args=(work,), daemon=True)
    thread.start()
    # No press: nothing happens on its own, however long we wait.
    assert not started.wait(0.3) and captures == []
    assert gate.press()
    assert started.wait(5)
    # A held key or a second press while the reading runs is dropped, not queued.
    assert not gate.press() and not gate.press()
    release.set()
    for _ in range(100):  # let the reading finish
        if not gate._busy.locked():
            break
        threading.Event().wait(0.01)
    started.clear()
    release.clear()
    assert gate.press() and started.wait(5)
    release.set()
    gate.stop()
    thread.join(5)
    assert captures == [1, 1] and not thread.is_alive()


def test_desk_client_records_through_the_real_api(server):
    client = screen.DeskClient(server)
    league, names = client.names()
    reading = parse_screen(exchange("TestOrb", "ChaosOrb", "1:9", amounts=(2, 18)), names)
    said = []
    assert screen.record_order(reading, client, league, said.append) == (True, "Recorded: buying 2 Test Orb for 18 Chaos.")
    assert "Delete it under Orders" in said[0], "the console says how to take it back"
    ledger = call(f"{server}/api/ledger?league={league}")[1]
    mine = [o for o in ledger["orders"] if o["name"] == "Test Orb" and o["units"] == 2]
    assert mine, "the record key wrote the order"
    for o in mine:  # leave the shared desk as it was
        call(f"{server}/api/order", {"delete": o["id"]})


def test_the_removed_endpoints_are_gone(server):
    # The verdict and the event channel are gone: the companion only records and reports.
    assert call(f"{server}/api/check", {"item": "Test Orb", "market": "chaos", "side": "buy", "ratio": "1:9"})[0] == 404
    assert call(f"{server}/api/event", {"title": "x"})[0] == 404


def test_cli_explains_the_missing_extra(monkeypatch, capsys, tmp_path):
    from vaalstreet import cli

    real_import = builtins.__import__

    def no_libraries(name, *args, **kwargs):
        if name.split(".")[0] in ("mss", "pynput", "rapidocr_onnxruntime"):
            raise ImportError(f"No module named {name!r}", name=name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setenv("VAAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(builtins, "__import__", no_libraries)
    with pytest.raises(SystemExit) as err:
        cli.main(["screen"])
    assert 'pip install "vaalstreet[screen]"' in str(err.value)


def test_settings_and_region(tmp_path):
    assert screen.parse_region("600, 200 700 500") == {"left": 600, "top": 200, "width": 700, "height": 500}
    with pytest.raises(ValueError):
        screen.parse_region("600 200 700")
    screen.save_settings(tmp_path, {"region": None, "record_hotkey": "<f8>"})
    assert screen.load_settings(tmp_path)["record_hotkey"] == "<f8>"
    assert screen.load_settings(tmp_path / "none") == {}
