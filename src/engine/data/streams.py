"""Live tick recorders: Kite WebSocket (KiteTicker) and FYERS data socket. Read-only.

Each recorder runs a daily session: wait for a trading day + today's login token, subscribe at
`ticks.session_start`, flush every `ticks.flush_seconds`, warn when no ticks arrive for
`stale_alert_seconds`, stop at `ticks.session_end`, then build 1-minute bars. `daemon()` repeats
forever (the Docker service runs this with restart: unless-stopped).

Subscriptions: underlyings (point-in-time universe + NIFTY + extras), nearest N expiries,
ATM +/- K strikes, capped at the broker's symbol limit.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from engine.data import kite_chain, ticks, tokens
from engine.data.common import IST, data_cfg
from engine.data.fyers_api import FyersApi, FyersBlocked
from engine.data.fyers_history import fyers_symbol
from engine.data.store import Store
from engine.log import get_logger

log = get_logger(__name__)


class Stream(Protocol):
    source: str

    def start(self, writer: ticks.TickWriter) -> int: ...  # returns subscribed count
    def stop(self) -> None: ...


def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def _at(d: date, hm: str) -> datetime:
    h, m = _hm(hm)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST)


# --- Kite ---------------------------------------------------------------------------------------
class KiteStream:
    source = "kite"

    def __init__(self, store: Store) -> None:
        self.store = store
        self.kws: Any = None
        self.stopping = False

    def instruments(self, kite: Any, today: date) -> dict[int, str]:
        c = data_cfg()["ticks"]["kite"]
        names = list(
            dict.fromkeys([*kite_chain.underlyings(self.store, today), *c["extra_underlyings"]])
        )
        ltp = kite.ltp([kite_chain.spot_symbol(s) for s in names])
        spots = {
            s: float(ltp[kite_chain.spot_symbol(s)]["last_price"])
            for s in names
            if kite_chain.spot_symbol(s) in ltp
        }
        out = {int(v["instrument_token"]): k for k, v in ltp.items()}
        contracts = kite_chain.select_contracts(
            kite_chain.load_instruments(kite, self.store, today),
            spots,
            today,
            c["expiries"],
            c["strikes_each_side"],
        )
        for r in contracts.itertuples():
            out[int(r.instrument_token)] = f"NFO:{r.tradingsymbol}"
        if len(out) > c["max_instruments"]:
            log.warning("kite_subscription_capped", wanted=len(out), cap=c["max_instruments"])
            out = dict(list(out.items())[: c["max_instruments"]])
        return out

    def start(self, writer: ticks.TickWriter) -> int:
        import os

        from kiteconnect import KiteTicker

        kite = kite_chain.make_kite()
        names = self.instruments(kite, datetime.now(IST).date())
        token_ids = list(names)
        mode = data_cfg()["ticks"]["kite"]["mode"]
        kws = KiteTicker(os.environ["KITE_API_KEY"], tokens.load(self.store.paths, "kite"))

        def on_ticks(ws: Any, batch: list[dict[str, Any]]) -> None:
            now = datetime.now(IST)
            for t in batch:
                writer.add(ticks.normalize_kite(t, names, now))

        def on_connect(ws: Any, _resp: Any) -> None:
            ws.subscribe(token_ids)
            ws.set_mode(getattr(ws, f"MODE_{mode.upper()}"), token_ids)
            log.info("kite_ws_subscribed", instruments=len(token_ids), mode=mode)

        def on_close(ws: Any, code: Any, reason: Any) -> None:
            if self.stopping:  # we asked for it; Kite often skips the close handshake (1006)
                log.info("kite_ws_closed_on_stop", code=code)
            else:
                log.warning("kite_ws_closed", code=code, reason=reason)

        def on_error(ws: Any, code: Any, reason: Any) -> None:
            if self.stopping:
                log.info("kite_ws_error_on_stop", code=code)
            else:
                log.error("kite_ws_error", code=code, reason=reason)

        kws.on_ticks, kws.on_connect = on_ticks, on_connect
        kws.on_close, kws.on_error = on_close, on_error
        kws.on_reconnect = lambda ws, n: log.warning("kite_ws_reconnecting", attempt=n)
        kws.connect(threaded=True)
        self.kws = kws
        return len(token_ids)

    def stop(self) -> None:
        self.stopping = True
        if self.kws is not None:
            self.kws.close()
            self.kws = None


# --- FYERS --------------------------------------------------------------------------------------
class FyersStream:
    source = "fyers"

    def __init__(self, store: Store) -> None:
        self.store = store
        self.ws: Any = None

    def symbols(self, api: FyersApi, today: date) -> list[str]:
        c = data_cfg()["ticks"]["fyers"]
        names = list(
            dict.fromkeys([*kite_chain.underlyings(self.store, today), *c["extra_underlyings"]])
        )
        out: list[str] = []
        for und in names:
            try:
                resp = api.call(
                    "optionchain",
                    {
                        "symbol": fyers_symbol(und),
                        "strikecount": c["strikes_each_side"],
                        "timestamp": "",
                    },
                )
            except FyersBlocked as e:  # stop calling FYERS; subscribe what we already found
                log.error("fyers_lookup_rate_limited_stop", underlying=und, error=str(e))
                break
            except Exception as e:
                log.warning("fyers_chain_lookup_failed", underlying=und, error=str(e))
                continue
            out += [
                r["symbol"]
                for r in (resp.get("data") or {}).get("optionsChain") or []
                if r.get("symbol")
            ]
        out = list(dict.fromkeys(out))
        if len(out) > c["max_symbols"]:
            log.warning("fyers_subscription_capped", wanted=len(out), cap=c["max_symbols"])
            out = out[: c["max_symbols"]]
        return out

    def start(self, writer: ticks.TickWriter) -> int:
        import os

        from fyers_apiv3.FyersWebsocket import data_ws

        api = FyersApi.from_env(self.store.paths)
        syms = self.symbols(api, datetime.now(IST).date())
        token = f"{os.environ['FYERS_APP_ID']}:{tokens.load(self.store.paths, 'fyers')}"

        def on_connect() -> None:
            ws.subscribe(symbols=syms, data_type="SymbolUpdate")
            log.info("fyers_ws_subscribed", symbols=len(syms))

        ws = data_ws.FyersDataSocket(
            access_token=token,
            litemode=False,
            reconnect=True,
            write_to_file=False,
            log_path="",
            on_connect=on_connect,
            on_message=lambda m: writer.add(ticks.normalize_fyers(m, datetime.now(IST))),
            on_error=lambda m: log.error("fyers_ws_error", message=str(m)[:300]),
            on_close=lambda m: log.warning("fyers_ws_closed", message=str(m)[:300]),
        )
        ws.connect()
        self.ws = ws
        return len(syms)

    def stop(self) -> None:
        if self.ws is not None:
            self.ws.close_connection()
            self.ws = None


# --- session runner -----------------------------------------------------------------------------
def run_session(
    store: Store,
    stream: Stream,
    day: date,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(IST),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Record one trading day. Returns ticks written."""
    c = data_cfg()["ticks"]
    start, end = _at(day, c["session_start"]), _at(day, c["session_end"])
    while now() < start:
        sleep(min(60.0, (start - now()).total_seconds()))
    writer = ticks.TickWriter(store, stream.source)
    subscribed = 0
    while now() < end and not subscribed:
        try:
            subscribed = stream.start(writer)
        except Exception as e:  # missing token / login not done yet -> retry every minute
            log.warning("recorder_waiting", source=stream.source, reason=f"{type(e).__name__}: {e}")
            sleep(60.0)
    log.info("recorder_started", source=stream.source, subscribed=subscribed)
    try:
        while now() < end:
            sleep(c["flush_seconds"])
            writer.flush(now())
            if writer.stale(now(), c["stale_alert_seconds"]) and now() > _at(day, "09:16"):
                log.warning(
                    "recorder_no_ticks", source=stream.source, last_tick=str(writer.last_tick)
                )
    finally:
        stream.stop()
        writer.flush(now())
    bars = ticks.build_bars(store, stream.source, day)
    log.info("recorder_day_done", source=stream.source, ticks=writer.total, bars=bars)
    return writer.total


def daemon(store: Store, stream: Stream, is_trading_day: Callable[[date], bool]) -> None:
    while True:
        today = datetime.now(IST).date()
        end = _at(today, data_cfg()["ticks"]["session_end"])
        if is_trading_day(today) and datetime.now(IST) < end:
            run_session(store, stream, today)
            ticks.prune(store, stream.source, today)
        tomorrow = datetime.combine(today + timedelta(days=1), datetime.min.time(), IST)
        time.sleep(max(60.0, (tomorrow - datetime.now(IST)).total_seconds()))
