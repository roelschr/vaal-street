"""The count round: which stash lines were counted since the last snapshot, decided by one rule from stored times.

A line is counted when it was set after the league's last snapshot (`wealth.recounted`); before the first
snapshot every line is. Most tests run on a clock the test sets, so every time below is a known answer.
"""

from __future__ import annotations

import pytest

from conftest import CARD, HOUR, ITEM, NEW, OLD, OTHER, call
from vaalstreet import wealth
from vaalstreet.desk import Desk
from vaalstreet.ledger import Ledger


@pytest.fixture(scope="module")
def desk(archive_root):
    from vaalstreet.db import connect

    con = connect(archive_root)
    yield Desk.build(con, NEW, root=archive_root)
    con.close()


@pytest.fixture()
def clocked(tmp_path):
    now = [1_000_000]
    return Ledger(tmp_path, clock=lambda: now[0]), now


def test_no_snapshot_yet_every_line_is_counted(clocked):
    ledger, now = clocked
    ledger.set_stash_many(NEW, {ITEM: 10, CARD: 2})
    state = wealth.count_round(ledger, NEW)
    assert state["since"] is None and state["snapshot"] is None and state["stale"] == []
    assert (state["lines"], state["counted"]) == (2, 2)
    assert wealth.recounted(0, None) and wealth.recounted(5, 4) and not wealth.recounted(4, 4)


def test_a_line_set_before_the_snapshot_is_not_recounted_until_set_again(clocked, desk):
    """Orb set at 1,000,000 and card at +60; snapshot at +120. Both are not recounted, the orb first (it waited
    longer). At +300 the card is set to the units it already holds: counted. A new snapshot at +400 starts
    the round again: the card is not recounted any more than the orb."""
    ledger, now = clocked
    ledger.set_stash(NEW, ITEM, 10)
    now[0] += 60
    ledger.set_stash(NEW, CARD, 2)
    now[0] += 60
    first = wealth.take(ledger, desk)
    assert ledger.snapshot(first)["t"] == 1_000_120
    assert wealth.count_round(ledger, NEW)["stale"] == [ITEM, CARD]
    now[0] += 180
    ledger.set_stash(NEW, CARD, 2)
    state = wealth.count_round(ledger, NEW)
    assert state["stale"] == [ITEM] and state["counted"] == 1 and state["since"] == 1_000_120
    assert ledger.stash(NEW) == {ITEM: 10, CARD: 2}
    now[0] += 100
    wealth.take(ledger, desk, left="keep")
    assert wealth.count_round(ledger, NEW)["stale"] == [ITEM, CARD]


def test_same_second_stamps_still_say_which_came_first(clocked, desk):
    """The clock stands still. A line set in the snapshot's own second after it is stamped a second later, so it
    is counted; a snapshot taken after that line is stamped no earlier than it, so the line is in its round."""
    ledger, now = clocked
    ledger.set_stash(NEW, ITEM, 10)
    first = wealth.take(ledger, desk)
    ledger.set_stash(NEW, CARD, 1)  # the same second as the snapshot, but after it
    assert ledger.stash_counted(NEW)[CARD] == ledger.snapshot(first)["t"] + 1
    assert wealth.count_round(ledger, NEW)["stale"] == [ITEM]
    second = wealth.take(ledger, desk, left="keep")
    assert ledger.snapshot(second)["t"] == now[0] + 1 and ledger.snapshot(second)["not_recounted"] == 1
    assert wealth.count_round(ledger, NEW)["stale"] == [ITEM, CARD]
    ledger.set_stash_many(NEW, {ITEM: 10, CARD: 1})  # a pasted list in that second counts too
    assert wealth.count_round(ledger, NEW)["stale"] == []


def test_leagues_do_not_mix(clocked, desk):
    ledger, now = clocked
    ledger.set_stash(NEW, ITEM, 10)
    ledger.set_stash(OLD, ITEM, 5)
    now[0] += 10
    wealth.take(ledger, desk)  # a snapshot of New only
    assert wealth.count_round(ledger, NEW)["stale"] == [ITEM]
    old = wealth.count_round(ledger, OLD)
    assert old["since"] is None and old["stale"] == [] and old["counted"] == 1


def test_still_right_and_gone_touch_only_lines_still_not_recounted(clocked, desk):
    ledger, now = clocked
    ledger.set_stash_many(NEW, {ITEM: 10, CARD: 2, OTHER: 7})
    now[0] += 10
    wealth.take(ledger, desk)
    since = wealth.count_round(ledger, NEW)["since"]
    now[0] += 10
    ledger.set_stash(NEW, OTHER, 9)  # the stack check counted it a moment ago
    assert ledger.recount_stash(NEW, [ITEM, OTHER], since) == [ITEM], "the fresh count is not undone"
    assert ledger.stash(NEW) == {ITEM: 10, CARD: 2, OTHER: 9} and ledger.stash_counted(NEW)[ITEM] == now[0]
    assert ledger.recount_stash(NEW, [CARD, OTHER, "nope"], since, remove=True) == [CARD]
    assert ledger.stash(NEW) == {ITEM: 10, OTHER: 9} and wealth.count_round(ledger, NEW)["stale"] == []
    assert ledger.recount_stash(NEW, [], since) == []


def test_a_snapshot_with_lines_left_asks_and_does_what_it_is_told(clocked, desk):
    ledger, now = clocked
    ledger.set_stash_many(NEW, {ITEM: 10, CARD: 2})
    now[0] += 10
    wealth.take(ledger, desk)
    now[0] += 10
    ledger.set_stash(NEW, ITEM, 12)
    with pytest.raises(wealth.NotRecounted) as err:
        wealth.take(ledger, desk)
    assert err.value.items == [CARD] and len(ledger.snapshots(NEW)) == 1, "nothing stored before an answer"
    with pytest.raises(ValueError, match="keep or remove"):
        wealth.take(ledger, desk, left="maybe")
    now[0] += 10
    removed = ledger.snapshot(wealth.take(ledger, desk, left="remove"))
    assert set(removed["stash"]) == {ITEM} and removed["not_recounted"] == 0 and ledger.stash(NEW) == {ITEM: 12}
    # Removing the rest can empty the stash: after an earlier snapshot that is a snapshot worth nothing.
    now[0] += 10
    empty = ledger.snapshot(wealth.take(ledger, desk, left="remove"))
    assert empty["stash"] == {} and empty["stash_value"] == 0 and ledger.stash(NEW) == {}


def test_the_round_over_the_api(server):
    assert call(f"{server}/api/stash_round?league={NEW}")[1]["lines"] == 0
    call(f"{server}/api/stash", {"league": NEW, "item": ITEM, "units": 10})
    call(f"{server}/api/stash", {"league": NEW, "item": CARD, "units": 2})
    status, out = call(f"{server}/api/stash?league={NEW}")
    assert out["round"]["since"] is None and all(r["counted"] for r in out["rows"]) and out["last"] is None
    assert call(f"{server}/api/snapshot", {"league": NEW})[0] == 200
    first = call(f"{server}/api/stash_round?league={NEW}")[1]
    assert first["not_recounted"] == 2 and {r["name"] for r in first["stale"]} == {"Test Orb", "Test Card"}
    out = call(f"{server}/api/stash?league={NEW}")[1]
    assert not any(r["counted"] for r in out["rows"]) and out["last"]["value"] == out["total"]["value"]
    assert out["since_last"]["change"] == 0 and out["since_last"]["per_hour"] is None, "seconds old: no rate"
    # A copy in game, as the stack check sends it: the tally follows and the key changes.
    call(f"{server}/api/stash", {"league": NEW, "item": "Test Orb", "units": 10})
    second = call(f"{server}/api/stash_round?league={NEW}")[1]
    assert second["not_recounted"] == 1 and second["key"] != first["key"]
    # Recording a trade is not a count, and does not move the stash.
    call(f"{server}/api/trade", {"league": NEW, "item": CARD, "side": "sell", "units": 2, "price": 30})
    assert call(f"{server}/api/stash_round?league={NEW}")[1]["key"] == second["key"]
    status, out = call(f"{server}/api/stash", {"league": NEW, "recount": "unchanged", "items": [CARD, ITEM]})
    assert status == 200 and out["done"] == [CARD] and out["round"]["not_recounted"] == 0
    assert {r["id"]: r["units"] for r in out["rows"]} == {ITEM: 10, CARD: 2}
    assert call(f"{server}/api/stash", {"league": NEW, "recount": "maybe", "items": []})[0] == 400


def test_an_answer_for_the_rest_is_refused_when_the_round_has_moved(server):
    """A window answers for "the rest" as it showed them. A snapshot taken in another window in the
    meantime begins another round, in which every line waits again: the old answer is not for it."""
    call(f"{server}/api/stash", {"league": NEW, "item": ITEM, "units": 10})
    call(f"{server}/api/stash", {"league": NEW, "item": CARD, "units": 2})
    call(f"{server}/api/snapshot", {"league": NEW})
    call(f"{server}/api/stash", {"league": NEW, "item": ITEM, "units": 10})  # counted again: one line is left
    shown = call(f"{server}/api/stash_round?league={NEW}")[1]
    assert [r["id"] for r in shown["stale"]] == [CARD] and shown["snapshot"] is not None
    # Elsewhere: the rest is kept as it is and a snapshot is taken. Both lines wait to be counted now.
    assert call(f"{server}/api/snapshot", {"league": NEW, "left": "keep"})[0] == 200
    now = call(f"{server}/api/stash_round?league={NEW}")[1]
    assert now["not_recounted"] == 2 and now["snapshot"] != shown["snapshot"]
    for how in ("remove", "unchanged"):
        status, out = call(f"{server}/api/stash", {"league": NEW, "recount": how, "items": [CARD],
                                                   "snapshot": shown["snapshot"]})
        assert status == 409 and "snapshot was taken" in out["error"]
    after = call(f"{server}/api/stash_round?league={NEW}")[1]
    assert after["key"] == now["key"] and after["not_recounted"] == 2, "a refused answer changes nothing"
    # The same answer for the round the window now shows is taken, and one without a round as before.
    status, out = call(f"{server}/api/stash", {"league": NEW, "recount": "unchanged", "items": [CARD],
                                               "snapshot": now["snapshot"]})
    assert status == 200 and out["done"] == [CARD]
    status, out = call(f"{server}/api/stash", {"league": NEW, "recount": "remove", "items": [ITEM]})
    assert status == 200 and out["done"] == [ITEM] and [r["id"] for r in out["rows"]] == [CARD]
