"""NSE cash-market bhavcopy (old <= 2024-07-05, UDiFF >= 2024-01-01) -> equity_eod.

Gives stock underlying closes; UDiFF F&O UndrlygPric equals the EQ close (checked 2024-07-08).
"""

from __future__ import annotations

from datetime import date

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


def parse_old(raw: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": parse_nse_dates(raw["TIMESTAMP"]),
            "symbol": raw["SYMBOL"].str.strip(),
            "series": raw["SERIES"].str.strip(),
            "open": raw["OPEN"],
            "high": raw["HIGH"],
            "low": raw["LOW"],
            "close": raw["CLOSE"],
            "prev_close": raw["PREVCLOSE"],
            "volume": raw["TOTTRDQTY"].astype("int64"),
            "turnover": raw["TOTTRDVAL"].astype(float),
            "src_format": "old",
        }
    )


def parse_udiff(raw: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(raw["TradDt"]),
            "symbol": raw["TckrSymb"].str.strip(),
            "series": raw["SctySrs"].fillna("").str.strip(),
            "open": raw["OpnPric"],
            "high": raw["HghPric"],
            "low": raw["LwPric"],
            "close": raw["ClsPric"],
            "prev_close": raw["PrvsClsgPric"],
            "volume": raw["TtlTradgVol"].astype("int64"),
            "turnover": raw["TtlTrfVal"].astype(float),
            "src_format": "udiff",
        }
    )


def ingest_day(d: date, client: NseClient, store: Store) -> Outcome:
    c = data_cfg()["cm_bhavcopy"]
    old = [fmt_url(u, d) for u in c["old_urls"]]
    new = [fmt_url(u, d) for u in c["udiff_urls"]]
    order = [new, old] if d >= parse_date(str(c["udiff_from"])) else [old, new]
    for urls in order:
        cache = store.paths.raw / "cm_bhavcopy" / f"{d:%Y}" / urls[0].rsplit("/", 1)[1]
        got = client.get_first(urls, cache=cache)
        if got is not None:
            break
    else:
        return Outcome(None)
    body, url = got
    raw = read_csv_bytes(body)
    df = parse_udiff(raw) if "TckrSymb" in raw.columns else parse_old(raw)
    df = df[df["close"] > 0]
    n = store.write("equity_eod", df, part="day", value=d.isoformat(), schema=schemas.EQUITY_EOD)
    return Outcome(n, url, sha256(body))
