"""NSE F&O ban list (securities in ban period) -> fo_ban.

The file for trade date D is published after the close of the previous session, so each row
carries `published_date` = previous session. Features must join on published_date <= t.
TODO(verify) exact publication time.
"""

from __future__ import annotations

import re
from datetime import date, datetime

import pandas as pd

from engine.data import schemas
from engine.data.common import data_cfg, fmt_url, previous_session, sha256
from engine.data.http import NseClient
from engine.data.manifest import Outcome
from engine.data.store import Store

HEADER_RE = re.compile(r"Trade Date\s+(\d{2}-[A-Z]{3}-\d{4})", re.I)
ROW_RE = re.compile(r"^\s*\d+\s*,\s*([A-Z0-9&\-_]+)\s*$")


def parse(text: str, d: date) -> pd.DataFrame:
    lines = text.strip().splitlines()
    m = HEADER_RE.search(lines[0]) if lines else None
    if m is None:
        raise ValueError(f"ban list header not found: {lines[:1]}")
    trade_date = datetime.strptime(m.group(1).title(), "%d-%b-%Y").date()
    if trade_date != d:
        raise ValueError(f"ban list is for {trade_date}, expected {d}")
    symbols = [r.group(1) for line in lines[1:] if (r := ROW_RE.match(line))]
    return pd.DataFrame(
        {
            "date": pd.to_datetime([d] * len(symbols)),
            "symbol": pd.Series(symbols, dtype=str),
            "published_date": pd.to_datetime([previous_session(d)] * len(symbols)),
        }
    )


def ingest_day(d: date, client: NseClient, store: Store) -> Outcome:
    urls = [fmt_url(u, d) for u in data_cfg()["banlist"]["urls"]]
    cache = store.paths.raw / "banlist" / f"{d:%Y}" / urls[0].rsplit("/", 1)[1]
    got = client.get_first(urls, cache=cache)
    if got is None:
        return Outcome(None)
    body, url = got
    df = parse(body.decode("utf-8", errors="replace"), d)
    n = store.write("fo_ban", df, part="day", value=d.isoformat(), schema=schemas.FO_BAN)
    return Outcome(n, url, sha256(body))
