from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pandas as pd
import pytest

from engine.data import kite_chain, schemas, universe
from engine.data.common import IST
from engine.data.store import Store


def put_month(store: Store, day: str, turnover: dict[str, float]) -> None:
    df = pd.DataFrame(
        {
            "symbol": list(turnover),
            "instrument": ["IDX" if s == "NIFTY" else "STK" for s in turnover],
            "premium_turnover": list(turnover.values()),
        }
    )
    store.write("options_eod", df, part="day", value=day)


def test_universe_is_point_in_time(store: Store) -> None:
    put_month(store, "2024-06-14", {"NIFTY": 9e9, "AAA": 300.0, "BBB": 200.0})
    put_month(store, "2024-07-12", {"NIFTY": 9e9, "AAA": 1.0, "BBB": 2.0, "CCC": 1e6})
    assert universe.build(store, date(2024, 7, 1), date(2024, 8, 1)) == 2
    jul = universe.latest(store, date(2024, 7, 20))
    schemas.UNIVERSE.validate(jul)
    stk = jul[jul["instrument"] == "STK"].set_index("symbol")["rank"]
    assert list(stk.index) == ["AAA", "BBB"]  # July ranked on June: CCC not visible yet
    aug = universe.latest(store, date(2024, 8, 5))
    assert aug[aug["instrument"] == "STK"]["symbol"].iloc[0] == "CCC"
    assert "NIFTY" in set(jul["symbol"])


def test_universe_skips_month_without_basis(store: Store) -> None:
    assert universe.build(store, date(2018, 1, 1), date(2018, 1, 1)) == 0


OPEN = datetime(2026, 11, 3, 10, 7, tzinfo=IST)  # a Tuesday


def test_noop_when_market_closed(store: Store) -> None:
    res = kite_chain.snapshot_once(store, now=datetime(2026, 11, 1, 10, 0, tzinfo=IST))  # Sunday
    assert res.status == "skipped" and res.reason == "market closed"
    hol = kite_chain.snapshot_once(store, now=OPEN, holidays={OPEN.date()})
    assert hol.reason == "market closed"


def test_noop_without_credentials(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("ENGINE_DATA_DIR", str(store.paths.root))
    res = kite_chain.snapshot_once(store, now=OPEN)
    assert res.status == "skipped"
    assert res.reason.startswith(kite_chain.NOT_AVAILABLE) and "Kite token" in res.reason
    assert not store.partitions("chain_snapshots")


class PermissionException(Exception):  # same name as kiteconnect's
    pass


class FakeKite:
    def __init__(self, refuse: bool = False) -> None:
        self.refuse = refuse
        self.quote_calls: list[list[str]] = []

    def ltp(self, keys: list[str]) -> dict[str, Any]:
        if self.refuse:
            raise PermissionException("Insufficient permission for that call.")
        px = {"NSE:NIFTY 50": 24310.0}
        return {k: {"last_price": px.get(k, 1000.0)} for k in keys}

    def instruments(self, exchange: str) -> list[dict[str, Any]]:
        rows = []
        tok = 1
        for name, strikes in (
            ("NIFTY", range(23000, 25600, 100)),
            ("RELIANCE", range(900, 1110, 10)),
        ):
            for exp in (date(2026, 11, 10), date(2026, 11, 17), date(2026, 11, 24)):
                for k in strikes:
                    for t in ("CE", "PE"):
                        rows.append(
                            {
                                "instrument_token": tok,
                                "tradingsymbol": f"{name}{exp:%y%m%d}{k}{t}",
                                "name": name,
                                "expiry": exp,
                                "strike": float(k),
                                "lot_size": 75,
                                "instrument_type": t,
                                "segment": "NFO-OPT",
                                "exchange": "NFO",
                            }
                        )
                        tok += 1
        rows.append(
            {
                "instrument_token": tok,
                "tradingsymbol": "NIFTY26NOVFUT",
                "name": "NIFTY",
                "expiry": date(2026, 11, 24),
                "strike": 0.0,
                "lot_size": 75,
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "exchange": "NFO",
            }
        )
        return rows

    def quote(self, keys: list[str]) -> dict[str, Any]:
        self.quote_calls.append(keys)
        return {
            k: {
                "last_price": 10.5,
                "volume": 100,
                "oi": 5000,
                "depth": {
                    "buy": [{"price": 10.4, "quantity": 75}],
                    "sell": [{"price": 10.6, "quantity": 150}],
                },
            }
            for k in keys
        }


def test_noop_when_kite_refuses_market_data(store: Store) -> None:
    res = kite_chain.snapshot_once(store, now=OPEN, kite=FakeKite(refuse=True))
    assert res.status == "skipped" and "PermissionException" in res.reason


def test_snapshot_with_fake_kite(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kite_chain, "underlyings", lambda s, d: ["NIFTY", "RELIANCE"])
    kite = FakeKite()
    res = kite_chain.snapshot_once(store, now=OPEN, kite=kite, sleep=lambda s: None)
    # 2 underlyings x 2 expiries x 21 strikes x 2 types
    assert res.status == "ok" and res.rows == 2 * 2 * 21 * 2
    df = store.read("chain_snapshots")
    schemas.CHAIN_SNAPSHOTS.validate(df)
    assert df["ts"].iloc[0] == pd.Timestamp("2026-11-03 10:00", tz=IST)  # aligned to the slot
    assert df["expiry"].nunique() == 2 and df["expiry"].max() == pd.Timestamp("2026-11-17")
    nifty = df[df["symbol"] == "NIFTY"]
    assert nifty["strike"].min() == 23300 and nifty["strike"].max() == 25300  # ATM 24300 +/- 10
    assert (df["bid"] < df["ask"]).all()
    assert store.partition_path("chain_snapshots", "day", "2026-11-03", "1000").exists()


def test_quote_batches_split_by_count_and_url_length() -> None:
    from urllib.parse import quote_plus

    from engine.data.kite_chain import _batched_quotes, quote_batches

    keys = [f"NFO:M&M26DEC{3000 + i}CE" for i in range(1200)]
    batches = quote_batches(keys, batch=500, max_url_chars=8000)
    assert [k for b in batches for k in b] == keys  # nothing lost or reordered
    assert all(len(b) <= 500 for b in batches)
    assert all(sum(len(quote_plus(k)) + 3 for k in b) <= 8000 for b in batches)
    assert len(quote_batches(keys, batch=100, max_url_chars=10**9)) == 12  # count cap alone

    class FakeKite:
        def __init__(self) -> None:
            self.calls: list[int] = []

        def quote(self, b: list[str]) -> dict[str, dict[str, int]]:
            self.calls.append(len(b))
            return {k: {"last_price": 1} for k in b}

    fk, slept = FakeKite(), []
    q = _batched_quotes(fk, keys, 500, 1.0, slept.append, 8000)
    assert len(q) == 1200 and sum(fk.calls) == 1200
    assert len(slept) == len(fk.calls) - 1
