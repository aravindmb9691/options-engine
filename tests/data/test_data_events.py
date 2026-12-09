from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from engine.data import nse_banlist, nse_events, nse_holidays, schemas
from engine.data.common import IST, month_end, today_ist
from engine.data.manifest import Entry, Manifest, run_keys
from engine.data.store import Store
from tests.data.conftest import FakeNse, fixture_bytes

SEEN = datetime(2026, 11, 3, 9, 0, tzinfo=IST)


def meetings() -> pd.DataFrame:
    return nse_events.parse_board_meetings(
        json.loads(fixture_bytes("board_meetings_2018-01.json")), SEEN
    )


def test_board_meetings_parse_and_validate() -> None:
    df = meetings()
    schemas.BOARD_MEETINGS.validate(df, lazy=True)
    assert not df["announced_at_is_proxy"].any()
    simplex = df[df["symbol"] == "SIMPLEX"].sort_values("announced_at")
    assert len(simplex) == 2  # two intimations for the same meeting are both kept
    assert simplex["is_results"].all()


def test_events_as_of_uses_announcement_time_not_meeting_date() -> None:
    df = meetings()
    simplex = df[df["symbol"] == "SIMPLEX"].sort_values("announced_at")
    first, second = simplex["announced_at"].iloc[0], simplex["announced_at"].iloc[1]
    just_before = first - timedelta(minutes=1)
    assert "SIMPLEX" not in set(nse_events.events_as_of(df, just_before)["symbol"])
    between = nse_events.events_as_of(df, first + timedelta(minutes=1))
    assert (between["symbol"] == "SIMPLEX").sum() == 1
    assert (nse_events.events_as_of(df, second)["symbol"] == "SIMPLEX").sum() == 2
    # naive timestamps are taken as IST
    assert len(nse_events.events_as_of(df, just_before.tz_localize(None))) == len(
        nse_events.events_as_of(df, just_before)
    )


def test_meeting_after_t_but_announced_before_t_is_visible() -> None:
    df = meetings()
    bse = df[df["symbol"] == "BSE"].iloc[0]
    t = bse["announced_at"] + timedelta(hours=1)
    assert bse["meeting_date"] > t.tz_localize(None)
    assert "BSE" in set(nse_events.events_as_of(df, t)["symbol"])


def test_results_calendar_only_results() -> None:
    cal = nse_events.results_calendar(meetings(), datetime(2018, 2, 1, tzinfo=IST))
    assert "BSE" not in set(cal["symbol"])  # buyback, not results
    assert "SIMPLEX" in set(cal["symbol"])
    assert not cal.duplicated(["symbol", "meeting_date"]).any()


def test_merge_keeps_history_and_first_seen() -> None:
    old = meetings()
    later = SEEN + timedelta(days=5)
    new = nse_events.parse_board_meetings(
        json.loads(fixture_bytes("board_meetings_2018-01.json"))[2:], later
    )
    merged = nse_events.merge_meetings(old, new)
    assert len(merged) == len(old)  # rows dropped from the new payload are kept
    assert (merged["first_seen_at"] == SEEN).all()


def test_meetings_partition_merges_on_refetch(fake_nse: FakeNse, store: Store) -> None:
    payload = json.loads(fixture_bytes("board_meetings_2018-01.json"))
    fake_nse.route(
        "to_date=31-01-2018",
        (200, json.dumps(payload).encode()),
        (200, json.dumps(payload[:1]).encode()),
    )
    client = fake_nse.client()
    m = date(2018, 1, 1)
    n1 = nse_events.ingest_meetings_month(m, client, store).rows
    n2 = nse_events.ingest_meetings_month(m, client, store).rows
    assert n1 == n2 == len(meetings())


def test_meetings_stale_until_month_is_well_past() -> None:
    def entry(updated: datetime) -> Entry:
        return Entry("board_meetings", "2018-01-01", "ok", 1, "", "", "", updated)

    assert nse_events.meetings_stale(entry(datetime(2018, 1, 20, tzinfo=UTC)))
    assert not nse_events.meetings_stale(entry(datetime(2018, 6, 1, tzinfo=UTC)))


def test_meetings_refetched_by_run_keys_when_stale(
    fake_nse: FakeNse, store: Store, manifest: Manifest
) -> None:
    # Use the real current month: a hard-coded month stops being "current" (and stale) over time.
    current = today_ist().replace(day=1)
    fake_nse.route(f"to_date={month_end(current):%d-%m-%Y}", (200, b"[]"))
    client = fake_nse.client()
    months = [current]
    fetch = lambda m: nse_events.ingest_meetings_month(m, client, store)  # noqa: E731
    run_keys("bm", months, fetch, manifest, stale=nse_events.meetings_stale)
    s = run_keys("bm", months, fetch, manifest, stale=nse_events.meetings_stale)
    assert s.ok == 1  # the current month is always re-fetched


def test_announcements_keep_results_filings_only() -> None:
    df = nse_events.parse_announcements(json.loads(fixture_bytes("announcements_2018-01-12.json")))
    schemas.ANNOUNCEMENTS.validate(df, lazy=True)
    assert len(df) == 4
    assert set(df["category"]) <= {"Outcome of Board Meeting", "Financial Result Updates"}
    assert df["announced_at"].dt.tz is not None


def test_empty_payloads_validate() -> None:
    schemas.BOARD_MEETINGS.validate(nse_events.parse_board_meetings([], SEEN))
    schemas.ANNOUNCEMENTS.validate(nse_events.parse_announcements([]))


def test_banlist_parse_with_published_date() -> None:
    df = nse_banlist.parse(fixture_bytes("fo_secban_08072024.csv").decode(), date(2024, 7, 8))
    schemas.FO_BAN.validate(df)
    assert {"ABFRL", "BANDHANBNK", "GNFC"} <= set(df["symbol"])
    assert (df["published_date"] == pd.Timestamp("2024-07-05")).all()  # Monday's list: Friday


def test_banlist_empty_and_wrong_date() -> None:
    empty = nse_banlist.parse(fixture_bytes("fo_secban_empty.csv").decode(), date(2024, 7, 9))
    assert empty.empty
    schemas.FO_BAN.validate(empty)
    with pytest.raises(ValueError):
        nse_banlist.parse(fixture_bytes("fo_secban_02012018.csv").decode(), date(2018, 1, 3))


def test_holidays(store: Store, fake_nse: FakeNse) -> None:
    fake_nse.route("holiday-master?type=trading", (200, fixture_bytes("holidays.json")))
    hol = nse_holidays.load(store, 2026, fake_nse.client())
    assert date(2026, 1, 26) in hol
    assert nse_holidays.load(store, 2026) == hol  # served from cache


def test_announcement_without_seq_id_gets_stable_id() -> None:
    items = json.loads(fixture_bytes("announcements_2018-01-12.json"))
    items[0]["seq_id"] = None
    a = nse_events.parse_announcements(items)
    b = nse_events.parse_announcements(items)
    schemas.ANNOUNCEMENTS.validate(a)
    assert a["seq_id"].iloc[0].startswith("h") and a["seq_id"].tolist() == b["seq_id"].tolist()
