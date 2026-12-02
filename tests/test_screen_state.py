"""What the screen check says of itself, and the warning the page shows when it is not working.

In the Windows app the companion has no console. A screen check that turned itself off looked the
same on the page as one that works: nothing. So the companion tells the desk when it waits, listens,
or is off and why, and the desk keeps that in memory only. None of it carries anything read from the
screen. The page says nothing while it works, and one warning line (`warning`) when it does not:
off, gone quiet, or waiting for market data far longer than a first download takes.
"""

from __future__ import annotations

import builtins
import threading
import time

import pytest

from conftest import call, exchange
from vaalstreet import desktop, screen
from vaalstreet import server as server_module

GOOD = exchange("Test Orb", "Chaos Orb", "1:2")


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def hideout(url, open=True):
    """What a hideout page says of itself; the record key works only while one is open."""
    call(f"{url}/api/hideout", {"id": "state-test", "open": open})


def state_of(url):
    return call(f"{url}/api/readings")[1]["screen"]


def wait_for(test, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        time.sleep(0.02)
    return False


def test_the_desk_keeps_the_state_it_is_told_and_nothing_else(server):
    assert state_of(server) is None  # no companion has talked to this desk
    assert call(f"{server}/api/screen_state", {"state": "dancing"})[0] == 400
    keys = {"hotkey": "<ctrl>+<alt>+<f9>", "record_hotkey": "<ctrl>+<alt>+<f10>", "stacks": True}  # an older companion's
    assert call(f"{server}/api/screen_state", {"state": "listening", **keys, "lines": ["secret"], "message": "x" * 900})[0] == 200
    state = state_of(server)
    assert state["state"] == "listening" and not state["quiet"] and state["warning"] is None
    assert len(state["message"]) == 300  # clipped, and only the known fields
    assert set(state) == {"state", "message", "t", "seen", "quiet", "warning"}
    # The short answer for "nothing new" carries the state too: it changes without a new reading.
    assert call(f"{server}/api/screen_state", {"state": "reading", **keys})[0] == 200
    short = call(f"{server}/api/readings?since=0")[1]
    assert short["readings"] == [] and short["screen"]["state"] == "reading" and short["hideout"] is False


def test_a_companion_that_stopped_talking_is_called_quiet(archive_root, tmp_path, monkeypatch):
    app = server_module.App(archive_root, sync=False)
    try:
        now = [1000.0]
        monkeypatch.setattr(server_module.time, "time", lambda: now[0])
        app.api_screen_state({"state": "listening"})
        now[0] += 30
        app.api_screen_state({"state": "listening"})  # said again: still the same state, since the first time
        assert app.screen_state()["t"] == 1000
        assert app.screen_state()["seen"] == 1030 and not app.screen_state()["quiet"]
        now[0] += server_module.SCREEN_QUIET_SECONDS + 1
        assert app.screen_state()["quiet"]
        app.api_screen_state({"state": "off", "message": "It was stopped."})
        now[0] += 10_000
        assert not app.screen_state()["quiet"]  # off is said once and stays true
    finally:
        app._stop.set()


def test_the_page_is_warned_only_when_the_screen_check_is_not_working(archive_root, monkeypatch):
    app = server_module.App(archive_root, sync=False)
    try:
        now = [1000.0]
        monkeypatch.setattr(server_module.time, "time", lambda: now[0])
        assert app.screen_state() is None  # no companion at all: the desk runs without one, nothing to warn of
        app.api_screen_state({"state": "listening"})
        assert app.screen_state()["warning"] is None, "a screen check that works is not mentioned"
        now[0] += server_module.SCREEN_QUIET_SECONDS + 1
        assert app.screen_state()["warning"].startswith("The screen check has stopped answering")
        app.api_screen_state({"state": "off", "message": "Its key listener stopped. Start the screen check again."})
        assert app.screen_state()["warning"] == "The screen check is off. Its key listener stopped. Start the screen check again."
        # Waiting for market data is normal on a first start; only a long wait is a warning.
        app.api_screen_state({"state": "waiting", "message": "It starts once the desk has market data."})
        assert app.screen_state()["warning"] is None
        for _ in range(int(server_module.SCREEN_WAIT_WARN_SECONDS / 20) + 1):
            now[0] += 20
            app.api_screen_state({"state": "waiting", "message": "It starts once the desk has market data."})
        assert app.screen_state()["warning"].startswith("The screen check is still waiting for market data")
        app.api_screen_state({"state": "listening"})
        assert app.screen_state()["warning"] is None
    finally:
        app._stop.set()


class TellingDesk:
    def __init__(self):
        self.readings, self.states = [], []

    def names(self):
        return "New", ["Test Orb", "Chaos Orb", "Divine Orb"]

    def hideout_open(self):
        return True

    def reading(self, report):
        self.readings.append(report)

    def state(self, state, message=None, **keys):
        self.states.append((state, message))


def test_a_press_that_cannot_read_the_screen_says_so_on_the_page():
    desk = TellingDesk()

    def no_screen():
        raise OSError("the screen is locked")

    with pytest.raises(OSError):
        screen.handle_press(no_screen, lambda image: GOOD, desk, lambda s: None)
    (report,) = desk.readings
    assert report == {"kind": "screen", "ok": False, "league": None,
                      "message": "The screen could not be read (OSError: the screen is locked). Press the key again."}


def test_a_desk_that_takes_no_state_changes_nothing():
    class OldDesk:
        def state(self, state, message=None, **keys):
            raise RuntimeError("Not found")

    assert screen.tell_state(OldDesk(), "listening") is False
    assert screen.tell_state(object(), "listening") is False


def test_a_desk_that_answers_too_late_or_hangs_up_never_breaks_the_notice():
    # urllib wraps only some failures; a timeout or a dropped connection comes through as it is. One
    # of those used to end the thread that repeats the state, and the page then said "stopped".
    class SlowDesk:
        def __init__(self, error):
            self.error = error

        def state(self, state, message=None, **keys):
            raise self.error

    for error in (TimeoutError("timed out"), ConnectionResetError("hung up"), ValueError("not JSON")):
        assert screen.tell_state(SlowDesk(error), "listening") is False


def test_listening_since_is_not_reset_by_a_press(archive_root, monkeypatch):
    app = server_module.App(archive_root, sync=False)
    try:
        now = [1000.0]
        monkeypatch.setattr(server_module.time, "time", lambda: now[0])
        app.api_screen_state({"state": "listening"})
        for state in ("reading", "listening"):  # one press: it has listened all along
            now[0] += 5
            app.api_screen_state({"state": state})
        assert app.screen_state()["t"] == 1000 and app.screen_state()["seen"] == 1010
        now[0] += 5
        app.api_screen_state({"state": "off", "message": "It was stopped."})
        assert app.screen_state()["t"] == 1015
    finally:
        app._stop.set()


class FakeKeys:
    """Stands in for pynput's keyboard module: keeps the keys it was given, hears nothing by itself."""

    def __init__(self):
        self.listener = None

    def GlobalHotKeys(self, hotkeys):  # noqa: N802, pynput's name
        self.listener = FakeListener(hotkeys)
        return self.listener


class FakeListener:
    def __init__(self, hotkeys):
        self.hotkeys, self.alive = hotkeys, False

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False

    def is_alive(self):
        return self.alive


def run_companion(server, tmp_path, monkeypatch, capture, recognise=lambda image: GOOD):
    keys = FakeKeys()
    monkeypatch.setattr(screen, "load_libraries", lambda: (None, keys, None))
    monkeypatch.setattr(screen, "make_recognise", lambda ocr: recognise)
    monkeypatch.setattr(screen, "make_capture", lambda mss, area: capture)
    monkeypatch.setattr(screen, "STATE_SECONDS", 0.05)
    gate = screen.PressGate()
    worker = threading.Thread(target=screen.run, args=(tmp_path, server), kwargs={"gate": gate}, daemon=True)
    worker.start()
    assert wait_for(lambda: (state_of(server) or {}).get("state") == "listening")
    return keys, gate, worker


def test_the_companion_says_it_listens_and_stops(server, tmp_path, monkeypatch):
    reading, go_on, seen = threading.Event(), threading.Event(), []

    def capture():
        seen.append(state_of(server)["state"])
        return "image"

    def recognise(image):
        reading.set()
        seen.append(state_of(server)["state"])  # a press says nothing of itself until it is done
        go_on.wait(10)
        return GOOD

    # An older version saved its read-only key here; it is ignored without a word.
    screen.save_settings(tmp_path, {"hotkey": "<ctrl>+<alt>+<f9>"})
    keys, gate, worker = run_companion(server, tmp_path, monkeypatch, capture, recognise)
    hideout(server)
    try:
        assert state_of(server)["warning"] is None
        # Off Windows there is no clipboard: the companion carries on with the record key alone.
        assert list(keys.listener.hotkeys) == [screen.DEFAULT_RECORD_HOTKEY], "one key, the record key"
        keys.listener.hotkeys[screen.DEFAULT_RECORD_HOTKEY]()  # one press
        assert reading.wait(10)
        go_on.set()
        assert wait_for(lambda: call(f"{server}/api/readings")[1]["readings"])
        assert seen == ["listening", "listening"]
        (row,) = call(f"{server}/api/readings")[1]["readings"]
        assert row["kind"] == "screen" and not row["ok"]
        assert "couldn't read an amount" in row["message"], "no amounts typed: not recorded, and why"
    finally:
        go_on.set()
        hideout(server, open=False)
        gate.stop()
        worker.join(10)
    assert not worker.is_alive()
    assert state_of(server)["state"] == "off" and state_of(server)["message"].startswith("It was stopped.")
    assert state_of(server)["warning"].startswith("The screen check is off. It was stopped.")


def test_with_a_clipboard_the_copy_key_reads_only_while_a_hideout_window_is_open(server, tmp_path, monkeypatch):
    from test_clipboard import ORBS, FakeClip

    from vaalstreet import clipboard

    clip = FakeClip(text=ORBS, writes_after=1)  # the look at the press sees 7, the game has written by the next
    monkeypatch.setattr(clipboard, "open_clipboard", lambda: clip)
    monkeypatch.setattr(clipboard, "WAIT", 0.05)
    keys, gate, worker = run_companion(server, tmp_path, monkeypatch, lambda: "image")
    try:
        copy = keys.listener.hotkeys[clipboard.COPY_KEY]
        copy()  # no hideout window: not read
        time.sleep(0.3)
        assert clip.reads == 0 and clip.looks == 1, "only the counter at the press, which reads nothing" and call(f"{server}/api/stash")[1]["rows"] == []
        assert call(f"{server}/api/hideout", {"id": "w", "open": True})[1]["open"]
        clip.looks = 0
        copy()
        assert wait_for(lambda: call(f"{server}/api/stash")[1]["rows"])
        assert clip.reads == 1 and call(f"{server}/api/readings")[1]["readings"][-1]["message"] == "Counted: 100 Test Orb."
    finally:
        gate.stop()
        worker.join(10)


def test_a_reading_that_fails_does_not_leave_the_page_on_reading(server, tmp_path, monkeypatch):
    def recognise(image):
        raise ValueError("the recognition broke")

    keys, gate, worker = run_companion(server, tmp_path, monkeypatch, lambda: "image", recognise)
    hideout(server)
    try:
        keys.listener.hotkeys[screen.DEFAULT_RECORD_HOTKEY]()
        assert wait_for(lambda: call(f"{server}/api/readings")[1]["readings"])  # the press shows, with its reason
        assert wait_for(lambda: state_of(server)["state"] == "listening")
        keys.listener.hotkeys[screen.DEFAULT_RECORD_HOTKEY]()  # and the next press is still heard
        assert wait_for(lambda: len(call(f"{server}/api/readings")[1]["readings"]) == 2)
        assert all("could not be read" in r["message"] for r in call(f"{server}/api/readings")[1]["readings"])
    finally:
        hideout(server, open=False)
        gate.stop()
        worker.join(10)


def test_a_key_listener_that_ended_is_reported_as_off(server, tmp_path, monkeypatch):
    keys, gate, worker = run_companion(server, tmp_path, monkeypatch, lambda: "image")
    try:
        keys.listener.alive = False  # the listener's thread ended: no key will be heard
        assert wait_for(lambda: state_of(server)["state"] == "off")
        assert "key listener stopped" in state_of(server)["message"]
    finally:
        gate.stop()
        worker.join(10)


def test_missing_libraries_show_on_the_page_as_off(server, tmp_path, monkeypatch):
    real_import = builtins.__import__

    def no_libraries(name, *args, **kwargs):
        if name.split(".")[0] in ("mss", "pynput", "rapidocr_onnxruntime"):
            raise ImportError(f"No module named {name!r}", name=name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_libraries)
    desktop.companion(server, tmp_path, screen.PressGate(), {}, lambda _: None)
    state = state_of(server)
    assert state["state"] == "off" and "vaalstreet[screen]" in state["message"]


def test_waiting_for_market_data_shows_on_the_page(tmp_path, monkeypatch):
    desk = server_module.start(0, tmp_path, sync=False)  # an empty folder: no market data yet
    gate = screen.PressGate()
    told, tell = [], screen.tell_state
    monkeypatch.setattr(screen, "STATE_SECONDS", 0.05)
    monkeypatch.setattr(screen, "tell_state", lambda desk, state, *a, **k: told.append(state) or tell(desk, state, *a, **k))
    worker = threading.Thread(target=desktop.companion, args=(desk.url, tmp_path, gate, {}, lambda _: None, 0.05))
    try:
        worker.start()
        assert wait_for(lambda: (state_of(desk.url) or {}).get("state") == "waiting")
        assert "market data" in state_of(desk.url)["message"]
        # It says so again while it waits: a first download takes minutes, and a companion that has
        # said nothing for longer than the quiet time is shown as stopped.
        assert wait_for(lambda: len(told) >= 3)
    finally:
        gate.stop()
        worker.join(5)
        desk.stop()
