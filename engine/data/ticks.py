"""Tick recording core: normalise broker ticks, buffer, flush to Parquet, build 1-minute bars.

Tables:
  ticks_<source>/day=YYYY-MM-DD/<HHMMSS>_<n>.parquet   raw ticks, one file per flush
  bars_1m/day=YYYY-MM-DD/<source>.parquet              1-minute OHLC/volume/OI from ticks
Raw ticks are pruned after `ticks.raw_retention_days`; bars are kept forever.
"""

from __future__ import annotations

import json
import shutil
import threading
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from engine.data import schemas
from engine.data.common import IST, data_cfg
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)
COLS = list(schemas.TICKS.columns)


def _ts(v: Any) -> pd.Timestamp | None:
    if v in (None, 0, ""):
        return None
    if isinstance(v, int | float):
        return pd.Timestamp(int(v), unit="s", tz="UTC").tz_convert(IST)
    t = pd.Timestamp(v)
    return t.tz_localize(IST) if t.tzinfo is None else t.tz_convert(IST)


def normalize_kite(tick: dict[str, Any], names: dict[int, str], recv: datetime) -> dict[str, Any]:
    depth = tick.get("depth") or {}
    buy, sell = (depth.get("buy") or [{}])[0], (depth.get("sell") or [{}])[0]
    return {
        "recv_ts": recv,
        "exch_ts": _ts(tick.get("exchange_timestamp") or tick.get("last_trade_time")),
        "source": "kite",
        "instrument": names.get(int(tick["instrument_token"]), str(tick["instrument_token"])),
        "ltp": tick.get("last_price"),
        "last_qty": tick.get("last_traded_quantity"),
        "volume": tick.get("volume_traded"),
        "oi": tick.get("oi"),
        "bid": buy.get("price") or None,
        "ask": sell.get("price") or None,
        "bid_qty": buy.get("quantity"),
        "ask_qty": sell.get("quantity"),
        "tot_buy_qty": tick.get("total_buy_quantity"),
        "tot_sell_qty": tick.get("total_sell_quantity"),
        "depth": json.dumps(depth, default=str) if depth else None,
    }


def normalize_fyers(msg: dict[str, Any], recv: datetime) -> dict[str, Any] | None:
    """FYERS SymbolUpdate/index feed -> row. Control messages (no symbol/ltp) -> None.
    Note: the FYERS SDK strips OI from symbol feeds, so oi is always null here (Kite has it)."""
    if not isinstance(msg, dict) or "symbol" not in msg or "ltp" not in msg:
        return None
    return {
        "recv_ts": recv,
        "exch_ts": _ts(msg.get("exch_feed_time") or msg.get("last_traded_time")),
        "source": "fyers",
        "instrument": msg["symbol"],
        "ltp": msg.get("ltp"),
        "last_qty": msg.get("last_traded_qty"),
        "volume": msg.get("vol_traded_today"),
        "oi": None,
        "bid": msg.get("bid_price") or None,
        "ask": msg.get("ask_price") or None,
        "bid_qty": msg.get("bid_size"),
        "ask_qty": msg.get("ask_size"),
        "tot_buy_qty": msg.get("tot_buy_qty"),
        "tot_sell_qty": msg.get("tot_sell_qty"),
        "depth": None,
    }


class TickWriter:
    """Thread-safe buffer (WebSocket callbacks run on another thread) -> periodic Parquet flush."""

    def __init__(self, store: Store, source: str) -> None:
        self.store, self.source = store, source
        self.buf: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.total = 0
        self.flushes = 0
        self.last_tick: datetime | None = None

    def add(self, row: dict[str, Any] | None) -> None:
        if row is None:
            return
        with self.lock:
            self.buf.append(row)
            self.last_tick = row["recv_ts"]

    def flush(self, now: datetime | None = None) -> int:
        with self.lock:
            rows, self.buf = self.buf, []
        if not rows:
            return 0
        now = (now or datetime.now(IST)).astimezone(IST)
        df = pd.DataFrame(rows, columns=COLS)
        self.flushes += 1
        n = self.store.write(
            f"ticks_{self.source}",
            df,
            part="day",
            value=f"{now:%Y-%m-%d}",
            schema=schemas.TICKS,
            name=f"{now:%H%M%S}_{self.flushes:05d}",
        )
        self.total += n
        self._heartbeat(now)
        return n

    def _heartbeat(self, now: datetime) -> None:
        p = self.store.paths.state / "ticks" / f"{self.source}.heartbeat.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {
                    "flushed_at": now.isoformat(),
                    "total": self.total,
                    "last_tick": self.last_tick.isoformat() if self.last_tick else None,
                }
            )
        )

    def stale(self, now: datetime, seconds: int) -> bool:
        return self.last_tick is None or (now - self.last_tick).total_seconds() > seconds


def build_bars(store: Store, source: str, day: date) -> int:
    """1-minute bars from one day's ticks (minute keyed on exchange time when present)."""
    ticks = store.read(f"ticks_{source}", day.isoformat(), day.isoformat())
    if ticks.empty:
        return 0
    t = ticks.dropna(subset=["ltp"]).copy()
    t["when"] = t["exch_ts"].fillna(t["recv_ts"])
    t = t.sort_values(["instrument", "when"])
    t["minute"] = t["when"].dt.floor("min")
    cum = t.groupby("instrument")["volume"].cummax()
    t["dvol"] = cum.groupby(t["instrument"]).diff().fillna(0).clip(lower=0)
    g = t.groupby(["instrument", "minute"])
    bars = (
        g.agg(
            open=("ltp", "first"),
            high=("ltp", "max"),
            low=("ltp", "min"),
            close=("ltp", "last"),
            volume=("dvol", "sum"),
            oi=("oi", "last"),
            bid=("bid", "last"),
            ask=("ask", "last"),
            ticks=("ltp", "size"),
        )
        .reset_index()
        .rename(columns={"minute": "ts"})
    )
    bars["source"] = source
    bars = bars[list(schemas.BARS_1M.columns)]
    return store.write(
        "bars_1m", bars, part="day", value=day.isoformat(), schema=schemas.BARS_1M, name=source
    )


def prune(store: Store, source: str, today: date, keep_days: int | None = None) -> int:
    keep = keep_days if keep_days is not None else data_cfg()["ticks"]["raw_retention_days"]
    cutoff = (today - timedelta(days=keep)).isoformat()
    removed = 0
    for day in store.partitions(f"ticks_{source}"):
        if day < cutoff:
            if not (store.paths.parquet / "bars_1m" / f"day={day}").exists():
                log.warning("prune_skip_no_bars", source=source, day=day)
                continue
            shutil.rmtree(store.table_dir(f"ticks_{source}") / f"day={day}")
            removed += 1
    log.info("ticks_pruned", source=source, removed=removed, cutoff=cutoff)
    return removed
