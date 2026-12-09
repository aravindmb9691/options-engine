"""Data pipeline CLI: uv run python -m engine.data <command> --from YYYY-MM-DD [--to ...]

Every command is idempotent and resumable (see manifest.py). Exit code 1 if any key errored;
re-running retries only the failed keys.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path

import pandas as pd
import typer

from engine.data import (
    journal,
    kite_chain,
    macro,
    nse_banlist,
    nse_bhavcopy,
    nse_cm,
    nse_events,
    nse_holidays,
    nse_indices,
    universe,
)
from engine.data.common import Paths, parse_date, sessions, today_ist
from engine.data.http import NseClient
from engine.data.manifest import Manifest, Outcome, RunStats, run_keys
from engine.data.store import Store

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def _main() -> None:
    """Load .env for every command (Docker passes env_file; on the Mac this reads ./.env)."""
    import signal

    from dotenv import load_dotenv

    load_dotenv()
    # `docker compose stop/restart` sends SIGTERM; turn it into SystemExit so `finally:` blocks
    # run (tick recorders flush their buffer and close the websocket instead of dropping it).
    signal.signal(signal.SIGTERM, _exit_on_sigterm)


def _exit_on_sigterm(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


snapshot_app = typer.Typer(no_args_is_help=True)
app.add_typer(snapshot_app, name="snapshot", help="Kite option-chain snapshots (15-min).")

FROM = typer.Option(..., "--from", help="Start date YYYY-MM-DD")
TO = typer.Option(None, "--to", help="End date YYYY-MM-DD (default: today IST)")
FORCE = typer.Option(False, "--force", help="Re-fetch keys already marked ok")
RETRY_MISSING = typer.Option(False, "--retry-missing", help="Re-try keys that were 404")
SERIES = typer.Option(None, "--series", help="Only these macro series (e.g. BRENT)")
FILES = typer.Argument(None, help="Zerodha P&L xlsx exports (default: data/journal/*.xlsx)")

DAILY: dict[str, Callable[[date, NseClient, Store], Outcome]] = {
    "indices": nse_indices.ingest_day,
    "cm": nse_cm.ingest_day,
    "bhavcopy": nse_bhavcopy.ingest_day,
    "banlist": nse_banlist.ingest_day,
}


def _ctx() -> tuple[Store, Manifest]:
    paths = Paths.default()
    return Store(paths), Manifest(paths.state / "manifest.sqlite")


def _range(start: str, end: str | None) -> tuple[date, date]:
    return parse_date(start), parse_date(end) if end else today_ist()


def _daily(source: str, start: date, end: date, force: bool, retry_missing: bool) -> RunStats:
    store, manifest = _ctx()
    with NseClient() as client:
        return run_keys(
            source,
            sessions(start, end),
            lambda d: DAILY[source](d, client, store),
            manifest,
            force=force,
            retry_missing=retry_missing,
        )


def _events(start: date, end: date, force: bool, retry_missing: bool) -> list[RunStats]:
    store, manifest = _ctx()
    with NseClient() as client:
        meetings = run_keys(
            "board_meetings",
            nse_events.meeting_months(start, end),
            lambda m: nse_events.ingest_meetings_month(m, client, store),
            manifest,
            force=force,
            retry_missing=retry_missing,
            stale=nse_events.meetings_stale,
        )
        ann = run_keys(
            "announcements",
            nse_events.announcement_days(start, end),
            lambda d: nse_events.ingest_announcements_day(d, client, store),
            manifest,
            force=force,
            retry_missing=retry_missing,
            stale=nse_events.announcements_stale,
        )
    return [meetings, ann]


def _exit(stats: list[RunStats]) -> None:
    if any(s.error for s in stats):
        raise typer.Exit(1)


def _daily_command(source: str, help_text: str) -> None:
    def cmd(
        start: str = FROM,
        end: str | None = TO,
        force: bool = FORCE,
        retry_missing: bool = RETRY_MISSING,
    ) -> None:
        _exit([_daily(source, *_range(start, end), force, retry_missing)])

    app.command(name=source, help=help_text)(cmd)


_daily_command("bhavcopy", "F&O bhavcopy -> options_eod + futures_eod.")
_daily_command("cm", "Cash-market bhavcopy -> equity_eod.")
_daily_command("indices", "Index closes -> index_eod + vix.")
_daily_command("banlist", "F&O ban list -> fo_ban.")


@app.command()
def events(
    start: str = FROM,
    end: str | None = TO,
    force: bool = FORCE,
    retry_missing: bool = RETRY_MISSING,
) -> None:
    """Board meetings (by meeting month) + results filings -> board_meetings, announcements."""
    _exit(_events(*_range(start, end), force, retry_missing))


@app.command("build-options")
def build_options(start: str = FROM, end: str | None = TO, force: bool = FORCE) -> None:
    """Fill underlying_close in options/futures partitions from equity_eod/index_eod."""
    store, _ = _ctx()
    nse_bhavcopy.build_options(store, *_range(start, end), force=force)


@app.command("universe")
def universe_cmd(start: str = FROM, end: str | None = TO) -> None:
    """Point-in-time monthly universe (month M ranked on M-1)."""
    store, _ = _ctx()
    universe.build(store, *_range(start, end))


@app.command()
def backfill(
    start: str = FROM,
    end: str | None = TO,
    retry_missing: bool = RETRY_MISSING,
    skip_events: bool = typer.Option(False, "--skip-events"),
) -> None:
    """Everything, in dependency order. Safe to interrupt and re-run."""
    s, e = _range(start, end)
    stats = [
        _daily(src, s, e, False, retry_missing) for src in ("indices", "cm", "bhavcopy", "banlist")
    ]
    if not skip_events:
        stats += _events(s, e, False, retry_missing)
    store, manifest = _ctx()
    stats.append(macro.ingest(store, manifest, s, e))
    nse_bhavcopy.build_options(store, s, e)
    universe.build(store, s, e)
    _exit(stats)


@app.command("macro")
def macro_cmd(
    start: str = FROM,
    end: str | None = TO,
    series: list[str] = SERIES,
) -> None:
    """Brent, USDINR, aluminium, copper, Nasdaq (yfinance) + US10Y (FRED) -> macro."""
    store, manifest = _ctx()
    _exit([macro.ingest(store, manifest, *_range(start, end), only=series or None)])


@app.command("journal")
def journal_cmd(files: list[Path] = FILES) -> None:
    """Import Zerodha Console F&O P&L exports into journal_trades and print a summary."""
    store, _ = _ctx()
    paths = files or sorted(Path("data/journal").glob("*.xlsx"))
    if not paths:
        typer.echo("no xlsx files in data/journal")
        raise typer.Exit(1)
    n = journal.save(store, list(paths))
    legs = pd.concat([journal.read_pnl_xlsx(f) for f in paths], ignore_index=True)
    typer.echo(f"saved {n} legs from {len(paths)} files")
    typer.echo(journal.summary(journal.to_positions(legs)))


@app.command()
def status() -> None:
    """Manifest summary per source and status."""
    _, manifest = _ctx()
    rows = manifest.summary()
    if not rows:
        typer.echo("manifest is empty")
    for source, st, n, lo, hi in rows:
        typer.echo(f"{source:16} {st:8} {n:6}  {lo} .. {hi}")


@snapshot_app.command("once")
def snapshot_once() -> None:
    """One snapshot now (no-op with a clear message if Kite/market unavailable)."""
    store, _ = _ctx()
    with NseClient() as client:
        hol = nse_holidays.load(store, today_ist().year, client)
    res = kite_chain.snapshot_once(store, holidays=hol)
    typer.echo(f"{res.status}: {res.reason or f'{res.rows} rows'}")


@snapshot_app.command("loop")
def snapshot_loop(
    every: int = typer.Option(None, "--every", help="Minutes (default config)"),
) -> None:
    """Snapshot every N minutes during market hours; exits cleanly if Kite is unavailable."""
    store, _ = _ctx()
    kite_chain.loop(store, every_minutes=every)


# --- broker login, FYERS data, tick recorders ---------------------------------------------------
login_app = typer.Typer(no_args_is_help=True)
fyers_app = typer.Typer(no_args_is_help=True)
ticks_app = typer.Typer(no_args_is_help=True)
app.add_typer(
    login_app, name="login", help="Daily Kite / FYERS login (tokens expire each morning)."
)
app.add_typer(
    fyers_app, name="fyers", help="FYERS on-demand candles, expired-F&O prefetch, chains."
)
app.add_typer(ticks_app, name="ticks", help="Live tick recorders (Kite, FYERS) and 1-minute bars.")


@login_app.command("kite")
def login_kite() -> None:
    """Print the Kite login URL, then paste the redirect URL (or request_token)."""
    from engine.data import login

    typer.echo(f"Open and log in:\n{login.kite_login_url()}\n")
    pasted = typer.prompt("Paste the full redirect URL (or request_token)")
    who = login.kite_exchange(pasted, Paths.default())
    typer.echo(f"Kite token saved ({who}); valid until tomorrow ~06:00 IST.")


@login_app.command("fyers")
def login_fyers() -> None:
    """Print the FYERS login URL, then paste the redirect URL (or auth_code)."""
    from engine.data import login

    typer.echo(f"Open and log in:\n{login.fyers_login_url()}\n")
    pasted = typer.prompt("Paste the full redirect URL (or auth_code)")
    login.fyers_exchange(pasted, Paths.default())
    typer.echo("FYERS token saved; valid until tomorrow ~06:30 IST.")


@login_app.command("status")
def login_status() -> None:
    """Which broker tokens are valid right now."""
    from engine.data import tokens

    for b in ("kite", "fyers"):
        typer.echo(f"{b:6} {'valid' if tokens.load(Paths.default(), b) else 'MISSING / expired'}")


def _fyers() -> tuple[Store, Manifest, object]:
    from engine.data.fyers_api import FyersApi

    store, manifest = _ctx()
    return store, manifest, FyersApi.from_env(store.paths)


@fyers_app.command("candles")
def fyers_candles(
    symbol: str = typer.Option(
        ..., "--symbol", help="SBIN, NIFTY, or a FYERS symbol like NSE:SBIN25MAR320PE"
    ),
    resolution: str = typer.Option("15", "--res", help="1,3,5,15,30,60,D ..."),
    start: str = FROM,
    end: str | None = TO,
    expired: bool = typer.Option(False, "--expired", help="Expired F&O contract"),
    greeks: bool = typer.Option(False, "--greeks", help="Include IV/greeks (expired F&O only)"),
    offline: bool = typer.Option(False, "--offline", help="Cache only, no requests"),
) -> None:
    """On-demand candles: downloads only missing chunks, then prints a summary."""
    from engine.data import fyers_history

    if offline:
        store, manifest = _ctx()
        api = None
    else:
        store, manifest, api = _fyers()
    s, e = _range(start, end)
    df = fyers_history.get_candles(
        api,
        store,
        manifest,
        symbol,
        resolution,
        s,
        e,  # type: ignore[arg-type]
        expired=True if expired else None,
        greeks=greeks,
        offline=offline,
    )
    typer.echo(
        f"{fyers_history.fyers_symbol(symbol)} res={resolution}: {len(df)} candles"
        + (f" {df['ts'].min()} .. {df['ts'].max()}" if len(df) else "")
    )


SYMBOLS_FILE = typer.Option(
    ..., "--file", help="Text/CSV file, one NSE symbol per line (e.g. Nifty 500/1000 list)"
)


@fyers_app.command("equities")
def fyers_equities(
    symbols_file: Path = SYMBOLS_FILE,
    resolution: str = typer.Option("D", "--res"),
    start: str = FROM,
    end: str | None = TO,
) -> None:
    """Bulk equity/index candles for a symbol list (for volatility calculations)."""
    from engine.data import fyers_history

    store, manifest, api = _fyers()
    s, e = _range(start, end)
    names = [ln.split(",")[0].strip().upper() for ln in symbols_file.read_text().splitlines()]
    names = [n for n in names if n and n != "SYMBOL"]
    for i, n in enumerate(names, 1):
        df = fyers_history.get_candles(api, store, manifest, n, resolution, s, e)  # type: ignore[arg-type]
        typer.echo(f"[{i}/{len(names)}] {n}: {len(df)} candles")


@fyers_app.command("prefetch")
def fyers_prefetch(start: str = FROM, end: str | None = TO) -> None:
    """Bulk-cache EXPIRED option candles for the universe (config fyers.prefetch). Resumable."""
    from engine.data import fyers_history

    store, manifest, api = _fyers()
    stats = fyers_history.prefetch(api, store, manifest, *_range(start, end))  # type: ignore[arg-type]
    typer.echo(stats)


@fyers_app.command("chain")
def fyers_chain_cmd(
    loop: bool = typer.Option(False, "--loop", help="Every N minutes in market hours"),
) -> None:
    """FYERS option-chain snapshot(s) with IV + greeks -> chain_snapshots_fyers."""
    from engine.data import fyers_chain

    store, _ = _ctx()
    with NseClient() as client:
        hol = nse_holidays.load(store, today_ist().year, client)
    if loop:
        fyers_chain.loop(store, hol)
    else:
        typer.echo(f"{fyers_chain.snapshot_once(None, store, holidays=hol)} rows")


def _trading_day_fn(store: Store) -> Callable[[date], bool]:
    from engine.data.common import is_candidate_session

    cache: dict[int, set[date]] = {}

    def fn(d: date) -> bool:
        if d.year not in cache:
            try:
                with NseClient() as client:
                    cache[d.year] = set(nse_holidays.load(store, d.year, client))
            except Exception:
                cache[d.year] = set()
        return is_candidate_session(d) and d not in cache[d.year]

    return fn


@ticks_app.command("record")
def ticks_record(
    source: str = typer.Argument(..., help="kite | fyers"),
    once: bool = typer.Option(False, "--once", help="Only today's session, then exit"),
) -> None:
    """Record live ticks every trading day (runs forever unless --once)."""
    from engine.data import streams

    store, _ = _ctx()
    stream = streams.KiteStream(store) if source == "kite" else streams.FyersStream(store)
    if once:
        streams.run_session(store, stream, today_ist())
    else:
        streams.daemon(store, stream, _trading_day_fn(store))


@ticks_app.command("bars")
def ticks_bars(source: str = typer.Argument(...), start: str = FROM, end: str | None = TO) -> None:
    """(Re)build 1-minute bars from recorded ticks."""
    from engine.data import ticks

    store, _ = _ctx()
    for d in sessions(*_range(start, end)):
        n = ticks.build_bars(store, source, d)
        if n:
            typer.echo(f"{d} {source}: {n} bars")


@ticks_app.command("prune")
def ticks_prune(
    source: str = typer.Argument(...), keep_days: int = typer.Option(None, "--keep-days")
) -> None:
    """Delete raw tick partitions older than the retention window (bars must exist)."""
    from engine.data import ticks

    store, _ = _ctx()
    typer.echo(f"removed {ticks.prune(store, source, today_ist(), keep_days)} day(s)")
