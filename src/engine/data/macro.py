"""Daily macro series -> macro (one partition per series): Brent, USDINR, aluminium, copper,
Nasdaq (yfinance) and US 10Y (FRED DGS10, no API key).

Each row carries `available_date` (= date + configured lag) so features at Indian date t only
use values known before that day's open: join on available_date <= t, never on date.
Re-runs merge into the existing partition (new values win), so ranges can overlap.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import httpx
import pandas as pd

from engine.data import schemas
from engine.data.common import data_cfg
from engine.data.manifest import ERROR, OK, Manifest, RunStats
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)

# (series config, start, end) -> frame indexed by date with open/high/low/close
Fetcher = Callable[[dict[str, Any], date, date], pd.DataFrame]


def fetch_yfinance(spec: dict[str, Any], start: date, end: date) -> pd.DataFrame:
    import yfinance as yf

    h = yf.Ticker(spec["ticker"]).history(
        start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(), auto_adjust=False
    )
    if h.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    h.index = h.index.tz_localize(None).normalize()  # exchange-local trading day
    return h.rename(columns=str.lower)[["open", "high", "low", "close"]]


def fetch_fred(
    spec: dict[str, Any], start: date, end: date, transport: httpx.BaseTransport | None = None
) -> pd.DataFrame:
    url = data_cfg()["macro"]["fred_url"].format(
        series_id=spec["series_id"], start=start.isoformat(), end=end.isoformat()
    )
    with httpx.Client(transport=transport, timeout=30, follow_redirects=True) as c:
        r = c.get(url)
        r.raise_for_status()
    raw = pd.read_csv(io.StringIO(r.text), na_values=["."])
    date_col = "observation_date" if "observation_date" in raw.columns else "DATE"
    out = pd.DataFrame(
        {"close": pd.to_numeric(raw[spec["series_id"]], errors="coerce").to_numpy()},
        index=pd.to_datetime(raw[date_col]),
    )
    return out.assign(open=float("nan"), high=float("nan"), low=float("nan"))


FETCHERS: dict[str, Fetcher] = {"yfinance": fetch_yfinance, "fred": fetch_fred}


def normalize(raw: pd.DataFrame, name: str, spec: dict[str, Any]) -> pd.DataFrame:
    df = raw.dropna(subset=["close"])
    dates = pd.DatetimeIndex(df.index)
    out = pd.DataFrame(
        {
            "date": dates,
            "series": name,
            "open": df["open"].to_numpy(dtype=float),
            "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float),
            "close": df["close"].to_numpy(dtype=float),
            "source": spec["source"],
            "available_date": dates + pd.Timedelta(days=int(spec["available_lag_days"])),
        }
    )
    return out.drop_duplicates("date", keep="last").reset_index(drop=True)


def merge(existing: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
    if existing is None or existing.empty:
        return new
    both = pd.concat([existing, new], ignore_index=True)
    return both.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


def ingest(
    store: Store,
    manifest: Manifest,
    start: date,
    end: date,
    *,
    only: list[str] | None = None,
    fetchers: dict[str, Fetcher] | None = None,
) -> RunStats:
    fetchers = fetchers or FETCHERS
    stats = RunStats()
    for name, spec in data_cfg()["macro"]["series"].items():
        if only and name not in only:
            continue
        try:
            raw = fetchers[spec["source"]](spec, start, end)
            new = normalize(raw, name, spec)
            if len(raw) and new.empty:
                raise ValueError(f"{len(raw)} rows fetched but none had a close")
            df = merge(store.read_partition("macro", "series", name), new)
            n = store.write("macro", df, part="series", value=name, schema=schemas.MACRO)
        except Exception as e:  # recorded; other series continue
            manifest.set("macro", name, ERROR, detail=f"{type(e).__name__}: {e}")
            log.error("macro_error", series=name, error=f"{type(e).__name__}: {e}")
            stats.error += 1
            stats.errors.append(name)
            continue
        manifest.set("macro", name, OK, rows=n, detail=f"{start}..{end}")
        log.info("macro_fetched", series=name, new_rows=len(new), total_rows=n)
        stats.ok += 1
    return stats


def as_of(macro: pd.DataFrame, t: date | pd.Timestamp) -> pd.DataFrame:
    """Latest value per series known on Indian date t (available_date <= t)."""
    known = macro[macro["available_date"] <= pd.Timestamp(t)]
    return known.sort_values("date").groupby("series").tail(1).reset_index(drop=True)
