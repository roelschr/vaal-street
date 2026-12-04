"""A league's price history as dense hour x item matrices.

Models and replays want aligned arrays, not rows. `Panel.load` pulls one
league out of the `prices` view and scatters each requested column into a
`[hours, items]` float array on a continuous hourly grid. Cells are NaN where the
item did not trade that hour, so "no print" stays distinguishable from a price.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field

import duckdb
import numpy as np

HOUR = 3600
CORE = ("price", "value", "volume")
LEG_FIELDS = ("price", "lo", "hi", "volume", "stock_lo", "stock_hi", "bid_lo", "bid_hi")


def leg_columns(legs: tuple[str, ...] = ("r", "b")) -> tuple[str, ...]:
    """The `prices` columns of the given markets ("r" is the reference market; see `games.py`)."""
    return tuple(f"{leg}_{name}" for leg in legs for name in LEG_FIELDS)


LEGS = leg_columns()  # PoE 1's two markets


def rate_column(leg: str) -> str:
    """The `prices` column with a converted market's rate (`ingest.rate_column` writes them)."""
    return "bridge" if leg == "b" else f"{leg}_rate"


@dataclass
class Panel:
    league: str
    hours: np.ndarray  # [T] unix seconds, continuous hourly grid
    items: list[str]  # [N] item ids
    names: list[str]
    categories: list[str]
    # [T] value of the second market's currency in reference currency, forward-filled: the Divine in
    # Chaos in PoE 1, the Exalted in Divines in PoE 2. `rates` has it for every market.
    bridge: np.ndarray
    data: dict[str, np.ndarray] = field(default_factory=dict)  # column -> [T, N]
    more_rates: dict[str, np.ndarray] = field(default_factory=dict)  # market beyond the second -> [T], as `bridge`

    def __getitem__(self, column: str) -> np.ndarray:
        return self.data[column]

    @property
    def shape(self) -> tuple[int, int]:
        return len(self.hours), len(self.items)

    @property
    def rates(self) -> dict[str, np.ndarray]:
        """Market -> [T] value of one unit of its currency in reference currency. The reference
        market's is one; the others are each hour's direct rate, forward-filled."""
        return {"r": np.ones(len(self.hours)), "b": self.bridge, **self.more_rates}

    def index(self, item: str) -> int:
        """Column index for an item id or (case-insensitive) name."""
        if item in self._by_id:
            return self._by_id[item]
        key = item.casefold()
        if key in self._by_name:
            return self._by_name[key]
        raise KeyError(f"{item!r} did not trade in {self.league}")

    def __post_init__(self) -> None:
        self._by_id = {item: i for i, item in enumerate(self.items)}
        self._by_name = {name.casefold(): i for i, name in enumerate(self.names)}

    def window(self, start: int | None = None, end: int | None = None) -> "Panel":
        """Row slice [start, end) as a new panel sharing item metadata."""
        rows = slice(start, end)
        return Panel(
            self.league, self.hours[rows], self.items, self.names, self.categories, self.bridge[rows],
            {k: v[rows] for k, v in self.data.items()}, {k: v[rows] for k, v in self.more_rates.items()},
        )

    @classmethod
    def load(
        cls,
        con: duckdb.DuckDBPyConnection,
        league: str,
        columns: tuple[str, ...] = CORE,
        *,
        since: int | None = None,
        until: int | None = None,
        min_value: float = 0.0,
        legs: tuple[str, ...] = ("r", "b"),
    ) -> "Panel":
        """Load one league. `since`/`until` are unix seconds; `min_value` drops items whose
        total traded value over the window is below it. `legs` names the game's markets: the rate
        of each one past the second is loaded next to `bridge`."""
        columns = tuple(dict.fromkeys(columns))
        rate_columns = [rate_column(leg) for leg in legs[1:]] or ["bridge"]
        where = ["league = $league"]
        params: dict = {"league": league}
        if since is not None:
            where.append("hour >= to_timestamp($since)")
            params["since"] = since
        if until is not None:
            where.append("hour <= to_timestamp($until)")
            params["until"] = until
        # Every column arrives as a numpy array, straight from DuckDB. The item of a row arrives as a
        # number, DuckDB's hash of its name, because a text column would cost one Python string per
        # row; the few thousand distinct names are read once beside it.
        rows_of = f"FROM prices WHERE {' AND '.join(where)}"
        for _attempt in range(2):
            got = con.execute(
                f"SELECT epoch(hour)::BIGINT AS t, hash(item) AS item_hash, {', '.join(rate_columns + list(columns))} {rows_of}",
                params,
            ).fetchnumpy()
            t = got["t"]
            if len(t) == 0:
                raise LookupError(f"No prices for league {league!r}")
            named = con.execute(f"SELECT DISTINCT hash(item), item {rows_of}", params).fetchall()
            name_of = dict(named)
            # Items in the order they first appear in the archive, which is the order every table and
            # every tie between equal figures has always had.
            hashes, first_at, codes = np.unique(got["item_hash"], return_index=True, return_inverse=True)
            # Two names with one hash, or an archive rewritten between the two reads: read again.
            if len(name_of) == len(named) == len(hashes) and all(int(h) in name_of for h in hashes):
                break
        else:
            raise RuntimeError(f"Could not read the items of league {league!r}; try again.")
        order = np.argsort(first_at, kind="stable")
        place = np.empty(len(order), dtype=np.int64)
        place[order] = np.arange(len(order))
        codes = place[codes]
        ids = [name_of[int(h)] for h in hashes[order]]

        def floats(column: str) -> np.ndarray:
            """A column as floats. DuckDB masks its NULLs; the models read them as NaN."""
            return np.ma.filled(got[column].astype(np.float64), np.nan)

        if min_value > 0:
            totals = np.bincount(codes, weights=np.nan_to_num(floats("value")) if "value" in columns else None,
                                 minlength=len(ids))
            keep = totals >= min_value
        else:
            keep = np.ones(len(ids), dtype=bool)
        remap = np.cumsum(keep) - 1
        mask = keep[codes]
        ids = [i for i, k in zip(ids, keep) if k]

        first, last = int(t.min()), int(t.max())
        hours = np.arange(first, last + HOUR, HOUR, dtype=np.int64)
        rows = ((t - first) // HOUR)[mask]
        cols = remap[codes][mask]
        data = {}
        for column in columns:
            grid = np.full((len(hours), len(ids)), np.nan)
            grid[rows, cols] = floats(column)[mask]
            data[column] = grid

        def rate(column: str) -> np.ndarray:
            """One rate per hour, carried forward over hours that did not publish it."""
            out = np.full(len(hours), np.nan)
            b = floats(column)
            ok = ~np.isnan(b)
            out[(t[ok] - first) // HOUR] = b[ok]
            return ffill(out[:, None])[:, 0]

        meta = dict(con.execute("SELECT item, (name, category) FROM items").fetchall())
        names = [meta.get(i, (i, "Currency"))[0] for i in ids]
        categories = [meta.get(i, (i, "Currency"))[1] for i in ids]
        return cls(league, hours, ids, names, categories, rate("bridge"), data,
                   {leg: rate(rate_column(leg)) for leg in legs[2:]})


def ffill(a: np.ndarray, limit: int | None = None) -> np.ndarray:
    """Forward-fill NaNs down each column, optionally at most `limit` rows."""
    a = np.asarray(a, dtype=np.float64)
    seen = ~np.isnan(a)
    idx = np.where(seen, np.arange(a.shape[0])[:, None], 0)
    np.maximum.accumulate(idx, axis=0, out=idx)
    out = np.take_along_axis(a, idx, axis=0)
    if limit is not None:
        age = np.arange(a.shape[0])[:, None] - idx
        out[age > limit] = np.nan
    out[~np.maximum.accumulate(seen, axis=0)] = np.nan
    return out


def rolling(a: np.ndarray, window: int, fn, min_count: int = 1) -> np.ndarray:
    """Trailing-window NaN-aware reduction (e.g. np.nanmedian) down each column.

    Row t summarises rows (t-window, t]. Rows with fewer than `min_count` observations are NaN.
    Columns are done a few at a time: reductions such as nanmedian copy the whole hours x columns x
    window view, which for a full league and a week-long window is several gigabytes.
    """
    if a.ndim == 2 and a.shape[1] > 1:
        step = max(1, ROLLING_CELLS // max(1, a.shape[0] * window))
        if step < a.shape[1]:
            return np.hstack([rolling(a[:, j:j + step], window, fn, min_count)
                              for j in range(0, a.shape[1], step)])
    view = _windows(a, window)
    counts = np.sum(~np.isnan(view), axis=-1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        out = fn(view, axis=-1)
    return np.where(counts >= min_count, out, np.nan)


ROLLING_CELLS = 20_000_000  # window cells per chunk in `rolling`: about 160 MB of float64


def rolling_quantile(a: np.ndarray, window: int, q: float, min_count: int = 1) -> np.ndarray:
    """Trailing-window NaN-aware quantile down each column (linear interpolation). Much faster
    than `rolling(a, window, np.nanquantile)` because it sorts each window once."""
    ordered = np.sort(_windows(a, window), axis=-1)  # NaNs sort last
    counts = np.sum(~np.isnan(ordered), axis=-1)
    pos = q * np.maximum(counts - 1, 0)
    lo = np.floor(pos).astype(np.int64)
    hi = np.minimum(lo + 1, np.maximum(counts - 1, 0))
    low = np.take_along_axis(ordered, lo[..., None], axis=-1)[..., 0]
    high = np.take_along_axis(ordered, hi[..., None], axis=-1)[..., 0]
    out = low + (high - low) * (pos - lo)
    return np.where(counts >= min_count, out, np.nan)


def weighted_quantile(a: np.ndarray, w: np.ndarray, q: float, min_count: int = 1) -> np.ndarray:
    """Weighted quantile along the last axis: the smallest value with at least `q` of the weight at
    or below it. NaN values (or zero weights) are ignored; fewer than `min_count` values gives NaN."""
    return weighted_quantiles(a, w, (q,), min_count)[0]


def weighted_quantiles(a: np.ndarray, w: np.ndarray, qs, min_count: int = 1) -> list[np.ndarray]:
    """`weighted_quantile` for each of `qs`, from one sort of the values.

    The sort is nearly all of the work, and it does not depend on the quantile asked for. The flip
    replay reads seven levels off the same windows of each market, so it asks for them together."""
    a = np.asarray(a, dtype=np.float64)
    w = np.where(np.isfinite(a), np.nan_to_num(np.asarray(w, dtype=np.float64)), 0.0)
    w = np.maximum(w, 0.0)
    order = np.argsort(a, axis=-1)  # NaNs sort last, with zero weight
    values = np.take_along_axis(a, order, axis=-1)
    cum = np.cumsum(np.take_along_axis(w, order, axis=-1), axis=-1)
    total = cum[..., -1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        share = cum / total
    count = np.sum(w > 0, axis=-1)
    known = (count >= min_count) & (total[..., 0] > 0)
    out = []
    for q in qs:
        with np.errstate(invalid="ignore"):
            first = np.argmax(share >= q - 1e-12, axis=-1)
        out.append(np.where(known, np.take_along_axis(values, first[..., None], axis=-1)[..., 0], np.nan))
    return out


def rolling_weighted_quantile(a: np.ndarray, w: np.ndarray, window: int, q: float, min_count: int = 1) -> np.ndarray:
    """Trailing-window weighted quantile down each column: row t covers rows (t-window, t]."""
    return rolling_weighted_quantiles(a, w, window, (q,), min_count)[0]


def rolling_weighted_quantiles(a: np.ndarray, w: np.ndarray, window: int, qs, min_count: int = 1) -> list[np.ndarray]:
    """`rolling_weighted_quantile` for each of `qs`, from one sort of every window."""
    return weighted_quantiles(_windows(a, window), _windows(np.where(np.isfinite(a), w, np.nan), window), qs, min_count)


def _windows(a: np.ndarray, window: int) -> np.ndarray:
    a = np.asarray(a, dtype=np.float64)
    pad = np.full((window - 1,) + a.shape[1:], np.nan)
    return np.lib.stride_tricks.sliding_window_view(np.concatenate([pad, a], axis=0), window, axis=0)
