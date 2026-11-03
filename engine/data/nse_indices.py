"""NSE ind_close_all daily file -> index_eod (all indices) + vix (the India VIX row).

India VIX is in this file from 2018 onward, so no separate VIX source is needed
(the NSE vixhistory API is blocked for scripts).
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from engine.data import schemas
from engine.data.common import data_cfg, fmt_url, read_csv_bytes, sha256
from engine.data.http import NseClient
from engine.data.manifest import Outcome
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)


def parse(raw: pd.DataFrame) -> pd.DataFrame:
    num = lambda c: pd.to_numeric(raw[c], errors="coerce")  # noqa: E731 - "-" means n/a
    df = pd.DataFrame(
        {
            "date": pd.to_datetime(raw["Index Date"], format="%d-%m-%Y"),
            "index_name": raw["Index Name"].str.strip(),
            "open": num("Open Index Value"),
            "high": num("High Index Value"),
            "low": num("Low Index Value"),
            "close": num("Closing Index Value"),
        }
    )
    for c in ("open", "high", "low"):
        df.loc[df[c] <= 0, c] = float("nan")
    bad = df["close"].isna() | (df["close"] <= 0)
    if bad.any():
        log.warning("index_rows_without_close", names=df.loc[bad, "index_name"].tolist()[:10])
    return df[~bad].drop_duplicates(["date", "index_name"]).reset_index(drop=True)


def vix_from(index_eod: pd.DataFrame) -> pd.DataFrame:
    name = data_cfg()["indices"]["vix_name"].lower()
    v = index_eod[index_eod["index_name"].str.lower() == name]
    return v[["date", "open", "high", "low", "close"]].reset_index(drop=True)


def ingest_day(d: date, client: NseClient, store: Store) -> Outcome:
    urls = [fmt_url(u, d) for u in data_cfg()["indices"]["urls"]]
    cache = store.paths.raw / "indices" / f"{d:%Y}" / urls[0].rsplit("/", 1)[1]
    got = client.get_first(urls, cache=cache)
    if got is None:
        return Outcome(None)
    body, url = got
    idx = parse(read_csv_bytes(body))
    day = d.isoformat()
    n = store.write("index_eod", idx, part="day", value=day, schema=schemas.INDEX_EOD)
    vix = vix_from(idx)
    if vix.empty:
        log.warning("vix_missing", day=day)
    else:
        store.write("vix", vix, part="day", value=day, schema=schemas.VIX)
    return Outcome(n, url, sha256(body))
