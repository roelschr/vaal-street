"""Turn raw hourly digests into Parquet: `markets` as published, `prices` derived.

    <data>/parquet/markets/realm=<realm>/month=<YYYY-MM>/data.parquet
    <data>/parquet/prices/realm=<realm>/month=<YYYY-MM>/data.parquet

`markets` has one row per market (currency pair), league and hour, in the
orientation GGG publishes (`item_a|item_b`). A ratio is published as a pair of
whole numbers: `ratio_*_a` units of item_a per `ratio_*_b` units of item_b.

`prices` has one row per item, league and hour in which the item traded against one of
the game's currencies (`games.py`): Chaos and Divine in PoE 1; Divine, Exalted and Chaos in PoE 2.
Every figure is in the game's reference currency, Chaos in PoE 1 and Divines in PoE 2. Columns:

    price            VWAP across the item's markets in reference currency (a market more than
                     3x away from the one that moved the most units is left out: it printed a
                     joke trade)
    volume, value    units traded, and their value in reference currency
    bridge           value of one unit of the second market's currency that hour (the Divine in
                     Chaos in PoE 1, the Exalted in Divines in PoE 2)
    c_rate           PoE 2 only: the same for the third market's currency (the Chaos Orb in Divines)
    r_*              the market against the reference currency
    b_*, c_*         the other markets, converted at that hour's rate above
      *_price        market VWAP         *_lo / *_hi       lowest/highest executed ratio
      *_volume       item units traded   *_stock_lo/_hi    item units on offer (asks)
                                         *_bid_lo/_hi      quote on offer for the item (bids), in reference currency

Ingest is incremental: only hours that are on disk but not yet in a month's
Parquet are parsed, and only months that changed are rewritten.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable

import duckdb

from vaalstreet.games import CHAOS, DIVINE, EXALTED, GAMES, Game  # noqa: F401  (the ids are imported from here too)
from vaalstreet.paths import REALMS, markets_dir, prices_dir, raw_dir

# Bump a game's version when the definition of its `prices` changes: its derived files are then rebuilt
# from `markets`, and the other game's are left alone. PoE 1's stamp is the file `VERSION`, as it always
# was; PoE 2's is `VERSION.poe2`, so an install that only ever held PoE 1 rebuilds nothing.
PRICES_VERSION = "2"
PRICES_VERSIONS = {"poe1": PRICES_VERSION, "poe2": "3"}

_MAP = "MAP(VARCHAR, UBIGINT)"
_DIGEST_COLUMNS = (
    "{markets: 'STRUCT(league VARCHAR, market_id VARCHAR, volume_traded " + _MAP + ", lowest_stock " + _MAP
    + ", highest_stock " + _MAP + ", lowest_ratio " + _MAP + ", highest_ratio " + _MAP + ")[]'}"
)

# DuckDB's JSON reader reserves about two buffers of `maximum_object_size` per thread up front, and
# DuckDB starts one thread per core. With 256 MiB buffers, 16 cores ask for 8 GiB before reading a
# byte, and ingest fails with an out-of-memory error. The largest real PoE 1 digest is about 1.7 MB
# uncompressed (measured on Oct-Nov 2026), so 32 MiB leaves ample headroom; the thread cap bounds the
# reservation on big machines (4 x 2 x 32 MiB = 256 MiB) and costs little, as ingest is mostly I/O.
_MAX_DIGEST_BYTES = 32 * 1024 * 1024
INGEST_THREADS = min(4, os.cpu_count() or 1)

_PARSE = """
WITH raw AS (
    SELECT CAST(regexp_extract(filename, '(\\d+)\\.json\\.gz$', 1) AS BIGINT) AS hour_id, unnest(markets) AS m
    FROM read_json($files, columns = {columns}, filename = true, maximum_object_size = {max_object})
), split AS (
    SELECT hour_id, m, split_part(m.market_id, '|', 1) AS a, split_part(m.market_id, '|', 2) AS b FROM raw
)
SELECT to_timestamp(hour_id) AS hour, m.league AS league, a AS item_a, b AS item_b,
       coalesce(m.volume_traded[a], 0) AS vol_a, coalesce(m.volume_traded[b], 0) AS vol_b,
       coalesce(m.lowest_stock[a], 0) AS stock_lo_a, coalesce(m.highest_stock[a], 0) AS stock_hi_a,
       coalesce(m.lowest_stock[b], 0) AS stock_lo_b, coalesce(m.highest_stock[b], 0) AS stock_hi_b,
       coalesce(m.lowest_ratio[a], 0) AS ratio_lo_a, coalesce(m.lowest_ratio[b], 0) AS ratio_lo_b,
       coalesce(m.highest_ratio[a], 0) AS ratio_hi_a, coalesce(m.highest_ratio[b], 0) AS ratio_hi_b
FROM split
""".format(columns=_DIGEST_COLUMNS, max_object=_MAX_DIGEST_BYTES)

# Every market seen from both sides: the price of `item` in `quote`.
LEGS_SQL = """
SELECT hour, league, item_a AS item, item_b AS quote,
       vol_a AS volume, vol_b AS volume_quote,
       vol_b / nullif(vol_a, 0) AS price,
       least(ratio_hi_b / nullif(ratio_hi_a, 0), ratio_lo_b / nullif(ratio_lo_a, 0)) AS price_lo,
       greatest(ratio_hi_b / nullif(ratio_hi_a, 0), ratio_lo_b / nullif(ratio_lo_a, 0)) AS price_hi,
       stock_lo_a AS stock_lo, stock_hi_a AS stock_hi,
       stock_lo_b AS quote_stock_lo, stock_hi_b AS quote_stock_hi
FROM {markets}
UNION ALL
SELECT hour, league, item_b, item_a,
       vol_b, vol_a,
       vol_a / nullif(vol_b, 0),
       least(ratio_lo_a / nullif(ratio_lo_b, 0), ratio_hi_a / nullif(ratio_hi_b, 0)),
       greatest(ratio_lo_a / nullif(ratio_lo_b, 0), ratio_hi_a / nullif(ratio_hi_b, 0)),
       stock_lo_b, stock_hi_b, stock_lo_a, stock_hi_a
FROM {markets}
"""

_LEG_COLUMNS = ("price", "lo", "hi", "volume", "stock_lo", "stock_hi", "bid_lo", "bid_hi")


def rate_column(leg: str) -> str:
    """The `prices` column that holds a converted market's rate: `bridge` for the second market, as it
    has always been called, and `<leg>_rate` for any further one."""
    return "bridge" if leg == "b" else f"{leg}_rate"


def prices_sql(game: Game, legs: str) -> tuple[str, dict]:
    """The query that derives `prices` for a game, and its parameters. `legs` is a query for the
    `legs` view (`LEGS_SQL`).

    One block per market of the game. The reference market's figures are as published; each other
    market's are converted at the same hour's direct rate between its currency and the reference,
    and an hour without that rate gives that market no price. A currency is priced in the other
    markets like any item, but never in its own.

    The headline price is the VWAP across the markets that agree. In PoE 1 an item's markets never
    honestly disagree by a factor of three; when they do, one of them printed a joke trade. So the
    market that moved the most units leads (the earlier one on a tie), and a market more than 3x
    away from it is left out of the headline price, volume and value. Its own columns keep what it
    printed.

    In PoE 2 the same rule does a second job, and does it less cleanly. A Divine is hundreds of
    Exalted there, and a player who buys a few cheap items with one pays many times the price in
    bulk: over the first week of two leagues an item under 10 Exalted cost a median 5 to 8 times as
    much in its Divine market as in its Exalted market. Measured on Runes of Aldur and Forbidden
    Rites, two of an item's markets were more than 3x apart in 41% and 47% of the item-hours that
    had two markets (holding under 2% of the value traded). The market that moved the most units
    was then the Exalted one in 78% and 62% of them, and that one was the cheapest 97% of the
    time, so the headline is the price in bulk. In the rest a dearer market moved more units and
    the headline is its price. For a thinly traded item the headline therefore jumps more than in
    PoE 1: it moved more than 2x from one hour to the next in 17% and 22% of item-hours, against
    5% to 8% in PoE 1, on under 0.1% of the value in either game; for the most traded quarter of
    items the two games are alike. Two other leaders were tried on that history (the smallest
    coin's market, and the cheapest market, each when it moved at least a third of the busiest
    one's units): neither cut the jumps or helped fair value predict, because the jumps are each
    market's own. So the rule stays the one PoE 1 has. Each market keeps its own price, which is
    what a flip between two markets is measured on.
    """
    ref, others = game.ref, game.others
    keys = [m.leg for m in game.markets]
    params = {"ref": ref.item} | {f"q_{m.leg}": m.item for m in others}
    ctes = [f"legs AS ({legs})"]
    for m in others:
        ctes.append(f"""rate_{m.leg} AS (
    SELECT hour, league, price AS rate FROM legs
    WHERE item = $q_{m.leg} AND quote = $ref AND volume > 0 AND volume_quote > 0
)""")
    ctes.append("r AS (SELECT * FROM legs WHERE quote = $ref AND item <> $ref)")
    for m in others:
        ctes.append(f"""{m.leg} AS (
    SELECT l.*, g.rate FROM legs l JOIN rate_{m.leg} g USING (hour, league)
    WHERE l.quote = $q_{m.leg} AND l.item NOT IN ($ref, $q_{m.leg})
)""")
    ctes.append("keys AS (" + " UNION ".join(f"SELECT hour, league, item FROM {k}" for k in keys) + ")")
    cols = ["k.hour AS hour, k.league AS league, k.item AS item"]
    cols += [f"g_{m.leg}.rate AS {rate_column(m.leg)}" for m in others]
    cols.append("""coalesce(r.volume, 0) AS r_volume, coalesce(r.volume_quote, 0) AS r_value,
           CASE WHEN r.volume > 0 AND r.volume_quote > 0 THEN r.price END AS r_price,
           CASE WHEN r.volume > 0 THEN r.price_lo END AS r_lo, CASE WHEN r.volume > 0 THEN r.price_hi END AS r_hi,
           r.stock_lo AS r_stock_lo, r.stock_hi AS r_stock_hi,
           r.quote_stock_lo AS r_bid_lo, r.quote_stock_hi AS r_bid_hi""")
    for m in others:
        b = m.leg
        cols.append(f"""coalesce({b}.volume, 0) AS {b}_volume, coalesce({b}.volume_quote * {b}.rate, 0) AS {b}_value,
           CASE WHEN {b}.volume > 0 AND {b}.volume_quote > 0 THEN {b}.price * {b}.rate END AS {b}_price,
           CASE WHEN {b}.volume > 0 THEN {b}.price_lo * {b}.rate END AS {b}_lo,
           CASE WHEN {b}.volume > 0 THEN {b}.price_hi * {b}.rate END AS {b}_hi,
           {b}.stock_lo AS {b}_stock_lo, {b}.stock_hi AS {b}_stock_hi,
           {b}.quote_stock_lo * {b}.rate AS {b}_bid_lo, {b}.quote_stock_hi * {b}.rate AS {b}_bid_hi""")
    joins = "".join(f"\n    LEFT JOIN {k} ON {k}.hour = k.hour AND {k}.league = k.league AND {k}.item = k.item" for k in keys)
    joins += "".join(f"\n    LEFT JOIN rate_{m.leg} g_{m.leg} ON g_{m.leg}.hour = k.hour AND g_{m.leg}.league = k.league"
                     for m in others)
    ctes.append("joined AS (\n    SELECT " + ",\n           ".join(cols) + "\n    FROM keys k" + joins + "\n)")

    # The market that moved the most units: it leads the headline price. Earlier markets win a tie.
    def leads(i: int) -> str:
        k = keys[i]
        beats = [f"({j}_price IS NULL OR {k}_volume {'>=' if n > i else '>'} {j}_volume)"
                 for n, j in enumerate(keys) if n != i]
        return " AND ".join([f"{k}_price IS NOT NULL"] + beats)

    lead = "CASE " + " ".join(f"WHEN {leads(i)} THEN {k}_price" for i, k in enumerate(keys)) + " END"
    use = ",\n           ".join(
        f"{k}_price IS NOT NULL AND greatest({k}_price, lead) <= 3 * least({k}_price, lead) AS use_{k}" for k in keys)
    alone = " ".join(
        "WHEN " + " AND ".join(f"{'' if j == k else 'NOT '}use_{j}" for j in keys) + f" THEN {k}_price" for k in keys)

    def total(column: str) -> str:
        return " + ".join(f"CASE WHEN use_{k} THEN {k}_{column} ELSE 0 END" for k in keys)

    out = [f"CAST(CASE {alone} ELSE ({total('value')}) / ({total('volume')}) END AS DOUBLE) AS price",
           f"CAST({total('volume')} AS UBIGINT) AS volume", f"CAST({total('value')} AS DOUBLE) AS value"]
    out += [rate_column(m.leg) for m in others]
    for k in keys:
        out.append(f"{k}_price, {k}_lo, {k}_hi, CAST({k}_volume AS UBIGINT) AS {k}_volume,\n       "
                   f"{k}_stock_lo, {k}_stock_hi, CAST({k}_bid_lo AS DOUBLE) AS {k}_bid_lo, CAST({k}_bid_hi AS DOUBLE) AS {k}_bid_hi")
    any_price = " OR ".join(f"{k}_price IS NOT NULL" for k in keys)
    query = ("WITH " + ",\n".join(ctes) + "\nSELECT hour, league, item,\n       " + ",\n       ".join(out)
             + f"\nFROM (\n    SELECT *,\n           {use}\n    FROM (SELECT *, {lead} AS lead FROM joined WHERE {any_price})\n)"
             + "\nORDER BY league, item, hour\n")
    return query, params


def _write(con: duckdb.DuckDBPyConnection, query: str, target: Path, params: dict | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name("data.parquet.part")
    con.execute(f"COPY ({query}) TO '{tmp.as_posix()}' (FORMAT parquet, COMPRESSION zstd)", params or {})
    os.replace(tmp, target)


def _ingested_hours(con: duckdb.DuckDBPyConnection, target: Path) -> set[int]:
    """Hours already folded into a month's Parquet. The sidecar also remembers hours that
    published no markets at all (league downtime), which leave no rows to find."""
    if not target.exists():
        return set()
    sidecar = target.with_name("hours.json")
    if sidecar.exists():
        return set(json.loads(sidecar.read_text()))
    rows = con.execute(f"SELECT DISTINCT epoch(hour)::BIGINT FROM read_parquet('{target.as_posix()}')").fetchall()
    return {r[0] for r in rows}


def ingest_month(con: duckdb.DuckDBPyConnection, root: Path, realm: str, month_dir: Path) -> int:
    """Add a month's not-yet-ingested hours to Parquet. Returns the number of hours added."""
    month = month_dir.name
    markets = markets_dir(root) / f"realm={realm}" / f"month={month}" / "data.parquet"
    prices = prices_dir(root) / f"realm={realm}" / f"month={month}" / "data.parquet"
    raw = {int(p.name.split(".")[0]): p for p in month_dir.glob("*.json.gz")} if month_dir.is_dir() else {}
    done = _ingested_hours(con, markets)
    new = sorted(set(raw) - done)
    if new:
        con.execute("CREATE OR REPLACE TEMP TABLE fresh AS " + _PARSE, {"files": [raw[h].as_posix() for h in new]})
        source = "SELECT * FROM fresh"
        if markets.exists():
            source += f" UNION ALL BY NAME SELECT * FROM read_parquet('{markets.as_posix()}')"
        _write(con, f"SELECT * FROM ({source}) ORDER BY league, item_a, item_b, hour", markets)
        con.execute("DROP TABLE fresh")
        markets.with_name("hours.json").write_text(json.dumps(sorted(done | set(new))))
    if markets.exists() and (new or not prices.exists()):
        query, params = prices_sql(GAMES[realm], LEGS_SQL.format(markets=f"read_parquet('{markets.as_posix()}')"))
        _write(con, query, prices, params)
    return len(new)


def _stamp(root: Path, realm: str) -> Path:
    """Where a game's `prices` version is written (see `PRICES_VERSIONS`)."""
    return prices_dir(root) / ("VERSION" if realm == "poe1" else f"VERSION.{realm}")


def ingest(root: Path, log: Callable[[str], None] | None = print) -> dict[str, int]:
    """Bring Parquet up to date with the raw archive. Returns hours added per realm."""
    added: dict[str, int] = {}
    for realm in REALMS:
        stamp = _stamp(root, realm)
        if not stamp.exists() or stamp.read_text().strip() != PRICES_VERSIONS[realm]:
            for stale in (prices_dir(root) / f"realm={realm}").glob("month=*/data.parquet"):
                stale.unlink()
    con = duckdb.connect(config={"threads": INGEST_THREADS})
    con.execute("SET TimeZone = 'UTC'")
    try:
        for realm in REALMS:
            realm_dir = raw_dir(root) / realm
            # Months known from raw digests, plus months restored as Parquet only (their prices may need deriving).
            months = {p.name for p in realm_dir.iterdir() if p.is_dir()} if realm_dir.is_dir() else set()
            months |= {p.name.removeprefix("month=") for p in (markets_dir(root) / f"realm={realm}").glob("month=*")}
            if not months:
                continue
            total = 0
            for month_dir in (realm_dir / month for month in sorted(months)):
                count = ingest_month(con, root, realm, month_dir)
                total += count
                if count and log:
                    log(f"[{realm}] {month_dir.name}: +{count} hours")
            added[realm] = total
            stamp = _stamp(root, realm)
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(PRICES_VERSIONS[realm])
    finally:
        con.close()
    return added
