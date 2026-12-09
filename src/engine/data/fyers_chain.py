"""FYERS option-chain snapshots WITH IV + greeks -> chain_snapshots_fyers (one file per slot).

Complements the Kite snapshot logger: FYERS returns bid/ask, OI, volume and FYERS-computed
IV/delta/gamma/theta/vega for ATM +/- strikecount strikes. Validate those greeks against our own
py_vollib IV before relying on them (the docs' sample shows identical greeks on every strike).
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from engine.data import schemas
from engine.data.common import IST, data_cfg
from engine.data.fyers_api import FyersApi, FyersBlocked, FyersUnavailable
from engine.data.fyers_history import fyers_symbol
from engine.data.kite_chain import market_open, slot, underlyings
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)


def parse_chain(resp: dict[str, Any], underlying: str, ts: datetime) -> pd.DataFrame:
    data = resp.get("data") or {}
    rows = data.get("optionsChain") or []
    spot = next((r.get("ltp") for r in rows if r.get("strike_price") == -1), None)
    out = []
    for r in rows:
        if r.get("option_type") not in ("CE", "PE"):
            continue
        g = r.get("greeks") or {}
        out.append(
            {
                "ts": ts,
                "underlying": underlying,
                "fy_symbol": r.get("symbol"),
                "strike": float(r["strike_price"]),
                "option_type": r["option_type"],
                "ltp": r.get("ltp"),
                "bid": r.get("bid") or None,
                "ask": r.get("ask") or None,
                "volume": r.get("volume"),
                "oi": r.get("oi"),
                "oi_change": r.get("oich"),
                "iv": g.get("iv"),
                "delta": g.get("delta"),
                "gamma": g.get("gamma"),
                "theta": g.get("theta"),
                "vega": g.get("vega"),
                "underlying_ltp": spot,
                "india_vix": (data.get("indiavixData") or {}).get("ltp"),
            }
        )
    return pd.DataFrame(out, columns=list(schemas.CHAIN_SNAPSHOTS_FYERS.columns))


def snapshot_once(
    api: FyersApi | None,
    store: Store,
    *,
    now: datetime | None = None,
    holidays: set[date] | frozenset[date] = frozenset(),
) -> int:
    now = (now or datetime.now(IST)).astimezone(IST)
    if not market_open(now, holidays):
        log.info("fyers_chain_skipped", reason="market closed")
        return 0
    try:
        api = api or FyersApi.from_env(store.paths)
    except FyersUnavailable as e:
        log.info("fyers_chain_skipped", reason=str(e))
        return 0
    c = data_cfg()["fyers"]["chain"]
    ts = slot(now, c["every_minutes"])
    frames = []
    for und in list(dict.fromkeys([*underlyings(store, now.date()), *c["extra_underlyings"]])):
        try:
            resp = api.call(
                "optionchain",
                {
                    "symbol": fyers_symbol(und),
                    "strikecount": c["strikecount"],
                    "timestamp": "",
                    "greeks": "1",
                },
            )
        except FyersUnavailable:
            raise
        except FyersBlocked as e:  # stop calling FYERS this slot; keep what we already have
            log.error("fyers_chain_rate_limited_stop", underlying=und, error=str(e))
            break
        except Exception as e:  # one bad symbol must not lose the slot
            log.warning("fyers_chain_symbol_failed", underlying=und, error=str(e))
            continue
        frames.append(parse_chain(resp, und, ts))
    if not frames:
        return 0
    df = pd.concat(frames, ignore_index=True)
    n = store.write(
        "chain_snapshots_fyers",
        df,
        part="day",
        value=f"{ts:%Y-%m-%d}",
        schema=schemas.CHAIN_SNAPSHOTS_FYERS,
        name=f"{ts:%H%M}",
    )
    log.info("fyers_chain_saved", ts=ts.isoformat(), rows=n, calls=api.calls)
    return n


def loop(store: Store, holidays: set[date] | frozenset[date] = frozenset()) -> None:
    every = data_cfg()["fyers"]["chain"]["every_minutes"]
    while True:
        try:
            snapshot_once(None, store, holidays=holidays)
        except FyersUnavailable as e:
            log.warning("fyers_chain_waiting_for_login", reason=str(e))
        now = datetime.now(IST)
        nxt = slot(now, every) + timedelta(minutes=every)
        time.sleep(max(5.0, (nxt - now).total_seconds()))
