"""One desk, two games: the desk shows one at a time, and each has its own archive and ledger.

`both_root` holds PoE 1's New league (tests/conftest.py) and the PoE 2 archive (tests/poe2.py).
"""

from __future__ import annotations

import shutil
import sqlite3
import urllib.error
import urllib.parse

import pytest
from conftest import ITEM, NEW, call
from poe2 import DAWN, DUSK, RUNE

from vaalstreet.games import DIVINE, EXALTED, POE2
from vaalstreet.ledger import Ledger
from vaalstreet.paths import ledger_file
from vaalstreet.server import GAME_HEADER, ApiError, App


def switch(server: str, game: str) -> tuple[int, dict]:
    return call(f"{server}/api/game", {"game": game})


def test_the_desk_opens_on_poe1_and_names_both_games(both_server):
    status, answer = call(f"{both_server}/api/game")
    assert status == 200 and answer["game"] == "poe1"
    games = {g["realm"]: g for g in answer["games"]}
    assert [m["key"] for m in games["poe1"]["markets"]] == ["chaos", "divine"]
    assert [m["key"] for m in games["poe2"]["markets"]] == ["divine", "exalted", "chaos"]
    assert (games["poe1"]["ref"], games["poe1"]["base"]) == ("chaos", "chaos")
    assert (games["poe2"]["ref"], games["poe2"]["base"], games["poe2"]["store"]) == ("divine", "exalted", "divine")
    assert call(f"{both_server}/api/status")[1]["league"] == NEW


def test_switching_shows_the_other_games_league_and_tells_every_window(both_server):
    before = call(f"{both_server}/api/status")[1]
    status, answer = switch(both_server, "poe2")
    assert status == 200 and answer["game"] == "poe2"
    after = call(f"{both_server}/api/status")[1]
    assert (after["game"], after["league"]) == ("poe2", DAWN) and after["generation"] > before["generation"]
    assert {l["league"] for l in after["leagues"]} == {DAWN, DUSK}
    desk = call(f"{both_server}/api/desk")[1]
    assert desk["summary"]["rates"]["exalted"] == pytest.approx(1 / 145.5, rel=1e-4)
    assert {r["id"] for r in desk["market"]} >= {RUNE, EXALTED}
    # Every page answers for the game on screen.
    for path in ("flips", "arbitrage", "league", "ledger", "stash", "baskets", "names", f"item?id={RUNE}"):
        assert call(f"{both_server}/api/{path}")[0] == 200, path
    assert {f["kind"] for f in call(f"{both_server}/api/flips?min_margin=0")[1]["flips"]} >= {"exalted", "exalted-divine"}
    # And back: PoE 1 as it was.
    assert switch(both_server, "poe1")[1]["game"] == "poe1"
    assert call(f"{both_server}/api/status")[1]["league"] == NEW
    assert any(r["id"] == ITEM for r in call(f"{both_server}/api/desk")[1]["market"])


def test_each_game_writes_its_own_ledger(both_server, tmp_path):
    assert call(f"{both_server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9})[0] == 200
    switch(both_server, "poe2")
    # 10 runes at 30 Exalted each; an Exalted is 1/145.5 Divine at Dawn's last hour.
    status, answer = call(f"{both_server}/api/trade", {"item": RUNE, "side": "buy", "units": 10, "price": 30, "market": "exalted"})
    assert status == 200 and answer["trade"]["price"] == pytest.approx(30 / 145.5, rel=1e-4)
    status, _ = call(f"{both_server}/api/order", {"item": RUNE, "side": "sell", "market": "exalted", "currency_units": 35,
                                                  "item_units": 1, "units": 10})
    assert status == 200
    ledger = call(f"{both_server}/api/ledger")[1]
    assert ledger["held"] == {RUNE: 10} and [o["market"] for o in ledger["orders"]] == ["exalted"]
    one, two = Ledger(tmp_path), Ledger(tmp_path, game=POE2)
    assert [t["item"] for t in one.trades(NEW)] == [ITEM] and one.orders(NEW) == []
    assert [t["item"] for t in two.trades(DAWN)] == [RUNE] and two.trades(NEW) == []
    # PoE 1 has no Exalted market: the same order there is refused, in its own words.
    switch(both_server, "poe1")
    status, answer = call(f"{both_server}/api/order", {"item": ITEM, "side": "sell", "market": "exalted",
                                                       "currency_units": 35, "item_units": 1, "units": 10})
    assert status == 400 and "chaos/divine" in answer["error"]


def test_a_window_that_shows_the_other_game_is_told_so_and_writes_nothing(both_server, tmp_path):
    """A hideout window that has not yet heard of the switch still means PoE 1: its order must not
    land in PoE 2's ledger."""
    switch(both_server, "poe2")
    stale = {GAME_HEADER: "poe1"}
    status, answer = call(f"{both_server}/api/trade", {"item": ITEM, "side": "buy", "units": 10, "price": 9}, headers=stale)
    assert status == 409 and answer["game"] == "poe2" and "PoE 2" in answer["error"]
    assert call(f"{both_server}/api/desk", headers=stale)[0] == 409
    assert Ledger(tmp_path).trades(NEW) == [] and Ledger(tmp_path, game=POE2).trades(DAWN) == []
    assert call(f"{both_server}/api/desk", headers={GAME_HEADER: "poe2"})[0] == 200


def test_a_request_finishes_on_the_game_it_began_on(both_root, tmp_path):
    """A thread held to PoE 1 reads PoE 1's desk and ledger even after the desk was switched."""
    app = App(both_root, sync=False)
    app.ledger = Ledger(tmp_path)
    app._ledgers["poe2"] = Ledger(tmp_path, game=POE2)
    release = app.on("poe1")
    try:
        app._active = "poe2"  # the switch, made by another request meanwhile
        assert app.realm == "poe1" and app.desk().league == NEW and app.ledger.game.realm == "poe1"
    finally:
        release()
    assert app.realm == "poe2" and app.desk().league == DAWN and app.ledger.game is POE2


def test_no_switch_during_a_rehearsal_and_an_unknown_game_is_refused(both_server):
    assert call(f"{both_server}/api/rehearsal", {"league": NEW, "start_day": 1})[0] == 200
    status, answer = switch(both_server, "poe2")
    assert status == 409 and answer["error"] == "Stop the practice to change game."
    assert call(f"{both_server}/api/status")[1]["game"] == "poe1"
    assert switch(both_server, "poe3")[0] == 400


def test_the_chosen_game_outlives_a_restart_and_poe1s_ledger_is_untouched(both_root, tmp_path):
    """The choice is one setting in PoE 1's ledger. PoE 2's trades go to a file of its own, made when
    the game is first shown; nothing else is written to desk.sqlite."""
    root = shutil.copytree(both_root, tmp_path / "data")
    first = App(root, sync=False)
    first.ledger.add_trade(NEW, ITEM, "buy", 10, 9)
    assert not ledger_file(root, "poe2").exists()
    first.set_game("poe2")
    first.ledger.add_trade(DAWN, RUNE, "buy", 1, 0.2)
    assert ledger_file(root, "poe2").exists()
    again = App(root, sync=False)
    assert again.realm == "poe2" and again.default_league() == DAWN
    db = sqlite3.connect(ledger_file(root))
    assert db.execute("SELECT item FROM trades").fetchall() == [(ITEM,)]
    assert db.execute("SELECT key, value FROM settings").fetchall() == [("game", '"poe2"')]
    with pytest.raises(ApiError):
        again.set_game("nope")


def test_a_poe2_rehearsal_practises_in_divines(both_server):
    switch(both_server, "poe2")
    status, banner = call(f"{both_server}/api/rehearsal", {"league": DUSK, "start_day": 2})
    assert status == 200
    # The practice purse is 1,000 PoE 1 Chaos' worth: 5 Divines. Holding Divines makes nothing.
    result = call(f"{both_server}/api/rehearsal")[1]["result"]
    assert result["bankroll"] == 5.0 and result["divine_then"] == 1.0 and result["hold_divines"] == 0
    assert call(f"{both_server}/api/desk")[1]["summary"]["league"] == DUSK
    assert call(f"{both_server}/api/trade", {"item": RUNE, "side": "buy", "units": 5, "price": 20, "market": "exalted"})[0] == 200
    # The practice trade is in the practice file, counted in Divines at the practice hour's rate.
    trades = call(f"{both_server}/api/ledger")[1]["trades"]
    assert len(trades) == 1 and 0.2 < trades[0]["price"] < 0.35


# The orders table as the desk made it before it knew PoE 2: no Exalted market.
OLD_ORDERS = """CREATE TABLE orders(
    id INTEGER PRIMARY KEY, league TEXT NOT NULL, item TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')), market TEXT NOT NULL CHECK(market IN ('chaos','divine')),
    currency_units INTEGER NOT NULL CHECK(currency_units > 0), item_units INTEGER NOT NULL CHECK(item_units > 0),
    units REAL NOT NULL CHECK(units > 0), filled REAL NOT NULL DEFAULT 0, gold REAL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','part-filled','filled','cancelled','closed')),
    created INTEGER NOT NULL, updated INTEGER NOT NULL)"""
OLD_ROW = "INSERT INTO orders(league, item, side, market, currency_units, item_units, units, created, updated) " \
          "VALUES ('Old', 'x', 'buy', 'chaos', 3, 1, 10, 1, 1)"


def old_file(path):
    con = sqlite3.connect(path)
    con.execute(OLD_ORDERS)
    con.execute(OLD_ROW)
    con.commit()
    con.close()


def test_a_practice_file_left_by_an_earlier_version_takes_an_exalted_order(both_server, tmp_path):
    """The practice file is one for both games, and one made before PoE 2 has no Exalted market in its
    orders table. A rehearsal starts on a new file, so the old table cannot refuse the order."""
    old_file(tmp_path / "rehearsal.sqlite")
    switch(both_server, "poe2")
    assert call(f"{both_server}/api/rehearsal", {"league": DAWN})[0] == 200
    status, _ = call(f"{both_server}/api/order", {"league": DAWN, "item": RUNE, "side": "buy", "market": "exalted",
                                                  "item_units": 1, "currency_units": 30, "units": 10})
    assert status == 200
    orders = call(f"{both_server}/api/ledger")[1]["orders"]
    assert [(o["market"], o["units"]) for o in orders] == [("exalted", 10)], "and the old file's order is gone"


def test_a_ledger_made_by_an_earlier_version_opens_as_it_is(tmp_path):
    """PoE 1's ledger file is never migrated: its orders table keeps the two markets it was made with,
    which are all PoE 1 has. An Exalted order is refused by the ledger in words, not by the table."""
    old_file(ledger_file(tmp_path))
    ledger = Ledger(tmp_path)
    assert [o["market"] for o in ledger.orders("Old")] == ["chaos"]
    ledger.add_order("Old", "x", "sell", "divine", 2, 5, 10)
    with pytest.raises(ValueError, match="market chaos/divine"):
        ledger.add_order("Old", "x", "buy", "exalted", 2, 5, 10)
    table = sqlite3.connect(ledger.path).execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0]
    assert "'exalted'" not in table, "the old table was left as it was"


def test_an_icon_is_the_game_its_address_names_not_the_game_shown(both_server, tmp_path, monkeypatch):
    """Both games have a Chaos Orb under one item id and draw it differently. A picture has no header to
    name its game and a browser keeps it for a week, so the address names the game; without one it is
    PoE 1's, whatever the desk shows."""
    import urllib.request
    from pathlib import Path

    from vaalstreet import items, paths, server
    from vaalstreet.games import CHAOS

    art, load = {"poe1": "Art/One/Chaos", "poe2": "Art/Two/Chaos"}, items.load
    monkeypatch.setattr(items, "load", lambda root, realm: load(root, realm) | {CHAOS: {"art": art[realm]}})
    # Not the shared archive's folder.
    monkeypatch.setattr(server, "icons_dir", lambda root, realm="poe1": paths.icons_dir(tmp_path, realm))
    for realm, path in art.items():  # already on disk, so nothing is asked of the network
        kept = paths.icons_dir(tmp_path, realm) / (path.replace("/", "_") + Path(items.ICON_URLS[realm]).suffix)
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(realm.encode())

    def icon(query: str) -> bytes:
        with urllib.request.urlopen(f"{both_server}/icon?id={urllib.parse.quote(CHAOS, safe='')}{query}") as response:
            return response.read()

    for shown in ("poe2", "poe1"):
        switch(both_server, shown)
        assert icon("") == b"poe1" and icon("&game=poe2") == b"poe2" and icon("&game=poe1") == b"poe1"
    with pytest.raises(urllib.error.HTTPError):
        icon("&game=poe3")


# ------------------------------------------------------------------ the sync round
def offline(app, monkeypatch, missing):
    """A sync round that downloads nothing: `missing(realm, start)` says which hours a game lacks, or raises."""
    from vaalstreet import server

    monkeypatch.setattr(server.items, "is_current", lambda *a, **k: True)
    monkeypatch.setattr(server.archive, "latest_published", lambda: 0)
    monkeypatch.setattr(server.archive, "have", lambda *a, **k: set())
    monkeypatch.setattr(server.archive, "missing", lambda root, realm, start, newest: missing(realm, start))
    monkeypatch.setattr(app, "_warm", lambda: None)
    return server


def both_app(both_root, tmp_path) -> App:
    app = App(both_root, sync=False)
    app.ledger = Ledger(tmp_path)
    app._ledgers["poe2"] = Ledger(tmp_path, game=POE2)
    return app


def test_a_full_history_download_that_failed_is_tried_again(both_root, tmp_path, monkeypatch):
    """"Download full history" is a request the player made. A round in which it failed does not
    end it: the next round starts from the game's first hour again."""
    app, starts, down = both_app(both_root, tmp_path), [], [True]

    def missing(realm, start):
        if realm == "poe1":
            starts.append(start)
            if down[0]:
                raise OSError("no network")
        return []

    server = offline(app, monkeypatch, missing)
    first = server.archive.FIRST_HOUR["poe1"]
    app.request_sync(backfill=True)
    app.sync_once()
    assert starts == [first] and app.sync_state["error"] == "no network" and app._backfill.is_set()
    down[0] = False
    app.sync_once()
    assert starts == [first, first] and app.sync_state["error"] is None and not app._backfill.is_set()
    app.sync_once()
    assert starts[2] != first, "done once, it is an hourly sync again"


def test_a_full_history_download_asked_for_during_the_other_games_turn_is_not_lost(both_root, tmp_path, monkeypatch):
    app, starts = both_app(both_root, tmp_path), []

    def missing(realm, start):
        if realm == "poe1":
            starts.append(start)
        elif not starts[1:]:
            app.request_sync(backfill=True)  # the click arrives while the round is on PoE 2
        return []

    server = offline(app, monkeypatch, missing)
    first = server.archive.FIRST_HOUR["poe1"]
    app.sync_once()
    assert starts[0] != first and app._backfill.is_set(), "this round's PoE 1 turn was over: the request waits"
    app.sync_once()
    assert starts[1] == first and not app._backfill.is_set()


def test_the_other_games_failed_sync_is_a_hint_and_holds_nothing_back(both_root, tmp_path, monkeypatch):
    """The desk shows PoE 1 and PoE 2's servers are down. PoE 1's line stays as it is, and `error`,
    which holds back the reach to the league's start, is about the game on screen only. After the
    switch PoE 2 is the game on screen, and its failure is the error."""
    app = both_app(both_root, tmp_path)

    def missing(realm, start):
        if realm == "poe2":
            raise OSError("no answer")
        return []

    offline(app, monkeypatch, missing)
    app.sync_once()
    state = app.api_status({})["sync"]
    assert (state["error"], state["other_error"], state["message"]) == (None, "PoE 2: no answer", "Up to date")
    app.set_game("poe2")
    app.sync_once()
    state = app.api_status({})["sync"]
    assert (state["error"], state["other_error"], state["message"]) == ("no answer", None, "Sync failed")


def test_what_follows_a_sync_round_stays_on_the_game_it_began_on(both_root, tmp_path, monkeypatch):
    """The fee table and the reach to the league's start take a while, and the player may switch game
    meanwhile. They finish on the game they began on, as a request does."""
    from vaalstreet import server

    app, asked = both_app(both_root, tmp_path), []
    monkeypatch.setattr(app, "refresh_ninja", lambda: setattr(app, "_active", "poe2"))  # the switch, mid-way
    monkeypatch.setattr(server.fees, "due", lambda root, realm, league, now: asked.append((realm, league)) or False)
    monkeypatch.setattr(app, "_reach_league_start", lambda: asked.append(app.realm) or False)
    assert app._after_sync() is False
    assert asked == [("poe1", NEW), "poe1"], "PoE 1's table is asked about PoE 1's league"
    assert app.realm == "poe2", "and the thread is let go afterwards"


def test_the_other_games_new_hour_leaves_a_practice_alone(both_root, tmp_path, monkeypatch):
    """A practice runs in the game on screen. Its connection and desks are built again when that
    game's archive changes, not when the other game's does."""
    app, resets = both_app(both_root, tmp_path), []
    app.start_rehearsal({"league": NEW, "start_day": 1})
    try:
        monkeypatch.setattr(app.rehearsal, "reset_data", lambda: resets.append(app.realm))
        generation = app._generation
        release = app.on("poe2")
        app._invalidate()
        release()
        assert resets == [] and app._generation == generation
        app._invalidate()
        assert resets == ["poe1"] and app._generation == generation + 1
    finally:
        app.stop_rehearsal()
