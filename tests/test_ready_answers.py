"""The desk's slow answers: worked out once, and kept for their hour.

None of this may change an answer. Each test states the property that makes the shortcut safe:
the replay's model does not depend on the share of the flow.
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest

from conftest import NEW
from vaalstreet import backtest, db
from vaalstreet.desk import PATIENCE, PLAN_LEGS, Desk
from vaalstreet.once import Once
from vaalstreet.panel import rolling_weighted_quantile, rolling_weighted_quantiles


def _plain(x):
    """JSON round trip, so NaN/None and tuple/list differences do not hide or fake a mismatch."""
    return json.loads(json.dumps(x, default=str, sort_keys=True))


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
    legs = {leg for _, *legs in PLAN_LEGS for leg in legs}
    assert len(asked) == len(legs) == 2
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
    assert len(runs) == len(PLAN_LEGS) * len(PATIENCE) and got[0] is got[1]
