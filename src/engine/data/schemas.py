"""pandera schemas for every stored table. Validation runs before every write; failures raise."""

from __future__ import annotations

import pandas as pd
import pandera.pandas as pa
from pandera.pandas import Check, Column

IST_TS = pd.DatetimeTZDtype("ns", "Asia/Kolkata")
DATE = "datetime64[ns]"

_nonneg = Check.ge(0)
_pos = Check.gt(0)


def _price(nullable: bool = False) -> Column:
    return Column(float, _nonneg, nullable=nullable)


def _expiry_after_date(df: pd.DataFrame) -> pd.Series:
    return df["expiry"] >= df["date"]


def _high_ge_low(df: pd.DataFrame) -> pd.Series:
    return df["high"].isna() | df["low"].isna() | (df["high"] >= df["low"])


_contract_cols = {
    "date": Column(DATE),
    "symbol": Column(str, Check.str_matches(r"^[A-Z0-9&\-_]+$")),
    "instrument": Column(str, Check.isin(["IDX", "STK"])),
    "expiry": Column(DATE),
    "open": _price(nullable=True),
    "high": _price(nullable=True),
    "low": _price(nullable=True),
    "close": _price(),
    "settle": _price(),
    "contracts": Column("int64", _nonneg),
    "notional_turnover": Column(float, _nonneg),
    "oi": Column("int64", _nonneg),
    "oi_change": Column("int64"),
    "lot_size": Column("Int64", _pos, nullable=True),
    "lot_size_derived": Column(bool),
    "underlying_close": Column(float, _pos, nullable=True),
    "underlying_close_nse": Column(float, _pos, nullable=True),
    "src_format": Column(str, Check.isin(["old", "udiff"])),
}

OPTIONS_EOD = pa.DataFrameSchema(
    {
        **_contract_cols,
        "strike": Column(float, _pos),
        "option_type": Column(str, Check.isin(["CE", "PE"])),
        "premium_turnover": Column(float, nullable=True),
    },
    checks=[
        Check(_expiry_after_date, error="expiry < date"),
        Check(_high_ge_low, error="high < low"),
    ],
    unique=["date", "symbol", "expiry", "strike", "option_type"],
    strict=True,
    coerce=True,
)

FUTURES_EOD = pa.DataFrameSchema(
    _contract_cols,
    checks=[
        Check(_expiry_after_date, error="expiry < date"),
        Check(_high_ge_low, error="high < low"),
    ],
    unique=["date", "symbol", "expiry"],
    strict=True,
    coerce=True,
)

EQUITY_EOD = pa.DataFrameSchema(
    {
        "date": Column(DATE),
        "symbol": Column(str),
        "series": Column(str),
        "open": _price(nullable=True),
        "high": _price(nullable=True),
        "low": _price(nullable=True),
        "close": Column(float, _pos),
        "prev_close": _price(nullable=True),
        "volume": Column("int64", _nonneg),
        "turnover": Column(float, _nonneg),
        "src_format": Column(str, Check.isin(["old", "udiff"])),
    },
    checks=[Check(_high_ge_low, error="high < low")],
    unique=["date", "symbol", "series"],
    strict=True,
    coerce=True,
)

INDEX_EOD = pa.DataFrameSchema(
    {
        "date": Column(DATE),
        "index_name": Column(str),
        "open": _price(nullable=True),
        "high": _price(nullable=True),
        "low": _price(nullable=True),
        "close": Column(float, _pos),
    },
    unique=["date", "index_name"],
    strict=True,
    coerce=True,
)

VIX = pa.DataFrameSchema(
    {
        "date": Column(DATE, unique=True),
        "open": _price(nullable=True),
        "high": _price(nullable=True),
        "low": _price(nullable=True),
        "close": Column(float, Check.in_range(5, 100)),
    },
    checks=[Check(_high_ge_low, error="high < low")],
    strict=True,
    coerce=True,
)

FO_BAN = pa.DataFrameSchema(
    {
        "date": Column(DATE),  # trade date the ban applies to
        "symbol": Column(str),
        "published_date": Column(DATE),  # when it was knowable: join on published_date <= t
    },
    checks=[Check(lambda df: df["published_date"] < df["date"], error="published >= date")],
    unique=["date", "symbol"],
    strict=True,
    coerce=True,
)

BOARD_MEETINGS = pa.DataFrameSchema(
    {
        "symbol": Column(str),
        "isin": Column(str, nullable=True),
        "company": Column(str, nullable=True),
        "meeting_date": Column(DATE),
        "purpose": Column(str),
        "description": Column(str, nullable=True),
        "is_results": Column(bool),
        "announced_at": Column(IST_TS),
        "announced_at_is_proxy": Column(bool),
        "first_seen_at": Column(IST_TS),
        "attachment": Column(str, nullable=True),
    },
    unique=["symbol", "meeting_date", "purpose", "announced_at"],
    strict=True,
    coerce=True,
)

ANNOUNCEMENTS = pa.DataFrameSchema(
    {
        "seq_id": Column(str, unique=True),
        "symbol": Column(str),
        "isin": Column(str, nullable=True),
        "company": Column(str, nullable=True),
        "category": Column(str),
        "text": Column(str, nullable=True),
        "announced_at": Column(IST_TS),
        "attachment": Column(str, nullable=True),
    },
    strict=True,
    coerce=True,
)

UNIVERSE = pa.DataFrameSchema(
    {
        "month": Column(DATE),
        "symbol": Column(str),
        "instrument": Column(str, Check.isin(["IDX", "STK"])),
        "rank": Column("int64", _pos),  # within instrument
        "premium_turnover": Column(float, _nonneg),
        "basis_month": Column(DATE),
    },
    checks=[
        Check(lambda df: df["basis_month"] < df["month"], error="universe uses same-month data")
    ],
    unique=["month", "symbol"],
    strict=True,
    coerce=True,
)

CHAIN_SNAPSHOTS = pa.DataFrameSchema(
    {
        "ts": Column(IST_TS),
        "symbol": Column(str),
        "expiry": Column(DATE),
        "strike": Column(float, _pos),
        "option_type": Column(str, Check.isin(["CE", "PE"])),
        "instrument_token": Column("int64"),
        "tradingsymbol": Column(str),
        "lot_size": Column("int64", _pos),
        "ltp": _price(nullable=True),
        "bid": _price(nullable=True),
        "ask": _price(nullable=True),
        "bid_qty": Column("Int64", nullable=True),
        "ask_qty": Column("Int64", nullable=True),
        "volume": Column("Int64", nullable=True),
        "oi": Column("Int64", nullable=True),
        "underlying_ltp": Column(float, _pos, nullable=True),
    },
    unique=["ts", "instrument_token"],
    strict=True,
    coerce=True,
)

MACRO = pa.DataFrameSchema(
    {
        "date": Column(DATE),
        "series": Column(str),
        "open": Column(float, nullable=True),
        "high": Column(float, nullable=True),
        "low": Column(float, nullable=True),
        "close": Column(float),
        "source": Column(str, Check.isin(["yfinance", "fred"])),
        "available_date": Column(DATE),  # join on available_date <= t
    },
    checks=[Check(lambda df: df["available_date"] > df["date"], error="available before close")],
    unique=["series", "date"],
    strict=True,
    coerce=True,
)

JOURNAL_TRADES = pa.DataFrameSchema(
    {
        "symbol": Column(str),
        "underlying": Column(str),
        "expiry_month": Column(str, Check.str_matches(r"^\d{4}-\d{2}$")),
        "strike": Column(float, _pos),
        "option_type": Column(str, Check.isin(["CE", "PE"])),
        "qty": Column(float),
        "buy_value": Column(float),
        "sell_value": Column(float),
        "realized_pnl": Column(float),
        "open_qty": Column(float, nullable=True),
        "open_value": Column(float),
        "unrealized_pnl": Column(float),
        "cost": Column(float),
        "pnl": Column(float),
        "source": Column(str),
    },
    strict=True,
    coerce=True,
)

CANDLES = pa.DataFrameSchema(
    {
        "ts": Column(IST_TS),
        "symbol": Column(str),  # FYERS symbol, e.g. NSE:SBIN-EQ, NSE:SBIN25MAR320PE
        "resolution": Column(str),
        "open": _price(nullable=True),
        "high": _price(nullable=True),
        "low": _price(nullable=True),
        "close": _price(),
        "volume": Column(float, _nonneg, nullable=True),
        "oi": Column(float, _nonneg, nullable=True),
        "iv": Column(float, nullable=True),
        "delta": Column(float, nullable=True),
        "gamma": Column(float, nullable=True),
        "theta": Column(float, nullable=True),
        "vega": Column(float, nullable=True),
    },
    checks=[Check(_high_ge_low, error="high < low")],
    unique=["ts", "symbol"],
    strict=True,
    coerce=True,
)

CHAIN_SNAPSHOTS_FYERS = pa.DataFrameSchema(
    {
        "ts": Column(IST_TS),
        "underlying": Column(str),
        "fy_symbol": Column(str),
        "strike": Column(float, _pos),
        "option_type": Column(str, Check.isin(["CE", "PE"])),
        "ltp": _price(nullable=True),
        "bid": _price(nullable=True),
        "ask": _price(nullable=True),
        "volume": Column(float, _nonneg, nullable=True),
        "oi": Column(float, _nonneg, nullable=True),
        "oi_change": Column(float, nullable=True),
        "iv": Column(float, nullable=True),
        "delta": Column(float, nullable=True),
        "gamma": Column(float, nullable=True),
        "theta": Column(float, nullable=True),
        "vega": Column(float, nullable=True),
        "underlying_ltp": Column(float, nullable=True),
        "india_vix": Column(float, nullable=True),
    },
    unique=["ts", "fy_symbol"],
    strict=True,
    coerce=True,
)

TICKS = pa.DataFrameSchema(
    {
        "recv_ts": Column(IST_TS),  # when we received it
        "exch_ts": Column(IST_TS, nullable=True),  # exchange timestamp if provided
        "source": Column(str, Check.isin(["kite", "fyers"])),
        "instrument": Column(str),  # kite: NFO:<tradingsymbol> / NSE:<sym>; fyers: NSE:...
        "ltp": _price(nullable=True),
        "last_qty": Column(float, nullable=True),
        "volume": Column(float, _nonneg, nullable=True),  # cumulative day volume
        "oi": Column(float, _nonneg, nullable=True),
        "bid": _price(nullable=True),
        "ask": _price(nullable=True),
        "bid_qty": Column(float, nullable=True),
        "ask_qty": Column(float, nullable=True),
        "tot_buy_qty": Column(float, nullable=True),
        "tot_sell_qty": Column(float, nullable=True),
        "depth": Column(str, nullable=True),  # JSON of 5-level depth (kite full mode)
    },
    strict=True,
    coerce=True,
)

BARS_1M = pa.DataFrameSchema(
    {
        "ts": Column(IST_TS),  # minute start
        "source": Column(str),
        "instrument": Column(str),
        "open": _price(),
        "high": _price(),
        "low": _price(),
        "close": _price(),
        "volume": Column(float, _nonneg, nullable=True),
        "oi": Column(float, _nonneg, nullable=True),
        "bid": _price(nullable=True),
        "ask": _price(nullable=True),
        "ticks": Column("int64", _pos),
    },
    checks=[Check(_high_ge_low, error="high < low")],
    unique=["ts", "source", "instrument"],
    strict=True,
    coerce=True,
)
