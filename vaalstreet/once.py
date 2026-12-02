"""Work an answer out once, however many ask for it at the same moment.

The desk remembers its slow answers for the hour they belong to: a league's flip plans with their
replays, the round trips, the league-start analytics. Remembering alone is not enough. A page asks
for several of them in one go, and the sync thread works the same ones out ahead of time, so two
threads often want the same answer while neither has it yet. Without a lock both compute it, and
because Python runs one of them at a time, each then takes twice as long.

`Once` gives every question its own lock. The first caller computes, the others wait for that
answer, and a question nobody is working on never waits for another one. An answer that fails is
not kept, so the next caller tries again.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Hashable


class Once:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[Hashable, threading.Lock] = {}

    def __call__(self, store: dict, key: Hashable, make: Callable[[], Any], lock: Hashable | None = None) -> Any:
        """`store[key]`, computed with `make()` if it is not there yet.

        `lock` names the lock to wait on when it should be wider than the key: answers that are built
        from one shared piece of work (the replays of every share use one fitted model) take the same
        lock, so that work is not started twice either.
        """
        try:
            return store[key]
        except KeyError:
            pass
        name = key if lock is None else lock
        with self._guard:
            waiting = self._locks.setdefault(name, threading.Lock())
        with waiting:
            if key not in store:
                store[key] = make()
            return store[key]
