"""Stack check: press the game's own copy key over a stack, and it is counted into your stash list.

Path of Exile copies an item's text to the clipboard when you hover it and press Ctrl+C. For a
stack, that text names the item and says how many you hold ("Stack Size: 2,448/40"). The companion
(`vaalstreet screen`, and the Windows app) hears that key press, reads the copied text once, and
writes the stack to the stash list on the desk, so the list fills without typing.

It works while a hideout window of the desk is open, and only then. There is no other switch: a
switch to find first is why a Ctrl+C once seemed to do nothing, and the hideout window is what a
player opens for a trading session anyway, and where the stash count shows. The companion asks the
desk before every read (`DeskClient.hideout_open`); the desk knows from the hideout page itself,
which says so every few seconds and once more when it closes.

GGG's rules for tools that read the clipboard shape the design, as they do for the screen check
(see docs/data-sources.md):
- One read of the clipboard per manual key press, and the press is yours: the companion sends no
  key to the game, unlike price-check overlays that press the copy key for you.
- The game writes the clipboard a moment after the key goes down. The companion must not read
  before that, or it would value whatever was copied last. So it notes Windows' clipboard sequence
  number when the key goes down, waits up to half a second for the number to change, and only then
  reads. The sequence number is a counter of changes; watching it reads nothing of the contents.
  If it does not change, the game copied nothing and the companion reads nothing.
- Ctrl+C is pressed in every program. A press counts only while the game is the window in front
  and a hideout window is open, and anything on the clipboard that is not item text is dropped: never printed, never sent to the
  desk. Only the item's name and the size of the stack leave this module, to the valuation, to the
  stash list, and in the one sentence the desk is told about the press (`stack_report`): "Counted:
  40 Test Shard.", or, when the desk failed to write a stack it knows, why. A copy that counts
  nothing (not an item, an item the desk does not trade) is not reported at all. Nothing else from the copied
  text is in it.

One item can sit in several stacks, and the copied text does not say which stack it came from. The rule is the owner's: a copy is compared with the copy just before it. The same item
with a different count is another stack, and adds. The same item with the same count is the same
stack pressed twice, and changes nothing. Any other copy sets the item's line to the count read.
"Just before" is also bounded in time (`ROW_SECONDS`): checking one currency again an hour later
must replace its count, not add to it.

A player who also plays maps drops loot into the stash all the time, so the same pile is copied
again with a new count far more often than a second stack is. The copied text tells the two apart
in the common case: it gives the size of a full stack after the slash ("2,448/40"), and a count
above that can only be a pile in a tab with one space for the item, such as the currency tab. Such
a pile always sets the line and never adds. Counts up to a full stack keep the rule above. So
count the pile first and loose stacks after it: 2,448, then 12 from the inventory, makes 2,460,
and once the 12 are dropped into the pile, copying the pile at 2,460 says 2,460.

What stays wrong, and why the console prints the sum on every write: two stacks of one item with
equal counts count once; a stack of up to a full stack copied twice with its count changed in
between is added to itself; two piles of one item in two tabs count as the later one; and a loose
stack copied before the pile is dropped when the pile is copied.

The parser and `handle_copy` are plain functions over an injected clipboard, so the tests run
without Windows. The Windows calls go through `ctypes` from the standard library and are resolved
only when the companion starts. Off Windows they cannot be, and the companion carries on without
the stack check (`open_clipboard`).
"""

from __future__ import annotations

import dataclasses
import re
import time
from typing import Callable

from vaalstreet.games import GAMES, game as game_of
from vaalstreet.screen import DeskUnreachable, hideout_open, press_report, tell_desk

# The game's copy key. Ctrl+Alt+C, the copy with advanced details, holds the same two keys and
# copies the same header, so it counts too.
COPY_KEY = "<ctrl>+c"
# The game's window class. Its title is not used: an Explorer window on the game's folder or a
# browser tab about the game also starts with "Path of Exile", and a Ctrl+C there must not be read.
GAME_CLASS = "POEWindowClass"
# That class is PoE 1's, seen in game. PoE 2 is assumed to use the same one, as community tools that
# serve both games suggest, but nobody has looked at its window for this project: if its class is
# another, a Ctrl+C in PoE 2 is taken for a copy in some other program and nothing is read. The
# title of a window of that class says which of the two games it is, so a stack copied in one game
# is never counted into the other game's stash. Only that one window's title is read, and only to
# tell the games apart; a title that is neither game's leaves the question open and the copy is read.
GAME_TITLES = {"Path of Exile": "poe1", "Path of Exile 2": "poe2"}
FIRST_LINE = "Item Class: "  # every copied item starts with this, in an English client
RARITY = "Rarity: "
STACK = "Stack Size: "
SEPARATOR = "--------"
WAIT = 0.5  # seconds the game gets to write the clipboard after the key goes down
# Copies of one item count as "one after another" only this close together. Counting the stacks of a
# tab takes seconds; a count taken again after some trading must replace the old one.
ROW_SECONDS = 120.0
TICK = 0.01
CF_UNICODETEXT = 13


class NotAnItem(ValueError):
    """The clipboard holds something other than a copied item; it is dropped unseen."""


@dataclasses.dataclass
class Stack:
    item: str
    units: int
    full: int | None = None  # the size of a full stack, when the copied text gave it

    @property
    def pile(self) -> bool:
        """More than a full stack: it lies in a tab with one space for the item, not in a stack."""
        return self.full is not None and self.units > self.full

    def describe(self) -> str:
        """What was read, in a player's words, so a wrong item or count is easy to spot."""
        return f"{self.units:,} {self.item}"


# ------------------------------------------------------------------ parsing
def parse_item(text: str) -> Stack:
    """The item and stack size from the text the game copies.

    The text opens with the item's class, its rarity and its name, then sections split by a line of
    dashes; a stackable item has a "Stack Size: held/full stack" line. An item without that line is
    one item. The held count can carry a thousands separator, which differs by Windows language.
    """
    if not text.startswith(FIRST_LINE):
        raise NotAnItem("not item text")
    lines = [ln.strip() for ln in text.splitlines()]
    head = lines[1:lines.index(SEPARATOR)] if SEPARATOR in lines else lines[1:]
    head = [ln for ln in head if ln and not ln.startswith(RARITY)]
    if not head:
        raise NotAnItem("no item name")
    units, full = 1, None
    for line in lines:
        if line.startswith(STACK):
            held, _, of = line[len(STACK):].partition("/")
            held, of = re.sub(r"\D", "", held), re.sub(r"\D", "", of)
            if not held or int(held) < 1:
                raise NotAnItem("no stack size")
            units, full = int(held), int(of) if of and int(of) > 0 else None
            break
    return Stack(head[0], units, full)


# ------------------------------------------------------------------ wording
def _money(chaos: float, bridge: float | None, told: dict | None = None) -> str:
    """Chaos, or Divines with the Chaos after them once the amount is worth a Divine or more.

    `told` is the desk's answer the amount came in. In PoE 2 it says so and gives the rates: there
    the amount is in Divines, and under one Divine it is said in Exalted, the everyday currency."""
    game = game_of((told or {}).get("game"))
    if game.ref.key == game.base:
        in_chaos = f"{chaos:,.0f} Chaos" if chaos >= 100 else f"{chaos:.3g} Chaos"
        if bridge and chaos >= bridge:
            return f"{chaos / bridge:.3g} Divine ({in_chaos})"
        return in_chaos
    value, everyday = chaos, game.market(game.base)
    rate = ((told or {}).get("rates") or {}).get(everyday.key)
    if value >= 1 or not rate:
        return f"{value:.3g} {game.ref.word}"
    amount = value / rate
    return f"{amount:,.0f} {everyday.word}" if amount >= 100 else f"{amount:.3g} {everyday.word}"


def _hours(hours: float) -> str:
    if hours < 1:
        return "under an hour"
    return f"about {hours:.0f} hour{'s' if round(hours) != 1 else ''}"


def describe_worth(worth: dict) -> list[str]:
    """What a stack is worth, in the lines the console shows."""
    if worth.get("value") is None:
        return [worth.get("note") or "The desk has no price for it."]
    bridge = worth.get("bridge")
    lines = [f"Worth {_money(worth['value'], bridge, worth)} at fair value "
             f"({_money(worth['low'], bridge, worth)} to {_money(worth['high'], bridge, worth)})."]
    best = worth.get("best")
    if best:
        # Against the next best of its other markets: with two markets, the other one.
        others = [m.key for m in game_of(worth.get("game")).markets if m.key != best and worth.get(m.key)]
        other = max(others, key=lambda k: worth[k]["value"], default=None)
        if worth.get("best_by") is not None and other:
            lines.append(f"The {best.title()} market pays {worth['best_by']:.0%} more: "
                         f"{_money(worth[best]['value'], bridge, worth)} against "
                         f"{_money(worth[other]['value'], bridge, worth)}.")
        else:
            lines.append(f"Only its {best.title()} market trades steadily: "
                         f"{_money(worth[best]['value'], bridge, worth)} there.")
        hours = worth.get("hours")
        if hours is None:
            lines.append("That market's volume is unknown, so selling it all may take long.")
        elif worth.get("thin"):
            lines.append(f"Thin market: this stack is {_hours(hours)} of that market's volume, "
                         "so selling it all at that price will push the price.")
        else:
            lines.append(f"Selling it all there: {_hours(hours)} of that market's volume.")
    else:
        lines.append("None of its markets trades steadily, so that value is a rough guide."
                     if len(game_of(worth.get("game")).markets) > 2 else
                     "Neither of its markets trades steadily, so that value is a rough guide.")
    return lines


# ------------------------------------------------------------------ the stash
class Tally:
    """Adds up the stacks of one item that are copied one after another (see the module docstring)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._last: tuple[str, int, int, float] | None = None  # item, its last count, running total, when

    def plan(self, stack: Stack) -> tuple[int | None, int | None]:
        """(the total to write, the total it adds to). No total: the same stack again, nothing to write.
        Nothing to add to: this copy sets the line."""
        last = self._last
        if not last or last[0] != stack.item or self._clock() - last[3] > ROW_SECONDS:
            return stack.units, None
        if last[1] == stack.units:
            return None, last[2]
        if stack.pile:
            return stack.units, None  # the pile counted again, with loot in it or an order out of it
        return last[2] + stack.units, last[2]

    def done(self, stack: Stack, total: int) -> None:
        """Call once the desk has taken the write (or the copy changed nothing), never before."""
        self._last = (stack.item, stack.units, total, self._clock())

    def forget(self) -> None:
        """A copy the stash cannot hold came in between: the next copy starts a new count."""
        self._last = None


def keep(stack: Stack, league: str, desk, tally: Tally, say: Callable[[str], None]) -> tuple[bool, str]:
    """Write the copied stack to the stash list by the tally's rule: (written, one sentence for the desk).

    The console gets the longer story: what the line held before, and the list's worth after.
    """
    total, before = tally.plan(stack)
    if total is None:
        tally.done(stack, before)
        say(f"    Stash unchanged: the same count as the copy before, so the same stack. {stack.item} stays at "
            f"{before:,}.")
        try:
            # The same units written again: nothing changes but the time the line was last counted.
            desk.set_stash(stack.item, before, league)
        except RuntimeError:
            pass  # the line is right as it stands; only its "last counted" time is a little old
        return True, f"Counted: {stack.item} stays at {before:,}, the same stack as the copy before."
    try:
        out = desk.set_stash(stack.item, total, league)
    except RuntimeError as err:
        say(f"    The stash was not changed: {err}")
        return False, f"Not counted: {err}"  # the tally has not moved, so copying the stack again tries again
    tally.done(stack, total)
    practice = " (practice stash)" if out.get("rehearsal") else ""
    if before is not None:
        words = f"Stash: {stack.item} {before:,} + {stack.units:,} = {total:,} (another stack)."
        short = f"Counted: {stack.item} {before:,} + {stack.units:,} = {total:,}{practice}."
    else:
        words = f"Stash: {stack.item} set to {total:,}."
        short = f"Counted: {total:,} {stack.item}{practice}."
        was = out.get("was")
        if was is not None and float(was) != total:
            words += f" It replaces the {float(was):,.10g} the list held."
        if stack.pile:
            words += f" More than a full stack of {stack.full:,}, so it is the pile in your tab: it never adds."
    if out.get("rehearsal"):
        words += " This is the practice stash: a rehearsal is running."
    say(f"    {words}")
    rows, value = out.get("rows") or [], (out.get("total") or {}).get("value")
    if value is not None:
        say(f"    Your stash list: {len(rows)} line{'s' if len(rows) != 1 else ''}, "
            f"worth {_money(value, out.get('bridge'), out)}.")
    return True, short


# ------------------------------------------------------------------ one press
def stack_report(ok: bool, message: str, league: str | None = None) -> dict:
    """What the desk is told about a copy: whether it was counted, and one sentence (`press_report`).

    The copied text itself is never part of it: the clipboard can hold anything. A sentence names at
    most the item and the count read.
    """
    return press_report("stack", ok, message, league)


def wait_changed(sequence: Callable[[], int], since: int, timeout: float = WAIT, tick: float = TICK,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> bool:
    """True once the clipboard's change counter has moved on from `since`; False after `timeout`.

    This watches the counter only. The clipboard's contents are not read here.
    """
    deadline = clock() + timeout
    while sequence() == since:
        if clock() >= deadline:
            return False
        sleep(tick)
    return True


def wanted(desk) -> bool:
    """True if the desk wants copies counted now: a hideout window is open. Anything else is no."""
    return hideout_open(desk)


def handle_copy(clip, since: int, desk, say: Callable[[str], None] = print,
                tally: Tally | None = None) -> dict | None:
    """Everything one press of the copy key does: at most one clipboard read, one valuation, one report.

    `clip` is the clipboard (`WindowsClipboard`, or a stand-in in tests); `since` is its change
    counter from the moment the key went down. Nothing is read unless the game is in front and the
    clipboard changed after the press. Text that is not an item is dropped without being shown.
    The stack is written to the stash list by the `tally`'s rule; the companion passes one tally for
    all its presses, so copies one after another can add up. A Ctrl+C in another window is not a press of this check and is not
    reported, and neither is one while no hideout window is open: the desk is asked first, and a desk
    that says no, or cannot be asked, means nothing is read. Players press Ctrl+C over gear and maps for
    other tools all the time, so a copy that counts nothing (nothing copied, not item text, an item the
    desk does not trade) is said in the console only, and the desk hears nothing of it. Only a stack
    written to the stash list is reported (`stack_report`), or the desk's own failure to write it.
    """
    if not clip.game_in_front():
        return None
    if not wanted(desk):
        say("\nCtrl+C heard in game, but no hideout window is open, so nothing was read. Open the hideout "
            "window (H on the desk's page) to count stacks.")
        return None
    # The desk shows one game at a time, and said which when it was asked just now. A copy in the
    # other game is not read: its stack belongs to the other game's stash.
    front, shown = getattr(clip, "front_game", lambda: None)(), getattr(desk, "game", None)
    if front and shown and front != shown:
        say(f"\nCtrl+C heard in {GAMES[front].name}, but the desk shows {GAMES[shown].short}, so nothing was "
            "read. Switch the game on the desk to count this stack.")
        return None
    if not wait_changed(clip.sequence, since):
        # The game copied nothing, so nothing is read. Said in the console, or a first try that fails is a riddle.
        say("\nCtrl+C heard in game, but nothing was copied: is the cursor over an item?")
        return None
    text = clip.read()
    try:
        stack = parse_item(text)
    except NotAnItem:
        say("  The copied text is not an item the desk can read (the game must be in English); ignored.")
        return None
    finally:
        del text
    say(f"\nCopied in game. Read: {stack.describe()}")
    try:
        worth = desk.worth(stack.item, stack.units)
    except RuntimeError as err:
        say(f"  {err}")
        # An item the desk does not know is a copy in between, and ends the row. A desk that could
        # not be reached is not: copying the stack again should carry on where the count stood.
        if tally is not None and not isinstance(err, DeskUnreachable):
            tally.forget()
        return None
    for line in describe_worth(worth):
        say(f"    {line}")
    ok, words = keep(stack, worth["league"], desk, tally or Tally(), say)
    tell_desk(desk, stack_report(ok, words, worth["league"]))
    return worth


# ------------------------------------------------------------------ Windows
class WindowsClipboard:
    """The Windows clipboard and the window in front, through `ctypes`; nothing to install.

    `user32` and `kernel32` are the two Windows libraries; the tests pass stand-ins that count calls.
    By default each is loaded afresh, so the argument types set here do not change the shared
    `ctypes.windll` objects other libraries (the hotkey listener among them) call through.
    """

    def __init__(self, user32=None, kernel32=None):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        user32 = user32 or ctypes.WinDLL("user32")  # AttributeError off Windows
        kernel32 = kernel32 or ctypes.WinDLL("kernel32")
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        if hasattr(user32, "GetWindowTextW"):  # a stand-in in the tests may have none
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self._user32, self._kernel32 = user32, kernel32

    def sequence(self) -> int:
        """How many times the clipboard has changed. A counter: it says nothing of the contents."""
        return int(self._user32.GetClipboardSequenceNumber())

    def front_class(self) -> str:
        """The class name of the window in front; empty when there is none. A name such as
        "POEWindowClass" or "Chrome_WidgetWin_1": it says which program, nothing of what it shows."""
        window = self._user32.GetForegroundWindow()
        if not window:
            return ""
        name = self._ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(window, name, 256)
        return name.value

    def game_in_front(self) -> bool:
        return self.front_class() == GAME_CLASS

    def front_game(self) -> str | None:
        """Which game the window in front is ("poe1" or "poe2"), by its title; None when it is not
        the game's window or its title is neither game's. A window that is not the game's is never
        asked for its title."""
        ask = getattr(self._user32, "GetWindowTextW", None)
        window = self._user32.GetForegroundWindow()
        if ask is None or not window or self.front_class() != GAME_CLASS:
            return None
        title = self._ctypes.create_unicode_buffer(256)
        ask(window, title, 256)
        return GAME_TITLES.get(title.value.strip())

    def read(self) -> str:
        """The clipboard's text, read once. Empty when it holds no text."""
        # The game may still hold the clipboard open while it writes. Opening is retried for a
        # moment; a failed open reads nothing, so this is still one read.
        deadline = time.monotonic() + WAIT
        while not self._user32.OpenClipboard(None):
            if time.monotonic() >= deadline:
                return ""
            time.sleep(TICK)
        try:
            handle = self._user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            pointer = self._kernel32.GlobalLock(handle)
            if not pointer:
                return ""
            try:
                return self._ctypes.wstring_at(pointer)
            finally:
                self._kernel32.GlobalUnlock(handle)
        finally:
            self._user32.CloseClipboard()


def open_clipboard() -> WindowsClipboard | None:
    """The clipboard for the stack check, or None where it cannot work (anywhere but Windows)."""
    try:
        return WindowsClipboard()
    except (AttributeError, ImportError, OSError):
        return None
