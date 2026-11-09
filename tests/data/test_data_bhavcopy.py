from __future__ import annotations

import numpy as np
import pandas as pd
import pandera.pandas as pa
import pytest

from engine.data import nse_cm, nse_indices, schemas
from engine.data.common import data_cfg, read_csv_bytes
from engine.data.nse_bhavcopy import attach_underlying, parse_old, parse_udiff
from tests.data.conftest import fixture_bytes

KEY = ["date", "symbol", "expiry", "strike", "option_type"]


def old_2024() -> tuple[pd.DataFrame, pd.DataFrame]:
    return parse_old(read_csv_bytes(fixture_bytes("fo05JUL2024bhav.csv.zip")))


def udiff_2024() -> tuple[pd.DataFrame, pd.DataFrame]:
    return parse_udiff(
        read_csv_bytes(fixture_bytes("BhavCopy_NSE_FO_0_0_0_20240705_F_0000.csv.zip"))
    )


def old_2018() -> tuple[pd.DataFrame, pd.DataFrame]:
    return parse_old(read_csv_bytes(fixture_bytes("fo02JAN2018bhav.csv.zip")))


def test_parse_old_and_udiff_validate() -> None:
    for opt, fut in (old_2024(), udiff_2024(), old_2018()):
        schemas.OPTIONS_EOD.validate(opt, lazy=True)
        schemas.FUTURES_EOD.validate(fut, lazy=True)
        assert set(opt["option_type"]) <= {"CE", "PE"}
        assert len(opt) and len(fut)


def test_both_formats_normalize_identically() -> None:
    (oo, of), (no, nf) = old_2024(), udiff_2024()
    assert len(oo) == len(no) and len(of) == len(nf)
    m = oo.merge(no, on=KEY, suffixes=("_o", "_n"), validate="1:1")
    assert len(m) == len(oo)
    for c in ["instrument", "close", "settle", "contracts", "oi", "oi_change", "lot_size"]:
        assert (m[f"{c}_o"] == m[f"{c}_n"]).all(), c
    for c in ["open", "high", "low"]:
        pd.testing.assert_series_equal(m[f"{c}_o"], m[f"{c}_n"], check_names=False)
    # old VAL_INLAKH is truncated to Rs 1,000
    assert ((m["notional_turnover_n"] - m["notional_turnover_o"]).between(-1e-6, 1000)).all()
    assert m["lot_size_derived_o"].all() and not m["lot_size_derived_n"].any()


def test_lot_size_is_per_expiry() -> None:
    opt, _ = old_2024()
    lots = opt.groupby(["symbol", "expiry"])["lot_size"].first()
    # FINNIFTY lot changed for contracts listed after the revision
    assert lots[("FINNIFTY", pd.Timestamp("2024-07-09"))] == 40
    assert lots[("FINNIFTY", pd.Timestamp("2024-07-30"))] == 25


def test_derived_lots_2018() -> None:
    opt, fut = old_2018()
    lots = pd.concat([opt, fut]).groupby("symbol")["lot_size"].max()
    assert lots["NIFTY"] == 75 and lots["BANKNIFTY"] == 40 and lots["SBIN"] == 3000


def test_untraded_rows_have_no_ohl_and_unknown_instruments_dropped() -> None:
    opt, fut = old_2018()
    untraded = opt[opt["contracts"] == 0]
    assert len(untraded) and untraded[["open", "high", "low"]].isna().all().all()
    assert (untraded["close"] > 0).all()
    assert "INDIAVIX" not in set(fut["symbol"])  # FUTIVX rows are skipped


def test_premium_turnover() -> None:
    opt, _ = udiff_2024()
    traded = opt[opt["contracts"] > 0]
    qty = traded["contracts"] * traded["lot_size"]
    avg_premium = traded["premium_turnover"] / qty
    assert ((avg_premium >= traded["low"] - 0.01) & (avg_premium <= traded["high"] + 0.01)).all()


def test_attach_underlying_old_format_from_cm_and_indices() -> None:
    opt, _ = old_2018()
    cm = nse_cm.parse_old(read_csv_bytes(fixture_bytes("cm02JAN2018bhav.csv.zip")))
    idx = nse_indices.parse(read_csv_bytes(fixture_bytes("ind_close_all_02012018.csv")))
    cfg = data_cfg()
    out = attach_underlying(opt, cm, idx, cfg["index_names"], cfg["cm_bhavcopy"]["series"])
    u = out.groupby("symbol")["underlying_close"].first()
    assert u["NIFTY"] == pytest.approx(10442.2)
    eq = cm[cm["series"] == "EQ"].set_index("symbol")
    assert u["SBIN"] == pytest.approx(eq.loc["SBIN", "close"])
    assert u["NIFTYIT"] > 0
    schemas.OPTIONS_EOD.validate(out)


def test_attach_underlying_udiff_matches_nse_price() -> None:
    opt, _ = udiff_2024()
    cm = nse_cm.parse_udiff(
        read_csv_bytes(fixture_bytes("BhavCopy_NSE_CM_0_0_0_20240705_F_0000.csv.zip"))
    )
    idx = nse_indices.parse(read_csv_bytes(fixture_bytes("ind_close_all_05072024.csv")))
    cfg = data_cfg()
    out = attach_underlying(opt, cm, idx, cfg["index_names"], cfg["cm_bhavcopy"]["series"])
    # UndrlygPric is the CM settlement price, which can differ from the close by ~0.01%
    np.testing.assert_allclose(out["underlying_close"], out["underlying_close_nse"], rtol=1e-3)


def test_attach_underlying_falls_back_to_nse_price() -> None:
    opt, _ = udiff_2024()
    out = attach_underlying(opt, None, None, {}, ["EQ"])
    assert (out["underlying_close"] == out["underlying_close_nse"]).all()


def test_literal_na_series_is_not_missing() -> None:
    raw = read_csv_bytes(
        b"SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,\n"
        b"NHAI,NA,1172.9,1172.9,1170,1171.87,1172.4,1168.8,2498,2924172.77,02-JAN-2018,33,INE906B07EJ8,\n"
    )
    cm = nse_cm.parse_old(raw)
    assert cm["series"].tolist() == ["NA"]
    schemas.EQUITY_EOD.validate(cm)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.assign(strike=-d["strike"]),
        lambda d: d.assign(expiry=d["date"] - pd.Timedelta(days=1)),
        lambda d: d.assign(option_type="CA"),
        lambda d: pd.concat([d, d.iloc[:1]], ignore_index=True),
        lambda d: d.assign(extra=1),
    ],
    ids=[
        "negative_strike",
        "expiry_before_date",
        "bad_option_type",
        "duplicate_key",
        "extra_column",
    ],
)
def test_options_schema_rejects(mutate) -> None:
    opt, _ = udiff_2024()
    with pytest.raises((pa.errors.SchemaErrors, pa.errors.SchemaError)):
        schemas.OPTIONS_EOD.validate(mutate(opt), lazy=True)


def test_nse_dates_accept_two_digit_years() -> None:
    from engine.data.common import parse_nse_dates

    out = parse_nse_dates(pd.Series(["02-JAN-2018", "13-Jul-20", "25-Jan-2018"]))
    assert out.tolist() == [
        pd.Timestamp("2018-01-02"),
        pd.Timestamp("2020-07-13"),
        pd.Timestamp("2018-01-25"),
    ]
    with pytest.raises(ValueError):
        parse_nse_dates(pd.Series(["2018/01/02"]))
