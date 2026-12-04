"""The desk's slow answers: worked out once, kept for their hour, and ready before a page asks.

None of this may change an answer. Each test states the property that makes the shortcut safe:
the replay's model does not depend on the share of the flow, a league book never looks at the
archive again, a practice hour gets a book of its own, and a new hour is shown only after its desk
is ready.
"""

from __future__ import annotations

import json
import shutil
import threading
import time

import numpy as np
import pytest

from conftest import HOUR, ITEM, NEW, OLD, all_hours, write_raw
from vaalstreet import backtest, db
from vaalstreet.desk import PATIENCE, Desk
from vaalstreet.ingest import ingest
from vaalstreet.leagues import LeagueBook
from vaalstreet.ledger import Ledger
from vaalstreet.once import Once
from vaalstreet.panel import rolling_weighted_quantile, rolling_weighted_quantiles
from vaalstreet.server import ASKED_KEPT, App


def _plain(x):
    """JSON round trip, so NaN/None and tuple/list differences do not hide or fake a mismatch."""
    return json.loads(json.dumps(x, default=str, sort_keys=True))


def _app(root, tmp_path) -> App:
    app = App(root, sync=False)
    app.ledger = Ledger(tmp_path)
    return app


# ------------------------------------------------------------------- once
def test_two_callers_at_the_same_moment_share_one_computation():
    once, store, calls = Once(), {}, []
    started, release = threading.Event(), threading.Event()

    def slow():
        calls.append(1)
        started.set()
        release.wait(5)
        return "answer"

    got = []
    first = threading.Thread(target=lambda: got.append(once(store, "k", slow)))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: got.append(once(store, "k", slow)))
    second.start()
    # A question nobody is working on does not wait for the slow one.
    assert once(store, "other", lambda: 2) == 2
    release.set()
    first.join(5)
    second.join(5)
    assert got == ["answer", "answer"] and len(calls) == 1


def test_an_answer_that_fails_is_not_kept():
    once, store = Once(), {}

    def broken():
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        once(store, "k", broken)
    assert "k" not in store
    assert once(store, "k", lambda: 3) == 3 and store == {"k": 3}


def test_answers_that_share_a_lock_wait_for_one_another():
    """The replays of two shares are different answers built from one model, so they take one lock."""
    once, store, running, most = Once(), {}, [0], [0]

    def make():
        running[0] += 1
        most[0] = max(most[0], running[0])
        time.sleep(0.05)
        running[0] -= 1
        return 1

    threads = [threading.Thread(target=once, args=(store, key, make, "model")) for key in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert set(store) == {"a", "b", "c"} and most[0] == 1


# ----------------------------------------------------------------- replay
def test_several_levels_from_one_sort_are_the_levels_asked_one_at_a_time():
    """Known answer: exactly the same arrays, NaN for NaN. The levels are quantiles of the same windows."""
    rng = np.random.default_rng(7)
    a = rng.normal(size=(120, 9))
    a[rng.random(a.shape) < 0.3] = np.nan
    w = rng.random(a.shape) * (rng.random(a.shape) > 0.1)
    qs = [level for reach in PATIENCE for level in (reach, 1 - reach)]
    together = rolling_weighted_quantiles(a, w, 48, qs, min_count=12)
    assert len(together) == len(qs)
    for q, level in zip(qs, together):
        np.testing.assert_array_equal(level, rolling_weighted_quantile(a, w, 48, q, min_count=12))
    assert np.isfinite(together[0]).any() and np.isnan(together[0]).any(), "not an empty comparison"


@pytest.mark.parametrize("root_name", ["archive_root", "flat_root"])
def test_a_second_share_borrows_the_model_and_changes_no_answer(root_name, request, monkeypatch):
    """The replay's model (fair values, each market's levels, the resting stock) does not depend on the
    share of the flow. Known answers: a desk asked for 10% and then 1% gives for 1% exactly what a desk
    asked for 1% alone gives, and the other way round; and the second share sorts no window. (On this
    archive 1,000 Chaos fills at 10% of the flow and not at 1%, so the two replays differ on every item.)"""
    root = request.getfixturevalue(root_name)
    con = db.connect(root)
    try:
        both, alone = Desk.build(con, NEW, root=root), Desk.build(con, NEW, root=root)
        first = both.replay(0.1)
        sorts = []
        real = backtest.rolling_weighted_quantiles
        monkeypatch.setattr(backtest, "rolling_weighted_quantiles", lambda *a, **k: sorts.append(1) or real(*a, **k))
        second = both.replay(0.01)
        assert not sorts, "the second share fitted the levels again"
        monkeypatch.undo()
        assert _plain(sorted(map(str, second.items()))) == _plain(sorted(map(str, alone.replay(0.01).items())))
        assert _plain(sorted(map(str, alone.replay(0.1).items()))) == _plain(sorted(map(str, first.items())))
        assert first and all(second[key] != first[key] for key in first), "not an empty comparison"
        # The plans read the replay, so they agree too, purse and all.
        assert _plain(both.flips(share=0.01, min_margin=0.0, bankroll=5000)) == _plain(
            alone.flips(share=0.01, min_margin=0.0, bankroll=5000))
    finally:
        con.close()


def test_the_replay_sorts_each_markets_windows_once(con, archive_root, monkeypatch):
    """Seven levels a market, two markets: two sorts for the whole replay, where there were fourteen."""
    desk = Desk.build(con, NEW, root=archive_root)
    asked = []
    real = backtest.rolling_weighted_quantiles
    monkeypatch.setattr(backtest, "rolling_weighted_quantiles",
                        lambda a, w, window, qs, **k: asked.append(list(qs)) or real(a, w, window, qs, **k))
    desk.replay()
    assert len(asked) == len(desk.game.legs) == 2
    assert all(sorted(qs) == sorted({level for reach in PATIENCE for level in (reach, 1 - reach)}) for qs in asked)


def test_the_page_and_the_sync_thread_work_a_replay_out_once(con, archive_root, monkeypatch):
    """Two threads that ask for the same replay at the same moment make twelve runs, not twenty-four."""
    desk = Desk.build(con, NEW, root=archive_root)
    runs, real = [], backtest.Simulation.run

    def run(self, *args, **kwargs):
        runs.append(1)
        time.sleep(0.01)  # long enough for the other thread to arrive
        return real(self, *args, **kwargs)

    monkeypatch.setattr(backtest.Simulation, "run", run)
    got = []
    threads = [threading.Thread(target=lambda: got.append(desk.replay())) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(runs) == len(desk.game.plans) * len(PATIENCE) and got[0] is got[1]


# ----------------------------------------------------------------- league
def test_the_league_answer_is_kept_by_its_book_and_made_again_for_a_new_hour(archive_root, tmp_path, monkeypatch):
    app = _app(archive_root, tmp_path)
    q = {"horizon": "7", "unit": "divine"}
    first = _plain(app.api_league(q))
    queries, real = [], LeagueBook._rows
    monkeypatch.setattr(LeagueBook, "_rows", lambda self, *a, **k: queries.append(1) or real(self, *a, **k))
    assert _plain(app.api_league(q)) == first and not queries, "the second ask read the archive again"
    other = _plain(app.api_league({"horizon": "3", "unit": "chaos"}))
    assert other != first and queries, "another question is another answer"
    # Each part is kept by what it depends on: the launch day and the meta shifts, which are most of the
    # work, know nothing of the horizon or the unit, so another horizon asks only for its playbook.
    assert other["launch"] == first["launch"] and other["meta"] == first["meta"]
    assert other["playbook"] != first["playbook"] and other["standing"] != first["standing"]
    asked, real_keep = [], LeagueBook.remember
    monkeypatch.setattr(LeagueBook, "remember", lambda self, key, make: real_keep(
        self, key, lambda: asked.append(key[0]) or make()))
    assert _plain(app.api_league({"horizon": "14", "unit": "divine"}))["playbook"] != first["playbook"]
    assert asked == ["playbook"]
    monkeypatch.setattr(LeagueBook, "remember", real_keep)
    book = app.book()
    app._invalidate()  # a new hour
    queries.clear()
    assert app.book() is not book
    assert _plain(app.api_league(q)) == first and queries, "the new hour's book answers for itself"
    assert first["playbook"]["items"] and first["launch"], "not an empty comparison"


def test_a_practice_hour_never_reads_an_answer_kept_for_another_hour(archive_root, tmp_path):
    """Causality. A rehearsal builds a book for every practice hour, on a connection that ends at that
    hour, so nothing a book keeps can come from a later hour, or stay from an earlier one. Known answer:
    after each step, every league answer equals the one a new book that ends at that hour gives."""
    app = _app(archive_root, tmp_path)
    live = _plain(app.api_league({}))  # the live book has its answers kept before the rehearsal starts
    app.start_rehearsal({"league": OLD, "start_day": 3})
    try:
        seen = []
        for _ in range(3):
            hour = app.rehearsal.hour
            bounded = db.connect(archive_root, until=hour)
            try:
                fresh = LeagueBook(bounded)
                for q in ({}, {"horizon": "3", "unit": "chaos"}):
                    assert _plain(app.api_league(q)) == _plain(App._league(fresh, OLD, q))
                    assert _plain(app.api_league(q)) == _plain(App._league(fresh, OLD, q)), "asked twice"
                assert _plain(app.api_cross_league({})) == _plain(fresh.cross_league(OLD))
                assert _plain(app.api_curve({"id": ITEM})) == _plain({"curve": fresh.curve(ITEM, max_day=90)})
                assert app.api_desk({})["summary"]["league_day"] == fresh.day_of(OLD)
            finally:
                bounded.close()
            seen.append(_plain(app.api_league({})))
            app.rehearsal.step(30)
        assert seen[0] != seen[1] != seen[2], "not an empty comparison: the answer moves with the practice hour"
        assert all(s != live for s in seen)
    finally:
        app.stop_rehearsal()
    assert _plain(app.api_league({})) == live, "back on the live market"


# ---------------------------------------------------------------- new hour
@pytest.fixture()
def growing_root(archive_root, tmp_path):
    """An archive that ends two hours early, and a function that puts the last two hours on disk."""
    hours = all_hours()
    root = tmp_path / "data"
    write_raw(root, hours[:-2])
    shutil.copytree(archive_root / "items", root / "items")
    ingest(root, log=None)

    def publish():
        write_raw(root, hours)
        ingest(root, log=None)

    return root, publish, hours[-1]


def test_a_new_hour_is_shown_only_when_its_answers_are_ready(growing_root, archive_root, tmp_path, monkeypatch):
    """Pages read the last hour's desk until the new one is built and warmed; then both change in one
    step with the generation. Known answers: while the new desk is prepared, the generation and the
    desk a page gets are the old ones; afterwards the first requests add nothing to what the desk and
    the book keep; and every answer equals the one a desk started on the finished archive gives."""
    root, publish, last = growing_root
    app = _app(root, tmp_path / "ledger")
    asked = {"share": "0.01", "bankroll": "5000", "min_margin": "0.03"}
    app.api_flips(asked)  # what the page asked for last: the next hour is warmed for it too
    app.api_league({"horizon": "3", "unit": "chaos"})
    old_desk, old_gen = app.desk(), app._generation
    assert old_desk.as_of == last - 2 * HOUR

    during, real = {}, app._warm_on

    def warm_on(desk, book):
        real(desk, book)
        during.update(generation=app._generation, desk=app.desk(), new=desk.as_of, warmed=set(desk._replays))

    monkeypatch.setattr(app, "_warm_on", warm_on)
    publish()
    app._refresh()
    assert during == {"generation": old_gen, "desk": old_desk, "new": last, "warmed": {(0.1, 7), (0.01, 7)}}
    desk, book = app.desk(), app.book()
    assert app._generation == old_gen + 1 and desk is not old_desk and desk.as_of == last

    kept = (set(desk._replays), set(desk._cache), set(book._answers))
    answers = {
        "desk": app.api_desk({}), "flips": app.api_flips({}), "flips_asked": app.api_flips(asked),
        "arbitrage": app.api_arbitrage({}), "league": app.api_league({"horizon": "7", "unit": "divine"}),
        "league_asked": app.api_league({"horizon": "3", "unit": "chaos"}), "ledger": app.api_ledger({}),
        "item": app.api_item({"id": ITEM}),
    }
    assert (set(desk._replays), set(desk._cache), set(book._answers)) == kept, "a first request still had work to do"
    assert app.desk() is desk and app.book() is book

    fresh = _app(archive_root, tmp_path / "fresh")
    want = {
        "desk": fresh.api_desk({}), "flips": fresh.api_flips({}), "flips_asked": fresh.api_flips(asked),
        "arbitrage": fresh.api_arbitrage({}), "league": fresh.api_league({"horizon": "7", "unit": "divine"}),
        "league_asked": fresh.api_league({"horizon": "3", "unit": "chaos"}), "ledger": fresh.api_ledger({}),
        "item": fresh.api_item({"id": ITEM}),
    }
    for name in answers:
        assert _plain(answers[name]) == _plain(want[name]), name
    assert answers["flips"]["flips"] and answers["league"]["playbook"]["items"], "not an empty comparison"


def test_a_new_hour_still_arrives_when_its_desk_cannot_be_prepared(growing_root, tmp_path, monkeypatch, capsys):
    """Preparing is a convenience. If it fails, the old desk is dropped as before and a page builds the new one."""
    root, publish, last = growing_root
    app = _app(root, tmp_path / "ledger")
    old_desk, old_gen = app.desk(), app._generation

    def broken():
        raise RuntimeError("cannot prepare")

    monkeypatch.setattr(app, "_prepare", broken)
    publish()
    app._refresh()
    assert "cannot prepare" in capsys.readouterr().err
    assert app._generation == old_gen + 1
    assert app.desk() is not old_desk and app.desk().as_of == last


def test_a_refresh_during_a_rehearsal_prepares_the_live_desk_with_the_real_ledger(growing_root, tmp_path):
    """The sync works on the live market whatever is being practised: the desk it prepares is the live
    league's at the newest hour, and the practice desk and the practice ledger stay what they were."""
    root, publish, last = growing_root
    app = _app(root, tmp_path / "ledger")
    real = app.ledger
    app.start_rehearsal({"league": OLD, "start_day": 3})
    try:
        hour = app.rehearsal.hour
        publish()
        app._refresh()  # from this thread, which is not marked as the sync thread
        assert app.desk().league == OLD and app.desk().as_of == hour and app.ledger is not real
        assert not getattr(app._thread, "live", False), "the thread is left as it was"
        assert set(app._desks) == {NEW} and app._desks[NEW].as_of == last
        assert (0.1, 7) in app._desks[NEW]._replays
    finally:
        app.stop_rehearsal()
    assert app.desk().as_of == last and app.ledger is real


def test_a_long_download_prepares_only_its_last_chunk(archive_root, tmp_path, monkeypatch):
    """A backfill indexes 48 hours at a time. Each chunk is shown at once, as before; only the last one,
    which is the whole of an hourly sync, waits for its desk to be ready. The hours here are PoE 1's;
    the other game, which every round of the sync looks at too, has nothing new."""
    from vaalstreet import server

    app = _app(archive_root, tmp_path)
    monkeypatch.setattr(server.items, "is_current", lambda *a, **k: True)
    monkeypatch.setattr(server.archive, "latest_published", lambda: 0)
    monkeypatch.setattr(server.archive, "have", lambda *a, **k: set())
    monkeypatch.setattr(server.db, "has_data", lambda *a, **k: True)
    monkeypatch.setattr(app, "_warm", lambda: None)
    monkeypatch.setattr(server.archive, "archive_hours", lambda root, realm, chunk, **k: len(chunk))
    monkeypatch.setattr(server, "ingest", lambda *a, **k: None)
    steps = []
    monkeypatch.setattr(app, "_refresh", lambda: steps.append("prepared"))
    monkeypatch.setattr(app, "_invalidate", lambda *a: steps.append("shown at once"))
    for hours, want in ((1, ["prepared"]), (48, ["prepared"]), (49, ["shown at once", "prepared"]),
                        (130, ["shown at once", "shown at once", "prepared"])):
        steps.clear()
        monkeypatch.setattr(server.archive, "missing",
                            lambda root, realm, *a, hours=hours, **k: list(range(hours)) if realm == "poe1" else [])
        app.sync_once()
        assert steps == want and app.sync_state["error"] is None


def test_the_desk_remembers_the_newest_question_of_each_kind(archive_root, tmp_path):
    """What a page asked last is warmed for the next hour: one question per answer and set of settings,
    the newest, without the league (a new hour is warmed for the league the desk opens on)."""
    app = _app(archive_root, tmp_path)
    app.api_flips({"share": "0.2", "bankroll": "5000", "limit": "40"})
    app.api_flips({"share": "0.3", "bankroll": "700", "league": NEW})
    app.api_flips({"share": "0.3", "kind": "cross"})
    app.api_item({"id": ITEM, "share": "0.3", "hours": "48"})
    assert sorted(app._asked.values(), key=str) == sorted([
        ("flips", {"share": "0.3", "bankroll": "700"}), ("flips", {"share": "0.3", "kind": "cross"}),
        ("item", {"share": "0.3"})], key=str)
    for i in range(40):  # a page that asks in many shapes never grows the list without end
        app.api_flips({"share": "0.1", f"x{i}": "1"})
    assert len(app._asked) == ASKED_KEPT
