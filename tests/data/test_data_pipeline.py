from __future__ import annotations

from datetime import date

import pytest

from engine.data import nse_bhavcopy, nse_cm, nse_indices
from engine.data.common import sessions
from engine.data.http import FetchError, RateLimiter
from engine.data.manifest import ERROR, MISSING, OK, Manifest, Outcome, RunStats, run_keys
from engine.data.store import Store
from tests.data.conftest import FakeNse, fixture_bytes

D24 = date(2024, 7, 5)
D18 = date(2018, 1, 2)
UDIFF_FO = "BhavCopy_NSE_FO_0_0_0_20240705_F_0000.csv.zip"
OLD_FO_18 = "fo02JAN2018bhav.csv.zip"


def serve_day(fake: FakeNse) -> None:
    fake.route(UDIFF_FO, (200, fixture_bytes(UDIFF_FO)))
    fake.route(OLD_FO_18, (200, fixture_bytes(OLD_FO_18)))
    fake.route("cm02JAN2018bhav.csv.zip", (200, fixture_bytes("cm02JAN2018bhav.csv.zip")))
    fake.route("ind_close_all_02012018.csv", (200, fixture_bytes("ind_close_all_02012018.csv")))


def test_bhavcopy_ingest_is_idempotent(fake_nse: FakeNse, store: Store, manifest: Manifest) -> None:
    serve_day(fake_nse)
    client = fake_nse.client()

    def run() -> RunStats:
        return run_keys(
            "bhavcopy",
            [D24],
            lambda d: nse_bhavcopy.ingest_day(d, client, store),
            manifest,
            today=date(2026, 1, 1),
        )

    s1 = run()
    path = store.partition_path("options_eod", "day", D24.isoformat())
    first = path.read_bytes()
    calls = len(fake_nse.calls)
    s2 = run()
    assert (s1.ok, s2.ok, s2.skipped) == (1, 0, 1)
    assert len(fake_nse.calls) == calls  # nothing fetched again
    assert path.read_bytes() == first
    assert store.partitions("options_eod") == [D24.isoformat()]
    assert manifest.get("bhavcopy", D24.isoformat()).status == OK


def test_force_reparses_from_raw_cache(fake_nse: FakeNse, store: Store, manifest: Manifest) -> None:
    serve_day(fake_nse)
    client = fake_nse.client()
    fetch = lambda d: nse_bhavcopy.ingest_day(d, client, store)  # noqa: E731
    run_keys("bhavcopy", [D24], fetch, manifest, today=date(2026, 1, 1))
    calls = len(fake_nse.calls)
    run_keys("bhavcopy", [D24], fetch, manifest, force=True, today=date(2026, 1, 1))
    assert len(fake_nse.calls) == calls  # re-parsed from data/raw, not re-downloaded
    assert len(store.read("options_eod")) == 110


def test_old_format_day_joins_underlying_when_cm_and_indices_exist(
    fake_nse: FakeNse, store: Store, manifest: Manifest
) -> None:
    serve_day(fake_nse)
    client = fake_nse.client()
    for fn in (nse_indices.ingest_day, nse_cm.ingest_day, nse_bhavcopy.ingest_day):
        run_keys(
            fn.__module__,
            [D18],
            lambda d, fn=fn: fn(d, client, store),
            manifest,
            today=date(2026, 1, 1),
        )
    opt = store.read("options_eod")
    assert opt["underlying_close"].notna().all()
    assert len(store.read("vix")) == 1


def test_build_options_fills_gaps_later(
    fake_nse: FakeNse, store: Store, manifest: Manifest
) -> None:
    serve_day(fake_nse)
    client = fake_nse.client()
    nse_bhavcopy.ingest_day(D18, client, store)  # CM / indices not there yet
    assert store.read("options_eod")["underlying_close"].isna().all()
    nse_indices.ingest_day(D18, client, store)
    nse_cm.ingest_day(D18, client, store)
    assert nse_bhavcopy.build_options(store, D18, D18) == 2
    assert store.read("options_eod")["underlying_close"].notna().all()
    assert nse_bhavcopy.build_options(store, D18, D18) == 0  # idempotent


def test_resumable_after_error(manifest: Manifest) -> None:
    days = list(sessions(date(2024, 7, 1), date(2024, 7, 5)))
    seen: list[date] = []

    def flaky(d: date) -> Outcome:
        seen.append(d)
        if d == days[2]:
            raise FetchError("boom")
        return Outcome(1)

    s1 = run_keys("x", days, flaky, manifest, today=date(2026, 1, 1))
    assert (s1.ok, s1.error) == (4, 1)
    assert manifest.get("x", days[2].isoformat()).status == ERROR
    seen.clear()
    s2 = run_keys("x", days, lambda d: Outcome(1), manifest, today=date(2026, 1, 1))
    assert (s2.ok, s2.skipped) == (1, 4)  # only the failed day is retried


def test_missing_is_skipped_unless_recent_or_retry(manifest: Manifest) -> None:
    old, recent = date(2024, 7, 1), date(2026, 1, 1)
    run_keys("x", [old, recent], lambda d: Outcome(None), manifest, today=recent)
    assert manifest.get("x", old.isoformat()).status == MISSING
    s = run_keys("x", [old, recent], lambda d: Outcome(1), manifest, today=recent)
    assert (s.ok, s.skipped) == (1, 1)  # recent 404 retried automatically (file may be late)
    s = run_keys("x", [old], lambda d: Outcome(1), manifest, retry_missing=True, today=recent)
    assert s.ok == 1


def test_retries_with_backoff_then_success(fake_nse: FakeNse) -> None:
    fake_nse.route("/f.csv", (429, b""), (503, b""), (200, b"ok"))
    assert fake_nse.client().get("https://x/f.csv") == b"ok"
    assert len(fake_nse.calls) == 3
    assert fake_nse.sleeps[0] >= 1.0 and fake_nse.sleeps[1] >= 2.0  # exponential


def test_404_is_none_and_exhausted_retries_raise(fake_nse: FakeNse) -> None:
    fake_nse.route("/gone.csv", (404, b""))
    fake_nse.route("/down.csv", (503, b""))
    client = fake_nse.client()
    assert client.get("https://x/gone.csv") is None
    with pytest.raises(FetchError):
        client.get("https://x/down.csv")
    assert fake_nse.calls.count("https://x/down.csv") == 4  # 1 + max_retries


def test_api_warms_up_cookies_and_retries_html(fake_nse: FakeNse) -> None:
    fake_nse.route("/api/x", (200, b"<html>blocked</html>"), (200, b"[]"))
    assert fake_nse.client().get("https://www.nseindia.com/api/x", api=True) == b"[]"
    assert fake_nse.calls[0] == "https://www.nseindia.com/"
    assert fake_nse.calls.count("https://www.nseindia.com/") == 2  # re-warmed after HTML page


def test_rate_limiter_spaces_requests() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    lim = RateLimiter(1.0, 0.0, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        lim.wait()
        now[0] += 0.25  # request takes 250 ms
    assert slept == [0.75, 0.75]


def test_rate_limiter_slows_down_when_throttled_and_recovers() -> None:
    lim = RateLimiter(
        1.0, 0.0, clock=lambda: 0.0, sleep=lambda s: None, max_interval=4.0, recover_after=2
    )
    lim.throttled()
    lim.throttled()
    lim.throttled()
    assert lim.interval == 4.0  # capped
    for _ in range(4):
        lim.succeeded()
    assert lim.interval == 1.0  # back to base after successes


def test_client_backs_off_interval_on_429(fake_nse: FakeNse) -> None:
    fake_nse.route("/f.csv", (429, b""), (200, b"ok"))
    client = fake_nse.client()
    client.limiter.max_interval = 8.0
    client.get("https://x/f.csv")
    assert client.limiter.interval > 0


def test_sessions_skip_weekends_but_keep_special_sessions() -> None:
    days = list(sessions(date(2020, 1, 31), date(2020, 2, 3)))
    assert days == [date(2020, 1, 31), date(2020, 2, 1), date(2020, 2, 3)]  # budget Saturday
