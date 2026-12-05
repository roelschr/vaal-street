"""The local desk: a loopback HTTP server over the analytics, plus a background sync.

Nothing leaves the machine except read-only requests to the public exchange
history, the item-name export and (optionally) item icons. The server binds to
127.0.0.1 only and has no accounts or tokens.
"""

from __future__ import annotations

import collections
import json
import math
import mimetypes
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

from vaalstreet import archive, basket, calibrate, check, db, export, fees, items, ninja, searchstring, wealth
from vaalstreet.desk import PATIENCE, Costs, Desk, _num, session_plan
from vaalstreet.games import DEFAULT, GAMES, Game
from vaalstreet.ingest import ingest
from vaalstreet.leagues import LeagueBook
from vaalstreet.ledger import SETTINGS, Ledger
from vaalstreet.paths import data_dir, icons_dir
from vaalstreet.rehearsal import DEFAULT_BANKROLL, PRACTICE_FILE, PracticeLedger, Rehearsal, league_hours

WEB = Path(__file__).parent / "web"
HOUR = 3600
PASTE_LIMIT = 200_000  # characters in a pasted stash list: thousands of lines, and far under the request limit
READINGS_KEPT = 10  # what came of the screen check's last presses, kept in memory only
ICON_RETRY_SECONDS = 7 * 86400  # a picture the icon address does not have is asked for again after a week
ICON_TIMEOUT = 4  # seconds to wait for a picture: a browser has few connections to the desk, shared with its questions
ICON_REST_SECONDS = 300  # an icon address that failed in any way but "no such picture" is left alone this long
ICON_BYTES = 1_000_000  # a picture is a few thousand bytes; anything near this is not one
SCREEN_STATES = ("waiting", "listening", "reading", "off")  # what the screen check says of itself
SCREEN_QUIET_SECONDS = 90  # it says so every 20 seconds; silent for this long, it is taken to be gone
SCREEN_WAIT_WARN_SECONDS = 600  # a first download takes minutes; waiting for market data longer is not normal
# A hideout window says it is open (a POST to /api/hideout) each time it looks for news, every 3 seconds
# (`SCREEN_LOOK_MS` and `watchScreen` in app.js), and says it closed when it closes. Not heard from for this long, it is taken to be closed:
# the backstop for a window that ended without a word. While one is open, Ctrl+C in game is read.
HIDEOUT_SECONDS = 15
# How many of the pages' last questions (their share of the flow, bankroll, filters) the desk keeps, so
# that the sync thread can work out the same answers for a new hour before any page asks. Memory only.
ASKED_KEPT = 12
# A window names the game it shows in this header on every request it makes for that game.
GAME_HEADER = "X-Vaal-Game"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class _Live:
    """What the desk holds of one game's live market: its connection, the desks built on it and the
    league book. Both games' are kept, so that a request made for one finishes on that one whatever
    game the desk is switched to meanwhile."""

    __slots__ = ("con", "desks", "book")

    def __init__(self) -> None:
        self.con, self.desks, self.book = None, {}, None


class App:
    """Shared state: one DuckDB over the Parquet files, cached desks, the ledger, the sync thread.

    The desk serves two games (`games.py`) and shows one at a time. Each game has its own archive,
    connection, desks, league book and ledger file; the sync thread keeps both archives current. A
    thread works on one game from start to end: a request on the game the desk showed when it
    arrived, the sync thread on each in turn (`realm`)."""

    def __init__(self, root: Path | None = None, *, sync: bool = True, bootstrap_days: int = 14,
                 ninja_base_url: str = ninja.DEFAULT_BASE_URL, fees_url: str = fees.DEFAULT_URL) -> None:
        self.root = root or data_dir()
        self.ninja_base_url = ninja_base_url
        self.fees_urls = dict(fees.URLS) | {DEFAULT: fees_url}
        self._fees_wait: dict[str, float] = {}
        self._icon_rest: dict[str, float] = {}  # icon host -> when it may be asked again; memory only
        self._icon_guard = threading.Lock()
        self._icon_turns: dict[Path, threading.Lock] = {}  # one request at a time for one picture
        self._ninja: ninja.Ninja | None = None
        # Kept apart from sync_state: a poe.ninja failure must not hold up the exchange sync.
        self.ninja_state = {"last_run": None, "league_id": None, "types": [], "errors": []}
        self._thread = threading.local()  # the sync thread marks itself: it always works on the live desk
        # PoE 1's ledger is opened at once, as it always was; another game's when the game is first shown.
        self._ledgers: dict[str, Ledger] = {DEFAULT: Ledger(self.root)}
        self._ledgers_lock = threading.Lock()
        self._lives = {realm: _Live() for realm in GAMES}
        stored = self._ledgers[DEFAULT].get("game")
        self._active = stored if stored in GAMES else DEFAULT  # the game the desk shows
        self.rehearsal: Rehearsal | None = None
        self.bootstrap_days = bootstrap_days
        self._lock = threading.RLock()
        self._generation = 0
        # Counts the changes made through the desk's write requests (orders, trades, the watchlist,
        # settings), from the page or the screen check, so every open window can redraw. Its own lock:
        # `_lock` is held for seconds while a league's desk is built.
        self._writes = 0
        self._writes_lock = threading.Lock()
        self.sync_state = {"running": False, "message": "idle", "last_run": None, "error": None, "other_error": None,
                           "backfill": False}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._backfill = threading.Event()
        # What came of the screen check's last presses, one sentence each, so the page can say it. In memory
        # only, and gone when the desk restarts.
        self._readings: collections.deque[dict] = collections.deque(maxlen=READINGS_KEPT)
        self._reading_id = 0
        self._screen_state: dict | None = None  # what the screen check last said of itself; memory only
        self._hideouts: dict[str, float] = {}  # open hideout windows: their id -> when last heard; memory only
        # Its own lock, for the presses, the state and the hideout windows: `_lock` is held for seconds
        # while a league's desk is built, and neither the companion's press nor the page's look every few
        # seconds should wait for that.
        self._screen_lock = threading.Lock()
        self._asked: dict[tuple, tuple[str, dict]] = {}  # see `_note`; memory only
        self._asked_lock = threading.Lock()
        if sync:
            threading.Thread(target=self._sync_loop, name="vaal-sync", daemon=True).start()

    # ----------------------------------------------------------------- game
    @property
    def realm(self) -> str:
        """The game this thread works on: the one a request or a sync round was begun for, or else the
        one the desk shows."""
        return getattr(self._thread, "realm", None) or self._active

    @property
    def game(self) -> Game:
        return GAMES[self.realm]

    def on(self, realm: str | None):
        """Hold this thread to one game until the returned function is called. A request is held to the
        game the desk showed when it arrived, so that it never reads one game's desk and writes the
        other's ledger."""
        was = getattr(self._thread, "realm", None)
        self._thread.realm = realm

        def release() -> None:
            self._thread.realm = was

        return release

    @property
    def _live(self) -> _Live:
        return self._lives[self.realm]

    @property
    def _con(self):
        return self._live.con

    @_con.setter
    def _con(self, value) -> None:
        self._live.con = value

    @property
    def _desks(self) -> dict[str, Desk]:
        return self._live.desks

    @_desks.setter
    def _desks(self, value: dict[str, Desk]) -> None:
        self._live.desks = value

    @property
    def _book(self) -> LeagueBook | None:
        return self._live.book

    @_book.setter
    def _book(self, value: LeagueBook | None) -> None:
        self._live.book = value

    @property
    def _ledger(self) -> Ledger:
        """The real ledger of the game this thread works on."""
        realm = self.realm
        with self._ledgers_lock:
            if realm not in self._ledgers:
                self._ledgers[realm] = Ledger(self.root, game=GAMES[realm])
            return self._ledgers[realm]

    @_ledger.setter
    def _ledger(self, value: Ledger) -> None:
        with self._ledgers_lock:
            self._ledgers[self.realm] = value

    def api_game(self, q: dict | None = None) -> dict:
        """The game the desk shows and the ones it can show, with what a page needs to write their money."""
        return {"game": self._active, "games": [g.describe() for g in GAMES.values()]}

    def set_game(self, realm: str) -> dict:
        """Show another game. Its desk is built first, on the request's own thread, so that the pages,
        which all draw again when the game changes, find it ready; with no data yet for that game they
        say so, as on a first start."""
        if realm not in GAMES:
            raise ApiError(f"Unknown game {realm!r}.")
        if realm == self._active:
            return self.api_game()
        if self.rehearsal:
            raise ApiError("Stop the practice to change game.", 409)
        release = self.on(realm)
        was, self._thread.live = getattr(self._thread, "live", False), True
        ready = None
        try:
            if self._live.con is None and db.has_data(self.root, realm):
                ready = self._prepare()
        except (ApiError, LookupError):
            pass  # no league to prepare yet
        except Exception:  # preparing is a convenience; the switch itself must still happen
            traceback.print_exc()
        finally:
            self._thread.live = was
            release()
        self._ledgers[DEFAULT].set("game", realm)  # the choice outlives a restart, as the chosen league does
        with self._lock:
            if ready:
                live = self._lives[realm]
                live.con, live.desks, live.book = ready[0], dict(ready[1]), ready[2]
            self._active = realm
            self._generation += 1
        self._wake.set()  # the sync thread turns to this game's fees and its league's first hours
        return self.api_game()

    # ----------------------------------------------------------------- data
    def _practice(self) -> Rehearsal | None:
        """The running rehearsal, unless this is the sync thread, which only ever sees the live market."""
        return None if getattr(self._thread, "live", False) else self.rehearsal

    @property
    def ledger(self) -> Ledger:
        """The real ledger, or while a rehearsal runs the practice ledger for activity and the real one
        for game facts and your settings (see `rehearsal.PracticeLedger`)."""
        practice = self._practice()
        return PracticeLedger(practice.ledger, self._ledger) if practice else self._ledger

    @ledger.setter
    def ledger(self, value: Ledger) -> None:
        self._ledger = value

    def cursor(self):
        practice = self._practice()
        return practice.cursor() if practice else self._live_cursor()

    def _live_cursor(self):
        with self._lock:
            if self._con is None:
                if not db.has_data(self.root, self.realm):
                    raise ApiError("No market data yet - the first sync is still running.", 503)
                self._con = db.connect(self.root, self.realm)
            return self._con.cursor()

    def _invalidate(self, ready: tuple | None = None) -> None:
        """Drop what was built from the archive, which has changed, and move the generation, which
        tells every open page to draw again. With `ready` (from `_prepare`), the connection, desk and
        book built for the new hour take their place in the same step."""
        con, desks, book = ready or (None, {}, None)
        with self._lock:
            # The old connection is dropped, not closed: a request may still be reading from it, or
            # from the book built on it. It closes itself when the last of them lets go.
            self._con, self._desks, self._book = con, dict(desks), book
            if self.realm == self._active:  # the other game's new hour changes nothing a page shows
                self._generation += 1
                # A practice runs in the game on screen (`set_game` refuses a switch during one), so
                # the other game's new hour is no reason to build its connection and desks again.
                if self.rehearsal:
                    self.rehearsal.reset_data()

    def _prepare(self) -> tuple:
        """The live league's desk and the league book for the archive as it is on disk now, with their
        slow answers worked out, on a connection of their own. Nothing here is shown to a page yet."""
        con = db.connect(self.root, self.realm)
        try:
            leagues = self._league_rows(con.cursor())
            if not leagues:
                raise LookupError("No leagues in the archive yet.")
            league = self._chosen(leagues)
            desk = Desk.build(con.cursor(), league, realm=self.realm, root=self.root)
            book = LeagueBook(con.cursor(), self.realm)
        except Exception:
            con.close()
            raise
        self._warm_on(desk, book)
        return con, {league: desk}, book

    def _refresh(self) -> None:
        """New hours are on disk: get their desk ready first, and only then show it.

        Building a league's desk and working out its flip replays, round trips and league analytics
        takes several seconds on a full league. Done after the generation moved, as it used to be,
        every open page asked for those answers at once and waited for them, while the sync thread
        worked out the same ones. So the new desk is built and warmed here, in the sync thread,
        while pages go on reading the last hour's desk; then it takes the old one's place and the
        generation moves, and the page's next request finds every answer ready. If the new desk
        cannot be prepared, the old one is dropped as before and pages build what they need.
        """
        ready = None
        was = getattr(self._thread, "live", False)
        self._thread.live = True  # the live market and the real ledger, whoever runs the sync and whatever is rehearsed
        try:
            # Only the game on screen is prepared: the other one's desk is built when it is switched to.
            if self.realm == self._active and db.has_data(self.root, self.realm):
                ready = self._prepare()
        except (ApiError, LookupError):
            pass  # no league to prepare yet
        except Exception:  # preparing is a convenience; the refresh itself must still happen
            traceback.print_exc()
        finally:
            self._thread.live = was
        self._invalidate(ready)

    def leagues(self) -> list[dict]:
        return self._league_rows(self.cursor())

    @staticmethod
    def _league_rows(cur) -> list[dict]:
        rows = cur.execute(
            """
            SELECT league, kind, family, epoch(first_hour)::BIGINT, epoch(last_hour)::BIGINT, hours, value
            FROM leagues WHERE kind <> 'private' AND value > 0 ORDER BY last_hour DESC, value DESC
            """
        ).fetchall()
        return [dict(zip(("league", "kind", "family", "first_hour", "last_hour", "hours", "value"), r)) for r in rows]

    def default_league(self) -> str:
        """The live challenge league with the most trade; the user's choice wins if it still exists."""
        practice = self._practice()
        if practice:
            return practice.league
        leagues = self.leagues()
        if not leagues:
            raise ApiError("No leagues in the archive yet.", 503)
        return self._chosen(leagues)

    def _chosen(self, leagues: list[dict]) -> str:
        chosen = self.ledger.get("league")
        if chosen and any(l["league"] == chosen for l in leagues):
            return chosen
        return self._busiest_live(leagues)

    @staticmethod
    def _busiest_live(leagues: list[dict]) -> str:
        newest = max(l["last_hour"] for l in leagues)
        live = [l for l in leagues if l["last_hour"] >= newest - 6 * HOUR]
        challenge = [l for l in live if l["family"] == "challenge"] or live
        return max(challenge, key=lambda l: l["value"] / max(l["hours"], 1))["league"]

    def live_league(self) -> str | None:
        """The challenge league running now, whatever league you chose to look at and whether or not a
        rehearsal runs. Game facts such as the Gold fee table follow this one."""
        was = getattr(self._thread, "live", False)
        self._thread.live = True  # read the live archive, as the sync thread does
        try:
            leagues = self.leagues()
        finally:
            self._thread.live = was
        return self._busiest_live(leagues) if leagues else None

    def desk(self, league: str | None = None) -> Desk:
        practice = self._practice()
        if practice:
            return practice.desk(league)
        league = league or self.default_league()
        with self._lock:
            if league not in self._desks:
                self._desks[league] = Desk.build(self.cursor(), league, realm=self.realm, root=self.root)
            return self._desks[league]

    def book(self) -> LeagueBook:
        practice = self._practice()
        if practice:
            return practice.book()
        with self._lock:
            if self._book is None:
                self._book = LeagueBook(self.cursor(), self.realm)
            return self._book

    # ----------------------------------------------------------------- sync
    def _sync_loop(self) -> None:
        self._thread.live = True
        while not self._stop.is_set():
            self.sync_once()
            if self._after_sync():
                continue  # keep going back, a fortnight at a time, until the live league's first hour is on disk
            self._wake.wait(timeout=300)
            self._wake.clear()

    def _after_sync(self) -> bool:
        """What follows a round of the sync, for the game the desk shows: poe.ninja's lists, the Gold
        fee table, and a further fortnight of history when its league started before the archive does
        (True when one was downloaded, so the loop goes round again at once).

        The thread is held to that one game throughout, as a request is (`on`). A fortnight takes
        minutes to download, and a player who switched game meanwhile would otherwise have the rest
        of the work done on the other game: one game's fee table stamped with the other's league, and
        the downloaded game's desk left as it was before the download.
        """
        release = self.on(self._active)
        try:
            self.refresh_ninja()  # at most hourly per category; the client enforces it
            self.refresh_fees()  # once per league; `fees.due` decides
            return self._reach_league_start()
        finally:
            release()

    def _reach_league_start(self) -> bool:
        """Download a further fortnight of history if the live league started before the archive does."""
        try:
            league = self.default_league()
            info = next((l for l in self.book().leagues() if l["league"] == league), None)
        except Exception:
            return False
        if not info or not info["truncated"] or self.sync_state["error"]:
            return False
        earliest = min(archive.have(self.root, self.realm))
        todo = archive.missing(self.root, self.realm, earliest - 14 * 24 * HOUR, earliest)
        if not todo:
            return False
        self.sync_state.update(running=True, message=f"Reaching back to the start of {league}")
        try:
            archive.archive_hours(self.root, self.realm, todo, log=None, stop=self._stop)
            ingest(self.root, log=None)
            self._refresh()
            self.sync_state["message"] = "Up to date"
        except Exception as err:
            self.sync_state.update(error=str(err), message="Sync failed")
            return False
        finally:
            self.sync_state.update(running=False)
        return not self._stop.is_set()

    def refresh_fees(self) -> None:
        """Fetch the Gold fee table when there is none, or when the live league is a new one. Never raises."""
        # The desk's own clock as well as the file's: if the data directory cannot be written, the
        # failed try is not on disk, and without this every sync round would ask poedb again.
        # Each game has its own table, from its own page, and only the game the desk shows is asked
        # for: a desk that never shows PoE 2 never asks for PoE 2's.
        now, realm = time.time(), self.realm
        if now < self._fees_wait.get(realm, 0.0):
            return
        try:
            league = self.live_league()
        except Exception:
            return  # no league yet: the next round of the sync loop tries again
        if not fees.due(self.root, realm, league, now):
            return
        self._fees_wait[realm] = now + fees.RETRY_AFTER
        try:
            fees.refresh(self.root, realm, league, url=self.fees_urls[realm])
        except Exception:
            pass

    def fees_status(self) -> dict:
        """What the desk knows about the Gold fee table, for the status line. Reads the cache only."""
        try:
            league = self.live_league()
        except Exception:
            league = None
        return fees.load(self.root, self.realm, league).status()

    def ninja(self) -> ninja.Ninja:
        with self._lock:
            if self._ninja is None:
                self._ninja = ninja.Ninja(self.root, self.ninja_base_url)
            return self._ninja

    def ninja_status(self) -> dict:
        """The footer's poe.ninja line. After a restart the in-memory state is empty until the next
        hourly refresh, so the newest time in the cache stands in; reading the cache sends nothing."""
        out = dict(self.ninja_state, on=self.ninja_on(), credit=ninja.CREDIT, from_cache=False)
        if out["last_run"] is None:
            try:
                newest = max((r["fetched"] for r in self.ninja().status() if r["fetched"]), default=None)
            except Exception:  # a broken cache must not take the status answer down
                newest = None
            if newest is not None:
                out.update(last_run=int(newest), from_cache=True)
        return out

    def ninja_on(self) -> bool:
        if self._practice():
            return False  # poe.ninja knows only today's prices: in a rehearsal they would leak the future
        if self.realm not in ninja.REALMS:
            return False  # the desk asks poe.ninja for PoE 1's card rewards only
        return bool(self.settings().get("ninja_prices"))

    def refresh_ninja(self) -> None:
        """Ask poe.ninja for the categories the card rewards need. Never raises."""
        if not self.ninja_on():
            return
        try:
            summary = ninja.refresh(self.ninja(), self.default_league(), items.load(self.root, self.realm))
            self.ninja_state.update(last_run=int(time.time()), league_id=summary["league_id"],
                                    types=summary["types"], errors=summary["errors"])
        except Exception as err:  # the desk works without these prices
            self.ninja_state.update(last_run=int(time.time()), errors=[str(err)])

    def _outside(self, desk, share: float, costs: Costs | None = None) -> list[dict]:
        """Card sets whose reward is priced by poe.ninja, read from the cache only."""
        if not self.ninja_on():
            return []
        prices = ninja.reward_prices(self.ninja(), desk.league, desk.meta)
        rows = desk.outside_conversions(prices, share=share, costs=costs)
        now = time.time()
        for row in rows:
            fetched = row.get("reward_fetched")
            row["reward_age_minutes"] = int((now - fetched) // 60) if fetched else None
        return rows

    def request_sync(self, backfill: bool = False) -> None:
        if backfill:
            self._backfill.set()
        self._wake.set()

    def sync_once(self) -> None:
        """Bring both games' archives up to date: the game the desk shows first, so that its new hour
        is on the page without waiting for the other's. One game's failure does not stop the other.

        `error` is the failure of the game on screen: it turns the page's line red and holds back the
        reach to its league's start (`_reach_league_start`). The other game's failure is kept beside it
        (`other_error`) and is only the line's hint, since nothing the page shows is the worse for it;
        once the player switches, that game is the one on screen and its failure is `error`.
        """
        state = self.sync_state
        if state["running"]:
            return
        state.update(running=True, error=None, other_error=None)
        try:
            shown = self._active
            for realm in sorted(GAMES, key=lambda r: r != shown):
                if self._stop.is_set():
                    break
                # The line the page shows is about its own game; the other game's work says whose it is.
                says = "" if realm == shown else f"{GAMES[realm].short}: "
                # The full history is asked for the game on screen. The request is read at that game's
                # turn and ends only when the turn went through: a download that failed is tried again
                # next round, and a request made later in this round waits for the next one.
                backfill = realm == shown and self._backfill.is_set()
                release = self.on(realm)
                try:
                    self._sync_game(state, says, backfill=backfill)
                    if backfill:
                        self._backfill.clear()
                except Exception as err:  # keep the desk alive; the next cycle retries
                    state["error" if realm == shown else "other_error"] = says + str(err)
                    traceback.print_exc()
                finally:
                    release()
            state["message"] = "Sync failed" if state["error"] else "Up to date"
        finally:
            state.update(running=False, last_run=int(time.time()), backfill=False)

    def _sync_game(self, state: dict, says: str, backfill: bool) -> None:
        """One game's round of the sync: the game this thread is held to (`on`)."""
        if not items.is_current(self.root, self.realm):
            state["message"] = says + "Downloading item names"
            items.download(self.root, self.realm)
        newest = archive.latest_published()
        start = archive.FIRST_HOUR[self.realm] if backfill else newest - self.bootstrap_days * 24 * HOUR
        # Never leave a hole between what is on disk and now.
        on_disk = archive.have(self.root, self.realm)
        if on_disk and not backfill:
            start = min(start, max(on_disk))
        todo = archive.missing(self.root, self.realm, start, newest)
        state["backfill"] = backfill
        if todo:
            done = 0
            for chunk_start in range(0, len(todo), 48):
                if self._stop.is_set():
                    break
                chunk = todo[chunk_start : chunk_start + 48]
                state["message"] = f"{says}Downloading market history: {done}/{len(todo)} hours"
                done += archive.archive_hours(self.root, self.realm, chunk, log=None, stop=self._stop)
                state["message"] = f"{says}Indexing: {done}/{len(todo)} hours"
                ingest(self.root, log=None)
                # The last chunk, which is the only one of an hourly sync, is prepared before it is
                # shown (`_refresh`). A long download shows each earlier chunk at once, as it always
                # did: preparing every one would add its seconds to each of hundreds of chunks.
                if chunk_start + 48 >= len(todo):
                    self._refresh()
                else:
                    self._invalidate()
        elif not db.has_data(self.root, self.realm):
            ingest(self.root, log=None)
            self._invalidate()
        else:
            # Nothing new, as when the desk starts within the hour it was last closed in: the answers
            # are worked out here all the same, so the first page does not wait for them. Once they
            # are kept this costs a few milliseconds a round.
            if self.realm == self._active:
                self._warm()

    def _warm(self) -> None:
        """Work out the slow answers of the desk and the book as they stand, so a page load does not wait."""
        try:
            self._warm_on(self.desk(), self.book())
        except (ApiError, LookupError):
            pass  # no market data or league yet: nothing to warm

    def _note(self, name: str, q: dict) -> None:
        """Remember what a page asked for, so the next hour's answer to it is ready before it asks again.

        The share of the flow, the bankroll and the filters live in the page, not in the desk, so the
        desk learns them from the requests. One question is kept per answer and set of settings it was
        asked with, the newest: a share or a bankroll you have moved on from is not worked out again.
        The league is left out, since a new hour is warmed for the league the desk opens on. Memory only.
        """
        kept = {k: v for k, v in q.items() if k not in ("league", "id", "limit")}
        key = (name, tuple(sorted(kept)))
        with self._asked_lock:
            self._asked.pop(key, None)
            self._asked[key] = (name, kept)
            while len(self._asked) > ASKED_KEPT:
                del self._asked[next(iter(self._asked))]

    def _warm_on(self, desk: Desk, book: LeagueBook) -> None:
        """Work out the slow answers of `desk` and `book`: what the pages open on, and what they asked last.

        The flip replays (12 simulator runs) take several seconds on a live league, the round trips
        and the league analytics over a second each; the desk and the book remember them for their
        hour. A failure here never takes the refresh down: the page then works the answer out itself.
        """
        with self._asked_lock:
            asked = list(self._asked.values())
        first = [("flips", {}), ("arbitrage", {}), ("league", {"horizon": "7", "unit": desk.game.store}), ("item", {})]
        for name, q in first + asked:
            try:
                if name == "flips":
                    self._flips(desk, q)
                elif name == "arbitrage":
                    self._arbitrage(desk, q)
                elif name == "league":
                    self._league(book, desk.league, q)
                else:  # an item's panel: every plan of the item, whatever its margin
                    desk.flips(share=float(q.get("share", 0.1)), min_margin=0.0)
            except (ApiError, LookupError, ValueError):
                pass  # a question that no longer fits this league
            except Exception:  # warming is a convenience; never let it take the refresh down
                traceback.print_exc()
        try:
            desk.market()
            desk.flips()  # the order levels the Ledger's advice reads
            desk.conversions()  # the sets an item's panel lists
            self._league_day(book, desk.league)
        except Exception:
            traceback.print_exc()

    def api_names(self, q: dict) -> dict:
        """The league's item names, for the screen check, which matches recognised text against them,
        and your corrections (normalised text -> item name), which it uses before its similarity match."""
        desk = self.desk(q.get("league"))
        return {"league": desk.league, "names": [str(n) for n in desk.panel.names],
                "corrections": {c["key"]: c["item"] for c in self.ledger.screen_corrections()},
                # The currencies an order can be priced in, the one everything is counted in first.
                "game": desk.game.realm, "currencies": [[m.name, m.key] for m in desk.game.markets]}

    def api_reading(self, body: dict) -> dict:
        """Keep what came of one press of the screen check (or one copied stack), in memory, for the page.

        It is one sentence in the companion's words, built from what the desk itself answered: the order
        recorded or the stack counted, or what to do now. Cut to size here; the page shows it as text.
        A companion from before this sends more (the recognised lines, the reading); only its sentence
        is kept.
        """
        kind = body.get("kind", "screen")
        if kind not in ("screen", "stack"):
            raise ApiError("Bad request: kind must be screen or stack.")
        if "ok" in body:
            ok = body.get("ok") is True
            message = body.get("message")
        else:  # an older companion
            ok = body.get("recorded") is True if kind == "screen" else not body.get("error")
            message = body.get("note") or body.get("error") or body.get("stash") or body.get("said")
        message = _clip(message, 300)
        if not message:
            raise ApiError("Bad request: message is required.")
        with self._screen_lock:
            self._reading_id += 1
            row = {"id": self._reading_id, "t": int(time.time()), "kind": kind, "ok": ok, "message": message}
            self._readings.append(row)
        return {"ok": True, "id": row["id"]}

    def api_screen_state(self, body: dict) -> dict:
        """Keep what the screen check says of itself, in memory, so the page can warn when it is not working.

        A screen check that had turned itself off said so only in a console the Windows app does not
        have. So the companion says when it waits for market data, listens, or is off and why, and
        repeats it every few seconds. Only the state and one clipped sentence are kept: nothing it read.
        """
        state = body.get("state")
        if state not in SCREEN_STATES:
            raise ApiError(f"Bad request: state must be one of {', '.join(SCREEN_STATES)}.")
        now = int(time.time())
        told = {"state": state, "message": _clip(body.get("message"), 300)}
        with self._screen_lock:
            old = self._screen_state
            # An older companion goes from listening to reading and back on a press; it listened all along.
            awake = ("listening", "reading")
            same = old is not None and (all(old[k] == v for k, v in told.items())
                                        or (old["state"] in awake and state in awake))
            # `t` is when it came to this state, `seen` when it last said anything.
            self._screen_state = told | {"t": old["t"] if same else now, "seen": now}
        return {"ok": True}

    def screen_state(self) -> dict | None:
        """The screen check's own state for the page, and `warning`: one sentence when it is not working.

        `quiet` when it has stopped saying anything. A screen check that works has no warning, and the
        page then says nothing about it. None when no screen check ever talked to this desk: the desk
        runs without one too.
        """
        with self._screen_lock:
            state = dict(self._screen_state) if self._screen_state else None
        if not state:
            return None
        now = time.time()
        state["quiet"] = state["state"] != "off" and now - state["seen"] > SCREEN_QUIET_SECONDS
        state["warning"] = screen_warning(state, now)
        return state

    def hideout_open(self) -> bool:
        """True while a hideout window is open: one said so within `HIDEOUT_SECONDS` and has not closed."""
        now = time.time()
        with self._screen_lock:
            for key in [k for k, t in self._hideouts.items() if now - t > HIDEOUT_SECONDS]:
                del self._hideouts[key]
            return bool(self._hideouts)

    def api_hideout(self, q: dict) -> dict:
        """Whether a hideout window is open, for the companion: it reads a Ctrl+C in game only then."""
        return {"open": self.hideout_open(), "game": self.realm}

    def api_hideout_post(self, body: dict) -> dict:
        """A hideout window says it is open (`open: true`, every few seconds) or that it closed.

        Each window sends its own id, so one closing does not end another. Only the id and the time are
        kept, in memory.
        """
        key = _clip(body.get("id"), 40)
        if not key:
            raise ApiError("Bad request: id is required.")
        with self._screen_lock:
            if body.get("open") is True:
                self._hideouts[key] = time.time()
            else:
                self._hideouts.pop(key, None)
        return {"open": self.hideout_open(), "game": self.realm}

    def api_readings(self, q: dict) -> dict:
        """What came of the screen check's last presses, oldest first, its state, and whether a hideout
        window is open.

        With `since` (the newest id the page has) only newer presses come back, so a page can look every
        few seconds and say each one once. A GET changes nothing: a hideout window says it is open with a
        POST (`api_hideout_post`), which a web page elsewhere cannot send without a preflight the desk
        refuses, while it could make the browser send a GET.
        """
        try:
            since = int(q.get("since") or 0)
        except ValueError as err:
            raise ApiError("Bad request: since must be a whole number.") from err
        with self._screen_lock:
            rows = [dict(r) for r in self._readings if r["id"] > since]
            last = self._reading_id
        return {"readings": rows, "last": last, "screen": self.screen_state(), "hideout": self.hideout_open()}

    # ------------------------------------------------------------------ api
    def api_status(self, q: dict) -> dict:
        have = archive.have(self.root, self.realm)
        out = {
            "sync": dict(self.sync_state),
            "hours_on_disk": len(have),
            "first_hour": min(have) if have else None,
            "last_hour": max(have) if have else None,
            "archive_start": archive.FIRST_HOUR[self.realm],
            "generation": self._generation,
            "writes": self._writes,
            "game": self.realm,
            "ready": db.has_data(self.root, self.realm),
            "ninja": self.ninja_status(),
            "fees": self.fees_status(),
        }
        if out["ready"]:
            try:
                out["leagues"] = self.leagues()
                out["league"] = self.default_league()
            except ApiError:
                out["ready"] = False
        return out

    def api_desk(self, q: dict) -> dict:
        desk = self.desk(q.get("league"))
        watch = set(self.ledger.watchlist(desk.league))
        market = desk.market()
        for row in market:
            row["watched"] = row["id"] in watch
        return {
            "summary": desk.summary() | {"league_day": self._league_day(self.book(), desk.league)},
            "market": market,
        }

    @staticmethod
    def _league_day(book: LeagueBook, league: str) -> int | None:
        """The league's day, or None while its first hour is not on disk: "day N" would then be counted
        from the wrong place."""
        info = next((l for l in book.remember(("leagues",), book.leagues) if l["league"] == league), None)
        return book.remember(("day_of", league), lambda: book.day_of(league)) if info and not info["truncated"] else None

    def api_item(self, q: dict) -> dict:
        desk = self.desk(q.get("league"))
        try:
            series = desk.series(q["id"], int(q.get("hours", 0)) or None)
        except KeyError as err:
            raise ApiError(str(err), 404) from err
        self._note("item", {"share": q["share"]} if q.get("share") else {})
        plans = [p for p in desk.flips(share=float(q.get("share", 0.1)), min_margin=0.0) if p["id"] == series["id"]]
        sets = [c for c in desk.conversions() if series["id"] in (c["id"], c["reward_id"])]
        return {"series": series, "flips": plans, "conversions": sets,
                "meta": desk.meta.get(series["id"], {}),
                "orders": [o for o in self._posted(desk.league) if o["item"] == series["id"]]}

    def _posted(self, league: str) -> list[dict]:
        """The orders you recorded that are still on the exchange.

        The Flips page and an item's panel show them next to the plan they belong to, so that a plan you
        already posted says so and is not recorded a second time.
        """
        keep = ("id", "item", "side", "market", "currency_units", "item_units", "units", "filled")
        return [{k: o[k] for k in keep} for o in self.ledger.orders(league) if o["status"] in ("open", "part-filled")]

    def costs(self, league: str) -> Costs:
        """Your records first, then the fee table. The table is a game fact, so a rehearsal uses it as it is."""
        return self.ledger.costs(league, fees.by_item(self.root, self.realm))

    def settings(self) -> dict:
        return self.ledger.settings()

    def api_flips(self, q: dict) -> dict:
        out = self._flips(self.desk(q.get("league")), q)
        self._note("flips", q)
        return out

    def _flips(self, desk: Desk, q: dict) -> dict:
        bankroll = float(q["bankroll"]) if q.get("bankroll") else None
        bankroll = bankroll if bankroll and bankroll > 0 else None
        share = float(q.get("share", 0.1))
        plans = desk.flips(share=share, min_margin=float(q.get("min_margin", 0.02)), bankroll=bankroll,
                           costs=self.costs(desk.league))
        # Filter by market before any cut. The Flips page re-ranks and searches the whole list itself, so a
        # cut to the most profitable plans would hide plans that rank high by Gold or match a search.
        kind = q.get("kind", "all")
        # "cross" is every plan that buys in one market and sells in another: PoE 1 has one such kind,
        # PoE 2 three, each with a name of its own as well.
        plans = [p for p in plans if kind == "all" or p["kind"] == kind
                 or (kind == "cross" and p["buy_market"] != p["sell_market"])]
        limit = int(q["limit"]) if q.get("limit") else None
        out = {"summary": desk.summary(), "flips": plans[:limit], "settings": self.settings(),
               "orders": self._posted(desk.league)}
        if bankroll:
            budget = float(q["gold_budget"]) if q.get("gold_budget") else None
            out["session"] = session_plan(plans, bankroll, budget if budget is not None and budget >= 0 else None)
        return out

    def api_arbitrage(self, q: dict) -> dict:
        out = self._arbitrage(self.desk(q.get("league")), q)
        self._note("arbitrage", q)
        return out

    def _arbitrage(self, desk: Desk, q: dict) -> dict:
        bankroll = float(q["bankroll"]) if q.get("bankroll") else 0.0
        # Cannot hold a single Divine: stay in the everyday currency's markets (Chaos; Exalted in PoE 2).
        poor = 0 < bankroll < desk.store_rate
        costs = self.costs(desk.league)
        share = float(q.get("share", 0.1))
        fixed = self.ledger.fixed_conversions()
        checks = self.ledger.recipe_checks()
        # Three swaps answer in well under a second on a full league; four can take several.
        swaps = max(1, min(int(q.get("swaps", 3)), 3))
        conversions = desk.conversions(share=share, fixed=fixed, costs=costs)
        # Kept apart: the page lists `conversions` as exchange prices, and these rewards are not.
        outside = self._outside(desk, share, costs)
        loops = desk.loops(chaos_only=poor, share=share, swaps=swaps, fixed=fixed, costs=costs)
        # "Only what my budgets can start" (`fit`, on unless the page says 0): a trip's Chaos to start
        # within the bankroll and its Gold within the Gold budget. When the trip shown does not fit but the
        # smallest one that pays does (`smaller`), that one is listed instead. The filter runs before the
        # cut, so a trip that fits is never pushed out by ones that do not. A trip whose Gold is unknown
        # stays, and the page says so, as it does for flips.
        budget = float(q["gold_budget"]) if q.get("gold_budget") else None
        budget = budget if budget is not None and budget >= 0 else None

        def fit(row: dict) -> bool:
            return ((not bankroll or row["start_chaos"] <= bankroll)
                    and (budget is None or row["gold"] is None or row["gold"] <= budget))

        fits = loops
        if q.get("fit") != "0":
            fits = [row if fit(row) else row["smaller"] | {"for_budget": True} for row in loops
                    if fit(row) or (row["smaller"] and fit(row["smaller"]))]
        over_budget = len(loops) - len(fits)
        loops = fits[:80]
        for row in conversions + outside + loops:
            _flag(row, checks)
            if row.get("vendor_keys"):
                row["vendor_checks"] = {k: _status(checks.get(k)) for k in row["vendor_keys"]}
        return {"summary": desk.summary(), "conversions": conversions, "ninja_conversions": outside,
                "ninja_credit": ninja.CREDIT, "loops": loops, "chaos_only": poor,
                "loops_over_budget": over_budget,
                "loops_not_whole": desk.loops_not_whole(chaos_only=poor, share=share, swaps=swaps, fixed=fixed),
                "settings": self.settings(), "swaps": swaps, "fixed": self._fixed(desk, fixed, checks)}

    @staticmethod
    def _fixed(desk, fixed: list[dict], checks: dict) -> list[dict]:
        """Your recipes and vendor prices as stored, with names and checks, priced or not in this league."""
        out = []
        for f in fixed:
            row = dict(f, output_name=desk._name(f["output"]),
                       inputs=[{"id": i, "name": desk._name(i), "units": n} for i, n in f["inputs"]])
            row["recipe_key"] = f["key"]
            _flag(row, checks)
            out.append(row)
        return out

    def api_baskets(self, q: dict) -> dict:
        """Your baskets, each priced in the league being viewed: cost now, its changes and its series."""
        desk = self.desk(q.get("league"))
        out = []
        for b in self.ledger.baskets():
            out.append(basket.cost(desk, b["items"]) | {"id": b["id"], "name": b["name"], "note": b["note"],
                                                        "saved": b["t"]})
        return {"league": desk.league, "bridge": _num(desk.store_price), "baskets": out}

    def _read_basket(self, desk, text: str) -> tuple[dict[str, dict], list[dict]]:
        """A pasted list read as basket lines: item id -> {"units", "lines"}, and the lines not read.

        Names are matched as for a pasted stash (`check.read_holdings`). A basket is kept for every
        league, so a line whose item does not trade here is still kept when the item export knows the
        name exactly: it may trade in another league, and the basket names it as having no price here.
        """
        lines, unread = check.read_holdings(desk, text)
        still = []
        for row in unread:
            parsed, _ = check.parse_holdings(row["text"])
            try:
                item = self._item_ref(parsed[0]["name"]) if len(parsed) == 1 else None
            except ApiError:
                item = None
            if item is None:
                still.append(row)
                continue
            entry = lines.setdefault(item, {"units": 0.0, "lines": []})
            entry["units"] += parsed[0]["units"]
            entry["lines"].append(row["line"])
        return lines, still

    def api_basket(self, body: dict) -> dict:
        """Read a basket from a name and a pasted list, and save it unless "preview" is set; or delete one.

        A preview answers with what every line was read as, priced in the league, and the lines that could
        not be read, so the page shows them before anything is saved. Saving reads the list again and keeps
        only the lines read; it is refused when no line could be read.
        """
        if body.get("delete") is not None:
            try:
                self.ledger.delete_basket(int(body["delete"]))
            except (ValueError, TypeError) as err:
                raise ApiError(f"Bad request: {err}") from err
            return {"ok": True}
        desk = self.desk(body.get("league"))
        name, text = str(body.get("name") or "").strip(), body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError("Bad request: paste a list first, one item per line.")
        if len(text) > PASTE_LIMIT:
            raise ApiError("Bad request: that list is too long to read in one go.")
        lines, unread = self._read_basket(desk, text)
        items = [(item, entry["units"]) for item, entry in sorted(lines.items(), key=lambda kv: kv[1]["lines"][0])]
        priced = basket.cost(desk, items) if items else {"items": [], "cost": None, "cheaper": None, "unpriced": []}
        for row, (item, _) in zip(priced["items"], items):
            row["lines"] = lines[item]["lines"]
        answer = {"league": desk.league, "name": name, "lines": priced["items"], "unread": unread,
                  "cost": priced["cost"], "cheaper": priced["cheaper"], "unpriced": priced["unpriced"],
                  "saved": None}
        if body.get("preview"):
            return answer
        if not name:
            raise ApiError("Bad request: give the basket a name.")
        if not items:
            raise ApiError("Bad request: no line of that list could be read.")
        try:
            answer["saved"] = self.ledger.add_basket(name, items, str(body.get("note") or ""))
        except (ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err
        return answer

    def api_league(self, q: dict) -> dict:
        out = self._league(self.book(), q.get("league") or self.default_league(), q)
        self._note("league", q)
        return out

    @staticmethod
    def _league(book: LeagueBook, league: str, q: dict) -> dict:
        """The League start page's answer, and the Desk page's two playbook tables.

        The book keeps each part by what that part depends on (`LeagueBook.remember`). On a full archive
        the whole answer takes over a second, mostly the launch day and the meta shifts, and neither
        depends on the horizon or the unit, so changing those on the page costs the playbook and the
        standing alone. The Desk page asks for the answer on every visit."""
        unit, launch_unit = q.get("unit") or book.store.key, q.get("launch_unit") or book.base.key
        horizon, max_day, launch_rows = int(q.get("horizon", 7)), int(q.get("max_day", 90)), int(q.get("launch_rows", 150))
        day = int(q["day"]) if q.get("day") else None
        keep = book.remember
        leagues = keep(("leagues",), book.leagues)
        info = next((l for l in leagues if l["league"] == league), None)
        return {
            "leagues": leagues, "league": league, "day": keep(("day_of", league), lambda: book.day_of(league)),
            "truncated": bool(info and info["truncated"]),
            "precedents": keep(("precedents", league), lambda: book.precedents(league)),
            "divine": keep(("divine_curve", max_day), lambda: book.divine_curve(max_day)),
            "playbook": keep(("playbook", league, horizon, unit, day),
                             lambda: book.playbook(league, horizon, unit=unit, day=day)),
            "standing": keep(("standing", league, unit), lambda: book.standing(league, unit=unit)),
            "divine_outlook": keep(("divine_outlook", league), lambda: book.divine_outlook(league)),
            "family": keep(("family_of", league), lambda: book.family_of(league)),
            "divine_timing": keep(("divine_timing", league), lambda: book.divine_timing(league)),
            "meta": keep(("meta", league), lambda: book.meta(league)),
            "launch": keep(("launch", league, launch_unit, launch_rows),
                           lambda: book.launch(league, unit=launch_unit, limit=launch_rows)),
        }

    def api_cross_league(self, q: dict) -> dict:
        book, league, days = self.book(), q.get("league") or self.default_league(), int(q.get("days", 7))
        return book.remember(("cross_league", league, days), lambda: book.cross_league(league, days=days))

    def api_curve(self, q: dict) -> dict:
        book, item, max_day = self.book(), q["id"], int(q.get("max_day", 90))
        return {"curve": book.remember(("curve", item, max_day), lambda: book.curve(item, max_day=max_day))}

    def _trades(self, desk) -> list[dict]:
        """Every trade in the league, oldest first, with its item's name."""
        trades = self.ledger.trades(desk.league)
        for tr in trades:
            tr["name"] = desk._name(tr["item"])
        return trades

    def api_ledger(self, q: dict) -> dict:
        """What the Ledger page and the hideout window show.

        `orders` are the orders still to deal with (open, part-filled, and filled ones not yet collected),
        with advice, newest first: the order you just posted is the one you look for. `history` is the
        orders you cancelled or collected, newest first, and `trades` the newest 200 trades. `held` is what
        the ledger holds of each item, for the sell order the page offers when a buy fills.
        """
        desk = self.desk(q.get("league"))
        share = float(q.get("share", 0.1))  # the share of the flow the page assumes, as Flips takes it
        held = {item: _num(p["units"]) for item, p in self.ledger.positions(desk.league).items() if p["units"] > 1e-9}
        history = [dict(o, name=desk._name(o["item"])) for o in self.ledger.orders(desk.league, include_done=True)
                   if o["status"] in ("cancelled", "closed")]
        return {
            "league": desk.league, "bridge": _num(desk.store_price), "rates": desk.rates, "held": held,
            "orders": self._advise(desk, share)[::-1], "history": history[::-1],
            "trades": self._trades(desk)[::-1][:200],
        }

    def api_ratio(self, q: dict) -> dict:
        """The whole-number ratio to type for a price per item. Needs no league: it is arithmetic."""
        try:
            game = self.game
            return check.ratio_helper(q.get("price"), q.get("currency") or game.base, q.get("max_items"),
                                      q.get("max_currency"), currencies=tuple(m.key for m in game.markets))
        except ValueError as err:
            raise ApiError(f"Bad request: {err}") from err

    def api_search_string(self, q: dict) -> dict:
        """Search strings for the game's search box that find the given items and no other item of the league."""
        desk = self.desk(q.get("league"))
        ids = [i for i in (q.get("items") or "").split(",") if i.strip()]
        if not ids:
            raise ApiError("Bad request: name at least one item.")
        try:
            limit = int(q.get("limit") or searchstring.DEFAULT_LIMIT)
            names = [desk.panel.names[desk.panel.index(i.strip())] for i in ids]
        except KeyError as err:
            raise ApiError(f"Bad request: no item {err} trades in {desk.league}.") from err
        except ValueError as err:
            raise ApiError(f"Bad request: the length limit must be a whole number ({err}).") from err
        # Every name the league trades, and the currency the prices are counted in, which is not one of them.
        known = set(desk.panel.names) | {desk._name(desk.game.ref.item)}
        try:
            return {"league": desk.league, **searchstring.build(names, known, limit)}
        except ValueError as err:
            raise ApiError(f"Bad request: {err}") from err

    def api_stash_paste(self, body: dict) -> dict:
        """A pasted list of what you hold, read into stash lines. Written only with "write": true.

        The answer says what every line was read as and what it would replace, so the page can show it
        before anything changes: `lines` (each with the units the stash holds now, `was`), `unread`
        (lines that could not be read, with the reason) and, with "replace", `dropped` (lines the stash
        holds that the list does not name, which would go). Replacing is refused while a line is unread:
        an item whose line could not be read would silently lose its place in the stash.
        """
        desk = self.desk(body.get("league"))
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError("Bad request: paste a list first, one item per line.")
        if len(text) > PASTE_LIMIT:
            raise ApiError("Bad request: that list is too long to read in one go.")
        holdings, unread = check.read_holdings(desk, text)
        held, replace = self.ledger.stash(desk.league), bool(body.get("replace"))
        lines = [{"id": item, "name": desk._name(item), "units": _num(entry["units"]), "was": _num(held.get(item)),
                  "lines": entry["lines"]} for item, entry in holdings.items()]
        dropped = [{"id": item, "name": desk._name(item), "units": _num(units)}
                   for item, units in held.items() if replace and item not in holdings]
        written = False
        if body.get("write"):
            if replace and unread:
                raise ApiError("Bad request: some lines could not be read. Fix or delete them before replacing the "
                               "whole stash, or the items on those lines would be removed from it.")
            if not lines:
                raise ApiError("Bad request: no line of that list could be read.")
            try:
                self.ledger.set_stash_many(desk.league, {item: entry["units"] for item, entry in holdings.items()},
                                           replace=replace)
            except (ValueError, TypeError) as err:
                raise ApiError(f"Bad request: {err}") from err
            written = True
        return {"league": desk.league, "lines": sorted(lines, key=lambda row: row["lines"][0]), "unread": unread,
                "dropped": dropped, "replace": replace, "written": written}

    def _round(self, league: str) -> dict:
        """The count round of the league's stash (`wealth.count_round`) with what the page shows of it.

        `key` changes whenever a line is set, counted again or removed, or a snapshot is taken or deleted,
        so an open page can look every few seconds and draw again only when something changed. It is
        built from stored rows and values nothing, so the look is cheap.
        """
        state = wealth.count_round(self.ledger, league)
        held = self.ledger.stash(league)
        newest = max(state["updated"].values(), default=0)
        stamps = sum(state["updated"].values())  # moves when a line is counted again at the units it held
        state["key"] = f"{state['snapshot']}:{len(held)}:{state['counted']}:{newest}:{stamps}:{sum(held.values()):.6g}"
        state["paused"] = self.rehearsal is not None
        return state

    def api_stash(self, q: dict) -> dict:
        """Your stash valued at today's prices, with the count round and the change since the last snapshot.

        Each row says whether it was counted since the last snapshot (`counted`) and how long ago it was
        last set (`counted_ago`), by the ledger's own clock: in a rehearsal that is practice time. `round`
        is the tally; `last` the last snapshot as stored, and `since_last` the change from it to the worth
        now, in Chaos and in Divines, each end at its own Divine price. Nothing here is stored.
        """
        desk = self.desk(q.get("league"))
        out = check.stash_value(desk, self.ledger.stash(desk.league))
        state, now = self._round(desk.league), self.ledger.clock()
        for row in out["rows"]:
            t = state["updated"].get(row["id"])
            row["counted_ago"] = max(0, int(now - t)) if t is not None else None
            row["counted"] = t is None or wealth.recounted(t, state["since"])
        out["round"] = self._tally(desk, state)
        rows = [] if state["paused"] else wealth.chart_rows(self.ledger, desk.league)
        last = rows[-1] if rows else None
        out["last"] = last
        # A snapshot stores one Divine in the currency its worth is counted in (`wealth.take`), so the
        # worth now is turned at the same: the Divine's Chaos price in PoE 1, and one in PoE 2.
        here = {"t": now, "value": out["total"]["value"], "bridge": _num(desk.store_rate)}
        out["since_last"] = wealth.interval(last, here) if last else None
        return out

    def _tally(self, desk, state: dict) -> dict:
        """What the page and the hideout window show of the count round: counts, and the lines still to count."""
        held = self.ledger.stash(desk.league)
        return {k: state[k] for k in ("since", "snapshot", "lines", "counted", "key", "paused")} | {
            "not_recounted": len(state["stale"]),
            "stale": [{"id": i, "name": desk._name(i), "units": _num(held.get(i)), "updated": state["updated"][i]}
                      for i in state["stale"]]}

    def api_stash_round(self, q: dict) -> dict:
        """The count round alone, for a page that looks every few seconds: no line is valued."""
        desk = self.desk(q.get("league"))
        return {"league": desk.league} | self._tally(desk, self._round(desk.league))

    def api_stash_plan(self, q: dict) -> dict:
        """A sell order for every line of the stash, as `check.stash_plan` makes it.

        `reach` is how patient the orders are (one of the flip plans' levels), `min_value` leaves out lines
        worth less in Chaos. Each item sells at `share` of the flow, the share set on the Flips page, and
        `orders` lists the orders still on the exchange so a posted line says so.
        """
        desk = self.desk(q.get("league"))
        try:
            reach = float(q["reach"]) if q.get("reach") else check.DEFAULT_REACH
            min_value = float(q["min_value"]) if q.get("min_value") else 0.0
            share = float(q.get("share", 0.1))
            if not 0 < share <= 1:
                raise ValueError("share must be above 0 and at most 1.")
            out = check.stash_plan(desk, self.ledger.stash(desk.league), reach=reach, min_value=min_value,
                                   share=share)
        except ValueError as err:
            raise ApiError(f"Bad request: {err}") from err
        return out | {"reaches": list(PATIENCE),
                      "orders": self._posted(desk.league)}

    def export(self, what: str, league: str | None = None) -> tuple[str, str]:
        """One of the Ledger page's tables as CSV text, with the file name to save it under.

        The rows are the ones the page's API answers, so the file agrees with the page; where the page
        shows only the latest 200 trades, the file has them all, and orders that are done
        (cancelled or collected) are in it too. During a rehearsal `self.ledger` is the practice ledger,
        so the file holds practice records, and its name says so.
        """
        if what not in export.KINDS:
            raise ApiError(f"Bad request: what must be one of {', '.join(export.KINDS)}.")
        desk = self.desk(league)
        if what == "trades":
            rows = [[export.iso(t["t"]), t["t"], t["name"], t["item"], t["side"], t["units"], t["price"], t.get("gold"),
                     t["note"], t.get("order_id")] for t in self._trades(desk)]
        elif what == "orders":
            rows = [[export.iso(o["created"]), desk._name(o["item"]), o["item"], o["side"], o["market"].title(),
                     o["item_units"], o["currency_units"], o["units"], o["filled"], o["gold"], o["status"]]
                    for o in self.ledger.orders(desk.league, include_done=True)]
        else:
            counted = self.ledger.stash_counted(desk.league)
            rows = [[r["name"], r["id"], r["units"], export.iso(counted.get(r["id"])), r.get("value"), r.get("low"),
                     r.get("high"), *((r.get(m.key) or {}).get("value") for m in desk.game.markets),
                     (r.get("best") or "").title()]
                    for r in check.stash_value(desk, self.ledger.stash(desk.league))["rows"]]
        return (export.filename(desk.league, what, practice=self._practice() is not None, game=desk.game),
                export.text(what, rows, desk.game))

    def api_snapshots(self, q: dict) -> dict:
        """Your worth over time for the Stash page: the stored snapshots, read as stored, each with the change
        and the rate from the one before (`wealth.chart_rows`). During a rehearsal snapshots pause, and the
        answer says so instead of listing anything."""
        if self.rehearsal is not None:
            return {"league": self.default_league(), "paused": True, "rows": []}
        league = q.get("league") or self.default_league()
        return {"league": league, "paused": False, "rows": wealth.chart_rows(self.ledger, league)}

    def api_snapshot_diff(self, q: dict) -> dict:
        """What changed between snapshots `a` and `b`, item by item, from what they stored and the trades
        recorded between them (`wealth.compare`)."""
        if self.rehearsal is not None:
            raise ApiError("Snapshots pause during a practice run. Stop the practice to compare them.", 409)
        try:
            a, b = self.ledger.snapshot(int(q["a"])), self.ledger.snapshot(int(q["b"]))
            out = wealth.compare(a, b, self.ledger.trades(a["league"]), currencies=self.game.currencies)
        except (KeyError, ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err
        name = self.desk(out["league"])._name  # for the names only; nothing is valued again
        for key in ("gained", "lost", "traded_only", "no_price"):
            for row in out[key]:
                row["name"] = name(row["id"])
        return out

    def api_snapshot_post(self, league: str, body: dict) -> dict:
        """Take a snapshot now (`note` optional), or delete one (`delete`: its id).

        While lines are not recounted since the last snapshot, a snapshot needs `left`: "keep" carries
        them over as they are, "remove" removes them first. Without it the answer is a refusal (409) that
        lists them; the page asks the player before it sends either.
        """
        if self.rehearsal is not None:
            raise ApiError("Snapshots pause during a practice run: practice has no wealth of yours to chart. "
                           "Stop the practice to take one.", 409)
        if body.get("delete"):
            self.ledger.delete_snapshot(int(body["delete"]))
            return {}
        desk = self.desk(league)
        try:
            new = wealth.take(self.ledger, desk, str(body.get("note") or ""), body.get("left") or None)
        except wealth.NotRecounted as err:
            raise ApiError(str(err), 409) from err
        if new is None:
            raise ApiError("There is nothing to picture yet: put what you hold in the stash list first "
                           "(open the hideout window and copy stacks in game, paste a list, or type a line).")
        return {"snapshot": new}

    def api_worth(self, q: dict) -> dict:
        """What one holding is worth, for the stack check: valued like a stash line, and not saved."""
        desk = self.desk(q.get("league"))
        try:
            units = float(q.get("units") or 1)
            if not (units > 0 and math.isfinite(units)):
                raise ValueError("units must be more than zero")
            item = check.resolve(desk, str(q["item"]))
        except (KeyError, ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err
        valued = check.stash_value(desk, {item: units})
        return {"league": valued["league"], "bridge": valued["bridge"], "game": desk.game.realm,
                "rates": valued["rates"]} | valued["rows"][0]

    def api_stash_post(self, body: dict) -> dict:
        """Set a line (units 0 removes it), clear the stash, or answer for lines not recounted; answers with
        the new valuation.

        `was` is the units the line held before, so the stack check can say what a copy replaced. With
        `recount` ("unchanged" or "remove") and `items`, the lines named that are still not recounted are
        marked counted with their units kept, or removed; `done` lists them. A line counted again in the
        meantime, by a copy in game say, is left as it is: the page asked about the count it showed.
        """
        desk = self.desk(body.get("league"))
        was = None
        try:
            if body.get("recount"):
                if body["recount"] not in ("unchanged", "remove") or not isinstance(body.get("items"), list):
                    raise ValueError("recount takes unchanged or remove, and a list of items.")
                state = wealth.count_round(self.ledger, desk.league)
                # "The rest" is the list a window showed. A snapshot taken or deleted since then began
                # another round, in which other lines wait to be counted, so that answer is not for it.
                if "snapshot" in body and body["snapshot"] != state["snapshot"]:
                    raise ApiError("A snapshot was taken or deleted since this window last looked. "
                                   "Check the list again.", 409)
                since = state["since"]
                done = [] if since is None else self.ledger.recount_stash(
                    desk.league, [str(i) for i in body["items"]], since, remove=body["recount"] == "remove")
                return self.api_stash({"league": desk.league}) | {"was": None, "done": done}
            if body.get("clear"):
                self.ledger.clear_stash(desk.league)
            else:
                item = check.resolve(desk, str(body["item"]))
                was = self.ledger.stash(desk.league).get(item)
                self.ledger.set_stash(desk.league, item, body.get("units", 0))
        except (KeyError, ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err
        return self.api_stash({"league": desk.league}) | {"was": was}

    def _advise(self, desk, share: float = 0.1) -> list[dict]:
        """Open orders with advice, from today's prices and the flip plan's own order levels.

        A buy order also carries `then_sell`: the sell order of the best plan that buys this item in
        this order's market, with the market it sells in. A flip is two orders, and the second is the
        one that gets forgotten: when the buy fills, the page offers this sell order ready to record.

        An order still on the exchange also carries a proposed fill (`_proposed_fill`) at `share` of the
        flow, the share set on the Flips page.
        """
        keys = [m.key for m in desk.game.markets]
        prices = {r["id"]: {"fair": r["price"]} | {k: r[k] for k in keys} for r in desk.market()}
        plans: dict[str, dict] = {}
        sell_after: dict[tuple[str, str], dict] = {}
        for plan in desk.flips():  # best first; every plan's level is kept, since two plans can share a market
            buy_market, sell_market = plan["buy_market"], plan["sell_market"]
            sides = plans.setdefault(plan["id"], {})
            sides.setdefault("buy", {}).setdefault(buy_market, []).append(plan["buy_order"])
            sides.setdefault("sell", {}).setdefault(sell_market, []).append(plan["sell_order"])
            sell_after.setdefault((plan["id"], buy_market), plan["sell_order"] | {"market": sell_market, "kind": plan["kind"]})
        if desk.game.two_prices:
            # A plan's level is read off hourly averages, and in a market that trades at two prices that
            # is no price to move an order to (`Desk.two_prices`). The advice says the two prices instead.
            for order in self.ledger.orders(desk.league):
                known, i = prices.get(order["item"]), desk.panel._by_id.get(order["item"])
                if known is not None and i is not None and (said := desk.says_two_prices(order["market"], i)):
                    known.setdefault("two_prices", {})[order["market"]] = said
        orders = self.ledger.advise_orders(desk.league, prices, plans, desk.rates, self.costs(desk.league))
        now = self.ledger.clock()  # in a rehearsal, practice time
        for order in orders:
            order["name"] = desk._name(order["item"])
            order["then_sell"] = sell_after.get((order["item"], order["market"])) if order["side"] == "buy" else None
            order.update(self._order_history(order, now))
            order.update(self._proposed_fill(desk, order, share))
        return orders

    @staticmethod
    def _proposed_fill(desk, order: dict, share: float) -> dict:
        """How much more of an open order has probably filled, for the page to propose (`calibrate.likely_filled`).

        At `share` of the flow. Only hours published up to the desk's last one count, so the estimate is
        one to two hours behind the game, like every price here.

        Nothing is proposed in a market that trades at two prices (`Desk.says_two_prices`). An hour
        counts when its average was at or beyond the order's price, and there the average is a mix of
        what sellers got and what buyers paid: on real history a sell order just under what buyers
        paid, in hours that traded dozens at that price, was credited with nothing.
        """
        if order["status"] not in ("open", "part-filled"):
            return {"proposed_fill": None}
        i = desk.panel._by_id.get(order["item"])
        if desk.game.two_prices and i is not None and desk.says_two_prices(order["market"], i):
            return {"proposed_fill": None}
        guess = calibrate.likely_filled(order, desk.panel, share, desk.as_of + HOUR, game=desk.game)
        return {"proposed_fill": _num(guess["more"]), "likely_filled": _num(guess["likely"]),
                "traded_through": _num(guess["through"]), "fill_share": share}

    def _order_history(self, order: dict, now: float) -> dict:
        """How long an order has stood, and for a re-posted one what came before it.

        `age` is seconds at the current ratio; `listed` is seconds since the first order of its chain
        was posted (None for an order posted fresh). `earlier` is the ratios of the orders it replaced,
        oldest first. `chain_gold` adds up the Gold paid to post every order of the chain, since Gold is
        not refunded on cancel; `chain_gold_known` is False when some order of it has no Gold recorded,
        so the sum is only a floor.
        """
        chain = self.ledger.order_chain(order["id"])
        everything = chain + [order]
        recorded = [o["gold"] for o in everything if o["gold"] is not None]
        return {
            "age": max(0, int(now - order["created"])),
            "listed": max(0, int(now - chain[0]["created"])) if chain else None,
            "earlier": [{"item_units": o["item_units"], "currency_units": o["currency_units"]} for o in chain],
            "chain_gold": _num(sum(recorded)) if recorded else None,
            "chain_gold_known": len(recorded) == len(everything),
        }

    def _item_ref(self, text) -> str:
        """An item id from an id or a name (any case) in the item export, which knows items that never traded."""
        text = str(text or "").strip()
        meta = items.load(self.root, self.realm)
        if text in meta:
            return text
        found = next((i for i, m in meta.items() if (m.get("name") or "").casefold() == text.casefold()), None)
        if not found:
            raise ApiError(f"No item called {text!r}. Use the name as the exchange shows it.")
        return found

    def _ledger_item(self, desk, text) -> str:
        """The item a ledger entry names, from an id or a name.

        The league's own market comes first, so the screen check's order names the very item the page
        records; then an id the ledger already holds, which may have stopped trading; then the item
        export, which knows items that never traded here.
        """
        text = str(text or "").strip()
        try:
            return check.resolve(desk, text)
        except LookupError:
            pass
        if text in self.ledger.positions(desk.league):
            return text
        return self._item_ref(text)

    def _rate(self, league: str, market: str) -> float | None:
        """What one of a market's currency is worth now in the currency the ledger counts in, for a
        price about to be recorded; None for the ledger's own currency, which needs no rate, and for a
        market the game does not have, which the ledger then refuses in its own words."""
        game = self.game
        if market == game.ref.key or market not in {m.key for m in game.markets}:
            return None
        return self.desk(league).rate(market)

    def api_post(self, path: str, body: dict) -> dict:
        league = body.get("league") or self.default_league()
        answer: dict = {}
        try:
            if path == "/api/trade":
                if body.get("delete"):
                    self.ledger.delete_trade(body["delete"])
                elif body.get("edit"):
                    fields = ("item", "side", "units", "price", "gold", "note")
                    self.ledger.edit_trade(body["edit"], **{k: body[k] for k in fields if k in body})
                else:
                    # A price in another market than the one the game counts in is counted at the desk's
                    # price of that market's currency now, as a fill is (a Divine-market price in PoE 1).
                    market = body.get("market") or self.game.base
                    bridge = self._rate(league, market)
                    trade_id = self.ledger.add_trade(league, body["item"], body["side"], body["units"], body["price"],
                                                     body.get("note", ""), gold=body.get("gold"), market=market,
                                                     bridge=bridge)
                    answer = {"trade": {"id": trade_id, "price": self.ledger.trade(trade_id)["price"]}}
            elif path == "/api/order":
                if body.get("delete"):
                    self.ledger.delete_order(body["delete"])
                elif body.get("fill"):
                    order = self.ledger.order(body["fill"])
                    bridge = self._rate(league, order["market"])
                    trade_id = self.ledger.fill_order(body["fill"], body["units"], bridge=bridge,
                                                      record_trade=bool(body.get("record_trade", True)))
                    # The page offers the plan's sell order once a buy's fill is in the ledger.
                    answer = {"trade": {"id": trade_id}} if trade_id is not None else {}
                elif body.get("status"):
                    self.ledger.set_order_status(body["id"], body["status"])
                elif body.get("repost"):
                    # Cancelled in game and posted again: the old order's item, side and market carry over.
                    self.ledger.repost_order(body["repost"], body["currency_units"], body["item_units"], body["units"],
                                             gold=body.get("gold"))
                else:
                    # The page sends the item's id; the screen check's record key sends its name.
                    self.ledger.add_order(league, self._ledger_item(self.desk(league), body["item"]), body["side"],
                                          body["market"], body["currency_units"],
                                          body["item_units"], body["units"], gold=body.get("gold"))
            elif path == "/api/recipe_check":
                if body.get("delete"):
                    self.ledger.delete_recipe_check(body["delete"])
                elif body.get("clear"):
                    self.ledger.clear_recipe_check(body["clear"])
                else:
                    self.ledger.check_recipe(body["key"], body["status"], body.get("note", ""))
            elif path == "/api/recipe":
                if body.get("delete"):
                    self.ledger.delete_fixed(body["delete"])
                else:
                    # The desk's form sends names, as the CLI takes them; ids still work.
                    inputs = [[self._item_ref(item), units] for item, units in body["inputs"]]
                    self.ledger.add_fixed(body["kind"], inputs, self._item_ref(body["output"]), body.get("gives", 1),
                                          body.get("note", ""))
            elif path == "/api/snapshot":
                answer = self.api_snapshot_post(league, body)
            elif path == "/api/watch":
                self.ledger.watch(league, body["item"], bool(body.get("on", True)))
            elif path == "/api/settings":
                for key, value in body.items():
                    if key not in SETTINGS:
                        raise ValueError(f"unknown setting {key}")
                    if value in (None, ""):
                        self.ledger.set(key, SETTINGS[key])  # empty restores the default (no assumed fee)
                        continue
                    value = float(value)
                    if not (math.isfinite(value) and value >= 0):
                        raise ValueError(f"{key} must be a number of zero or more")
                    self.ledger.set(key, value)
            elif path == "/api/league":
                self.ledger.set("league", body["league"])
            elif path == "/api/sync":
                self.request_sync(backfill=bool(body.get("backfill")))
            else:
                raise ApiError("Unknown endpoint.", 404)
        except (KeyError, ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err
        # The window that wrote draws itself again. Another window of the desk, or the page when the
        # screen check's record key wrote the order, learns of it from this count in `/api/status`.
        with self._writes_lock:
            self._writes += 1
            writes = self._writes
        return {"ok": True, "writes": writes, **answer}

    # ------------------------------------------------------------- rehearsal
    def rehearsal_banner(self) -> dict | None:
        """What every answer carries during a rehearsal."""
        practice = self.rehearsal
        return practice.banner() if practice else None

    def api_rehearsal(self, q: dict) -> dict:
        practice = self.rehearsal
        if not practice:
            return {"running": False}
        return {"running": True, **practice.banner(), "bankroll": practice.bankroll, "result": practice.result()}

    def api_rehearsal_post(self, path: str, body: dict) -> dict:
        try:
            if path == "/api/rehearsal/step":
                if not self.rehearsal:
                    raise ApiError("No rehearsal is running.", 409)
                if body.get("speed") is not None:
                    self.rehearsal.set_speed(float(body["speed"]))
                else:
                    self.rehearsal.step(int(body.get("hours", 1)))
                return self.api_rehearsal({})
            if body.get("stop"):
                return self.stop_rehearsal()
            return self.start_rehearsal(body)
        except (KeyError, ValueError, TypeError) as err:
            raise ApiError(f"Bad request: {err}") from err

    def start_rehearsal(self, body: dict) -> dict:
        """Start practice on a past league; any running rehearsal ends first (its result is returned too)."""
        league = str(body["league"])
        first, last = league_hours(self._live_cursor(), league)  # checked before a running rehearsal is ended
        if body.get("start") not in (None, ""):
            start = int(body["start"])
        else:
            start = first + int(float(body.get("start_day") or 0) * 24) * HOUR
        speed, bankroll = float(body.get("speed") or 0), body.get("bankroll")
        bankroll = float(bankroll) if bankroll not in (None, "") else DEFAULT_BANKROLL * self.game.unit
        if not first <= start <= last:
            raise ApiError(f"{league} has {(last - first) // HOUR // 24 + 1} days on disk; start inside them.")
        if not (math.isfinite(speed) and speed >= 0 and math.isfinite(bankroll) and bankroll > 0):
            raise ApiError("speed must be zero or more game hours per real minute, and bankroll a positive number.")
        ended = self.stop_rehearsal()["result"] if self.rehearsal else None
        practice = Rehearsal(self.root, league, first, last, start, realm=self.realm, speed=speed, bankroll=bankroll,
                             ledger_path=self._ledger.path.with_name(PRACTICE_FILE))
        with self._lock:
            self.rehearsal = practice
        return self.api_rehearsal({}) | {"previous": ended}

    def stop_rehearsal(self) -> dict:
        """End the rehearsal and report its result; the practice ledger stays on disk until the next one."""
        with self._lock:
            practice, self.rehearsal = self.rehearsal, None
        if not practice:
            return {"running": False, "result": None}
        result = practice.result()
        practice.close()
        return {"running": False, "result": result}

    # ---------------------------------------------------------------- icons
    def icon(self, item_id: str, realm: str | None = None) -> bytes | None:
        """An item's picture in the game the address names, PoE 1 when it names none. Not the game the
        desk shows: a browser keeps a picture for a week under its address, and the two games draw the
        Chaos Orb and the Divine Orb differently under one item id, so a window that still shows the
        other game must not be handed this game's orb under its own address."""
        realm = realm or DEFAULT
        if realm not in GAMES:
            return None
        art = (items.load(self.root, realm).get(item_id) or {}).get("art")
        if not art:
            return None
        # Each game has its own address and its own folder (`items.ICON_URLS`, `paths.icons_dir`). The
        # file is named like the address, so that it says what kind of picture it holds.
        url = items.ICON_URLS[realm].format(art=urllib.parse.quote(art))
        address = urllib.parse.urlsplit(url)
        path = icons_dir(self.root, realm) / (art.replace("/", "_") + Path(address.path).suffix)
        try:
            return path.read_bytes()  # kept for good, and read without waiting for any request below
        except OSError:
            pass
        # Many items share one picture (every level of an uncut gem), and a page that shows them asks
        # for each at the same moment under its own address. One of them asks the picture's address;
        # the others wait for it and read what it kept, or learn what it learnt.
        with self._icon_guard:
            turn = self._icon_turns.setdefault(path, threading.Lock())
        with turn:
            return self._ask_icon(url, address.netloc, path)

    def _ask_icon(self, url: str, host: str, path: Path) -> bytes | None:
        """Ask a picture's address for it and keep it at `path`. One caller at a time per picture."""
        try:
            return path.read_bytes()  # kept by the request this one waited for
        except OSError:
            pass
        # A picture the address does not have is not asked for again for a week: a page draws hundreds
        # of rows, each of which would ask again at every draw.
        absent, now = path.with_suffix(".none"), time.time()
        try:
            if now - absent.stat().st_mtime < ICON_RETRY_SECONDS:
                return None
        except OSError:
            pass
        # An address that failed in any other way is left alone for some minutes, and nothing is
        # written: it is slow, down, or asking for fewer requests. The wait is short for the same
        # reason. A browser keeps about six connections to the desk, and a picture that hangs on one
        # of them holds up the page's own questions.
        if now < self._icon_rest.get(host, 0.0):
            return None
        try:
            request = urllib.request.Request(url, headers={"User-Agent": archive.user_agent()})
            with urllib.request.urlopen(request, timeout=ICON_TIMEOUT) as response:
                data = response.read(ICON_BYTES + 1)
        except urllib.error.HTTPError as err:
            if err.code == 404:  # said by the address itself
                path.parent.mkdir(parents=True, exist_ok=True)
                absent.write_bytes(b"")
            else:
                self._icon_rest[host] = time.time() + ICON_REST_SECONDS
            return None
        except Exception:
            self._icon_rest[host] = time.time() + ICON_REST_SECONDS
            return None
        if len(data) > ICON_BYTES or items.picture_type(data) is None:
            self._icon_rest[host] = time.time() + ICON_REST_SECONDS  # a page of text, not a picture
            return None
        part = path.with_name(path.name + ".part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(data)
            part.replace(path)  # whole or not there: another request may be reading the folder
        except OSError:
            part.unlink(missing_ok=True)  # shown now, asked for again at the next draw
        return data


def screen_warning(state: dict, now: float) -> str | None:
    """One sentence for the page when the screen check is not working; None when it is.

    Its own words say why when it turned itself off; the rest are said here. Waiting for market data is
    normal on a first start, so it is a warning only once it has lasted far longer than a download.
    """
    if state["state"] == "off":
        return f"The screen check is off. {state.get('message') or 'Start it again.'}"
    if now - state["seen"] > SCREEN_QUIET_SECONDS:
        return ("The screen check has stopped answering, so your keys may not be heard. Start it again; in the "
                "Windows app, quit the app and open it again.")
    if state["state"] == "waiting" and now - state["t"] > SCREEN_WAIT_WARN_SECONDS:
        return ("The screen check is still waiting for market data, so it does not hear your keys yet. It starts "
                "by itself once the desk has the data.")
    return None


def _clip(value, limit: int) -> str | None:
    return str(value)[:limit] if value not in (None, "") else None


def _status(found: dict | None) -> str:
    return found["status"] if found else "unchecked"


def _flag(row: dict, checks: dict) -> None:
    """Add the latest in-game check of a row's recipe: confirmed, failed or unchecked."""
    found = checks.get(row["recipe_key"])
    row["check"] = _status(found)
    row["check_note"] = found["note"] if found else ""


GET_ROUTES = {
    "/api/status": "api_status", "/api/desk": "api_desk", "/api/item": "api_item", "/api/flips": "api_flips",
    "/api/arbitrage": "api_arbitrage", "/api/baskets": "api_baskets", "/api/league": "api_league", "/api/curve": "api_curve",
    "/api/cross_league": "api_cross_league",
    "/api/ledger": "api_ledger", "/api/stash": "api_stash", "/api/stash_plan": "api_stash_plan", "/api/worth": "api_worth",
    "/api/stash_round": "api_stash_round",
    "/api/snapshots": "api_snapshots", "/api/snapshot_diff": "api_snapshot_diff",
    "/api/names": "api_names",
    "/api/readings": "api_readings", "/api/hideout": "api_hideout", "/api/rehearsal": "api_rehearsal", "/api/ratio": "api_ratio",
    "/api/search_string": "api_search_string",
    "/api/game": "api_game",
}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "VaalStreet/2"

        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str, cache: str = "no-store",
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload, status: int = 200) -> None:
            if isinstance(payload, dict) and app.rehearsal and "rehearsal" not in payload:
                # Every answer says it is practice, so the page can show a banner and never pass for live.
                payload = payload | {"rehearsal": app.rehearsal_banner()}
            self._send(status, json.dumps(payload, separators=(",", ":"), default=_default).encode(), "application/json")

        def _local(self) -> bool:
            """Refuse cross-site requests: a web page must not be able to drive the desk."""
            host = (self.headers.get("Host") or "").split(":")[0]
            origin = self.headers.get("Origin")
            if host not in ("127.0.0.1", "localhost", "[::1]"):
                return False
            if origin and urllib.parse.urlparse(origin).hostname not in ("127.0.0.1", "localhost", "::1"):
                return False
            return True

        def _guarded(self, fn) -> None:
            if not self._local():
                self._json({"error": "Local requests only."}, 403)
                return
            # The whole request works on the game the desk shows now, whatever it is switched to
            # meanwhile. A window that still shows the other game says which one it means
            # (`GAME_HEADER`) and is told the game changed, so it can never write to the wrong ledger.
            shown = app._active
            release = app.on(shown)
            try:
                meant = self.headers.get(GAME_HEADER)
                if meant and meant != shown:
                    self._json({"error": f"The desk now shows {GAMES[shown].short}.", "game": shown}, 409)
                    return
                fn()
            except ApiError as err:
                self._json({"error": str(err)}, err.status)
            except LookupError as err:
                self._json({"error": str(err)}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as err:
                traceback.print_exc()
                self._json({"error": f"{type(err).__name__}: {err}"}, 500)
            finally:
                release()

        def do_GET(self) -> None:
            self._guarded(self._get)

        def do_POST(self) -> None:
            self._guarded(self._post)

        def do_DELETE(self) -> None:
            self._guarded(self._delete)

        def _delete(self) -> None:
            if urllib.parse.urlparse(self.path).path != "/api/rehearsal":
                raise ApiError("Unknown endpoint.", 404)
            self._json(app.stop_rehearsal())

        def _get(self) -> None:
            url = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            if url.path in GET_ROUTES:
                self._json(getattr(app, GET_ROUTES[url.path])(q))
            elif url.path == "/api/export":
                # A file to save, not a page: the byte order mark lets Excel read the item names right.
                name, text = app.export(q.get("what", ""), q.get("league"))
                self._send(200, (export.BOM + text).encode("utf-8"), "text/csv; charset=utf-8",
                           headers={"Content-Disposition": f'attachment; filename="{name}"'})
            elif url.path == "/icon":
                data = app.icon(q.get("id", ""), q.get("game"))
                if data:
                    self._send(200, data, items.picture_type(data) or "image/png", "max-age=604800")
                else:
                    self._send(404, b"", "text/plain")
            else:
                name = "index.html" if url.path in ("/", "") else url.path.lstrip("/")
                file = (WEB / name).resolve()
                if WEB.resolve() not in file.parents or not file.is_file():
                    self._send(404, b"Not found", "text/plain")
                    return
                ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                self._send(200, file.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ""))

        def _post(self) -> None:
            url = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_000_000:
                raise ApiError("Request too large.", 413)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError as err:
                raise ApiError("Body must be JSON.") from err
            if "json" not in (self.headers.get("Content-Type") or ""):
                raise ApiError("Content-Type must be application/json.", 415)
            if url.path == "/api/stash/paste":
                self._json(app.api_stash_paste(body))
            elif url.path == "/api/basket":
                self._json(app.api_basket(body))
            elif url.path == "/api/reading":
                self._json(app.api_reading(body))
            elif url.path == "/api/screen_state":
                self._json(app.api_screen_state(body))
            elif url.path == "/api/hideout":
                self._json(app.api_hideout_post(body))
            elif url.path == "/api/stash":
                self._json(app.api_stash_post(body))
            elif url.path in ("/api/rehearsal", "/api/rehearsal/step"):
                self._json(app.api_rehearsal_post(url.path, body))
            elif url.path == "/api/game":
                self._json(app.set_game(str(body.get("game") or "")))
            else:
                self._json(app.api_post(url.path, body))

    return Handler


def _default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return _num(o)
    raise TypeError(type(o).__name__)


def _listen(port: int, root: Path | None, sync: bool) -> tuple[ThreadingHTTPServer, App]:
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), None)
    except OSError as err:
        raise RuntimeError(f"Cannot listen on port {port} ({err.strerror}). Is the desk already running? "
                           f"Try --port {port + 1}.") from err
    app = App(root, sync=sync)
    httpd.RequestHandlerClass = make_handler(app)
    return httpd, app


class Running:
    """A desk that answers on a background thread, for a program that has other work on its main thread."""

    def __init__(self, httpd: ThreadingHTTPServer, app: App) -> None:
        self.httpd, self.app = httpd, app
        self.port = httpd.server_port
        # 127.0.0.1 and not localhost: on Windows localhost can resolve to ::1 first, where nothing listens.
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=httpd.serve_forever, name="vaal-desk", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.app._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)


def start(port: int = 3000, root: Path | None = None, *, sync: bool = True) -> Running:
    """Start the desk without blocking. Port 0 takes any free port; read it from the result."""
    return Running(*_listen(port, root, sync))


def serve(port: int = 3000, root: Path | None = None, *, sync: bool = True) -> None:
    httpd, app = _listen(port, root, sync)
    print(f"Vaal Street desk: http://localhost:{httpd.server_port}   (data in {app.root})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app._stop.set()
        httpd.server_close()
