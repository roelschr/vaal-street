"""Your records as CSV files, for a spreadsheet.

The ledger's tables (trades, orders and the stash) can be saved as
CSV from the Ledger page or with `vaalstreet export`. The rows come from what the page's own API
answers (`App.export`), so a number in the file is the number on the page. This module only
writes them: it is a file on your machine, and nothing is uploaded.

Two details make the files open right in a spreadsheet. They start with a UTF-8 byte order mark,
without which Excel reads item names with accents as gibberish. And a text cell that starts with
`=`, `+`, `-` or `@` gets a leading apostrophe: a note is free text, and a spreadsheet would
otherwise run "=HYPERLINK(...)" typed into a note as a formula.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone

from vaalstreet.games import POE1, Game

KINDS = ("trades", "orders", "stash")


def headers(game: Game = POE1) -> dict[str, list[str]]:
    """Each file's column names. Every amount is in the currency the game is counted in, and the
    header says which: Chaos in PoE 1, Divines in PoE 2. The stash has a column per market."""
    unit = game.ref.plural
    return {
        "trades": ["Time (UTC)", "Unix time", "Item", "Item id", "Side", "Units", f"Price each ({unit})", "Gold", "Note",
                   "Order id"],
        "orders": ["Created (UTC)", "Item", "Item id", "Side", "Market", "Ratio items", "Ratio currency", "Units", "Filled",
                   "Gold", "Status"],
        "stash": ["Item", "Item id", "Units", "Last counted (UTC)", f"Worth ({unit})", f"Low ({unit})", f"High ({unit})",
                  *(f"{m.word}-market value ({unit})" for m in game.markets), "Better market"],
    }


HEADERS = headers()  # PoE 1's, as they have always been
# Characters a spreadsheet reads as the start of a formula, and the tab and carriage return that
# some spreadsheets strip before looking.
_FORMULA = ("=", "+", "-", "@", "\t", "\r")
BOM = "\ufeff"  # written as an escape: the character itself is invisible in an editor


def iso(t: float | None) -> str:
    """A unix time as ISO 8601 in UTC ("2026-11-24T18:00:00Z"); empty for no time."""
    return "" if t is None else datetime.fromtimestamp(int(t), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cell(value) -> object:
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA):
        return "'" + value
    return value


def text(what: str, rows: list[list], game: Game = POE1) -> str:
    """The table as CSV text (without the byte order mark), its header first."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers(game)[what])
    writer.writerows([_cell(v) for v in row] for row in rows)
    return out.getvalue()


def filename(league: str, what: str, practice: bool = False, game: Game = POE1) -> str:
    """`vaalstreet-<league>-<what>.csv`, with "practice" in it during a rehearsal and the game's name
    for any game but PoE 1, whose files keep the names they had. A league name can hold
    spaces and brackets ("Dead (PL1)"), which do not belong in a file name or a header."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", league).strip("-") or "league"
    of = "" if game is POE1 else f"-{game.realm}"
    return f"vaalstreet{of}-{safe}{'-practice' if practice else ''}-{what}.csv"
