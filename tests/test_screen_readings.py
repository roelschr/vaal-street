"""What came of a press of the screen check, said on the desk, and the corrections it still applies.

The companion tells the desk, after each press, whether it worked and one sentence: the order recorded
("Recorded: buying 64 Orb of Alteration for 1 Divine.") or what to do now. Nothing else of what was
read: no recognised text, no screenshot. The page shows the sentence as a toast, and a failure also as
a line in the hideout window; a press that worked shows as its result, the order under Orders. The
desk keeps the last 10 in memory only.

A correction ("when it reads this, it means that item") saved before the page stopped offering them
lives in the ledger file, is a fact about the player's setup (kept during a rehearsal in the real
ledger), and is still used by `match_name` before its similarity match, for that exact text only.
"""

from __future__ import annotations

import sqlite3

import pytest

from conftest import call, exchange
from vaalstreet import screen
from vaalstreet.ledger import Ledger
from vaalstreet.paths import ledger_file
from vaalstreet.rehearsal import PracticeLedger
from vaalstreet.screen import ScreenError, parse_screen
from vaalstreet.server import ApiError, App

NAMES = ["Orb of Alteration", "Orb of Augmentation", "Orb of Alchemy", "Exalted Orb", "Divine Orb", "Test Orb"]
GOOD = exchange("OrbofAlteration", "DivineOrb", "64:1")
TYPED = exchange("OrbofAlteration", "DivineOrb", "64:1", amounts=(64, 1))
# "Orb of Altrtn" is near Alteration but not near enough to be taken for it without a correction.
DAMAGED = exchange("Orb of Altrtn", "DivineOrb", "64:1")
REPORT_KEYS = {"kind", "ok", "message", "league"}


class TellingDesk:
    """A desk stand-in that also takes press reports, and can hand out corrections with the names."""

    def __init__(self, corrections=None):
        self.orders, self.readings = [], []
        self.corrections = corrections or {}

    def names(self):
        return "New", NAMES

    def hideout_open(self):
        return True

    def order(self, reading, league):
        self.orders.append(reading)

    def reading(self, report):
        self.readings.append(report)


def test_a_press_that_records_says_so_in_one_sentence():
    desk = TellingDesk()
    screen.handle_press(lambda: "image", lambda image: TYPED, desk, lambda s: None)
    (report,) = desk.readings
    assert report == {"kind": "screen", "ok": True, "message": "Recorded: buying 64 Orb of Alteration for 1 Divine.",
                      "league": "New"}
    assert len(desk.orders) == 1


def test_a_press_that_fails_says_what_to_do_and_sends_nothing_it_read():
    desk = TellingDesk()
    screen.handle_press(lambda: "image", lambda image: GOOD, desk, lambda s: None)
    (report,) = desk.readings
    # No amounts typed in the window: nothing recorded, and the sentence says what to do.
    assert set(report) == REPORT_KEYS and report["ok"] is False and desk.orders == []
    assert report["message"].startswith("Not recorded: couldn't read an amount") and "Ledger page" in report["message"]
    assert "Posted this order" not in report["message"], "that button is gone"
    for line in GOOD:
        if line not in ("64:1",):
            assert line not in repr(report), "no recognised text is sent"
    assert "image" not in repr(report), "the screenshot is never sent"

    desk = TellingDesk()
    assert screen.handle_press(lambda: "image", lambda image: DAMAGED, desk, lambda s: None) is None
    (report,) = desk.readings
    assert set(report) == REPORT_KEYS and report["ok"] is False
    assert "couldn't tell which item" in report["message"].casefold() and "press the key again" in report["message"]
    assert "Altrtn" not in report["message"], "the name it could not place is said in the console, not sent"


def test_the_same_order_again_and_a_refused_order_say_what_to_do():
    desk, recent = TellingDesk(), {}
    screen.handle_press(lambda: "image", lambda image: TYPED, desk, lambda s: None, recent)
    screen.handle_press(lambda: "image", lambda image: TYPED, desk, lambda s: None, recent)
    assert desk.readings[-1]["ok"] is False and desk.readings[-1]["message"].startswith("Not recorded again:")
    assert "record it on the Ledger page" in desk.readings[-1]["message"] and len(desk.orders) == 1

    class Refusing(TellingDesk):
        def order(self, reading, league):
            raise RuntimeError("No item called 'Orb of Alteration' traded in New.")

    desk = Refusing()
    screen.handle_press(lambda: "image", lambda image: TYPED, desk, lambda s: None)
    assert desk.readings[-1] == {"kind": "screen", "ok": False, "league": "New",
                                 "message": "Not recorded: No item called 'Orb of Alteration' traded in New."}


def test_a_screen_that_cannot_be_read_still_reaches_the_page():
    desk = TellingDesk()

    def broken(image):
        raise OSError("the capture failed")

    with pytest.raises(OSError):
        screen.handle_press(lambda: "image", broken, desk, lambda s: None)
    (report,) = desk.readings
    assert report["ok"] is False and "could not be read" in report["message"] and "Press the key again." in report["message"]


def test_a_desk_that_cannot_take_reports_does_not_stop_the_record_key():
    class OldDesk(TellingDesk):
        def reading(self, report):
            raise RuntimeError("Unknown endpoint.")

    desk = OldDesk()
    assert screen.handle_press(lambda: "image", lambda image: TYPED, desk, lambda s: None).item == "Orb of Alteration"
    assert len(desk.orders) == 1, "the order is still recorded"


def test_a_correction_changes_what_is_understood_and_nothing_else():
    with pytest.raises(ScreenError):
        parse_screen(DAMAGED, NAMES)
    corrections = {screen.correction_key("Orb of Altrtn"): "Orb of Alteration"}
    assert parse_screen(DAMAGED, NAMES, corrections).item == "Orb of Alteration"
    # A similar but different text is not the corrected one: still refused.
    similar = exchange("Orb of Altrtm", "DivineOrb", "64:1")
    with pytest.raises(ScreenError):
        parse_screen(similar, NAMES, corrections)
    assert screen.correction_key("Orb of Altrtn") == screen.correction_key("orb of altrtn") == "orbofaltrtn"
    # A correction to an item the league does not know is ignored.
    assert screen.match_name("Orb of Altrtn", NAMES, {"orbofaltrtn": "Mirror of Kalandra"}) is None


def test_the_companion_uses_the_corrections_it_was_given():
    desk = TellingDesk({"orbofaltrtn": "Orb of Alteration"})
    damaged_typed = exchange("Orb of Altrtn", "DivineOrb", "64:1", amounts=(64, 1))
    screen.handle_press(lambda: "image", lambda image: damaged_typed, desk, lambda s: None)
    assert desk.orders[0].item == "Orb of Alteration"


def _files(root):
    return sorted((p.relative_to(root), p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())


def test_the_desk_keeps_only_the_last_10_and_writes_no_file(tmp_path):
    app = App(tmp_path, sync=False)
    before = _files(tmp_path)
    for k in range(12):
        app.api_reading(screen.press_report("screen", False, f"failed <b>{k}</b>", "New"))
    assert _files(tmp_path) == before, "they live in memory only"
    rows = app.api_readings({})["readings"]
    assert len(rows) == 10 and rows[0]["message"] == "failed <b>2</b>" and rows[-1]["message"] == "failed <b>11</b>"
    assert set(rows[0]) == {"id", "t", "kind", "ok", "message"}, "the page escapes; the desk keeps the words as sent"
    # Asked with the newest id it has, the page gets nothing again; with an older one, only what is newer.
    last = app.api_readings({})["last"]
    assert app.api_readings({"since": str(last)})["readings"] == []
    assert [r["message"] for r in app.api_readings({"since": str(last - 1)})["readings"]] == ["failed <b>11</b>"]
    # A restarted desk has none.
    assert App(tmp_path, sync=False).api_readings({})["readings"] == []


def test_the_desk_cuts_what_it_is_sent_and_understands_an_older_companion(tmp_path):
    app = App(tmp_path, sync=False)
    app.api_reading({"kind": "stack", "ok": True, "message": "m" * 900, "lines": ["secret"]})
    row = app.api_readings({})["readings"][-1]
    assert len(row["message"]) == 300 and "lines" not in row and row["ok"] is True
    # A companion from before this sends its old report: only a sentence of it is kept.
    app.api_reading({"kind": "screen", "lines": ["y" * 500] * 100, "recorded": True,
                     "note": "Recorded in your Ledger: buying 2 Test Orb for 19 Chaos."})
    row = app.api_readings({})["readings"][-1]
    assert row["ok"] is True and row["message"].startswith("Recorded in your Ledger") and "lines" not in row
    app.api_reading({"kind": "stack", "item": "Test Orb", "units": 3, "error": "No price.", "worth": []})
    assert app.api_readings({})["readings"][-1] | {"id": 0, "t": 0} == {"id": 0, "t": 0, "kind": "stack", "ok": False,
                                                                       "message": "No price."}
    for bad in ({"kind": "other", "ok": True, "message": "x"}, {"kind": "screen", "ok": False},
                {"kind": "stack", "ok": True, "message": ""}):
        with pytest.raises(ApiError):
            app.api_reading(bad)
    with pytest.raises(ApiError):
        app.api_readings({"since": "soon"})


def test_press_reports_through_the_api(server):
    league = call(f"{server}/api/names")[1]["league"]
    report = screen.press_report("screen", False, "Couldn't tell which item \"Tst0rb\" is; press the key again.", league)
    assert call(f"{server}/api/reading", report)[0] == 200
    status, out = call(f"{server}/api/readings")
    assert status == 200 and out["readings"][-1]["message"].startswith("Couldn't tell") and "corrections" not in out
    # Still local only.
    assert call(f"{server}/api/reading", report, headers={"Origin": "https://evil.example"})[0] == 403
    # The page can no longer edit corrections.
    assert call(f"{server}/api/screen_correction", {"text": "Tst0rb", "item": "Test Orb", "league": league})[0] == 404


def test_saved_corrections_still_reach_the_companion(server, tmp_path):
    ledger = Ledger(tmp_path)  # the test desk's ledger (tests/conftest.py, `serve`)
    ledger.set_screen_correction("tst0rb", "Tst0rb", "Test Orb")
    ledger.close()
    client = screen.DeskClient(server)
    _, names = client.names()
    assert client.corrections == {"tst0rb": "Test Orb"}
    assert parse_screen(exchange("Tst0rb", "ChaosOrb", "1:9"), names, client.corrections).item == "Test Orb"


def test_corrections_are_facts_kept_in_the_real_ledger_during_a_rehearsal(tmp_path):
    real, practice = Ledger(tmp_path / "real"), Ledger(tmp_path / "practice")
    during = PracticeLedger(practice, real)
    during.set_screen_correction("orbofa", "Orb of A", "Orb of Alteration")
    assert [c["item"] for c in real.screen_corrections()] == ["Orb of Alteration"]
    assert practice.screen_corrections() == []
    assert during.screen_corrections() == real.screen_corrections()


def test_a_ledger_file_from_before_opens_and_keeps_corrections(tmp_path):
    # A file as the ledger made it before corrections existed: no screen_corrections table.
    db = sqlite3.connect(ledger_file(tmp_path))
    db.executescript("""
        CREATE TABLE trades(id INTEGER PRIMARY KEY, t INTEGER NOT NULL, league TEXT NOT NULL, item TEXT NOT NULL,
            side TEXT NOT NULL, units REAL NOT NULL, price REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
        CREATE TABLE watchlist(league TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY(league, item));
    """)
    db.execute("INSERT INTO trades(t, league, item, side, units, price) VALUES (1, 'L', 'orb', 'buy', 10, 2)")
    db.commit()
    db.close()
    ledger = Ledger(tmp_path)
    assert ledger.trades("L")[0]["units"] == 10 and ledger.screen_corrections() == []
    ledger.set_screen_correction("orbofa", "Orb of A", "Orb of Alteration")
    ledger.set_screen_correction("orbofa", "Orb ofA", "Orb of Augmentation")  # saving a text again replaces it
    ledger.close()
    (row,) = Ledger(tmp_path).screen_corrections()
    assert (row["key"], row["text"], row["item"]) == ("orbofa", "Orb ofA", "Orb of Augmentation")


def test_the_record_key_reads_nothing_while_no_hideout_window_is_open():
    # The hideout window is the switch for both of the companion's keys. With none open, no
    # screenshot is taken and nothing is recorded; the page gets one sentence saying what to do.
    for answer in (False, RuntimeError("the desk cannot be asked")):
        desk, shots = TellingDesk(), []

        def closed(answer=answer):
            if isinstance(answer, Exception):
                raise answer
            return answer

        desk.hideout_open = closed
        assert screen.handle_press(lambda: shots.append(1), lambda image: TYPED, desk, lambda s: None) is None
        assert shots == [] and desk.orders == []
        assert desk.readings == [{"kind": "screen", "ok": False, "league": None, "message": screen.NO_HIDEOUT}]


def test_a_desk_that_does_not_know_the_hideout_question_means_no():
    class OldDesk:
        def names(self):
            raise AssertionError("not asked for names: nothing is read")

    shots = []
    assert screen.handle_press(lambda: shots.append(1), lambda image: TYPED, OldDesk(), lambda s: None) is None
    assert shots == []
