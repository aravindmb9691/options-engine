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
