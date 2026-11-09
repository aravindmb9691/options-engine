"""Live NSE smoke tests. Not run by default: uv run pytest -m network -q"""

from __future__ import annotations

from datetime import date

import pytest

from engine.data import nse_banlist, nse_bhavcopy, nse_cm, nse_events, nse_indices
from engine.data.http import NseClient
from engine.data.store import Store

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def client():
    with NseClient() as c:
        yield c


@pytest.mark.parametrize("d", [date(2018, 1, 2), date(2024, 7, 5), date(2024, 7, 8)])
def test_fo_bhavcopy_live(client: NseClient, store: Store, d: date) -> None:
    assert nse_indices.ingest_day(d, client, store).rows
    assert nse_cm.ingest_day(d, client, store).rows
    assert nse_bhavcopy.ingest_day(d, client, store).rows
    opt = store.read("options_eod")
    assert opt["underlying_close"].notna().mean() > 0.99
    assert opt.loc[opt["contracts"] > 0, "lot_size"].notna().all()


def test_old_and_udiff_overlap_lot_sizes_live(client: NseClient, store: Store) -> None:
    """Derived (old format) lots must equal UDiFF NewBrdLotQty on an overlap day."""
    from engine.data.common import read_csv_bytes

    d = date(2024, 3, 15)
    old_url = "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2024/MAR/fo15MAR2024bhav.csv.zip"
    new_url = (
        "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20240315_F_0000.csv.zip"
    )
    oo, _ = nse_bhavcopy.parse_old(read_csv_bytes(client.get(old_url) or b""))
    no, _ = nse_bhavcopy.parse_udiff(read_csv_bytes(client.get(new_url) or b""))
    key = ["symbol", "expiry"]
    m = oo.drop_duplicates(key).merge(no.drop_duplicates(key), on=key, suffixes=("_o", "_n"))
    m = m.dropna(subset=["lot_size_o"])
    assert (m["lot_size_o"] == m["lot_size_n"]).mean() > 0.99, d


def test_banlist_live(client: NseClient, store: Store) -> None:
    assert nse_banlist.ingest_day(date(2024, 7, 8), client, store).rows


def test_board_meetings_live(client: NseClient, store: Store) -> None:
    assert nse_events.ingest_meetings_month(date(2018, 1, 1), client, store).rows


def test_announcements_live(client: NseClient, store: Store) -> None:
    assert nse_events.ingest_announcements_day(date(2018, 1, 12), client, store).rows


def test_macro_live(store: Store) -> None:
    from engine.data import macro
    from engine.data.manifest import Manifest

    m = Manifest(store.paths.state / "manifest.sqlite")
    s = macro.ingest(store, m, date(2018, 1, 1), date(2018, 1, 31))
    assert (s.ok, s.error) == (6, 0)
    assert store.read("macro").groupby("series").size().min() >= 15
