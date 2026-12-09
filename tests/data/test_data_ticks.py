from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from engine.data import streams, ticks
from engine.data.common import IST
from engine.data.store import Store

T0 = datetime(2026, 11, 9, 10, 0, 5, tzinfo=IST)


def kite_tick(ltp: float, vol: int, oi: int, when: datetime) -> dict[str, Any]:
    return {
        "instrument_token": 123,
        "last_price": ltp,
        "volume_traded": vol,
        "oi": oi,
        "last_traded_quantity": 75,
        "exchange_timestamp": when.replace(tzinfo=None),
        "total_buy_quantity": 1,
        "total_sell_quantity": 2,
        "depth": {
            "buy": [{"price": ltp - 0.05, "quantity": 75, "orders": 1}],
            "sell": [{"price": ltp + 0.05, "quantity": 150, "orders": 2}],
        },
    }


def test_normalize_kite_and_fyers() -> None:
    r = ticks.normalize_kite(kite_tick(10.0, 1000, 5000, T0), {123: "NFO:SBIN26NOV800CE"}, T0)
    assert r["instrument"] == "NFO:SBIN26NOV800CE" and r["bid"] == 9.95 and r["oi"] == 5000
    assert r["exch_ts"].tzinfo is not None
    f = ticks.normalize_fyers(
        {
            "symbol": "NSE:SBIN-EQ",
            "ltp": 800.5,
            "vol_traded_today": 10,
            "exch_feed_time": int(T0.timestamp()),
            "bid_price": 800.4,
        },
        T0,
    )
    assert f is not None and f["instrument"] == "NSE:SBIN-EQ" and f["oi"] is None
    assert ticks.normalize_fyers({"type": "cn", "code": 200}, T0) is None


def test_writer_flush_and_bars(store: Store) -> None:
    w = ticks.TickWriter(store, "kite")
    names = {123: "NFO:SBIN26NOV800CE"}
    for i, (px, vol) in enumerate([(10, 1000), (11, 1300), (9, 1500), (12, 2000)]):
        w.add(
            ticks.normalize_kite(
                kite_tick(px, vol, 5000 + i, T0 + timedelta(seconds=20 * i)),
                names,
                T0 + timedelta(seconds=20 * i),
            )
        )
    assert w.flush(T0 + timedelta(minutes=2)) == 4 and w.flush() == 0
    assert w.total == 4 and (store.paths.state / "ticks" / "kite.heartbeat.json").exists()
    assert ticks.build_bars(store, "kite", T0.date()) == 2
    bars = store.read("bars_1m", "2026-11-09", "2026-11-09").sort_values("ts")
    first, second = bars.iloc[0], bars.iloc[1]
    assert (first["open"], first["high"], first["low"], first["close"]) == (10, 11, 9, 9)
    assert second["close"] == 12 and second["volume"] == 500 and second["oi"] == 5003


def test_prune_keeps_days_without_bars(store: Store) -> None:
    w = ticks.TickWriter(store, "fyers")
    old = datetime(2026, 7, 1, 10, 0, tzinfo=IST)
    w.add(ticks.normalize_fyers({"symbol": "NSE:SBIN-EQ", "ltp": 1.0}, old))
    w.flush(old)
    assert ticks.prune(store, "fyers", date(2026, 11, 9), keep_days=90) == 0  # no bars yet
    ticks.build_bars(store, "fyers", old.date())
    assert ticks.prune(store, "fyers", date(2026, 11, 9), keep_days=90) == 1
    assert store.partitions("ticks_fyers") == []


class FakeStream:
    source = "kite"

    def __init__(self, fail_first: bool = True) -> None:
        self.fail_first, self.started, self.stopped = fail_first, 0, False
        self.writer: ticks.TickWriter | None = None

    def start(self, writer: ticks.TickWriter) -> int:
        self.started += 1
        if self.fail_first and self.started == 1:
            raise RuntimeError("token missing")
        self.writer = writer
        return 3

    def stop(self) -> None:
        self.stopped = True


def test_run_session_waits_for_login_then_records(store: Store) -> None:
    clock = [datetime(2026, 11, 9, 8, 58, tzinfo=IST)]
    s = FakeStream()

    def sleep(sec: float) -> None:
        clock[0] += timedelta(seconds=sec)
        if s.writer is not None and clock[0].hour == 10 and clock[0].minute == 0:
            s.writer.add(
                ticks.normalize_kite(kite_tick(5.0, 10, 1, clock[0]), {123: "X"}, clock[0])
            )

    n = streams.run_session(store, s, date(2026, 11, 9), now=lambda: clock[0], sleep=sleep)
    assert s.started == 2 and s.stopped and n == 1
    assert clock[0] >= datetime(2026, 11, 9, 15, 35, tzinfo=IST)
