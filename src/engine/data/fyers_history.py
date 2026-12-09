"""On-demand, cached FYERS candles for any symbol: stocks, indices, live and EXPIRED F&O.

    df = get_candles(api, store, manifest, "NATIONALUM", "15", date(2025, 11, 1), date(2026, 11, 9))

Only missing chunks are downloaded (<=100 days per intraday request, <=366 per daily one); every
chunk is cached as Parquet under candles_<res>/sym=<symbol>/ and recorded in the manifest, so
asking again is free and offline. Chunks that touch the last few days are re-fetched (still
filling). Expired options/futures use FYERS' expired-F&O endpoint (optionally with OI + greeks).

`prefetch()` bulk-downloads expired option candles for the point-in-time universe while the
Prime plan is active: ATM +/- N strikes per expiry, plus 1-minute candles around results dates.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from engine.data import schemas
from engine.data import universe as universe_mod
from engine.data.common import IST, data_cfg, month_end, next_month, today_ist
from engine.data.fyers_api import FyersApi, FyersBlocked
from engine.data.manifest import ERROR, MISSING, OK, Manifest
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)

DERIV_RE = re.compile(r"(CE|PE|FUT)$")
COLUMN_ALIASES = {
    "timestamp": "ts",
    "time": "ts",
    "datetime": "ts",
    "epoch": "ts",
    "date": "ts",
    "open_interest": "oi",
    "openinterest": "oi",
    "oi": "oi",
    "implied_volatility": "iv",
    "iv": "iv",
    "o": "open",
    "h": "high",
    "l": "low",
    "c": "close",
    "v": "volume",
}
GREEKS = ["iv", "delta", "gamma", "theta", "vega"]
CANDLE_COLS = [
    "ts",
    "symbol",
    "resolution",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
    *GREEKS,
]


# --- symbols -----------------------------------------------------------------------------------
def fyers_symbol(sym: str) -> str:
    """Our name (SBIN, NIFTY) or a full FYERS symbol (NSE:SBIN25MAR320PE) -> FYERS symbol."""
    if ":" in sym:
        return sym
    m = data_cfg()["fyers"]["underlying_map"]
    return m.get(sym, f"NSE:{sym}-EQ")


def safe(sym: str) -> str:
    return sym.replace(":", "_").replace("/", "_")


def table(resolution: str) -> str:
    return f"candles_{resolution}"


def is_derivative(fy_sym: str) -> bool:
    return bool(DERIV_RE.search(fy_sym))


_WEEKLY_MONTH = {**{i: str(i) for i in range(1, 10)}, 10: "O", 11: "N", 12: "D"}


def parse_contract(fy_sym: str, name: str, expiry: date) -> tuple[float, str] | None:
    """Strike and CE/PE from a FYERS option symbol, given its underlying and expiry.

    Monthly: NSE:SBIN25MAR320PE. Weekly: NSE:NIFTY2531323000CE (YY + month code + DD)."""
    body = fy_sym.split(":", 1)[-1]
    if not body.startswith(name) or not body.endswith(("CE", "PE")):
        return None
    rest, opt = body[len(name) : -2], body[-2:]
    yy = f"{expiry:%y}"
    for prefix in (f"{yy}{expiry:%b}".upper(), f"{yy}{_WEEKLY_MONTH[expiry.month]}{expiry:%d}"):
        if rest.startswith(prefix):
            try:
                return float(rest[len(prefix) :]), opt
            except ValueError:
                return None
    return None


# --- chunking + parsing ------------------------------------------------------------------------
def chunks(start: date, end: date, resolution: str) -> Iterator[tuple[date, date]]:
    c = data_cfg()["fyers"]
    step = (
        c["chunk_days_daily"]
        if resolution.upper() in ("D", "1D", "W", "1W", "M", "1M")
        else c["chunk_days_intraday"]
    )
    s = start
    while s <= end:
        e = min(end, s + timedelta(days=step - 1))
        yield s, e
        s = e + timedelta(days=1)


def parse_candles(resp: dict[str, Any], symbol: str, resolution: str) -> pd.DataFrame:
    body = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    rows = body.get("candles") or []
    cols = body.get("columns") or resp.get("columns")
    if not rows:
        return pd.DataFrame(columns=CANDLE_COLS)
    if cols:
        names = [COLUMN_ALIASES.get(str(c).lower(), str(c).lower()) for c in cols]
    else:
        names = ["ts", "open", "high", "low", "close", "volume", "oi"][: len(rows[0])]
    df = pd.DataFrame(rows, columns=names)
    ts = pd.to_numeric(df["ts"], errors="coerce")
    df["ts"] = pd.to_datetime(ts, unit="s", utc=True).dt.tz_convert(IST)
    df["symbol"], df["resolution"] = symbol, resolution
    for c in CANDLE_COLS:
        if c not in df:
            df[c] = None
    df = df[CANDLE_COLS].dropna(subset=["ts", "close"])
    return df.drop_duplicates(["ts", "symbol"], keep="last").sort_values("ts")


# --- fetching ----------------------------------------------------------------------------------
def _request(
    api: FyersApi,
    fy_sym: str,
    resolution: str,
    s: date,
    e: date,
    expired: bool,
    oi: bool,
    greeks: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbol": fy_sym,
        "resolution": resolution,
        "date_format": "1",
        "range_from": s.isoformat(),
        "range_to": e.isoformat(),
    }
    if expired:
        payload |= {"include_oi": int(oi), "include_greeks": int(greeks)}
        return api.call("fno_historical_data", payload)
    payload |= {"cont_flag": "1", "oi_flag": "1" if oi else "0"}
    return api.call("history", payload)


def get_candles(
    api: FyersApi | None,
    store: Store,
    manifest: Manifest,
    symbol: str,
    resolution: str,
    start: date,
    end: date,
    *,
    expired: bool | None = None,
    oi: bool = True,
    greeks: bool = False,
    today: date | None = None,
    offline: bool = False,
    errors: list[str] | None = None,
) -> pd.DataFrame:
    """Cached candles for [start, end]. `api=None` or offline=True -> cache only (no requests).

    Failed chunks are recorded in the manifest (retried next run) and appended to `errors`."""
    fy = fyers_symbol(symbol)
    today = today or today_ist()
    end = min(end, today)
    recent = today - timedelta(days=data_cfg()["fyers"]["refresh_recent_days"])
    src = f"fyers_{resolution}"
    for s, e in chunks(start, end, resolution):
        key = f"{fy}|{s.isoformat()}"
        entry = manifest.get(src, key)
        fresh = entry is not None and entry.status in (OK, MISSING)
        if fresh and (expired or e < recent or entry.updated_at.date() >= today):  # type: ignore[union-attr]
            continue
        if offline or api is None:
            continue
        exp = expired
        if exp is None:
            exp = False
        try:
            resp = _request(api, fy, resolution, s, e, exp, oi, greeks)
            df = parse_candles(resp, fy, resolution)
            if df.empty and expired is None and is_derivative(fy):
                resp = _request(api, fy, resolution, s, e, True, oi, greeks)
                df = parse_candles(resp, fy, resolution)
        except FyersBlocked:
            raise
        except Exception as ex:
            manifest.set(src, key, ERROR, detail=f"{type(ex).__name__}: {ex}")
            log.error("fyers_fetch_error", symbol=fy, chunk=key, error=str(ex))
            if errors is not None:
                errors.append(key)
            continue
        if df.empty:
            manifest.set(src, key, MISSING)
            continue
        n = store.write(
            table(resolution),
            df,
            part="sym",
            value=safe(fy),
            schema=schemas.CANDLES,
            name=f"c{s:%Y%m%d}",
        )
        manifest.set(src, key, OK, rows=n)
    return read_candles(store, fy, resolution, start, end)


def read_candles(
    store: Store, symbol: str, resolution: str, start: date, end: date
) -> pd.DataFrame:
    fy = fyers_symbol(symbol)
    df = store.read(table(resolution), safe(fy), safe(fy))
    if df.empty:
        return pd.DataFrame(columns=CANDLE_COLS)
    d = df["ts"].dt.tz_convert(IST).dt.date
    df = df[(d >= start) & (d <= end)]
    return df.drop_duplicates(["ts"], keep="last").sort_values("ts").reset_index(drop=True)


# --- expired-contract discovery ----------------------------------------------------------------
def _as_date(v: Any) -> date:
    if isinstance(v, int | float) or (isinstance(v, str) and v.isdigit()):
        return datetime.fromtimestamp(int(v), IST).date()
    return date.fromisoformat(str(v)[:10])


def expiries(api: FyersApi, underlying: str, start: date, end: date) -> list[date]:
    out: set[date] = set()
    s = start
    while s <= end:
        e = min(end, s + timedelta(days=365))
        resp = api.call(
            "expiry_dates",
            {
                "symbol": fyers_symbol(underlying),
                "range_from": s.isoformat(),
                "range_to": e.isoformat(),
                "date_format": 1,
            },
        )
        opts = ((resp.get("data") or {}).get("expiry_dates") or {}).get("options") or []
        out |= {_as_date(x) for x in opts}
        s = e + timedelta(days=1)
    return sorted(d for d in out if start <= d <= end)


def expired_contracts(api: FyersApi, underlying: str, expiry: date) -> list[str]:
    resp = api.call(
        "history_underlying_symbols",
        {"symbol": fyers_symbol(underlying), "expiry_date": expiry.isoformat()},
    )
    c = (resp.get("data") or {}).get("contracts") or {}
    return [str(x) for x in (c.get("options") or [])]


def select_strikes(
    contracts: list[str], name: str, expiry: date, closes: pd.Series, n: int
) -> list[str]:
    """Contracts whose strike was within ATM +/- n on ANY day in `closes` (date-indexed)."""
    parsed = {s: parse_contract(s, name, expiry) for s in contracts}
    strikes = sorted({p[0] for p in parsed.values() if p})
    if not strikes or closes.empty:
        return []
    keep: set[float] = set()
    for px in closes.dropna():
        atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - px))
        keep |= set(strikes[max(0, atm - n) : atm + n + 1])
    return [s for s, p in parsed.items() if p and p[0] in keep]


def _name(underlying: str) -> str:
    """Option-symbol prefix: NSE:NIFTY50-INDEX -> NIFTY, NSE:SBIN-EQ -> SBIN."""
    if ":" not in underlying:
        return underlying
    body = underlying.split(":", 1)[1]
    return {"NIFTY50-INDEX": "NIFTY", "NIFTYBANK-INDEX": "BANKNIFTY"}.get(
        body, body.rsplit("-", 1)[0]
    )


def results_dates(store: Store, symbol: str) -> list[date]:
    bm = store.read("board_meetings", columns=["symbol", "meeting_date", "is_results"])
    if bm.empty:
        return []
    bm = bm[(bm["symbol"] == symbol) & bm["is_results"]]
    return sorted({pd.Timestamp(d).date() for d in bm["meeting_date"]})


def universe_for(store: Store, month: date, top_n: int, indices: list[str]) -> list[str]:
    u = universe_mod.latest(store, month)
    stocks = (
        u[u["instrument"] == "STK"].sort_values("rank")["symbol"].head(top_n).tolist()
        if len(u)
        else list(data_cfg()["snapshot"]["fallback_symbols"])
    )
    return list(dict.fromkeys([*indices, *stocks]))


@dataclass
class _Progress:
    """Logs requests/min, expiries done and an ETA every `every_s` seconds."""

    api: FyersApi
    total: int
    every_s: float = 60.0
    clock: Callable[[], float] = time.monotonic
    done: int = 0
    worked: int = 0  # expiries actually fetched (skipped ones finish instantly)
    t0: float = field(init=False)
    last_t: float = field(init=False)
    last_calls: int = field(init=False)
    work_s: float = 0.0

    def __post_init__(self) -> None:
        self.t0 = self.last_t = self.clock()
        self.last_calls = self.api.calls
        self.lock = threading.Lock()

    def finished(self, started: float, skipped: bool, stats: dict[str, int]) -> None:
        with self.lock:
            self.done += 1
            if not skipped:
                self.worked += 1
                self.work_s += self.clock() - started
        self.tick(stats)

    def tick(self, stats: dict[str, int]) -> None:
        """Log if `every_s` passed. Called after each contract too (one expiry can take minutes)."""
        if self.clock() - self.last_t >= self.every_s:
            self.log("prefetch_progress", stats)

    def log(self, event: str, stats: dict[str, int]) -> None:
        with self.lock:
            self._log(event, stats)

    def _log(self, event: str, stats: dict[str, int]) -> None:
        now = self.clock()
        span = max(now - self.last_t, 1e-9)
        per_exp = self.work_s / self.worked if self.worked else None
        eta = per_exp * (self.total - self.done) if per_exp is not None else None
        log.info(
            event,
            expiries_done=self.done,
            expiries_total=self.total,
            requests_per_min=round((self.api.calls - self.last_calls) * 60 / span, 1),
            requests=self.api.calls,
            elapsed_min=round((now - self.t0) / 60, 1),
            eta_hours=round(eta / 3600, 2) if eta is not None else None,
            **stats,
        )
        self.last_t, self.last_calls = now, self.api.calls


def _plan(
    api: FyersApi, store: Store, start: date, end: date, c: dict[str, Any]
) -> list[tuple[date, str, list[date]]]:
    """(month, underlying, expiries in that month), NEWEST month first."""
    months: list[date] = []
    m = start.replace(day=1)
    while m <= end:
        months.append(m)
        m = next_month(m)
    exp_cache: dict[str, list[date]] = {}
    plan = []
    for m in reversed(months):
        for und in universe_for(store, m, c["top_n_stocks"], c["indices"]):
            if und not in exp_cache:
                exp_cache[und] = expiries(api, und, start, end)
            month_exp = [d for d in exp_cache[und] if (d.year, d.month) == (m.year, m.month)]
            if und in c["indices"] and c["monthly_only_for_indices"] and month_exp:
                month_exp = [max(month_exp)]
            plan.append((m, und, sorted(month_exp, reverse=True)))
    return plan


def prefetch(
    api: FyersApi,
    store: Store,
    manifest: Manifest,
    start: date,
    end: date,
    *,
    today: date | None = None,
    workers: int | None = None,
) -> dict[str, int]:
    """Bulk-cache expired option candles for the universe, newest month first.

    Contracts of one expiry download in parallel (`fyers.prefetch.workers`), sharing the one
    rate limiter and stop-before-day-block state in `api`. Resumable via the manifest; an expiry
    is marked done only when none of its chunks failed. Stops cleanly on FyersBlocked."""
    c = data_cfg()["fyers"]["prefetch"]
    today = today or today_ist()
    end = min(end, today - timedelta(days=1))
    workers = workers or int(c.get("workers", 4))
    stats = {
        "contracts": 0,
        "fetched": 0,
        "skipped": 0,
        "event_chunks": 0,
        "underlying_months": 0,
        "errors": 0,
    }
    progress: _Progress | None = None
    try:
        plan = _plan(api, store, start, end, c)
        progress = _Progress(api, total=sum(len(e) for _, _, e in plan))
        log.info(
            "prefetch_plan",
            months=len({m for m, _, _ in plan}),
            expiries=progress.total,
            workers=workers,
        )
        for m, und, month_exp in plan:
            for exp in month_exp:
                t = progress.clock()
                skipped = _prefetch_expiry(api, store, manifest, und, exp, c, stats, today, workers)
                progress.finished(t, skipped, stats)
            if c.get("underlying_resolution"):
                errs: list[str] = []
                get_candles(
                    api,
                    store,
                    manifest,
                    und,
                    c["underlying_resolution"],
                    max(m, start),
                    min(month_end(m), end),
                    today=today,
                    errors=errs,
                )
                stats["errors"] += len(errs)
                stats["underlying_months"] += 1
    except FyersBlocked as e:
        log.warning("prefetch_paused", reason=str(e), **stats)
    if progress is not None:
        progress.log("prefetch_done", stats)
    else:
        log.info("prefetch_done", **stats)
    return stats


def _prefetch_expiry(
    api: FyersApi,
    store: Store,
    manifest: Manifest,
    und: str,
    exp: date,
    c: dict[str, Any],
    stats: dict[str, int],
    today: date,
    workers: int = 1,
    progress: _Progress | None = None,
) -> bool:
    """Fetch one expiry's contracts (in parallel). Returns True if it was already done."""
    key = f"{und}|{exp.isoformat()}"
    if (e := manifest.get("fyers_prefetch", key)) is not None and e.status == OK:
        stats["skipped"] += 1
        return True
    lo = exp - timedelta(days=c["window_days"])
    errors: list[str] = []
    closes = get_candles(api, store, manifest, und, "D", lo, exp, today=today, errors=errors)
    closes = (
        closes.set_index(closes["ts"].dt.date)["close"] if len(closes) else pd.Series(dtype=float)
    )
    contracts = expired_contracts(api, und, exp)
    ev = [
        d
        for d in results_dates(store, und)
        if lo - timedelta(days=c["event_days_after"]) <= d <= exp
    ]
    is_index = und in c["indices"]
    n = (
        c.get("index_strikes_each_side", c["strikes_each_side"])
        if is_index
        else c["strikes_each_side"]
    )
    res = c.get("index_resolution", c["resolution"]) if is_index else c["resolution"]
    chosen = select_strikes(contracts, _name(fyers_symbol(und)), exp, closes, n)
    if res == c["event_resolution"]:  # already 1-minute for the whole window: no event extras
        ev = []
    lock = threading.Lock()

    def one(sym: str) -> None:
        get_candles(
            api,
            store,
            manifest,
            sym,
            res,
            lo,
            exp,
            expired=True,
            oi=c["include_oi"],
            greeks=c["include_greeks"],
            today=today,
            errors=errors,
        )
        with lock:
            stats["fetched"] += 1
        for d in ev:
            get_candles(
                api,
                store,
                manifest,
                sym,
                c["event_resolution"],
                max(lo, d - timedelta(days=c["event_days_before"])),
                min(exp, d + timedelta(days=c["event_days_after"])),
                expired=True,
                oi=c["include_oi"],
                greeks=c["include_greeks"],
                today=today,
                errors=errors,
            )
            with lock:
                stats["event_chunks"] += 1
        if progress is not None:
            progress.tick(stats)

    if workers <= 1:
        for sym in chosen:
            one(sym)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="prefetch") as ex:
            futures = [ex.submit(one, sym) for sym in chosen]
            try:
                for f in as_completed(futures):
                    f.result()  # re-raises FyersBlocked from any worker
            except BaseException:
                for f in futures:
                    f.cancel()  # queued contracts never start; running ones fail fast
                raise
    stats["contracts"] += len(chosen)
    stats["errors"] += len(errors)
    if errors:  # retry next run (completed chunks are skipped via the manifest)
        manifest.set("fyers_prefetch", key, ERROR, rows=len(chosen), detail=f"{errors[:3]}")
    else:
        manifest.set("fyers_prefetch", key, OK, rows=len(chosen))
    log.info(
        "prefetch_expiry",
        underlying=und,
        expiry=exp.isoformat(),
        contracts=len(chosen),
        events=len(ev),
        errors=len(errors),
        calls=api.calls,
    )
    return False
