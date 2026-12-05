"""DuckDB views over the Parquet archive.

    markets        one row per market, league and hour, as published
    legs           every market seen from both sides: the price of `item` in `quote`
    prices         one reference-currency price per item, league and hour (see ingest.py)
    items          item id -> name, category, stack size
    leagues        first/last hour, traded value, kind, family and base league per league (a table,
                   computed when the connection opens: reconnect after an ingest to see new leagues).
                   `family` groups leagues that make fair precedents for each other; see
                   `leagues.classify` for the rules.
    league_prices  prices plus name, category and hours/days since the league's first trade

Reference currency: the Chaos Orb in PoE 1, the Divine Orb in PoE 2 (`games.py` says why). A
connection reads one game's files only: the two games' `prices` do not have the same columns.
Every process opens its own in-memory DuckDB over the same Parquet files, so the desk, the CLI
and a notebook can all read while an ingest replaces month files atomically.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from vaalstreet import items
from vaalstreet.games import game
from vaalstreet.ingest import LEGS_SQL
from vaalstreet.paths import data_dir, markets_dir, prices_dir

PERMANENT_LEAGUES = ("Standard", "Hardcore", "Ruthless", "Hardcore Ruthless")

_VIEWS = r"""
CREATE VIEW markets AS
SELECT * EXCLUDE (realm, month) FROM read_parquet('{markets}', hive_partitioning = true) WHERE realm = '{realm}'{until};

CREATE VIEW legs AS {legs};

CREATE VIEW prices AS
SELECT * EXCLUDE (realm, month) FROM read_parquet('{prices}', hive_partitioning = true) WHERE realm = '{realm}'{until};

CREATE TABLE leagues AS
SELECT league,
       min(hour) AS first_hour, max(hour) AS last_hour, count(DISTINCT hour) AS hours,
       sum(value) AS value,
       CASE WHEN regexp_matches(league, '\(PL\d+\)$') THEN 'private'
            WHEN league IN {permanent} THEN 'permanent'
            WHEN regexp_matches(league, '^(Hardcore|HC|Ruthless|SSF|Solo) ') THEN 'variant'
            ELSE 'challenge' END AS kind
FROM prices
GROUP BY league;

CREATE VIEW league_prices AS
SELECT p.*, i.name, i.category,
       date_diff('hour', l.first_hour, p.hour) AS league_hour,
       date_diff('hour', l.first_hour, p.hour) // 24 AS league_day
FROM prices p
JOIN leagues l USING (league)
LEFT JOIN items i USING (item);
"""


def has_data(root: Path | None = None, realm: str = "poe1") -> bool:
    root = root or data_dir()
    return any((prices_dir(root) / f"realm={realm}").glob("month=*/data.parquet"))


def connect(root: Path | None = None, realm: str = "poe1", *, until: int | None = None) -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB with the views above. Run `vaal sync` first.

    `until` (unix seconds) hides every hour after it, so the archive looks exactly as it did then:
    league ends, families, precedents and fair value all follow. The league report uses it to keep
    a past day's page free of anything published later.
    """
    root = root or data_dir()
    if not has_data(root, realm):
        raise FileNotFoundError(f"No {realm} data under {root}. Run `python -m vaalstreet sync` first.")

    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")

    meta = items.load(root, realm)
    ref = game(realm).ref.item
    # One list per column, unnested side by side: DuckDB zips them into rows in one statement, so the
    # few thousand items of the export need no other library to become a table.
    con.execute(
        "CREATE TABLE known_items AS SELECT unnest(?::VARCHAR[]) AS item, unnest(?::VARCHAR[]) AS name, "
        "unnest(?::VARCHAR[]) AS category, unnest(?::BIGINT[]) AS stack",
        [list(meta), [e["name"] for e in meta.values()], [e["category"] for e in meta.values()],
         [e.get("stack") for e in meta.values()]],
    )

    # The items table is cut too, so a bounded connection does not even name items first traded later.
    bound = "" if until is None else f" AND hour <= to_timestamp({int(until)})"
    markets = (markets_dir(root) / f"realm={realm}" / "month=*" / "data.parquet").as_posix()
    prices = (prices_dir(root) / f"realm={realm}" / "month=*" / "data.parquet").as_posix()
    # Names for every traded item, falling back to one derived from the ID.
    con.execute(
        f"""
        CREATE TABLE items AS
        SELECT t.item,
               coalesce(k.name, regexp_replace(regexp_replace(split_part(t.item, '/', -1),
                        '^(Currency|DivinationCard)', ''), '([a-z0-9])([A-Z])', '\\1 \\2', 'g')) AS name,
               coalesce(k.category, 'Currency') AS category, k.stack
        FROM (SELECT DISTINCT item FROM read_parquet('{prices}', hive_partitioning = true) WHERE realm = '{realm}'{bound}
              UNION SELECT '{ref}') t
        LEFT JOIN known_items k USING (item)
        """
    )
    con.execute(
        _VIEWS.format(
            markets=markets, prices=prices, realm=realm, permanent=PERMANENT_LEAGUES,
            legs=LEGS_SQL.format(markets="markets"),
            until=bound,
        )
    )
    _add_families(con)
    return con


def _add_families(con: duckdb.DuckDBPyConnection) -> None:
    from vaalstreet.leagues import classify

    rows = con.execute(
        "SELECT league, epoch(first_hour)::BIGINT, epoch(last_hour)::BIGINT FROM leagues"
    ).fetchall()
    end = max((r[2] for r in rows), default=0)
    found = classify([{"league": r[0], "first_hour": r[1], "last_hour": r[2]} for r in rows], end)
    con.execute("ALTER TABLE leagues ADD COLUMN family VARCHAR")
    con.execute("ALTER TABLE leagues ADD COLUMN base VARCHAR")
    con.execute(
        "UPDATE leagues SET family = t.family, base = t.base FROM (SELECT unnest(?::VARCHAR[]) AS league, "
        "unnest(?::VARCHAR[]) AS family, unnest(?::VARCHAR[]) AS base) t WHERE leagues.league = t.league",
        [list(found), [f for f, _ in found.values()], [b for _, b in found.values()]],
    )
