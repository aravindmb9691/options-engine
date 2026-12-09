"""NSE F&O bhavcopy (old format <= 2024-07-05, UDiFF >= 2024-01-01) -> options_eod + futures_eod.

Both formats normalize to identical rows (checked on 2024-07-05, where both exist):
- `contracts` = traded contracts (old CONTRACTS == UDiFF TtlTradgVol).
- `notional_turnover` in rupees (old VAL_INLAKH * 1e5 ~= UDiFF TtlTrfVal; old is truncated to
  Rs 1,000), i.e. (strike + premium) * qty.
- `premium_turnover` = notional - strike * contracts * lot_size.
- `oi` as published (identical in both formats).
- open/high/low are NaN when nothing traded (NSE prints 0); close is then NSE's reference price.
- `lot_size` is per (symbol, expiry): UDiFF NewBrdLotQty, or derived from turnover in old files
  (`lot_size_derived=True`). TODO(verify) derived lots against UDiFF over the 2024-01..07 overlap.
- `expiry` always comes from the file; it is never computed.

Usage: python -m engine.data.nse_bhavcopy --from 2018-01-01 [--to D] [--force]
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from engine.data import schemas
from engine.data.common import (
    data_cfg,
    fmt_url,
    parse_date,
    parse_nse_dates,
    read_csv_bytes,
    sha256,
)
from engine.data.http import NseClient
from engine.data.manifest import Outcome
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)

OLD_KINDS = {
    "OPTIDX": ("IDX", True),
    "OPTSTK": ("STK", True),
    "FUTIDX": ("IDX", False),
    "FUTSTK": ("STK", False),
}
UDIFF_KINDS = {
    "IDO": ("IDX", True),
    "STO": ("STK", True),
    "IDF": ("IDX", False),
    "STF": ("STK", False),
}

OPTION_COLS = list(schemas.OPTIONS_EOD.columns)
FUTURE_COLS = list(schemas.FUTURES_EOD.columns)


def _known(df: pd.DataFrame, col: str, kinds: dict[str, tuple[str, bool]]) -> pd.DataFrame:
    unknown = df.loc[~df[col].isin(list(kinds)), col]
    if len(unknown):
        log.warning("bhavcopy_unknown_instruments", counts=unknown.value_counts().to_dict())
    return df[df[col].isin(list(kinds))]


def parse_old(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = _known(raw.assign(INSTRUMENT=raw["INSTRUMENT"].str.strip()), "INSTRUMENT", OLD_KINDS)
    kind = df["INSTRUMENT"].map(OLD_KINDS)
    d = pd.DataFrame(
        {
            "date": parse_nse_dates(df["TIMESTAMP"]),
            "symbol": df["SYMBOL"].str.strip(),
            "instrument": kind.str[0],
            "is_option": kind.str[1].astype(bool),
            "expiry": parse_nse_dates(df["EXPIRY_DT"]),
            "strike": df["STRIKE_PR"].astype(float),
            "option_type": df["OPTION_TYP"].str.strip(),
            "open": df["OPEN"],
            "high": df["HIGH"],
            "low": df["LOW"],
            "close": df["CLOSE"],
            "settle": df["SETTLE_PR"],
            "contracts": df["CONTRACTS"].astype("int64"),
            "notional_turnover": df["VAL_INLAKH"].astype(float) * 1e5,
            "oi": df["OPEN_INT"].astype("int64"),
            "oi_change": df["CHG_IN_OI"].astype("int64"),
            "underlying_close_nse": np.nan,
        }
    )
    d["lot_size"] = derive_lot_sizes(d)
    d["lot_size_derived"] = True
    return _finish(d, "old")


def parse_udiff(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = _known(raw, "FinInstrmTp", UDIFF_KINDS)
    kind = df["FinInstrmTp"].map(UDIFF_KINDS)
    d = pd.DataFrame(
        {
            "date": pd.to_datetime(df["TradDt"]),
            "symbol": df["TckrSymb"].str.strip(),
            "instrument": kind.str[0],
            "is_option": kind.str[1].astype(bool),
            "expiry": pd.to_datetime(df["XpryDt"]),
            "strike": df["StrkPric"].fillna(0).astype(float),
            "option_type": df["OptnTp"].fillna("XX"),
            "open": df["OpnPric"],
            "high": df["HghPric"],
            "low": df["LwPric"],
            "close": df["ClsPric"],
            "settle": df["SttlmPric"],
            "contracts": df["TtlTradgVol"].astype("int64"),
            "notional_turnover": df["TtlTrfVal"].astype(float),
            "oi": df["OpnIntrst"].astype("int64"),
            "oi_change": df["ChngInOpnIntrst"].astype("int64"),
            "underlying_close_nse": df["UndrlygPric"].astype(float),
            "lot_size": df["NewBrdLotQty"].astype("Int64"),
        }
    )
    d["lot_size_derived"] = False
    return _finish(d, "udiff")


OLD_TURNOVER_TRUNCATION = 1000.0  # VAL_INLAKH is truncated to 2 decimals: true value in [N, N+1000)


def derive_lot_sizes(d: pd.DataFrame) -> pd.Series:
    """Lot size per (symbol, expiry) for old-format files, which don't publish it.

    Every traded contract bounds the lot: notional = qty * (strike + p) with p in [low, high],
    so lot is in [N / (c * (K + high)), (N + 1000) / (c * (K + low))] (VAL_INLAKH is truncated).
    Intersecting these bounds over all options and futures of the expiry usually leaves one
    integer; ties go to the "roundest" candidate. Falls back to the contract-weighted
    estimate if the bounds conflict. NaN when nothing traded in that expiry that day.
    """
    t = d[(d["contracts"] > 0) & (d["low"] > 0)]
    k = t["strike"].where(t["is_option"], 0.0)
    c = t["contracts"].astype(float)
    n = t["notional_turnover"]
    t = t.assign(
        lo=n / (c * (k + t["high"])),
        hi=(n + OLD_TURNOVER_TRUNCATION) / (c * (k + t["low"])),
        den=c * (k + t[["open", "high", "low", "close"]].mean(axis=1)),
    )
    t = t.replace([np.inf, -np.inf], np.nan)
    g = t.groupby(["symbol", "expiry"]).agg(
        lo=("lo", "max"), hi=("hi", "min"), n=("notional_turnover", "sum"), den=("den", "sum")
    )
    g["lo"] *= 1 - 1e-7  # float slack
    g["hi"] *= 1 + 1e-7
    g["lot"] = [_pick_lot(r.lo, r.hi, r.n / r.den) for r in g.itertuples()]
    # Thin far expiries have wide bounds; if the symbol's tightest-bounded expiry's lot fits
    # inside them, use it (lots usually only change for contracts listed after a revision).
    width = (g["hi"] - g["lo"]).where(g["hi"] >= g["lo"])
    anchor = g.assign(w=width).dropna(subset=["w", "lot"]).sort_values("w")
    anchor = anchor.reset_index().drop_duplicates("symbol").set_index("symbol")["lot"]
    a = g.index.get_level_values("symbol").map(anchor)
    fits = pd.notna(a) & (g["lo"] <= a.astype(float)) & (a.astype(float) <= g["hi"])
    g.loc[fits.to_numpy(), "lot"] = a[fits.to_numpy()]
    est = g["lot"].astype("Int64").rename("lot_est")
    return d.join(est, on=["symbol", "expiry"])["lot_est"]


def _pick_lot(lo: float, hi: float, fallback: float) -> int | None:
    if not np.isfinite(fallback) or fallback <= 0:
        return None
    if not (np.isfinite(lo) and np.isfinite(hi)):
        return round(fallback)
    first, last = int(np.ceil(lo)), int(np.floor(hi))
    if first > last or last - first > 10_000:
        return round(fallback)
    cands = range(first, last + 1)
    return max(cands, key=lambda x: (_roundness(x), -abs(x - fallback)))


def _roundness(x: int) -> int:
    """Count trailing factors of 5/10: lots are usually multiples of 25/50/100."""
    score = 0
    for f in (5, 25, 50, 100, 500, 1000):
        score += x % f == 0
    return score


def _finish(d: pd.DataFrame, src: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    d["src_format"] = src
    d["underlying_close"] = np.nan
    untraded = d["contracts"] == 0
    d.loc[untraded, ["open", "high", "low"]] = np.nan
    d = d.astype({"open": float, "high": float, "low": float, "close": float, "settle": float})
    opt = d[d["is_option"]].copy()
    qty = opt["contracts"] * opt["lot_size"].astype(float)
    opt["premium_turnover"] = (opt["notional_turnover"] - opt["strike"] * qty).clip(lower=0)
    fut = d[~d["is_option"]].copy()
    return opt[OPTION_COLS].reset_index(drop=True), fut[FUTURE_COLS].reset_index(drop=True)


def attach_underlying(
    df: pd.DataFrame,
    equity: pd.DataFrame | None,
    index: pd.DataFrame | None,
    index_names: dict[str, str],
    series: list[str],
) -> pd.DataFrame:
    """Fill underlying_close: stocks from CM close (series order = preference), indices from
    ind_close_all. Falls back to UDiFF UndrlygPric (= CM settlement price, usually equal to the
    close, ~0.01% off on some days); warns when the two disagree by > 0.5%."""
    out = df.copy()
    closes = pd.Series(dtype=float)
    if equity is not None and len(equity):
        eq = equity[equity["series"].isin(series)].copy()
        eq["pref"] = eq["series"].map({s: i for i, s in enumerate(series)})
        eq = eq.sort_values("pref").drop_duplicates("symbol")
        closes = eq.set_index("symbol")["close"].astype(float)
    stock = out["instrument"] == "STK"
    out.loc[stock, "underlying_close"] = out.loc[stock, "symbol"].map(closes)
    if index is not None and len(index):
        by_name = index.assign(k=index["index_name"].str.lower()).set_index("k")["close"]
        idx_close = {s: by_name.get(n.lower()) for s, n in index_names.items()}
        idx = out["instrument"] == "IDX"
        out.loc[idx, "underlying_close"] = out.loc[idx, "symbol"].map(idx_close).astype(float)
    nse = out["underlying_close_nse"]
    both = out["underlying_close"].notna() & nse.notna()
    bad = both & ((out["underlying_close"] / nse - 1).abs() > 0.005)
    if bad.any():
        log.warning("underlying_mismatch", symbols=sorted(out.loc[bad, "symbol"].unique())[:20])
    out["underlying_close"] = out["underlying_close"].fillna(nse)
    missing = out.loc[out["underlying_close"].isna(), "symbol"].unique()
    if len(missing):
        log.warning("underlying_missing", symbols=sorted(missing)[:20], n=len(missing))
    return out


def _urls(d: date) -> list[list[str]]:
    c = data_cfg()["fo_bhavcopy"]
    old = [fmt_url(u, d) for u in c["old_urls"]]
    new = [fmt_url(u, d) for u in c["udiff_urls"]]
    return [new, old] if d >= parse_date(str(c["udiff_from"])) else [old, new]


def ingest_day(d: date, client: NseClient, store: Store) -> Outcome:
    for urls in _urls(d):
        cache = store.paths.raw / "fo_bhavcopy" / f"{d:%Y}" / urls[0].rsplit("/", 1)[1]
        got = client.get_first(urls, cache=cache)
        if got is not None:
            break
    else:
        return Outcome(None)
    body, url = got
    raw = read_csv_bytes(body)
    opt, fut = parse_udiff(raw) if "TckrSymb" in raw.columns else parse_old(raw)
    opt, fut = (_attach_from_store(x, d, store) for x in (opt, fut))
    day = d.isoformat()
    n = store.write("options_eod", opt, part="day", value=day, schema=schemas.OPTIONS_EOD)
    store.write("futures_eod", fut, part="day", value=day, schema=schemas.FUTURES_EOD)
    return Outcome(n, url, sha256(body))


def _attach_from_store(df: pd.DataFrame, d: date, store: Store) -> pd.DataFrame:
    cfg = data_cfg()
    day = d.isoformat()
    return attach_underlying(
        df,
        store.read_partition("equity_eod", "day", day),
        store.read_partition("index_eod", "day", day),
        cfg["index_names"],
        cfg["cm_bhavcopy"]["series"],
    )


def build_options(store: Store, start: date, end: date, *, force: bool = False) -> int:
    """Re-attach underlying closes for partitions that still have gaps (CM/index fetched later)."""
    fixed = 0
    for table, schema in (
        ("options_eod", schemas.OPTIONS_EOD),
        ("futures_eod", schemas.FUTURES_EOD),
    ):
        for day in store.partitions(table):
            if not (start.isoformat() <= day <= end.isoformat()):
                continue
            df = store.read_partition(table, "day", day)
            if df is None or (not force and df["underlying_close"].notna().all()):
                continue
            df = _attach_from_store(df, date.fromisoformat(day), store)
            store.write(table, df, part="day", value=day, schema=schema)
            fixed += 1
    log.info("build_options_done", partitions_rewritten=fixed)
    return fixed


if __name__ == "__main__":
    import sys

    from engine.data.cli import app

    app(["bhavcopy", *sys.argv[1:]])
