"""NSE board meetings and results announcements, keyed by ANNOUNCEMENT time (no look-ahead).

- board_meetings: one row per intimation (symbol, meeting_date, purpose, announced_at).
  Fetched per calendar month of meeting date. Recent months are re-fetched and MERGED with
  what we already have (union; earliest first_seen_at wins), so reschedules and withdrawn
  intimations stay in history: they were public information when announced.
- announcements: results-related filings only (outcome of board meeting, financial results),
  whose timestamp tells whether results came during market hours or after the close.

Use `events_as_of(df, t)` for any feature at time t.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta

import pandas as pd

from engine.data import schemas
from engine.data.common import IST, data_cfg, month_end, next_month, sha256, today_ist
from engine.data.http import NseClient
from engine.data.manifest import Entry, Outcome
from engine.data.store import Store

TS_FMT = "%d-%b-%Y %H:%M:%S"


def _ist(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, format=TS_FMT, errors="coerce").dt.tz_localize(IST)


def parse_board_meetings(items: list[dict[str, object]], seen_at: datetime) -> pd.DataFrame:
    raw = pd.DataFrame(items)
    if raw.empty:
        return pd.DataFrame({c: pd.Series(dtype=object) for c in schemas.BOARD_MEETINGS.columns})
    rx = data_cfg()["events"]["results_regex"]
    announced = _ist(raw["bm_timestamp"])
    seen = pd.Timestamp(seen_at).tz_convert(IST)
    purpose = raw["bm_purpose"].fillna("").str.strip()
    desc = raw["bm_desc"].fillna("").str.strip()
    df = pd.DataFrame(
        {
            "symbol": raw["bm_symbol"].str.strip(),
            "isin": raw.get("sm_isin"),
            "company": raw.get("sm_name"),
            "meeting_date": pd.to_datetime(raw["bm_date"], format="%d-%b-%Y"),
            "purpose": purpose,
            "description": desc,
            "is_results": purpose.str.contains(rx) | desc.str.contains(rx),
            "announced_at": announced.fillna(seen),
            "announced_at_is_proxy": announced.isna(),
            "first_seen_at": seen,
            "attachment": raw.get("attachment"),
        }
    )
    return df.drop_duplicates(["symbol", "meeting_date", "purpose", "announced_at"])


def merge_meetings(existing: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
    """Union of old and new intimations; a row keeps the earliest first_seen_at."""
    if existing is None or existing.empty:
        return new.reset_index(drop=True)
    key = ["symbol", "meeting_date", "purpose", "announced_at"]
    both = pd.concat([existing, new], ignore_index=True).sort_values("first_seen_at")
    return both.drop_duplicates(key, keep="first").sort_values(key).reset_index(drop=True)


def parse_announcements(items: list[dict[str, object]]) -> pd.DataFrame:
    raw = pd.DataFrame(items)
    cols = list(schemas.ANNOUNCEMENTS.columns)
    if raw.empty:
        return pd.DataFrame({c: pd.Series(dtype=object) for c in cols})
    raw = raw[raw["desc"].fillna("").str.contains(data_cfg()["events"]["announcement_desc_regex"])]
    df = pd.DataFrame(
        {
            "seq_id": _seq_ids(raw),
            "symbol": raw["symbol"].str.strip(),
            "isin": raw.get("sm_isin"),
            "company": raw.get("sm_name"),
            "category": raw["desc"].str.strip(),
            "text": raw.get("attchmntText"),
            "announced_at": _ist(raw["an_dt"]),
            "attachment": raw.get("attchmntFile"),
        }
    )
    return df.dropna(subset=["announced_at"]).drop_duplicates("seq_id").reset_index(drop=True)


def _seq_ids(raw: pd.DataFrame) -> pd.Series:
    """NSE's seq_id; a few rows lack it, so fall back to a stable hash of the filing."""
    key = raw["symbol"].astype(str) + "|" + raw["an_dt"].astype(str) + "|" + raw["desc"].astype(str)
    synthetic = "h" + key.map(lambda k: hashlib.sha1(k.encode()).hexdigest()[:16])
    return raw["seq_id"].astype("string").fillna(synthetic).astype(str)


def events_as_of(meetings: pd.DataFrame, t: datetime | pd.Timestamp) -> pd.DataFrame:
    """Only intimations public at time t (announced_at <= t). Never filter on meeting_date alone."""
    ts = pd.Timestamp(t)
    ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
    return meetings[meetings["announced_at"] <= ts]


def results_calendar(meetings: pd.DataFrame, t: datetime | pd.Timestamp) -> pd.DataFrame:
    """Latest-known results meeting date per (symbol, meeting_date) as of t, with the first
    time it became public."""
    known = events_as_of(meetings, t)
    known = known[known["is_results"]]
    return known.groupby(["symbol", "meeting_date"], as_index=False).agg(
        announced_at=("announced_at", "min"),
        purposes=("purpose", lambda s: "; ".join(sorted(set(s)))),
    )


def _api_date(d: date) -> str:
    return f"{d:%d-%m-%Y}"


def ingest_meetings_month(m: date, client: NseClient, store: Store) -> Outcome:
    url = data_cfg()["events"]["board_meetings_url"].format(
        from_ddmmyyyy=_api_date(m), to_ddmmyyyy=_api_date(month_end(m))
    )
    body = client.get(url, api=True)
    if body is None:
        return Outcome(None, url)
    new = parse_board_meetings(json.loads(body), datetime.now(IST))
    key = f"{m:%Y-%m}"
    df = merge_meetings(store.read_partition("board_meetings", "ym", key), new)
    n = store.write("board_meetings", df, part="ym", value=key, schema=schemas.BOARD_MEETINGS)
    return Outcome(n, url, sha256(body))


def meetings_stale(entry: Entry) -> bool:
    """Re-fetch a month until it has been over for `refetch_months_after_end` months."""
    m = date.fromisoformat(entry.key)
    final_after = month_end(m) + timedelta(
        days=31 * data_cfg()["events"]["refetch_months_after_end"]
    )
    return entry.updated_at.astimezone(IST).date() <= final_after


def meeting_months(start: date, end: date) -> list[date]:
    last = end
    for _ in range(data_cfg()["events"]["forward_months"]):
        last = next_month(last)
    out, m = [], start.replace(day=1)
    while m <= last:
        out.append(m)
        m = next_month(m)
    return out


def ingest_announcements_day(d: date, client: NseClient, store: Store) -> Outcome:
    url = data_cfg()["events"]["announcements_url"].format(
        from_ddmmyyyy=_api_date(d), to_ddmmyyyy=_api_date(d)
    )
    body = client.get(url, api=True)
    if body is None:
        return Outcome(None, url)
    df = parse_announcements(json.loads(body))
    n = store.write(
        "announcements", df, part="day", value=d.isoformat(), schema=schemas.ANNOUNCEMENTS
    )
    return Outcome(n, url, sha256(body))


def announcement_days(start: date, end: date) -> list[date]:
    """Every calendar day (filings happen on weekends too), up to today."""
    end = min(end, today_ist())
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def announcements_stale(entry: Entry) -> bool:
    """A day fetched on (or the day after) itself may be incomplete: fetch again."""
    return date.fromisoformat(entry.key) >= entry.updated_at.astimezone(IST).date() - timedelta(
        days=1
    )
