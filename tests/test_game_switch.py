"""One desk, two games: the desk shows one at a time, and each has its own archive and ledger.

`both_root` holds PoE 1's New league (tests/conftest.py) and the PoE 2 archive (tests/poe2.py).
"""

from __future__ import annotations

import shutil
import sqlite3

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
    assert status == 409 and answer["error"] == "End the rehearsal before you switch games."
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
