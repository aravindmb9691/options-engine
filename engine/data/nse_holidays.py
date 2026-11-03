"""NSE trading holidays (F&O segment, current year) for the live snapshot logger.

History doesn't need this: a weekday bhavcopy 404 marks a holiday in the manifest.
"""

from __future__ import annotations

import json
from datetime import date, datetime

from engine.data.http import NseClient
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)

URL = "https://www.nseindia.com/api/holiday-master?type=trading"


def parse(payload: dict[str, list[dict[str, str]]], segment: str = "FO") -> set[date]:
    return {
        datetime.strptime(h["tradingDate"], "%d-%b-%Y").date() for h in payload.get(segment, [])
    }


def load(store: Store, year: int, client: NseClient | None = None) -> set[date]:
    """Cached per year in state/; fetched once if missing. Empty set if NSE is unreachable."""
    cache = store.paths.state / f"holidays_{year}.json"
    if not cache.exists():
        if client is None:
            return set()
        try:
            body = client.get(URL, api=True)
        except Exception as e:
            log.warning("holidays_fetch_failed", error=str(e))
            return set()
        if body is None:
            return set()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(body)
    return {d for d in parse(json.loads(cache.read_bytes())) if d.year == year}
