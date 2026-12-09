from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pandas as pd
import pytest

from engine.data import fyers_chain, fyers_history, login, tokens
from engine.data.common import IST, Paths
from engine.data.fyers_api import FyersApi, FyersBlocked, RateLimiter
from engine.data.manifest import Manifest
from engine.data.store import Store

CFG = {
    "plan": "prime",
    "limits": {"prime": {"per_sec": 1000, "per_min": 100000, "per_day": 1000000}},
    "max_minute_violations": 2,
    "retry_codes": [-429],
    "max_retries": 2,
    "backoff_base_s": 0.0,
}


def epoch(y: int, m: int, d: int, hh: int = 9, mm: int = 15) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=IST).timestamp())


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: dict[str, Any] = {}

    def _r(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, data))
        r = self.responses.get(name)
        return r(data) if callable(r) else (r or {"s": "ok", "candles": []})

    def history(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._r("history", data)

    def fno_historical_data(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._r("fno_historical_data", data)

    def expiry_dates(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._r("expiry_dates", data)

    def history_underlying_symbols(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._r("history_underlying_symbols", data)

    def optionchain(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._r("optionchain", data)

    def place_order(self, data: dict[str, Any]) -> dict[str, Any]:  # must never be reachable
        raise AssertionError("order placed")


def api_with(model: FakeModel) -> FyersApi:
    return FyersApi(model, cfg=CFG, sleep=lambda s: None)


# --- client --------------------------------------------------------------------------------------
def test_rate_limiter_paces_per_second() -> None:
    t = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        t[0] += s

    rl = RateLimiter(2, 100, 1000, clock=lambda: t[0], sleep=sleep)
    for _ in range(3):
        rl.acquire()
    assert slept and slept[0] == pytest.approx(1.01)


def test_daily_budget_stops() -> None:
    rl = RateLimiter(100, 100, 2, clock=lambda: 0.0, sleep=lambda s: None)
    rl.acquire()
    rl.acquire()
    with pytest.raises(FyersBlocked):
        rl.acquire()


def test_only_read_only_methods() -> None:
    api = api_with(FakeModel())
    with pytest.raises(PermissionError):
        api.call("place_order", {"symbol": "NSE:SBIN-EQ"})


def test_rate_limit_hits_stop_before_fyers_blocks_us() -> None:
    m = FakeModel()
    m.responses["history"] = {"s": "error", "code": -429, "message": "limit"}
    with pytest.raises(FyersBlocked):
        api_with(m).call("history", {})


# --- symbols / parsing -----------------------------------------------------------------------
def test_symbol_mapping() -> None:
    assert fyers_history.fyers_symbol("SBIN") == "NSE:SBIN-EQ"
    assert fyers_history.fyers_symbol("NIFTY") == "NSE:NIFTY50-INDEX"
    assert fyers_history.fyers_symbol("NSE:SBIN25MAR320PE") == "NSE:SBIN25MAR320PE"


def test_parse_contract_monthly_and_weekly() -> None:
    assert fyers_history.parse_contract("NSE:SBIN25MAR320PE", "SBIN", date(2025, 3, 27)) == (
        320.0,
        "PE",
    )
    assert fyers_history.parse_contract("NSE:NIFTY2531323000CE", "NIFTY", date(2025, 3, 13)) == (
        23000.0,
        "CE",
    )
    assert fyers_history.parse_contract("NSE:NIFTY25O0925000CE", "NIFTY", date(2025, 10, 9)) == (
        25000.0,
        "CE",
    )
    assert fyers_history.parse_contract("NSE:TCS25MAR3500CE", "SBIN", date(2025, 3, 27)) is None


def test_chunks_respect_100_day_limit() -> None:
    cs = list(fyers_history.chunks(date(2025, 1, 1), date(2025, 12, 31), "5"))
    assert len(cs) == 4 and all((e - s).days < 100 for s, e in cs)
    assert len(list(fyers_history.chunks(date(2020, 1, 1), date(2025, 12, 31), "D"))) == 6


def test_parse_candles_positional_and_named() -> None:
    pos = {"s": "ok", "candles": [[epoch(2025, 3, 3), 10, 12, 9, 11, 100, 5000]]}
    df = fyers_history.parse_candles(pos, "NSE:X-EQ", "5")
    assert df.iloc[0]["oi"] == 5000 and str(df.iloc[0]["ts"].tz) == "Asia/Kolkata"
    named = {
        "s": "ok",
        "data": {
            "columns": [
                "timestamp",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "open_interest",
                "implied_volatility",
                "delta",
            ],
            "candles": [[epoch(2025, 3, 3), 1, 2, 1, 1.5, 10, 20, 0.31, 0.45]],
        },
    }
    df = fyers_history.parse_candles(named, "NSE:SBIN25MAR320PE", "1")
    assert df.iloc[0]["iv"] == 0.31 and df.iloc[0]["delta"] == 0.45 and df.iloc[0]["oi"] == 20


# --- on-demand cache -------------------------------------------------------------------------
def _daily(data: dict[str, Any]) -> dict[str, Any]:
    s = date.fromisoformat(data["range_from"])
    return {"s": "ok", "candles": [[epoch(s.year, s.month, s.day), 100, 101, 99, 100.5, 1000]]}


def test_get_candles_caches_and_serves_offline(store: Store, manifest: Manifest) -> None:
    m = FakeModel()
    m.responses["history"] = _daily
    api = api_with(m)
    args = (store, manifest, "SBIN", "D", date(2024, 1, 1), date(2025, 6, 30))
    df = fyers_history.get_candles(api, *args, today=date(2026, 11, 9))
    assert len(m.calls) == 2 and len(df) == 2
    again = fyers_history.get_candles(api, *args, today=date(2026, 11, 9))
    assert len(m.calls) == 2 and len(again) == 2  # served from cache
    off = fyers_history.get_candles(None, *args, offline=True, today=date(2026, 11, 9))
    assert len(off) == 2


def test_recent_chunk_is_refreshed_next_day(store: Store, manifest: Manifest) -> None:
    m = FakeModel()
    m.responses["history"] = _daily
    api = api_with(m)
    args = (store, manifest, "SBIN", "D", date(2026, 11, 1), date(2026, 11, 9))
    fyers_history.get_candles(api, *args, today=date(2026, 11, 9))
    n = len(m.calls)
    fyers_history.get_candles(api, *args, today=date(2026, 11, 9))
    assert len(m.calls) == n  # same day: cached
    import sqlite3

    manifest.db.execute("UPDATE fetches SET updated_at='2026-11-08T00:00:00+00:00'")
    manifest.db.commit()
    assert isinstance(manifest.db, sqlite3.Connection)
    fyers_history.get_candles(api, *args, today=date(2026, 11, 10))
    assert len(m.calls) == n + 1  # touches recent days -> refetched


def test_expired_contract_uses_fno_endpoint_with_greeks(store: Store, manifest: Manifest) -> None:
    m = FakeModel()
    m.responses["fno_historical_data"] = {
        "s": "ok",
        "data": {
            "columns": [
                "timestamp",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "open_interest",
                "implied_volatility",
                "delta",
                "gamma",
                "theta",
                "vega",
            ],
            "candles": [[epoch(2025, 3, 20), 5, 6, 4, 5.5, 10, 100, 0.3, 0.4, 0.01, -1.0, 0.2]],
        },
    }
    df = fyers_history.get_candles(
        api_with(m),
        store,
        manifest,
        "NSE:SBIN25MAR760CE",
        "5",
        date(2025, 2, 20),
        date(2025, 3, 27),
        expired=True,
        greeks=True,
        today=date(2026, 11, 9),
    )
    name, payload = m.calls[0]
    assert name == "fno_historical_data" and payload["include_greeks"] == 1
    assert df.iloc[0]["vega"] == 0.2


def test_select_strikes_tracks_moving_atm() -> None:
    contracts = [f"NSE:SBIN25MAR{k}{t}" for k in range(700, 860, 10) for t in ("CE", "PE")]
    closes = pd.Series([750.0, 790.0])
    chosen = fyers_history.select_strikes(contracts, "SBIN", date(2025, 3, 27), closes, 1)
    strikes = sorted(
        {fyers_history.parse_contract(s, "SBIN", date(2025, 3, 27))[0] for s in chosen}
    )  # type: ignore[index]
    assert strikes == [740.0, 750.0, 760.0, 780.0, 790.0, 800.0]


def test_prefetch_end_to_end(
    store: Store, manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fyers_history, "universe_for", lambda *a, **k: ["SBIN"])
    m = FakeModel()
    m.responses["expiry_dates"] = {"s": "ok", "data": {"expiry_dates": {"options": ["2025-03-27"]}}}
    m.responses["history_underlying_symbols"] = {
        "s": "ok",
        "data": {
            "contracts": {
                "options": [
                    f"NSE:SBIN25MAR{k}{t}" for k in range(700, 860, 10) for t in ("CE", "PE")
                ]
            }
        },
    }
    m.responses["history"] = lambda d: {
        "s": "ok",
        "candles": [[epoch(2025, 3, 3), 760, 762, 758, 761, 1]],
    }
    m.responses["fno_historical_data"] = lambda d: {
        "s": "ok",
        "candles": [[epoch(2025, 3, 20), 5, 6, 4, 5, 1, 9]],
    }
    stats = fyers_history.prefetch(
        api_with(m), store, manifest, date(2025, 3, 1), date(2025, 3, 31), today=date(2026, 11, 9)
    )
    assert stats["contracts"] == 32  # ATM 760 +/- 10 covers all 16 strikes (700..850), CE+PE
    n = len(m.calls)
    again = fyers_history.prefetch(
        api_with(m), store, manifest, date(2025, 3, 1), date(2025, 3, 31), today=date(2026, 11, 9)
    )
    assert again["skipped"] == 1 and len(m.calls) == n + 1  # only the expiry list is re-asked


# --- chain snapshots -------------------------------------------------------------------------
def test_parse_chain() -> None:
    resp = {
        "s": "ok",
        "data": {
            "indiavixData": {"ltp": 16.8},
            "optionsChain": [
                {"strike_price": -1, "ltp": 315.0, "symbol": "NSE:NATIONALUM-EQ"},
                {
                    "strike_price": 320,
                    "option_type": "CE",
                    "ltp": 6.1,
                    "bid": 6.0,
                    "ask": 6.2,
                    "oi": 1000,
                    "oich": 50,
                    "volume": 500,
                    "symbol": "NSE:NATIONALUM26NOV320CE",
                    "greeks": {
                        "iv": 41.2,
                        "delta": 0.45,
                        "gamma": 0.01,
                        "theta": -0.5,
                        "vega": 0.3,
                    },
                },
            ],
        },
    }
    df = fyers_chain.parse_chain(resp, "NATIONALUM", datetime(2026, 11, 9, 10, 0, tzinfo=IST))
    assert len(df) == 1 and df.iloc[0]["underlying_ltp"] == 315.0 and df.iloc[0]["iv"] == 41.2


# --- tokens + login ----------------------------------------------------------------------------
def test_token_expires_at_morning_reset(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FYERS_ACCESS_TOKEN", raising=False)
    tokens.save(paths, "fyers", "tok", now=datetime(2026, 11, 9, 8, 0, tzinfo=IST))
    assert tokens.load(paths, "fyers", now=datetime(2026, 11, 9, 15, 0, tzinfo=IST)) == "tok"
    assert tokens.load(paths, "fyers", now=datetime(2026, 11, 10, 6, 0, tzinfo=IST)) == "tok"
    assert tokens.load(paths, "fyers", now=datetime(2026, 11, 10, 7, 0, tzinfo=IST)) is None
    assert oct(tokens._path(paths, "fyers").stat().st_mode)[-3:] == "600"


def test_login_param_extraction() -> None:
    url = "http://127.0.0.1:8000/fyers/callback?s=ok&code=200&auth_code=ABC123&state=x"
    assert login.param_from(url, "auth_code") == "ABC123"
    assert login.param_from("XYZ", "request_token") == "XYZ"
    with pytest.raises(ValueError):
        login.param_from("http://x/?foo=1", "auth_code")


def test_prefetch_index_uses_1min_wide_strikes_and_fetches_underlying(
    store: Store, manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fyers_history, "universe_for", lambda *a, **k: ["NIFTY"])
    m = FakeModel()
    m.responses["expiry_dates"] = {
        "s": "ok",
        "data": {"expiry_dates": {"options": ["2025-03-13", "2025-03-27"]}},
    }
    m.responses["history_underlying_symbols"] = lambda d: {
        "s": "ok",
        "data": {
            "contracts": {
                "options": [
                    f"NSE:NIFTY25{'313' if d['expiry_date'] == '2025-03-13' else 'MAR'}{k}{t}"
                    for k in range(21000, 25050, 50)
                    for t in ("CE", "PE")
                ]
            }
        },
    }
    m.responses["history"] = lambda d: {
        "s": "ok",
        "candles": [[epoch(2025, 3, 3), 23000, 23010, 22990, 23000, 1]],
    }
    m.responses["fno_historical_data"] = lambda d: {
        "s": "ok",
        "candles": [[epoch(2025, 3, 10), 5, 6, 4, 5, 1, 9]],
    }
    stats = fyers_history.prefetch(
        api_with(m), store, manifest, date(2025, 3, 1), date(2025, 3, 31), today=date(2026, 11, 9)
    )
    fno = [d for n, d in m.calls if n == "fno_historical_data"]
    assert {d["resolution"] for d in fno} == {"1"}  # index options at 1-minute
    assert stats["contracts"] == 2 * 41 * 2  # 2 expiries (weekly incl.), ATM +/- 20, CE+PE
    hist = [d for n, d in m.calls if n == "history"]
    assert any(d["resolution"] == "1" and d["symbol"] == "NSE:NIFTY50-INDEX" for d in hist)
    assert stats["underlying_months"] == 1


def test_live_underlyings_capped_at_top_50(store: Store) -> None:
    from engine.data import kite_chain, schemas

    u = pd.DataFrame(
        {
            "month": pd.Timestamp("2026-11-01"),
            "symbol": [f"S{i}" for i in range(300)],
            "instrument": "STK",
            "rank": range(1, 301),
            "premium_turnover": 1.0,
            "basis_month": pd.Timestamp("2026-10-01"),
        }
    )
    store.write("universe", u, part="ym", value="2026-11", schema=schemas.UNIVERSE)
    names = kite_chain.underlyings(store, date(2026, 11, 9))
    assert len([n for n in names if n.startswith("S")]) == 50 and "NIFTY" in names


# --- rate-limit handling at the call sites (seen live 2026-12-09: code -360) ---------------------
def test_minus_360_counts_as_rate_limit() -> None:
    m = FakeModel()
    m.responses["history"] = {"s": "error", "code": -360, "message": "request limit"}
    cfg = {**CFG, "retry_codes": [-429, -360]}
    with pytest.raises(FyersBlocked):
        FyersApi(m, cfg=cfg, sleep=lambda s: None).call("history", {})
    assert len(m.calls) == 2  # stopped at max_minute_violations, not after max_retries


def _chain_resp(sym: str) -> dict[str, Any]:
    return {
        "s": "ok",
        "data": {
            "optionsChain": [
                {"strike_price": -1, "ltp": 100.0, "symbol": f"NSE:{sym}-EQ"},
                {"strike_price": 100, "option_type": "CE", "ltp": 1.0, "symbol": f"NSE:{sym}C"},
            ]
        },
    }


class BlockAfter:
    """Fake FyersApi: answers `ok` calls, then raises FyersBlocked; counts calls."""

    def __init__(self, ok: int) -> None:
        self.ok, self.calls = ok, 0

    def call(self, method: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls += 1
        if self.calls > self.ok:
            raise FyersBlocked("limit")
        return _chain_resp((data or {})["symbol"].split(":")[1].split("-")[0])


def test_chain_snapshot_stops_calling_and_keeps_rows_when_blocked(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fyers_chain, "underlyings", lambda s, d: ["AAA", "BBB", "CCC", "DDD"])
    monkeypatch.setattr(fyers_chain, "market_open", lambda now, hol: True)
    api = BlockAfter(ok=2)
    n = fyers_chain.snapshot_once(api, store, now=datetime(2026, 12, 9, 10, 0, tzinfo=IST))  # type: ignore[arg-type]
    assert n == 2  # rows from the two successful underlyings were saved
    assert api.calls == 3  # no calls after the block


def test_fyers_stream_lookup_stops_when_blocked(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from engine.data import kite_chain, streams

    monkeypatch.setattr(kite_chain, "underlyings", lambda s, d: ["AAA", "BBB", "CCC"])
    api = BlockAfter(ok=1)
    syms = streams.FyersStream(store).symbols(api, date(2026, 12, 9))  # type: ignore[arg-type]
    assert syms == ["NSE:AAA-EQ", "NSE:AAAC"] and api.calls == 2  # spot + option of AAA only


# --- parallel prefetch ------------------------------------------------------------------------
class SlowModel(FakeModel):
    """FakeModel whose expired-F&O calls take a moment and track how many run at once."""

    def __init__(self, delay: float = 0.02) -> None:
        super().__init__()
        import threading

        self.delay, self.in_flight, self.max_in_flight = delay, 0, 0
        self.threads: set[int] = set()
        self._lk = threading.Lock()

    def fno_historical_data(self, data: dict[str, Any]) -> dict[str, Any]:
        import threading
        import time

        with self._lk:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.threads.add(threading.get_ident())
        time.sleep(self.delay)
        with self._lk:
            self.in_flight -= 1
        return self._r("fno_historical_data", data)


def _epoch_of(iso: str) -> int:
    d = date.fromisoformat(iso)
    return epoch(d.year, d.month, d.day)


def _sbin_market(m: FakeModel, expiries: list[str]) -> None:
    m.responses["expiry_dates"] = {"s": "ok", "data": {"expiry_dates": {"options": expiries}}}
    m.responses["history_underlying_symbols"] = lambda d: {
        "s": "ok",
        "data": {
            "contracts": {
                "options": [
                    f"NSE:SBIN{d['expiry_date'][2:4]}"
                    f"{date.fromisoformat(d['expiry_date']).strftime('%b').upper()}{k}{t}"
                    for k in range(700, 860, 10)
                    for t in ("CE", "PE")
                ]
            }
        },
    }
    m.responses["history"] = lambda d: {  # one daily close inside whatever range is asked
        "s": "ok",
        "candles": [[_epoch_of(d["range_from"]), 760, 762, 758, 761, 1]],
    }
    m.responses["fno_historical_data"] = lambda d: {
        "s": "ok",
        "candles": [[epoch(2025, 3, 20), 5, 6, 4, 5, 1, 9]],
    }


def test_parallel_prefetch_respects_worker_count_and_shares_one_limiter(
    store: Store, manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fyers_history, "universe_for", lambda *a, **k: ["SBIN"])
    m = SlowModel()
    _sbin_market(m, ["2025-03-27"])
    limiter = RateLimiter(1000, 100000, 1000000)
    api = FyersApi(m, cfg=CFG, sleep=lambda s: None, limiter=limiter)
    stats = fyers_history.prefetch(
        api,
        store,
        manifest,
        date(2025, 3, 1),
        date(2025, 3, 31),
        today=date(2026, 11, 9),
        workers=3,
    )
    assert stats["contracts"] == 32 and stats["errors"] == 0
    assert 1 < m.max_in_flight <= 3  # really parallel, never above the worker count
    assert len(m.threads) > 1
    # every request from every worker went through the ONE shared limiter
    assert len(limiter.windows[2][2]) == api.calls == len(m.calls)


def test_parallel_prefetch_stops_all_workers_on_rate_limit(
    store: Store, manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fyers_history, "universe_for", lambda *a, **k: ["SBIN"])
    m = SlowModel()
    _sbin_market(m, ["2025-03-27"])
    m.responses["fno_historical_data"] = {"s": "error", "code": -360, "message": "request limit"}
    cfg = {**CFG, "retry_codes": [-429, -360]}
    api = FyersApi(m, cfg=cfg, sleep=lambda s: None)
    stats = fyers_history.prefetch(
        api,
        store,
        manifest,
        date(2025, 3, 1),
        date(2025, 3, 31),
        today=date(2026, 11, 9),
        workers=4,
    )
    fno = [c for c in m.calls if c[0] == "fno_historical_data"]
    # max_minute_violations=2 trips the breaker; at most the requests already in flight finish
    assert len(fno) <= cfg["max_minute_violations"] + 4 - 1
    assert api.blocked and stats["contracts"] == 0
    assert manifest.get("fyers_prefetch", "SBIN|2025-03-27") is None  # not marked done
    with pytest.raises(FyersBlocked):  # the shared flag fails every later call fast
        api.call("history", {})


def test_prefetch_newest_month_first_and_failed_expiry_is_retried(
    store: Store, manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    from engine.data.manifest import ERROR, OK

    monkeypatch.setattr(fyers_history, "universe_for", lambda *a, **k: ["SBIN"])
    m = FakeModel()
    _sbin_market(m, ["2025-02-27", "2025-03-27"])
    bad = {"NSE:SBIN25FEB760CE"}
    ok_fno = m.responses["fno_historical_data"]
    m.responses["fno_historical_data"] = lambda d: (
        {"s": "error", "code": -50, "message": "boom"} if d["symbol"] in bad else ok_fno(d)
    )
    stats = fyers_history.prefetch(
        api_with(m),
        store,
        manifest,
        date(2025, 2, 1),
        date(2025, 3, 31),
        today=date(2026, 11, 9),
        workers=2,
    )
    asked = [d["expiry_date"] for n, d in m.calls if n == "history_underlying_symbols"]
    assert asked == ["2025-03-27", "2025-02-27"]  # newest first
    assert stats["errors"] >= 1
    assert manifest.get("fyers_prefetch", "SBIN|2025-03-27").status == OK  # type: ignore[union-attr]
    assert manifest.get("fyers_prefetch", "SBIN|2025-02-27").status == ERROR  # type: ignore[union-attr]
    bad.clear()  # the failing contract recovers; a re-run fetches only what is missing
    n = len(m.calls)
    again = fyers_history.prefetch(
        api_with(m),
        store,
        manifest,
        date(2025, 2, 1),
        date(2025, 3, 31),
        today=date(2026, 11, 9),
        workers=2,
    )
    fno_again = [d["symbol"] for name, d in m.calls[n:] if name == "fno_historical_data"]
    assert again["errors"] == 0 and fno_again == ["NSE:SBIN25FEB760CE"]
    assert manifest.get("fyers_prefetch", "SBIN|2025-02-27").status == OK  # type: ignore[union-attr]


def test_prefetch_progress_logs_rate_and_eta_mid_expiry() -> None:
    from structlog.testing import capture_logs

    t = [0.0]
    api = api_with(FakeModel())
    prog = fyers_history._Progress(api, total=4, every_s=60.0, clock=lambda: t[0])
    with capture_logs() as logs:
        api.calls = 30
        t[0] = 30.0
        prog.tick({})  # < 60 s: nothing
        t[0] = 61.0
        prog.finished(0.0, False, {"fetched": 1})  # 1 of 4 expiries took 61 s
    (ev,) = (e for e in logs if e["event"] == "prefetch_progress")
    assert ev["requests_per_min"] == pytest.approx(29.5, abs=0.1)
    assert ev["expiries_done"] == 1 and ev["eta_hours"] == pytest.approx(3 * 61 / 3600, abs=0.01)
