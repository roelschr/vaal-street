"""Screen check: read the order you are placing off the Currency Exchange window when you press a
key, and record it in your Ledger.

It runs as its own small process, `vaalstreet screen` (or inside the Windows app's one process,
`desktop.py`), next to the game, under Windows Python, because a Python inside WSL can neither
see the Windows screen nor hear Windows hotkeys. It talks to the desk over `http://localhost:<port>`
(WSL2 forwards localhost) and never opens the desk's archive or ledger itself.

GGG's rules for tools that read the screen shape the whole design (see docs/data-sources.md):
- One capture per manual key press; its text is recognised, and the offer's own row a second time,
  enlarged, from the same picture (`make_recognise`). There is no timer, no polling
  and no trigger on window or log changes. Presses that arrive while a reading is still running are
  dropped, not queued, so a held key cannot turn into a stream of captures.
- The player knows what is read: the console says which rectangle is captured, and every press
  echoes what was read ("buy 64 Orb of Alteration for 1 Divine"), so a misread digit is caught.
- Nothing is sent to the game: no keys, clicks, chat or mouse moves.
- No game memory or files are read, and the screenshot lives in memory only.
- Each press writes the order read, with the amounts typed and its Gold, to the Ledger through the
  desk's API (`record_order`); the player posts the order in game. It needs both amounts read
  without doubt, and the same order read again within a minute is not written twice.
- After each press the companion tells the local desk whether it worked and one sentence about it:
  the order it recorded ("Recorded: buying 40 Test Orb for 3 Divine.") or what to do now that it
  could not. The page shows that sentence, and the recorded order under Orders; it says nothing of
  a press that worked beyond that. The desk keeps the sentences in memory only. Neither the
  recognised text nor the screenshot is sent, stored or shown; the console prints what was read.

The desk's prices are an hour behind the game, so the companion passes no judgement on the order:
the player checks it against the live order book in game.

The parser is the testable core. It is a pure function from recognised text lines to one offer,
matched against the desk's item names. The layout is the game's own, read from the live window in
November 2026 (`_find_items` describes it): the "Market Ratio", "I Want" and "I Have" labels, then
one row with the wanted item's name, its amount, the ratio, the other amount and the offered item's
name, then the Gold above "Place Order". Text recognition often drops spaces ("OrbofAlteration"),
and a whole-screen capture holds other text too (minimap names, the desk's own page). When the
parser is not sure, it fails with a message that tells the player to press again or type the offer,
rather than guessing.

The companion also counts a stack you copy in game with the game's own copy key into your stash
list, while a hideout window of the desk is open, and only where it can: under Windows Python. That
reads the clipboard, not the screen, once per press, and lives in `clipboard.py`. Both keys go
through one `PressGate`, so only one read runs at a time. Both work only while a hideout window of
the desk is open: the desk is asked before each read (`hideout_open`), and with none open the record
key takes no screenshot and the page says to open one.

The optional libraries (`pip install "vaalstreet[screen]"`) are imported only when the companion
starts, so the rest of the package never needs them.
"""

from __future__ import annotations

import dataclasses
import difflib
import functools
import json
import math
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

from vaalstreet.check import parse_ratio
from vaalstreet.games import GAMES

# The currencies an order can be priced in, as (name, market), the one the desk counts in first.
# These are PoE 1's; the desk says which the game on screen has (`DeskClient.names`).
CURRENCIES = (("Chaos Orb", "chaos"), ("Divine Orb", "divine"))
# Ctrl+Alt+C is the game's own "copy item with advanced details", and the listener does not swallow
# keys (the game sees every press too), so the default stays clear of the game's bindings.
DEFAULT_RECORD_HOTKEY = "<ctrl>+<alt>+<f10>"
RECORD_AGAIN_SECONDS = 60.0  # the same order read again this soon is the same press repeated, not a second order
STATE_SECONDS = 20.0  # how often the companion tells the desk it is still there
DEFAULT_DESK = "http://localhost:3000"
GAME_HEADER = "X-Vaal-Game"  # the desk's own name for it (`server.GAME_HEADER`); the companion does not import the server
SETTINGS_FILE = "screen.json"
# A name is accepted only if it is this close to a known item, and clearly closer than the next
# best one: "Orb of Alteration" and "Orb of Augmentation" must never be confused.
NAME_CUTOFF = 0.85
NAME_MARGIN = 0.06
LABELS = ("iwant", "ihave")
NO_HIDEOUT = "Not recorded: the record key works while the hideout window is open. Open it, then press the key again."
TRY_AGAIN = "press the key again, or record the order by hand on the desk's Ledger page."
INSTALL = ('The screen check needs its optional libraries. On Windows, in the Python you run it with:\n'
           '    pip install "vaalstreet[screen]"\n'
           '(from a checkout: pip install -e ".[screen]"). See "Screen check" in the README.')


class ScreenError(ValueError):
    """The recognised text could not be read with confidence; the message says what to do.

    `text` is the item text that matched no name, when that was the trouble.
    """

    def __init__(self, message: str, text: str | None = None):
        super().__init__(message)
        self.text = text


class DeskUnreachable(RuntimeError):
    """The desk did not answer at all, as opposed to answering with an error."""


@dataclasses.dataclass
class Reading:
    item: str
    market: str  # "chaos" or "divine" (in PoE 2 also "exalted"): the currency the offer is priced in
    side: str  # "buy": you give currency for the item; "sell": you give the item for currency
    item_units: float
    currency_units: float
    stock: float | None = None
    # The amounts the player typed into the window either side of the ratio, when both were read
    # without doubt (`_row_amounts`); otherwise both None.
    want_amount: int | None = None
    have_amount: int | None = None
    # The Gold the window says the order costs, when a number stands alone above "Place Order".
    gold: int | None = None

    def describe(self) -> str:
        """What was read, in the words a player would say it, so a misread is easy to spot."""
        text = (f"{self.side} {self.item_units:g} {self.item} for {self.currency_units:g} "
                f"{self.market.title()}")
        return text + (f" ({self.stock:g} on offer)" if self.stock else "")


# ------------------------------------------------------------------ parsing
def _key(text: str) -> str:
    """Case, spaces and punctuation removed: recognition often drops spaces between words."""
    return re.sub(r"[^0-9a-z]", "", text.casefold())


def correction_key(text: str) -> str:
    """The key a correction is saved under: the text as `match_name` sees it."""
    return _key(text)


def match_name(text: str, names: Iterable[str], corrections: dict[str, str] | None = None) -> str | None:
    """The one item name `text` is, or None when no name is close enough or two are about as close.

    `corrections` (normalised text -> item name) are the player's own: "when it reads this, it means
    that item". Only an exact match of the text counts, and only for an item among `names`; a text
    merely like a corrected one still goes through the similarity rule below.
    """
    key = _key(text)
    if len(key) < 3:
        return None
    keys = {}
    for name in names:
        keys.setdefault(_key(name), name)
    meant = (corrections or {}).get(key)
    if meant is not None and _key(meant) in keys:
        return keys[_key(meant)]
    if key in keys:
        return keys[key]
    scored = sorted(((difflib.SequenceMatcher(None, key, k).ratio(), k) for k in keys), reverse=True)
    if not scored or scored[0][0] < NAME_CUTOFF:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < NAME_MARGIN:
        return None
    return keys[scored[0][1]]


# Digits as recognition misreads them; fixed only inside number tokens, never in names
# ("Orb of Alteration" holds both an O and an l).
_DIGITS = str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1", "|": "1"})
_DIGITS_RUN = r"[0-9OolI|][0-9OolI|,.]*(?![0-9OolI|,.])"
_NUM = r"(?<![A-Za-z0-9])" + _DIGITS_RUN  # not the tail of a word
_RATIO_ROW = re.compile(rf"({_NUM})\s*[:;]\s*({_NUM})")
_NOT_A_NAME = ("iwant", "ihave", "marketratio", "placeorder", "availabletrades", "competingtrades", "nostock")


def _number(token: str) -> float:
    """A recognised number, with letter-for-digit misreads fixed and thousands commas removed."""
    raw = token.strip().translate(_DIGITS).replace(" ", "")
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", raw):
        raw = raw.replace(",", "")
    raw = raw.replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", raw):
        raise ValueError(token)
    return float(raw)


def _label(lines: list[str], label: str) -> int | None:
    for k, line in enumerate(lines):
        if _key(line).startswith(label):
            return k
    return None


# How far under the labels the two names are looked for. The window's own rows end within a few
# lines; the rest of a whole-screen capture (the desk's page can be on screen too) holds other names.
NAME_WINDOW = 14
NEARLY = 0.7
AMOUNTS_AGREE = 0.02  # the shown ratio is rounded to two or three digits
_EMPTY_SIDE = ("selectcurrency", "clicktoselect")


def _wordy(text: str) -> bool:
    """Text that could be a name: letters, and not a number or a ratio with misread digits."""
    return bool(_key(text)) and not re.fullmatch(rf"\W*{_DIGITS_RUN}(\s*[:;]\s*{_DIGITS_RUN})?\W*", text.strip())


def _nearness(text: str, names: list[str]) -> float:
    """How close `text` is to the nearest item name, or 0 when it is too far to be a misread of one.

    Other text on screen (minimap names, buttons) must not be offered for teaching. Short words are
    never offered: "SHOP" is three quarters of the way to an item called "Hope".
    """
    key = _key(text)
    if len(key) < 6:
        return 0.0
    best = max((difflib.SequenceMatcher(None, key, _key(n)).ratio() for n in names), default=0.0)
    return best if best >= NEARLY else 0.0


def _find_items(lines: list[str], want_at: int, have_at: int, names: list[str],
                corrections: dict[str, str] | None = None) -> tuple[str, str, int, int]:
    """(item wanted, item offered, and the line each name stands on).

    The game's window, as its recognised text reads top to bottom and left to right (seen in game,
    November 2026): "MARKET RATIO"; then "I WANT", the market's ratio, "I HAVE" on one row; then one
    row with the wanted item's name, its amount, the ratio, the other amount, and the offered item's
    name; then the Gold and "PLACE ORDER". So both names come after both labels and above the
    button, the wanted one first.
    """
    start = max(want_at, have_at) + 1
    end = min(len(lines), start + NAME_WINDOW)
    # The window's own names stand above its "Place Order" button; the desk's page, if it is on
    # screen, has item names of its own further down.
    end = next((k for k in range(start, end) if _key(lines[k]).startswith("placeorder")), end)
    window = [k for k in range(start, end) if _wordy(lines[k]) and not _key(lines[k]).startswith(_NOT_A_NAME)]
    if any(_key(lines[k]).startswith(_EMPTY_SIDE) for k in window):
        raise ScreenError("One side of the exchange window has no item yet. Pick both items in game, then press the key again.")
    named = [(k, name) for k in window if (name := match_name(lines[k], names, corrections))]
    if len(named) >= 2:
        return named[0][1], named[1][1], named[0][0], named[1][0]
    # The line nearest to some item's name is the likely misread: offer it for teaching.
    used = {k for k, _ in named}
    near = max(((_nearness(lines[k], names), -k) for k in window if k not in used), default=(0.0, 0))
    if near[0]:
        text = lines[-near[1]].strip()
        raise ScreenError(f"Couldn't tell which item \"{text}\" is; {TRY_AGAIN}", text=text)
    raise ScreenError(f"Couldn't read {'one of the two items' if named else 'the two items'} under the labels; {TRY_AGAIN}")


def parse_screen(text: str | Iterable[str], names: Iterable[str],
                 corrections: dict[str, str] | None = None,
                 currencies: Iterable[tuple[str, str]] | None = None) -> Reading:
    """One offer from the recognised text of the exchange window.

    `names` are the desk's item names for the league, `corrections` the player's own (see
    `match_name`), `currencies` the game's (`CURRENCIES`, PoE 1's, when none are given). Raises
    ScreenError with a plain message whenever a part cannot be read with confidence.
    """
    currencies = [tuple(c) for c in (currencies or CURRENCIES)]
    by_key = {_key(name): market for name, market in currencies}
    order = [market for _, market in currencies]
    # Recognition returns some punctuation in its full-width form ("1：2"); fold it to the plain one.
    lines = [unicodedata.normalize("NFKC", ln) for ln in (text.splitlines() if isinstance(text, str) else list(text))
             if ln.strip()]
    names = list(dict.fromkeys([*(name for name, _ in currencies), *names]))
    want_at, have_at = _label(lines, "iwant"), _label(lines, "ihave")
    if want_at is None or have_at is None:
        raise ScreenError("Couldn't find the \"I Want\" and \"I Have\" labels. Check the captured area covers the "
                          f"exchange window (vaalstreet screen --calibrate), then {TRY_AGAIN}")
    want, have, want_k, have_k = _find_items(lines, want_at, have_at, names, corrections)
    if want == have:
        raise ScreenError(f"Read {want} on both sides; {TRY_AGAIN}")

    ratio_at = _label(lines, "marketratio")
    search = lines[ratio_at:] if ratio_at is not None else lines
    # The offer read is the player's own: the amounts typed either side of the ratio on the names'
    # row, else that row's ratio (the market's suggestion until the player types). Only when neither
    # is read does the market's ratio at the top of the window count.
    want_amount, have_amount = _row_amounts(lines, want_k, have_k)
    own = None
    if 0 < have_k - want_k <= 6:
        for line in lines[want_k + 1:have_k]:
            m = _RATIO_ROW.search(line)
            if m:
                try:
                    own = (_number(m.group(1)), _number(m.group(2)))
                except ValueError:
                    own = None
                break
    rows = []
    for k, line in enumerate(search):
        for m in _RATIO_ROW.finditer(line):
            try:
                rows.append((k, _number(m.group(1)), _number(m.group(2))))
            except ValueError:
                continue
    if want_amount is not None:
        want_units, have_units = float(want_amount), float(have_amount)
    elif own:
        want_units, have_units = own
    else:
        if not rows and any(_key(ln) == "nostock" for ln in search):
            raise ScreenError("The window shows \"No Stock\" for this pair, so there is no market ratio to read. "
                              "Type your own amounts on both sides and press the key again.")
        if not rows:
            raise ScreenError(f"Couldn't read the ratio; {TRY_AGAIN}")
        if ratio_at is None and len({r[1:] for r in rows}) > 1:
            raise ScreenError(f"Read more than one ratio and no \"Market Ratio\" label to pick one; {TRY_AGAIN}")
        _, want_units, have_units = rows[0]

    # The window reads want : have. Whichever side is Chaos or Divine is the market's currency;
    # Divine against Chaos is the Divine Orb's own Chaos market. In general, of two currencies the
    # one the desk lists first is the market and the other is the item: an Exalted Orb against a
    # Divine in PoE 2 is the Exalted Orb's Divine market.
    want_cur, have_cur = by_key.get(_key(want)), by_key.get(_key(have))
    if want_cur and have_cur:
        market = min(want_cur, have_cur, key=order.index)
        item, side = (have, "sell") if market == want_cur else (want, "buy")
    elif have_cur:
        item, market, side = want, have_cur, "buy"
    elif want_cur:
        item, market, side = have, want_cur, "sell"
    else:
        words = " or ".join(m.title() for m in order)
        raise ScreenError(f"Neither side is {words} ({want} for {have}); the desk only records orders "
                          f"priced in {words}.")
    item_side, money_side = (want_units, have_units) if side == "buy" else (have_units, want_units)
    ratio = f"{item_side:g}:{money_side:g}"
    item_units, currency_units = parse_ratio(ratio, market)  # the same rules as a ratio typed on the desk
    return Reading(item, market, side, item_units, currency_units, None, want_amount, have_amount,
                   _gold_fee(lines, have_k))


def _row_amounts(lines: list[str], want_k: int, have_k: int) -> tuple[int | None, int | None]:
    """The two amounts on the game's own row: wanted name, amount, ratio, amount, offered name.

    Only that exact shape counts: one whole number on each side of one ratio, between the two names,
    and the two numbers must give the ratio shown between them.
    """
    if not 0 < have_k - want_k <= 6:
        return None, None
    between = [ln for ln in lines[want_k + 1:have_k] if not _wordy(ln) or _RATIO_ROW.search(ln)]
    if len(between) != 3 or not _RATIO_ROW.fullmatch(between[1].strip()):
        return None, None
    a, b = _amount(between[0].strip()), _amount(between[2].strip())
    if a is None or b is None:
        return None, None
    # The window shows the ratio of the two amounts between them. Amounts that do not give that ratio
    # hold a misread digit ("11" for "1"), and a wrong amount must never reach the Ledger.
    m = _RATIO_ROW.fullmatch(between[1].strip())
    try:
        left, right = _number(m.group(1)), _number(m.group(2))
    except ValueError:
        return None, None
    if left <= 0 or right <= 0 or abs((a / b) / (left / right) - 1) > AMOUNTS_AGREE:
        return None, None
    return a, b


_GOLD = re.compile(r"\d{1,3}(?:[.,]\d{3})+|\d+")


def _gold_fee(lines: list[str], have_k: int) -> int | None:
    """The Gold the order costs: the last number standing alone between the names' row and "Place Order".

    Seen in game: "455" and "2.100" (the recognition returns the thousands comma as a full stop),
    with minimap text sometimes between. No "Place Order" within a few lines, no Gold.
    """
    found = None
    for line in lines[have_k + 1:have_k + 9]:
        if _key(line).startswith("placeorder"):
            return found
        text = line.strip()
        if _GOLD.fullmatch(text):
            found = int(re.sub(r"[.,]", "", text))
    return None


def _amount(token: str) -> int | None:
    if not re.search(r"\d", token):
        return None  # a lone "O", "l" or "I" is a letter, not a number
    try:
        value = _number(token)
    except ValueError:
        return None
    return int(value) if value == int(value) and value > 0 else None


# ------------------------------------------------------------------ desk client
class DeskClient:
    """The desk's local HTTP API, with the standard library only."""

    def __init__(self, base_url: str = DEFAULT_DESK, league: str | None = None, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.league = league
        self.timeout = timeout
        self.corrections: dict[str, str] = {}  # the player's own, refreshed with every `names()`
        self.currencies: list[tuple[str, str]] | None = None  # the game's, likewise; None from an older desk
        self.game: str | None = None  # the game the desk shows, as it last said

    def _call(self, path: str, body: dict | None = None, mine: bool = False) -> dict:
        """One request. `mine` marks one that reads or writes a game's own records (a worth, a stash
        line, an order): it names the game the desk last said it shows, and the desk refuses it if the
        player has switched games since, so what was read in one game never lands in the other's ledger."""
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if data else {}
        if mine and self.game:
            headers[GAME_HEADER] = self.game
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as err:
            try:
                message = json.loads(err.read()).get("error") or str(err)
            except Exception:
                message = str(err)
            raise RuntimeError(message) from err
        except urllib.error.URLError as err:
            raise DeskUnreachable(f"Can't reach the desk at {self.base_url} ({err.reason}). Is `vaalstreet serve` "
                                  "running?") from err

    def names(self) -> tuple[str, list[str]]:
        query = "?" + urllib.parse.urlencode({"league": self.league}) if self.league else ""
        out = self._call("/api/names" + query)
        self.corrections = dict(out.get("corrections") or {})  # an older desk sends none
        self.currencies = [tuple(c) for c in out["currencies"]] if out.get("currencies") else None
        self.game = out.get("game") or self.game
        return out["league"], out["names"]

    def worth(self, item: str, units: float) -> dict:
        """What a holding is worth, for the stack check. Nothing is saved on the desk."""
        query = {"item": item, "units": f"{units:g}"} | ({"league": self.league} if self.league else {})
        return self._call("/api/worth?" + urllib.parse.urlencode(query), mine=True)

    def hideout_open(self) -> bool:
        """Whether the desk wants the companion's keys read now: true while a hideout window is open."""
        out = self._call("/api/hideout")
        self.game = out.get("game") or self.game
        return out.get("open") is True

    def set_stash(self, item: str, units: float, league: str) -> dict:
        """Set one line of the stash list (the stack check); answers with the list, valued."""
        return self._call("/api/stash", {"league": league, "item": item, "units": units}, mine=True)

    def order(self, reading: "Reading", league: str) -> dict:
        """Record the order a reading shows, with its amounts, in the Ledger (the record key)."""
        items, money = ((reading.want_amount, reading.have_amount) if reading.side == "buy"
                        else (reading.have_amount, reading.want_amount))
        common = math.gcd(items, money)
        return self._call("/api/order", {"league": league, "item": reading.item, "side": reading.side,
                                         "market": reading.market, "item_units": items // common,
                                         "currency_units": money // common, "units": items, "gold": reading.gold},
                          mine=True)

    def state(self, state: str, message: str | None = None, **keys) -> dict:
        """Tell the desk what the screen check is doing: waiting, listening, reading, or off and why."""
        return self._call("/api/screen_state", {"state": state, "message": message, **keys})

    def reading(self, report: dict) -> dict:
        """Tell the desk what came of one press (`press_report`); it keeps the last few in memory."""
        return self._call("/api/reading", report)


def press_report(kind: str, ok: bool, message: str, league: str | None = None) -> dict:
    """What the desk is told about one press: which key (`screen`, the record key, or `stack`, a copy
    in game), whether it worked, and one sentence: what was recorded or counted, or what to do now.
    Nothing that was read is in it beyond what that sentence names: no recognised text, no screenshot,
    no copied text."""
    return {"kind": kind, "ok": bool(ok), "message": message, "league": league}


def tell_desk(desk, report: dict) -> bool:
    """Send what came of a press to the desk; True if it took it. A desk that cannot take it (one older
    than the companion, or a test stand-in) is not told, and the press goes on as before."""
    send = getattr(desk, "reading", None)
    if send is None:
        return False
    try:
        send(report)
    except RuntimeError:
        return False
    return True


def hideout_open(desk) -> bool:
    """True if a hideout window of the desk is open, which is when the companion's keys work. A desk
    that says no, cannot be asked, or does not know the question means no: nothing is read then."""
    ask = getattr(desk, "hideout_open", None)
    if ask is None:
        return False
    try:
        return ask() is True
    except Exception:
        return False


def tell_state(desk, state: str, message: str | None = None, **keys) -> bool:
    """Tell the desk the screen check's own state, for the page; True if it took it.

    The page is the only place the Windows app can show it: there is no console there. Like
    `tell_desk`, a desk that cannot take it is not told, and nothing else changes. That covers any
    failure, a desk that answers too late or drops the connection included: this is only a notice,
    and it must never end the thread that repeats it or stand in for a press's own error.
    """
    send = getattr(desk, "state", None)
    if send is None:
        return False
    try:
        send(state, message, **keys)
    except Exception:
        return False
    return True


# ------------------------------------------------------------------ one press
def record_order(reading: Reading, desk, league: str, say: Callable[[str], None], recent: dict | None = None,
                 clock: Callable[[], float] = time.monotonic) -> tuple[bool, str]:
    """Write the order the window shows to the Ledger through the desk: (written, what happened in words).

    It needs both amounts, read without doubt. The same order read again within a minute is the same
    press repeated and is not written twice. Nothing is sent to the game: the player posts the order.
    """
    def told(written: bool, words: str) -> tuple[bool, str]:
        say(f"  {words}")
        return written, words

    if reading.want_amount is None or reading.have_amount is None:
        return told(False, "Not recorded: couldn't read an amount on both sides of the ratio. Type both amounts in "
                           "the window and press the key again, or record the order on the Ledger page.")
    key = (league, reading.item, reading.side, reading.market, reading.want_amount, reading.have_amount)
    now = clock()
    if recent is not None and now - recent.get(key, -1e9) < RECORD_AGAIN_SECONDS:
        return told(False, "Not recorded again: this is the order recorded a moment ago. For a second order like "
                           "it, wait a minute or record it on the Ledger page.")
    try:
        desk.order(reading, league)
    except RuntimeError as err:
        return told(False, f"Not recorded: {err}")
    if recent is not None:
        recent[key] = now
    items, money = ((reading.want_amount, reading.have_amount) if reading.side == "buy"
                    else (reading.have_amount, reading.want_amount))
    gold = f"{reading.gold:,} Gold" if reading.gold is not None else "no Gold read"
    words = (f"Recorded: {'buying' if reading.side == 'buy' else 'selling'} {items:,} {reading.item} for "
             f"{money:,} {reading.market.title()}.")
    say(f"  {words[:-1]} in your Ledger, {gold}. Didn't post it? Delete it under Orders on the Ledger page.")
    return True, words


def handle_press(capture: Callable[[], object], recognise: Callable[[object], list[str]],
                 desk: DeskClient, say: Callable[[str], None] = print,
                 recent: dict | None = None, front_game: Callable[[], str | None] | None = None) -> Reading | None:
    """Everything one key press does: one capture, one recognition of it, one order recorded, one report.

    The screenshot is a local variable and is dropped when this returns; nothing is written to disk.
    The order read is written to the Ledger (`record_order`). The desk is then told whether that
    worked, in one sentence (`press_report`): the order recorded, or what to do now. The app has no
    console, so a press that fails must say so on the page. Returns what was read, or None when
    nothing could be.

    The key works while a hideout window of the desk is open, as the copy key does (`clipboard.py`):
    the desk is asked first, and with none open no screenshot is taken. Unlike a copy, this key is
    pressed only on purpose, so the page says what to do.

    The desk shows one game at a time, and its answer just now said which. `front_game` says which
    game's window is in front (`WindowsClipboard.front_game`, by the window's title). When that is the
    other game, no screenshot is taken either: many items and both games' Chaos and Divine Orbs have
    the same names, so the order would be read without complaint and written into the wrong game's
    ledger. A window that names neither game, or no way to ask, changes nothing.
    """
    if not hideout_open(desk):
        say("  No hideout window is open, so the screen was not read. Open the hideout window (H on the "
            "desk's page), then press the key again.")
        tell_desk(desk, press_report("screen", False, NO_HIDEOUT))
        return None
    front, shown = (front_game() if front_game else None), getattr(desk, "game", None)
    if front in GAMES and shown in GAMES and front != shown:
        say(f"  The desk shows {GAMES[shown].short}, but the game in front is {GAMES[front].short}, so the "
            "screen was not read.")
        tell_desk(desk, press_report("screen", False, f"Not recorded: the desk shows {GAMES[shown].short}, but the "
                                                      f"game in front is {GAMES[front].short}. Switch the game on "
                                                      "the desk, then press the key again."))
        return None
    try:
        image = capture()
        lines = recognise(image)
    except Exception as err:
        tell_desk(desk, press_report("screen", False, f"The screen could not be read ({type(err).__name__}: {err}). "
                                                      "Press the key again."))
        raise
    del image
    league, names = desk.names()
    try:
        reading = parse_screen(lines, names, getattr(desk, "corrections", None), getattr(desk, "currencies", None))
    except ScreenError as err:
        say(f"  {err}")
        # The console quotes the text that matched no name; the desk is not sent recognised text.
        told = f"Couldn't tell which item one of the two names is; {TRY_AGAIN}" if err.text else str(err)
        tell_desk(desk, press_report("screen", False, told, league))
        return None
    except ValueError:
        # The ratio rules' own refusal (a misread "O:1" reads as zero), whose words may quote what was
        # read: the page gets its own sentence, the console the refusal as before.
        tell_desk(desk, press_report("screen", False, f"Couldn't read the ratio; {TRY_AGAIN}", league))
        raise
    say(f"  Read: {reading.describe()}")
    recorded, words = record_order(reading, desk, league, say, recent)
    tell_desk(desk, press_report("screen", recorded, words, league))
    return reading


class PressGate:
    """Hands hotkey presses to the main thread, one at a time.

    The hotkey callback runs inside the system keyboard hook, where slow work lags all input, so it
    only sets a flag. The main thread does the work. A press that arrives while a reading is running
    is dropped, so one press is always one capture and nothing captures on its own.

    A press may bring its own job, as the copy key does for the stack check. It goes through the
    same gate, so a screen read and a clipboard read never run at once and neither queues.
    """

    def __init__(self):
        self._pressed = threading.Event()
        self._busy = threading.Lock()
        self._job: Callable[[], object] | None = None
        self.stopped = threading.Event()

    def press(self, job: Callable[[], object] | None = None) -> bool:
        """Called from a hotkey; True if the press was taken, False if a reading was already running.

        `job` is what this press should do instead of the work `serve` was given.
        """
        if self._busy.locked() or self._pressed.is_set():
            return False
        self._job = job
        self._pressed.set()
        return True

    def busy(self) -> bool:
        """True while a press is being worked on."""
        return self._busy.locked()

    def stop(self) -> None:
        self.stopped.set()
        self._pressed.set()

    def serve(self, work: Callable[[], object]) -> None:
        """Run `work` once per taken press until stopped. Nothing runs without a press.

        The wait wakes twice a second and goes back to waiting. On Windows a wait with no end never
        hears Ctrl+C in the console, so the companion could not be stopped.
        """
        while True:
            while not self._pressed.wait(0.5):
                pass
            if self.stopped.is_set():
                return
            with self._busy:
                job, self._job = self._job or work, None
                self._pressed.clear()
                try:
                    job()
                except Exception as err:  # one bad press must not end the companion
                    print(f"  That press failed: {err}")


# ------------------------------------------------------------------ settings and libraries
def load_settings(root: Path) -> dict:
    try:
        return json.loads((root / SETTINGS_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_settings(root: Path, settings: dict) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / SETTINGS_FILE
    path.write_text(json.dumps(settings, indent=2))
    return path


def parse_region(text: str) -> dict:
    """"left top width height" (spaces or commas) as an mss region."""
    parts = [p for p in re.split(r"[,\s]+", text.strip()) if p]
    if len(parts) != 4 or not all(p.lstrip("-").isdigit() for p in parts):
        raise ValueError("Give four whole numbers: left top width height, e.g. \"600 200 700 500\".")
    left, top, width, height = map(int, parts)
    if width <= 0 or height <= 0:
        raise ValueError("Width and height must be more than zero.")
    return {"left": left, "top": top, "width": width, "height": height}


def load_libraries():
    """(mss, pynput.keyboard, RapidOCR) or SystemExit with the install line."""
    try:
        import mss
        from pynput import keyboard
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as err:
        raise SystemExit(f"Missing {err.name}. {INSTALL}") from err
    return mss, keyboard, RapidOCR


def make_capture(mss, region: dict | None):
    """A function that grabs the region (or the main monitor) once, into memory, as an RGB array."""
    import numpy as np

    def capture():
        with mss.mss() as shot:
            area = region or shot.monitors[1]
            raw = shot.grab(area)
            return np.asarray(raw)[:, :, 2::-1]  # BGRA to RGB, in memory only

    return capture


def reading_order(boxes: Iterable[tuple[float, float, float, str]]) -> list[str]:
    """Recognised texts, top to bottom by row and left to right within a row.

    `boxes` are (left, top, bottom, text). Two texts are on one row when their vertical centres are
    closer than half the taller one's height. The parser depends on this: the wanted item's name and
    the offered item's stand on one row, a few pixels apart in height, and the left one is the wanted.
    (Rounding each top edge to a grid, as before, put them in the wrong order about every other press.)
    """
    rows: list[list] = []  # [centre of the row's first text, its height, [(left, text), ...]]
    for left, top, bottom, text in sorted(boxes, key=lambda b: (b[1] + b[2]) / 2):
        centre, height = (top + bottom) / 2, bottom - top
        if rows and centre - rows[-1][0] <= max(height, rows[-1][1]) / 2:
            rows[-1][2].append((left, text))
        else:
            rows.append([centre, height, [(left, text)]])
    return [text for _, _, row in rows for _, text in sorted(row, key=lambda x: x[0])]


ZOOM = 3
TYPED_BRIGHT = 170  # typed amounts are near white (226 of 255 in game); the grey suggestions reach about 117
FIELD_SCORE = 0.5  # how sure the recognition must be of a number read from an amount field alone


@dataclasses.dataclass
class OfferPlace:
    """Where the offer's own row is in the picture, worked out from the two labels."""
    strip: tuple[int, int, int, int]  # left, top, right, bottom of the row with names, amounts and ratio
    middle: float  # the x half way between the labels, where the ratio stands
    apart: float  # the distance between the labels' left edges: the window's scale
    row: float  # the y where the row's text is expected, until the ratio is found
    tall: float  # the height of a label's text

    def fields(self, row: float, tall: float) -> list[tuple[int, int, int, int]]:
        """The wanted amount's field and the offered amount's, either side of the ratio.

        Measured in game on a 2560 x 1440 screen: the labels 671 pixels apart, the fields from 72 to
        170 pixels either side of the middle. The numbers here are those, as shares of the distance.
        """
        near, far = 0.10 * self.apart, 0.26 * self.apart
        top, bottom = max(0, int(row - 0.6 * tall)), int(row + 0.6 * tall)  # inside the field's frame
        return [(max(0, int(self.middle - far)), top, int(self.middle - near), bottom),
                (int(self.middle + near), top, int(self.middle + far), bottom)]


def offer_place(boxes: Iterable[tuple[float, float, float, float, str]], width: int, height: int) -> OfferPlace | None:
    """Where the offer's row is, from (left, top, right, bottom, text) boxes, or None without both labels.

    The row with the two names, the two amounts and the ratio stands right under the "I Want" and
    "I Have" labels and reaches a little past them on both sides. The amount fields are small, and a
    pass over a whole screen often misses what is typed in them, so the strip is recognised a second
    time, enlarged, and a field still without a number a third time by itself (`make_recognise`).
    """
    boxes = list(boxes)
    wants = sorted((b for b in boxes if _key(b[4]) == "iwant"), key=lambda b: b[1])
    for want in wants:  # the topmost pair on one row: the desk's page may show the same words lower down
        tall = want[3] - want[1]
        for have in boxes:
            if _key(have[4]) == "ihave" and have[0] > want[2] and abs(have[1] - want[1]) < tall:
                apart = have[0] - want[0]
                strip = (max(0, int(want[0] - 0.3 * apart)), max(0, int(want[3])),
                         min(width, int(have[2] + 0.3 * apart)), min(height, int(want[3] + 4 * tall)))
                return OfferPlace(strip, ((want[0] + want[2]) / 2 + (have[0] + have[2]) / 2) / 2, apart,
                                  (want[1] + want[3]) / 2 + 2.4 * tall, tall)
    return None


def _agreeing(wants: list[str], haves: list[str], ratio: str | None) -> tuple[str, str] | None:
    """The first pair of readings, one per field, whose amounts give the ratio shown; None if none does."""
    m = _RATIO_ROW.fullmatch(ratio.strip()) if ratio else None
    if not m:
        return None
    try:
        shown = _number(m.group(1)) / _number(m.group(2))
    except (ValueError, ZeroDivisionError):
        return None
    for a in wants:
        for b in haves:
            x, y = _amount(a), _amount(b)
            if x and y and shown > 0 and abs((x / y) / shown - 1) <= AMOUNTS_AGREE:
                return a, b
    return None


def make_recognise(RapidOCR):
    engine = RapidOCR()

    def read(image) -> list[tuple[float, float, float, float, str]]:
        result, _ = engine(image)
        # Each result is (four corner points, text, score); the corners start top left, clockwise.
        return [(min(p[0] for p in r[0]), min(p[1] for p in r[0]), max(p[0] for p in r[0]), max(p[1] for p in r[0]), r[1])
                for r in result or []]

    def enlarge(image):
        try:
            import cv2  # the recognition library's own dependency
            return cv2.resize(image, None, fx=ZOOM, fy=ZOOM, interpolation=cv2.INTER_CUBIC)
        except Exception:
            return image.repeat(ZOOM, axis=0).repeat(ZOOM, axis=1)

    def text_alone(image, shape: str) -> str | None:
        """The text a small picture holds, when it has the given shape and the recognition is sure."""
        try:
            result, _ = engine(enlarge(image), use_det=False, use_cls=False)
        except Exception:
            return None
        if not result:
            return None
        text, score = unicodedata.normalize("NFKC", str(result[0][0])).strip(), float(result[0][1])
        return text if score >= FIELD_SCORE and re.fullmatch(shape, text) else None

    def number_alone(image) -> str | None:
        return text_alone(image, r"\d[\d,.]*")

    def recognise(image) -> list[str]:
        boxes = read(image)
        place = offer_place(boxes, image.shape[1], image.shape[0])
        if place:
            left, top, right, bottom = place.strip
            inside = lambda b, area: area[0] <= (b[0] + b[2]) / 2 <= area[2] and area[1] <= (b[1] + b[3]) / 2 <= area[3]
            again = [(left + a / ZOOM, top + b / ZOOM, left + c / ZOOM, top + d / ZOOM, text)
                     for a, b, c, d, text in read(enlarge(image[top:bottom, left:right]))]
            if again:  # the closer look replaces what the first pass saw there
                boxes = [b for b in boxes if not inside(b, place.strip)] + again
            ratio = next((b for b in boxes if inside(b, place.strip)
                          and _RATIO_ROW.fullmatch(unicodedata.normalize("NFKC", b[4]).strip())), None)
            row, tall = ((ratio[1] + ratio[3]) / 2, ratio[3] - ratio[1]) if ratio else (place.row, place.tall)
            if not ratio:
                # With amounts typed the game dims the ratio between them, and both looks can miss it.
                half = 0.09 * place.apart
                area = (int(place.middle - half), max(0, int(row - 0.6 * tall)), int(place.middle + half), int(row + 0.6 * tall))
                text = text_alone(image[area[1]:area[3], area[0]:area[2]], r"\d[\d,.]*\s*[:;]\s*\d[\d,.]*")
                if text:
                    ratio = (area[0], row - tall / 2, area[2], row + tall / 2, text)
                    boxes.append(ratio)
            # A field the two looks left empty is read by itself, at a few slightly different cuts:
            # a lone thin "1" next to the field's frame reads right at some and wrong at others. With
            # both amounts open to doubt, the pair that gives the ratio shown between them wins.
            fields = place.fields(row, tall)
            seen = []
            for field in fields:
                if image[field[1]:field[3], field[0]:field[2]].mean(axis=2).max(initial=0) < TYPED_BRIGHT:
                    # Grey: the game's own suggestion, not an amount the player typed. Never an amount.
                    boxes = [b for b in boxes if not inside(b, field)]
                    seen.append(([], False))
                    continue
                held = [b[4].strip() for b in boxes if inside(b, field)]
                if held:
                    seen.append((held[:1], False))
                    continue
                found = []
                for cut in (0, 0.01, 0.02, -0.01):
                    inset = int(cut * place.apart)
                    text = number_alone(image[field[1]:field[3], field[0] + inset:field[2] - inset])
                    if text and text not in found:
                        found.append(text)
                seen.append((found, True))
            pair = _agreeing(seen[0][0], seen[1][0], unicodedata.normalize("NFKC", ratio[4]) if ratio else None)
            for field, (found, new), text in zip(fields, seen, pair or (None, None)):
                text = text or (found[0] if found and not pair else None)
                if new and text:
                    boxes.append((field[0], row - tall / 2, field[2], row + tall / 2, text))
        return reading_order((b[0], b[1], b[3], b[4]) for b in boxes)

    return recognise


def calibrate(root: Path, mss, ask: Callable[[str], str] = input) -> dict:
    """Capture once to learn the screen size, then save the rectangle the player types in."""
    with mss.mss() as shot:
        mon = shot.monitors[1]
        shot.grab(mon)  # one capture, so the size printed is the size the companion will see
    print(f"Your main screen is {mon['width']} x {mon['height']} pixels, starting at {mon['left']}, {mon['top']}.")
    print("Type the rectangle around the exchange window as: left top width height")
    print(f"(press Enter for the whole screen; e.g. \"{mon['width'] // 4} {mon['height'] // 6} "
          f"{mon['width'] // 2} {mon['height'] * 2 // 3}\")")
    settings = load_settings(root)
    answer = ask("> ").strip()
    settings["region"] = parse_region(answer) if answer else None
    path = save_settings(root, settings)
    print(f"Saved to {path}.")
    return settings


def run(root: Path, desk_url: str = DEFAULT_DESK, league: str | None = None,
        do_calibrate: bool = False, region: str | None = None,
        record_hotkey: str | None = None, gate: PressGate | None = None) -> None:
    """The companion: wait for the record key, and read and record one order per press until Ctrl+C.

    A "hotkey" left in the settings file by an older version (the key that only read the offer) is
    not used: that key is gone.

    A caller that runs the companion on a thread of its own (`desktop.py`) passes its `gate` and ends
    the companion with `gate.stop()`, since no Ctrl+C reaches that thread.

    The game's own copy key also counts the stack under the cursor into the stash list, while a hideout
    window is open (`clipboard.py`). Where the clipboard cannot be read, off Windows, that is said once
    and the record key works as before: the stack check is a part of the companion, not a reason to
    stop it. The record key waits for the hideout window too (`handle_press`).
    """
    mss, keyboard, RapidOCR = load_libraries()
    if do_calibrate:
        calibrate(root, mss)
        return
    settings = load_settings(root)
    if region:
        settings["region"] = parse_region(region)
        save_settings(root, settings)
    area = settings.get("region")
    desk = DeskClient(desk_url, league)
    league_name, names = desk.names()  # fail early if the desk is not running
    recognise = make_recognise(RapidOCR)
    capture = make_capture(mss, area)
    where = (f"the rectangle {area['width']} x {area['height']} at {area['left']}, {area['top']}"
             if area else "your whole main screen")
    print(f"Screen check for {league_name}, talking to the desk at {desk.base_url}.")
    record_hotkey = record_hotkey or settings.get("record_hotkey") or DEFAULT_RECORD_HOTKEY
    print(f"While the desk's hideout window is open, each press of {record_hotkey} takes one screenshot of {where}, "
          "reads the order you are placing, and "
          "records it in your Ledger with the amounts you typed and its Gold.")
    print("Press it when you post the order; you still post it yourself. The screenshot stays in memory and is "
          "dropped after the reading. Nothing is sent to the game.")
    gate = gate or PressGate()
    recent: dict = {}  # the orders recorded lately, so one press repeated is not a second order

    from vaalstreet import clipboard

    # The window in front, where it can be asked (Windows): the copy key needs the clipboard, and both
    # keys ask which game's window it is, by its title.
    clip = clipboard.open_clipboard()

    def work():
        print("\nReading the screen to record the order…")
        handle_press(capture, recognise, desk, recent=recent, front_game=getattr(clip, "front_game", None))

    hotkeys = {record_hotkey: gate.press}
    if clip is None:
        print("Ctrl+C over a stack is not read here: that needs Windows Python, next to the game. The record "
              "key works as above.")
    else:
        tally = clipboard.Tally()

        def copied(since: int) -> None:
            clipboard.handle_copy(clip, since, desk, tally=tally)

        # The counter is noted here, inside the key press, before the game has written the clipboard.
        hotkeys[clipboard.COPY_KEY] = lambda: gate.press(functools.partial(copied, clip.sequence()))
        print("While the desk's hideout window is open and the game is the window in front, each press of "
              "Ctrl+C over an item reads the clipboard once and counts the stack into your stash list on the "
              "desk. With no hideout window open, Ctrl+C is not read. Only the item's name and the size "
              "of the stack are kept; anything else on the clipboard is dropped. You press the key; nothing "
              "is sent to the game.")
        print("A copy sets the item's line to the count read. The same item copied again within "
              f"{clipboard.ROW_SECONDS / 60:g} minutes with a different count is another stack and adds; with "
              "the same count it is the same stack and changes nothing.")
        print("A count above a full stack is the pile in a tab with one space for the item: it always sets the "
              "line, so loot dropped into it never doubles. Count the pile first, loose stacks after it.")
        print("To start an item's count over, copy another item first, or edit the line on the Stash page.")
    print("Press Ctrl+C here to stop.")
    listener = keyboard.GlobalHotKeys(hotkeys)
    listener.start()
    tell_state(desk, "listening")

    def still_here() -> None:
        # Said again every few seconds, so the page can tell a companion that is gone from one that
        # works, and warn only about the first. A listener that has ended hears no key; that is said
        # instead of "listening".
        while not gate.stopped.wait(STATE_SECONDS):
            if not listener.is_alive():
                tell_state(desk, "off", "Its key listener stopped. Start the screen check again; in the Windows "
                                        "app, quit the app and open it again.")
            elif not gate.busy():
                tell_state(desk, "listening")

    threading.Thread(target=still_here, name="vaal-screen-state", daemon=True).start()
    try:
        gate.serve(work)
    except KeyboardInterrupt:
        pass
    finally:
        gate.stop()
        listener.stop()
        tell_state(desk, "off", "It was stopped. Start it again to record orders and count stacks.")
