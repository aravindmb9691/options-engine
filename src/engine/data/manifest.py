"""Fetch manifest (SQLite): makes every ingest idempotent and resumable.

One row per (source, key): status ok | missing | error. A run skips keys that are
`ok` (or `missing`, unless recent or --retry-missing) and retries `error` keys.
SQLite (not DuckDB) so the snapshot loop and a backfill can run concurrently.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from engine.data.common import data_cfg, today_ist
from engine.log import get_logger

log = get_logger(__name__)

OK, MISSING, ERROR = "ok", "missing", "error"


@dataclass(frozen=True)
class Entry:
    source: str
    key: str
    status: str
    rows: int
    url: str
    sha256: str
    detail: str
    updated_at: datetime


@dataclass(frozen=True)
class Outcome:
    """What a fetch function returns. rows=None means the file does not exist (404)."""

    rows: int | None
    url: str = ""
    sha256: str = ""


class Manifest:
    """Thread-safe: each thread gets its own SQLite connection (WAL allows concurrent use)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._local = threading.local()
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS fetches (
                source TEXT, key TEXT, status TEXT, rows INTEGER, url TEXT, sha256 TEXT,
                detail TEXT, updated_at TEXT, PRIMARY KEY (source, key))"""
        )

    @property
    def db(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "db", None)
        if conn is None:
            conn = self._local.db = sqlite3.connect(self.path, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def get(self, source: str, key: str) -> Entry | None:
        row = self.db.execute(
            "SELECT * FROM fetches WHERE source=? AND key=?", (source, key)
        ).fetchone()
        if row is None:
            return None
        return Entry(*row[:7], updated_at=datetime.fromisoformat(row[7]))

    def set(
        self,
        source: str,
        key: str,
        status: str,
        *,
        rows: int = 0,
        url: str = "",
        sha256: str = "",
        detail: str = "",
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO fetches VALUES (?,?,?,?,?,?,?,?)",
            (source, key, status, rows, url, sha256, detail[:500], datetime.now(UTC).isoformat()),
        )
        self.db.commit()

    def summary(self) -> list[tuple[str, str, int, str, str]]:
        """(source, status, count, min key, max key)."""
        return self.db.execute(
            "SELECT source, status, COUNT(*), MIN(key), MAX(key) FROM fetches "
            "GROUP BY source, status ORDER BY source, status"
        ).fetchall()

    def keys(self, source: str, status: str) -> list[str]:
        q = "SELECT key FROM fetches WHERE source=? AND status=? ORDER BY key"
        return [r[0] for r in self.db.execute(q, (source, status))]


@dataclass
class RunStats:
    ok: int = 0
    missing: int = 0
    skipped: int = 0
    error: int = 0
    errors: list[str] = field(default_factory=list)


def should_fetch(
    entry: Entry | None,
    key: date,
    *,
    force: bool,
    retry_missing: bool,
    today: date,
    stale: Callable[[Entry], bool] | None = None,
) -> bool:
    if entry is None or force or entry.status == ERROR:
        return True
    if entry.status == MISSING:
        recent = (today - key) <= timedelta(
            days=data_cfg()["calendar"]["recent_missing_retry_days"]
        )
        return retry_missing or recent
    return stale(entry) if stale else False


def run_keys(
    source: str,
    keys: Iterable[date],
    fetch: Callable[[date], Outcome],
    manifest: Manifest,
    *,
    force: bool = False,
    retry_missing: bool = False,
    stale: Callable[[Entry], bool] | None = None,
    today: date | None = None,
) -> RunStats:
    """Run `fetch` for every key that needs it. Errors are recorded and the run continues."""
    today = today or today_ist()
    stats = RunStats()
    for k in keys:
        key = k.isoformat()
        entry = manifest.get(source, key)
        if not should_fetch(
            entry, k, force=force, retry_missing=retry_missing, today=today, stale=stale
        ):
            stats.skipped += 1
            continue
        try:
            out = fetch(k)
        except Exception as e:  # recorded, run continues; re-run retries it
            manifest.set(source, key, ERROR, detail=f"{type(e).__name__}: {e}")
            log.error("fetch_error", source=source, key=key, error=f"{type(e).__name__}: {e}")
            stats.error += 1
            stats.errors.append(key)
            continue
        if out.rows is None:
            manifest.set(source, key, MISSING, url=out.url)
            stats.missing += 1
        else:
            manifest.set(source, key, OK, rows=out.rows, url=out.url, sha256=out.sha256)
            log.info("fetched", source=source, key=key, rows=out.rows)
            stats.ok += 1
    log.info(
        "run_done",
        source=source,
        ok=stats.ok,
        missing=stats.missing,
        skipped=stats.skipped,
        error=stats.error,
    )
    return stats
