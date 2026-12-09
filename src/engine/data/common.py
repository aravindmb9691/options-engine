"""Shared helpers for the data pipeline: config, paths, dates, URL templates."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from engine import config

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[3]  # src/engine/data/common.py -> repo


def data_cfg() -> dict[str, Any]:
    return config.load("data")


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def raw(self) -> Path:
        return self.root / data_cfg()["paths"]["raw"]

    @property
    def parquet(self) -> Path:
        return self.root / data_cfg()["paths"]["parquet"]

    @property
    def state(self) -> Path:
        return self.root / data_cfg()["paths"]["state"]

    @classmethod
    def default(cls) -> Paths:
        root = os.environ.get("ENGINE_DATA_DIR") or str(REPO_ROOT / data_cfg()["paths"]["root"])
        return cls(Path(root))


def parse_date(s: str | date) -> date:
    return s if isinstance(s, date) else date.fromisoformat(s)


def today_ist() -> date:
    return datetime.now(IST).date()


def special_sessions() -> set[date]:
    return {parse_date(str(d)) for d in data_cfg()["calendar"]["special_sessions"]}


def is_candidate_session(d: date) -> bool:
    """Weekdays plus configured weekend sessions. Holidays are discovered via 404s."""
    return d.weekday() < 5 or d in special_sessions()


def sessions(start: date, end: date) -> Iterator[date]:
    d = start
    while d <= end:
        if is_candidate_session(d):
            yield d
        d += timedelta(days=1)


def previous_session(d: date) -> date:
    """Previous candidate session (ignores holidays; good enough for publication lags)."""
    d -= timedelta(days=1)
    while not is_candidate_session(d):
        d -= timedelta(days=1)
    return d


def fmt_url(template: str, d: date) -> str:
    return template.format(
        yyyy=f"{d:%Y}", MON=f"{d:%b}".upper(), dd=f"{d:%d}", mm=f"{d:%m}", yyyymmdd=f"{d:%Y%m%d}"
    )


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def month_end(d: date) -> date:
    return next_month(d) - timedelta(days=1)


def read_csv_bytes(body: bytes) -> pd.DataFrame:
    """Read a CSV (optionally zipped) and drop the empty trailing column old NSE files have."""
    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            body = z.read(name)
    # Only blanks and "-" are missing: NSE uses the literal series code "NA" (bonds), which
    # pandas would otherwise turn into NaN.
    df = pd.read_csv(
        io.BytesIO(body), skipinitialspace=True, keep_default_na=False, na_values=["", "-"]
    )
    df.columns = df.columns.str.strip()
    return df.loc[:, ~df.columns.str.startswith("Unnamed")]


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def parse_nse_dates(s: pd.Series) -> pd.Series:
    """'02-JAN-2018' or, in some old files, '13-Jul-20'. Fails loudly on anything else."""
    s = s.astype(str).str.strip()
    long = pd.to_datetime(s, format="%d-%b-%Y", errors="coerce")
    short = pd.to_datetime(s, format="%d-%b-%y", errors="coerce")
    out = long.fillna(short)
    if out.isna().any():
        raise ValueError(f"unparseable NSE dates: {s[out.isna()].unique()[:5].tolist()}")
    return out
