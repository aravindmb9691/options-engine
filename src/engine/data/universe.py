"""Point-in-time trading universe: top-N F&O stocks by options premium turnover, monthly.

The universe for month M is ranked on month M-1 data only (no look-ahead) and includes
names later delisted or removed from F&O (no survivorship bias). Configured indices
(e.g. NIFTY) are always included.
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from engine.data import schemas
from engine.data.common import data_cfg, month_end, next_month
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)


def rank_month(options: pd.DataFrame, month: date, basis: date) -> pd.DataFrame:
    """Rank one month from the previous month's options_eod rows."""
    c = data_cfg()["universe"]
    turnover = (
        options.assign(pt=options["premium_turnover"].fillna(0))
        .groupby(["instrument", "symbol"])["pt"]
        .sum()
    )
    stocks = turnover.get("STK", pd.Series(dtype=float)).nlargest(c["top_n"])
    idx = turnover.get("IDX", pd.Series(dtype=float))
    idx = idx[idx.index.isin(c["always_include"])].sort_values(ascending=False)
    parts = [
        pd.DataFrame(
            {
                "symbol": s.index,
                "instrument": inst,
                "rank": range(1, len(s) + 1),
                "premium_turnover": s.to_numpy(),
            }
        )
        for inst, s in (("IDX", idx), ("STK", stocks))
    ]
    df = pd.concat(parts, ignore_index=True)
    df.insert(0, "month", pd.Timestamp(month))
    df["basis_month"] = pd.Timestamp(basis)
    return df


def build(store: Store, start: date, end: date) -> int:
    """(Re)build universe partitions for months start..end. Returns months written."""
    written = 0
    m = start.replace(day=1)
    while m <= end:
        basis = (m.replace(day=1) - pd.Timedelta(days=1)).replace(day=1)
        opts = store.read(
            "options_eod",
            basis.isoformat(),
            month_end(basis).isoformat(),
            columns=["symbol", "instrument", "premium_turnover"],
        )
        if opts.empty:
            log.warning("universe_no_basis_data", month=f"{m:%Y-%m}", basis=f"{basis:%Y-%m}")
        else:
            df = rank_month(opts, m, basis)
            store.write("universe", df, part="ym", value=f"{m:%Y-%m}", schema=schemas.UNIVERSE)
            written += 1
        m = next_month(m)
    log.info("universe_built", months=written)
    return written


def latest(store: Store, as_of: date) -> pd.DataFrame:
    """Universe in force for the month of `as_of` (or the latest earlier one)."""
    parts = [p for p in store.partitions("universe") if p <= f"{as_of:%Y-%m}"]
    if not parts:
        return pd.DataFrame(columns=list(schemas.UNIVERSE.columns))
    df = store.read_partition("universe", "ym", parts[-1])
    assert df is not None
    return df
