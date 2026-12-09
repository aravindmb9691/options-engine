"""15-minute option-chain snapshot logger (Kite Connect) -> chain_snapshots.

Kite serves no history for expired options, so we log our own: nearest N expiries,
ATM +/- K strikes, for the point-in-time universe + NIFTY. Read-only: quote/ltp/instruments
only, never orders.

Until the Kite Connect plan and a daily access token exist this is a clean no-op (exit 0,
one clear log line): missing kiteconnect, missing KITE_API_KEY / today's token (login kite), market
closed, or Kite refusing market data (PermissionException / TokenException). The token is
never logged.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote_plus

import pandas as pd

from engine import config
from engine.data import schemas
from engine.data import universe as universe_mod
from engine.data.common import IST, data_cfg, special_sessions
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)

KITE_DATA_REFUSED = {"PermissionException", "TokenException"}
NOT_AVAILABLE = "Kite Connect market data not available"


class KiteUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class SnapshotResult:
    status: str  # ok | skipped
    reason: str = ""
    rows: int = 0


def make_kite() -> Any:
    try:
        from kiteconnect import KiteConnect
    except ImportError as e:
        raise KiteUnavailable("kiteconnect not installed (uv sync --extra broker)") from e
    from engine.data import tokens
    from engine.data.common import Paths

    key, token = os.environ.get("KITE_API_KEY"), tokens.load(Paths.default(), "kite")
    if not key or not token:
        raise KiteUnavailable(
            "KITE_API_KEY or today's Kite token missing (run: python -m engine.data login kite)"
        )
    kite = KiteConnect(api_key=key)
    kite.set_access_token(token)
    return kite


def market_open(now: datetime, holidays: set[date] | frozenset[date] = frozenset()) -> bool:
    hours = config.load("market")["trading_hours"]
    d = now.astimezone(IST)
    if d.date() in holidays or (d.weekday() >= 5 and d.date() not in special_sessions()):
        return False
    t = d.strftime("%H:%M")
    return bool(hours["open"] <= t <= hours["close"])


def slot(now: datetime, every_minutes: int) -> datetime:
    d = now.astimezone(IST).replace(second=0, microsecond=0)
    return d - timedelta(minutes=d.minute % every_minutes)


def underlyings(store: Store, today: date, top_n: int | None = None) -> list[str]:
    """Live-data underlyings: top `snapshot.top_n` (default 50) of the universe + always_include.
    The universe itself may rank many more names (for history); live feeds stay capped."""
    c = data_cfg()
    n = top_n if top_n is not None else c["snapshot"].get("top_n", 50)
    u = universe_mod.latest(store, today)
    if len(u):
        u = u.sort_values(["instrument", "rank"])
        u = u[(u["instrument"] == "IDX") | (u["rank"] <= n)]
    names = list(u["symbol"]) if len(u) else list(c["snapshot"]["fallback_symbols"])
    if not len(u):
        log.warning("snapshot_no_universe", using=names)
    extra = c["universe"]["always_include"] + c["snapshot"]["extra_underlyings"]
    return list(dict.fromkeys([*extra, *names]))


def spot_symbol(sym: str) -> str:
    return data_cfg()["snapshot"]["kite_spot_symbols"].get(sym, f"NSE:{sym}")


def select_contracts(
    instruments: pd.DataFrame,
    spots: dict[str, float],
    today: date,
    n_expiries: int,
    strikes_each_side: int,
) -> pd.DataFrame:
    """Nearest `n_expiries` expiries, ATM +/- `strikes_each_side` strikes, CE and PE."""
    opt = instruments[(instruments["segment"] == "NFO-OPT") & instruments["name"].isin(list(spots))]
    opt = opt[pd.to_datetime(opt["expiry"]).dt.date >= today]
    out = []
    for (name, _), g in opt.groupby(["name", "expiry"]):
        if (
            g["expiry"].iloc[0]
            not in sorted(opt.loc[opt["name"] == name, "expiry"].unique())[:n_expiries]
        ):
            continue
        strikes = sorted(g["strike"].unique())
        atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spots[name]))
        keep = strikes[max(0, atm - strikes_each_side) : atm + strikes_each_side + 1]
        out.append(g[g["strike"].isin(keep)])
    return pd.concat(out, ignore_index=True) if out else opt.iloc[0:0]


def quote_batches(keys: list[str], batch: int, max_url_chars: int) -> list[list[str]]:
    """Split keys by count AND URL length: kite.quote is a GET with one `i=` per key, and Kite
    rejects long URLs (HTTP 400) before the 500-instrument cap (~13.8k chars failed, Dec 2026)."""
    out: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for k in keys:
        n = len(quote_plus(k)) + 3  # "&i=" + encoded key
        if cur and (len(cur) >= batch or size + n > max_url_chars):
            out.append(cur)
            cur, size = [], 0
        cur.append(k)
        size += n
    if cur:
        out.append(cur)
    return out


def _batched_quotes(
    kite: Any,
    keys: list[str],
    batch: int,
    min_interval: float,
    sleep: Callable[[float], None],
    max_url_chars: int = 8000,
) -> dict[str, Any]:
    quotes: dict[str, Any] = {}
    for i, b in enumerate(quote_batches(keys, batch, max_url_chars)):
        if i:
            sleep(min_interval)
        quotes.update(kite.quote(b))
    return quotes


def _top(depth: dict[str, Any] | None, side: str) -> tuple[float | None, int | None]:
    levels = (depth or {}).get(side) or []
    if not levels or not levels[0].get("price"):
        return None, None
    return float(levels[0]["price"]), int(levels[0]["quantity"])


def to_frame(
    contracts: pd.DataFrame, quotes: dict[str, Any], spots: dict[str, float], ts: datetime
) -> pd.DataFrame:
    rows = []
    for c in contracts.itertuples():
        q = quotes.get(f"NFO:{c.tradingsymbol}")
        if q is None:
            continue
        bid, bid_qty = _top(q.get("depth"), "buy")
        ask, ask_qty = _top(q.get("depth"), "sell")
        rows.append(
            {
                "ts": ts,
                "symbol": c.name,
                "expiry": pd.Timestamp(c.expiry),
                "strike": float(c.strike),
                "option_type": c.instrument_type,
                "instrument_token": int(c.instrument_token),
                "tradingsymbol": c.tradingsymbol,
                "lot_size": int(c.lot_size),
                "ltp": q.get("last_price"),
                "bid": bid,
                "ask": ask,
                "bid_qty": bid_qty,
                "ask_qty": ask_qty,
                "volume": q.get("volume"),
                "oi": q.get("oi"),
                "underlying_ltp": spots.get(c.name),
            }
        )
    return pd.DataFrame(rows, columns=list(schemas.CHAIN_SNAPSHOTS.columns))


def load_instruments(kite: Any, store: Store, today: date) -> pd.DataFrame:
    cache = store.paths.state / "kite" / f"instruments_NFO_{today:%Y-%m-%d}.parquet"
    if cache.exists():
        return pd.read_parquet(cache)
    df = pd.DataFrame(kite.instruments("NFO"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(cache, index=False)
    return df


def snapshot_once(
    store: Store,
    *,
    now: datetime | None = None,
    kite: Any = None,
    holidays: set[date] | frozenset[date] = frozenset(),
    sleep: Callable[[float], None] = time.sleep,
) -> SnapshotResult:
    now = (now or datetime.now(IST)).astimezone(IST)
    if not market_open(now, holidays):
        return _skip("market closed")
    try:
        kite = kite or make_kite()
    except KiteUnavailable as e:
        return _skip(f"{NOT_AVAILABLE}: {e}")
    c = data_cfg()["snapshot"]
    ts = slot(now, c["every_minutes"])
    try:
        names = underlyings(store, now.date())
        ltp = kite.ltp([spot_symbol(s) for s in names])
        spots = {
            s: float(ltp[spot_symbol(s)]["last_price"]) for s in names if spot_symbol(s) in ltp
        }
        contracts = select_contracts(
            load_instruments(kite, store, now.date()),
            spots,
            now.date(),
            c["expiries"],
            c["strikes_each_side"],
        )
        keys = [f"NFO:{t}" for t in contracts["tradingsymbol"]]
        quotes = _batched_quotes(
            kite,
            keys,
            c["quote_batch"],
            c["quote_min_interval_s"],
            sleep,
            c.get("quote_max_url_chars", 8000),
        )
    except Exception as e:
        if type(e).__name__ in KITE_DATA_REFUSED:
            return _skip(f"{NOT_AVAILABLE} (personal plan or expired token): {type(e).__name__}")
        raise
    df = to_frame(contracts, quotes, spots, ts)
    n = store.write(
        "chain_snapshots",
        df,
        part="day",
        value=f"{ts:%Y-%m-%d}",
        schema=schemas.CHAIN_SNAPSHOTS,
        name=f"{ts:%H%M}",
    )
    log.info("snapshot_saved", ts=ts.isoformat(), underlyings=len(spots), rows=n)
    return SnapshotResult("ok", rows=n)


def _skip(reason: str) -> SnapshotResult:
    log.info("snapshot_skipped", reason=reason)
    return SnapshotResult("skipped", reason)


def loop(store: Store, *, every_minutes: int | None = None) -> None:
    """Snapshot at each aligned slot during market hours. Exits cleanly if Kite is unavailable."""
    every = every_minutes or data_cfg()["snapshot"]["every_minutes"]
    while True:
        res = snapshot_once(store)
        if res.status == "skipped" and res.reason.startswith(NOT_AVAILABLE):
            return
        now = datetime.now(IST)
        nxt = slot(now, every) + timedelta(minutes=every)
        time.sleep(max(1.0, (nxt - now).total_seconds()))
