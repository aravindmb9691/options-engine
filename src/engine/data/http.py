"""Polite HTTP client for NSE: rate limit, retries with backoff, cookie warm-up, raw-file cache."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from engine.data.common import data_cfg
from engine.log import get_logger

log = get_logger(__name__)


class FetchError(RuntimeError):
    """Retries exhausted or a non-retryable error status."""


class RateLimiter:
    """At most one request per `interval` seconds (+ random jitter).

    Adaptive: `throttled()` doubles the interval (up to `max_interval`) when the server pushes
    back (403/429/5xx); every `recover_after` consecutive successes halve it back toward the base.
    """

    def __init__(
        self,
        min_interval: float,
        jitter: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        max_interval: float | None = None,
        recover_after: int = 20,
    ) -> None:
        self.min_interval = min_interval
        self.interval = min_interval
        self.max_interval = max_interval if max_interval is not None else min_interval
        self.recover_after = recover_after
        self._ok_streak = 0
        self.jitter = jitter
        self.clock = clock
        self.sleep = sleep
        self._last: float | None = None

    def wait(self) -> None:
        if self._last is not None:
            gap = self.interval + random.uniform(0, self.jitter) - (self.clock() - self._last)
            if gap > 0:
                self.sleep(gap)
        self._last = self.clock()

    def throttled(self) -> None:
        self._ok_streak = 0
        new = min(self.max_interval, max(self.interval, 0.5) * 2)
        if new > self.interval:
            log.warning("nse_slowing_down", interval_s=new)
        self.interval = new

    def succeeded(self) -> None:
        self._ok_streak += 1
        if self._ok_streak >= self.recover_after and self.interval > self.min_interval:
            self.interval = max(self.min_interval, self.interval / 2)
            self._ok_streak = 0


class NseClient:
    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        cfg: dict[str, Any] | None = None,
    ) -> None:
        c = cfg or data_cfg()["http"]
        self.cfg = c
        self.sleep = sleep
        self.limiter = RateLimiter(
            c["min_interval_s"],
            c["jitter_s"],
            clock,
            sleep,
            max_interval=c.get("max_interval_s", c["min_interval_s"]),
        )
        self.http = httpx.Client(
            transport=transport,
            timeout=c["timeout_s"],
            follow_redirects=True,
            headers={
                "User-Agent": c["user_agent"],
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.nseindia.com/",
            },
        )
        self._warmed = False
        self.requests = 0

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> NseClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _warmup(self) -> None:
        self.limiter.wait()
        self.requests += 1
        try:
            self.http.get(self.cfg["api_warmup_url"])  # status ignored; we only want cookies
        except httpx.HTTPError as e:
            log.warning("nse_warmup_failed", error=str(e))
        self._warmed = True

    def get(self, url: str, *, api: bool = False) -> bytes | None:
        """GET with retries. Returns None on 404 (holiday / not published)."""
        if api and not self._warmed:
            self._warmup()
        retry_statuses = set(self.cfg["retry_statuses"])
        last = ""
        for attempt in range(self.cfg["max_retries"] + 1):
            if attempt:
                delay = self.cfg["backoff_base_s"] * 2 ** (attempt - 1) + random.uniform(0, 1)
                log.info("nse_retry", url=url, attempt=attempt, delay_s=round(delay, 1), last=last)
                self.sleep(delay)
                if api and last in {"401", "403", "html"}:
                    self._warmup()
            self.limiter.wait()
            self.requests += 1
            try:
                r = self.http.get(url, headers={"Accept": "application/json"} if api else None)
            except httpx.TransportError as e:
                last = type(e).__name__
                continue
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                # Blocked API calls sometimes come back as an HTML error page.
                if api and r.content.lstrip()[:1] == b"<":
                    last = "html"
                    continue
                self.limiter.succeeded()
                return r.content
            last = str(r.status_code)
            if r.status_code in retry_statuses:
                self.limiter.throttled()
            if r.status_code not in retry_statuses and r.status_code != 401:
                break
        raise FetchError(f"GET {url} failed: {last}")

    def get_first(self, urls: list[str], *, cache: Path | None = None) -> tuple[bytes, str] | None:
        """Try each URL in order; first non-404 wins. Cached under `cache` if given."""
        if cache is not None and cache.exists():
            return cache.read_bytes(), "cache"
        for url in urls:
            body = self.get(url)
            if body is not None:
                if cache is not None:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache.with_suffix(cache.suffix + ".tmp")
                    tmp.write_bytes(body)
                    tmp.replace(cache)
                return body, url
        return None
