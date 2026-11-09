from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from engine.data import journal, macro, schemas
from engine.data.manifest import ERROR, OK, Manifest
from engine.data.store import Store

FRED_CSV = "observation_date,DGS10\n2018-01-02,2.46\n2018-01-03,.\n2018-01-04,2.46\n"


def fake_yf(spec: dict[str, Any], start: date, end: date) -> pd.DataFrame:
    idx = pd.to_datetime(["2018-01-02", "2018-01-03"])
    base = {"BZ=F": 66.0}.get(spec["ticker"], 100.0)
    return pd.DataFrame(
        {"open": base, "high": base + 1, "low": base - 1, "close": [base, base + 0.5]}, index=idx
    )


def fake_fred(spec: dict[str, Any], start: date, end: date) -> pd.DataFrame:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=FRED_CSV))
    return macro.fetch_fred(spec, start, end, transport=transport)


FAKES = {"yfinance": fake_yf, "fred": fake_fred}


def test_macro_ingest_all_series(store: Store, manifest: Manifest) -> None:
    s = macro.ingest(store, manifest, date(2018, 1, 1), date(2018, 1, 5), fetchers=FAKES)
    assert (s.ok, s.error) == (6, 0)
    df = store.read("macro")
    schemas.MACRO.validate(df)
    assert set(df["series"]) == {"BRENT", "USDINR", "ALUMINIUM", "COPPER", "NASDAQ", "US10Y"}
    us10y = df[df["series"] == "US10Y"]
    assert len(us10y) == 2  # FRED "." (missing) dropped
    assert (us10y["available_date"] - us10y["date"] == pd.Timedelta(days=2)).all()
    assert manifest.get("macro", "BRENT").status == OK


def test_macro_rerun_merges_and_new_values_win(store: Store, manifest: Manifest) -> None:
    macro.ingest(
        store, manifest, date(2018, 1, 1), date(2018, 1, 5), fetchers=FAKES, only=["BRENT"]
    )

    def revised(spec: dict[str, Any], start: date, end: date) -> pd.DataFrame:
        idx = pd.to_datetime(["2018-01-03", "2018-01-04"])
        return pd.DataFrame(
            {"open": 1.0, "high": 2.0, "low": 0.5, "close": [70.0, 71.0]}, index=idx
        )

    macro.ingest(
        store,
        manifest,
        date(2018, 1, 3),
        date(2018, 1, 5),
        fetchers={"yfinance": revised},
        only=["BRENT"],
    )
    df = store.read("macro").set_index("date")["close"]
    assert df.to_dict() == {
        pd.Timestamp("2018-01-02"): 66.0,
        pd.Timestamp("2018-01-03"): 70.0,
        pd.Timestamp("2018-01-04"): 71.0,
    }


def test_macro_as_of_has_no_look_ahead(store: Store, manifest: Manifest) -> None:
    macro.ingest(
        store, manifest, date(2018, 1, 1), date(2018, 1, 5), fetchers=FAKES, only=["BRENT"]
    )
    df = store.read("macro")
    # Brent's 2018-01-02 US close is only usable from India on 2018-01-03
    assert macro.as_of(df, date(2018, 1, 2)).empty
    assert macro.as_of(df, date(2018, 1, 3))["close"].tolist() == [66.0]
    assert macro.as_of(df, date(2018, 1, 4))["close"].tolist() == [66.5]


def test_macro_one_failing_series_does_not_stop_others(store: Store, manifest: Manifest) -> None:
    def broken(spec: dict[str, Any], start: date, end: date) -> pd.DataFrame:
        raise httpx.ConnectError("down")

    s = macro.ingest(
        store,
        manifest,
        date(2018, 1, 1),
        date(2018, 1, 5),
        fetchers={"yfinance": fake_yf, "fred": broken},
    )
    assert (s.ok, s.error, s.errors) == (5, 1, ["US10Y"])
    assert manifest.get("macro", "US10Y").status == ERROR


def console_xlsx(path: Path) -> Path:
    """Minimal Zerodha Console F&O P&L export: preamble rows, then the trade table."""
    rows = [
        ["NIFTY24JUL24300CE", "", 50, 5000.0, 7000.0, 2000.0, 0, 0.0, 0.0],
        ["NIFTY24JUL24300PE", "", 50, 4000.0, 1000.0, -3000.0, 0, 0.0, 0.0],
        ["NATIONALUM24NOV250CE", "", 3750, 30000.0, 0.0, 0.0, 3750, 30000.0, -12000.0],
        ["Total", None, None, None, None, None, None, None, None],
    ]
    cols = [
        "Symbol",
        "ISIN",
        "Quantity",
        "Buy Value",
        "Sell Value",
        "Realized P&L",
        "Open Quantity",
        "Open Value",
        "Unrealized P&L",
    ]
    with pd.ExcelWriter(path) as w:
        pd.DataFrame([["Client ID", "XX0000"], ["P&L Statement", ""]]).to_excel(
            w, sheet_name="F&O", header=False, index=False
        )
        pd.DataFrame(rows, columns=cols).to_excel(w, sheet_name="F&O", startrow=4, index=False)
    return path


def test_journal_save_trades_table(store: Store, tmp_path: Path) -> None:
    f = console_xlsx(tmp_path / "pnl FY25.xlsx")
    assert journal.save(store, [f]) == 3
    trades = store.read("journal_trades")
    schemas.JOURNAL_TRADES.validate(trades)
    assert set(trades["expiry_month"]) == {"2024-07", "2024-11"}
    assert trades["pnl"].sum() == pytest.approx(-13000.0)
    assert store.partitions("journal_trades") == ["pnl_FY25"]
    journal.save(store, [f])  # re-import replaces the partition
    assert len(store.read("journal_trades")) == 3
    pos = journal.to_positions(journal.read_pnl_xlsx(f))
    assert set(pos["kind"]) == {"strangle", "long_call"}
