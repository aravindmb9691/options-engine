"""Rate-limited, read-only FYERS API v3 client (market data only, never orders).

FYERS blocks a user for the rest of the day after the per-minute limit is exceeded more than
3 times, so we (a) pace requests under sliding per-second/minute/day windows set a little below
the published caps and (b) stop outright after `max_minute_violations` rate-limit responses
(-429 / -360, config `retry_codes`).

Thread-safe: one FyersApi (one limiter, one violation counter, one "blocked" flag) may be shared
by worker threads; each thread gets its own SDK client when built with a `model_factory`.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from engine.data import tokens
from engine.data.common import Paths, data_cfg
from engine.log import get_logger

log = get_logger(__name__)

# Only these SDK methods may be called through this client: market data, no trading.
ALLOWED = {
    "history",
    "quotes",
    "depth",
    "optionchain",
    "expiry_dates",
    "history_underlying_symbols",
    "fno_historical_data",
    "market_status",
    "get_profile",
}


class FyersUnavailable(RuntimeError):
    pass


class FyersBlocked(RuntimeError):
    """Too many rate-limit hits today; stop before FYERS blocks the account for the day."""


class FyersError(RuntimeError):
    pass


class RateLimiter:
    def __init__(
        self,
        per_sec: int,
        per_min: int,
        per_day: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.windows = [
            (1.0, per_sec, deque()),
            (60.0, per_min, deque()),
            (86400.0, per_day, deque()),
        ]
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()

    def acquire(self) -> None:
        """Block until a request may be sent. Safe to call from several threads."""
        while True:
            with self.lock:
                now = self.clock()
                wait = 0.0
                for span, cap, q in self.windows:
                    while q and now - q[0] >= span:
                        q.popleft()
                    if len(q) >= cap:
                        if span == 86400.0:
                            raise FyersBlocked(f"daily request budget ({cap}) used up")
                        wait = max(wait, span - (now - q[0]) + 0.01)
                if wait <= 0:
                    for _, _, q in self.windows:
                        q.append(now)
                    return
            self.sleep(wait)  # outside the lock so other threads can re-check


def make_model(paths: Paths) -> Any:
    try:
        from fyers_apiv3 import fyersModel
    except ImportError as e:
        raise FyersUnavailable("fyers-apiv3 not installed (uv sync --extra broker)") from e
    app_id = os.environ.get("FYERS_APP_ID")
    token = tokens.load(paths, "fyers")
    if not app_id or not token:
        raise FyersUnavailable(
            "FYERS_APP_ID or today's FYERS token missing (run: python -m engine.data login fyers)"
        )
    return fyersModel.FyersModel(client_id=app_id, token=token, is_async=False, log_path="")


class FyersApi:
    def __init__(
        self,
        model: Any,
        *,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        cfg: dict[str, Any] | None = None,
        model_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.cfg = cfg or data_cfg()["fyers"]
        lim = self.cfg["limits"][self.cfg["plan"]]
        self.model = model
        self.model_factory = model_factory
        self.limiter = limiter or RateLimiter(lim["per_sec"], lim["per_min"], lim["per_day"])
        self.sleep = sleep
        self.minute_violations = 0
        self.calls = 0
        self.blocked: str | None = None  # set once; every later call fails fast, in every thread
        self._lock = threading.Lock()
        self._local = threading.local()

    @classmethod
    def from_env(cls, paths: Paths | None = None) -> FyersApi:
        p = paths or Paths.default()
        return cls(make_model(p), model_factory=lambda: make_model(p))

    def _model(self) -> Any:
        """The SDK client for this thread (the SDK's HTTP session is not assumed thread-safe)."""
        if self.model_factory is None or threading.current_thread() is threading.main_thread():
            return self.model
        m = getattr(self._local, "model", None)
        if m is None:
            m = self._local.model = self.model_factory()
        return m

    def _block(self, reason: str) -> FyersBlocked:
        with self._lock:
            self.blocked = self.blocked or reason
        return FyersBlocked(self.blocked)

    def call(self, method: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        if method not in ALLOWED:
            raise PermissionError(f"FYERS method {method!r} is not a read-only data call")
        for attempt in range(self.cfg["max_retries"] + 1):
            if self.blocked:
                raise FyersBlocked(self.blocked)
            try:
                self.limiter.acquire()
            except FyersBlocked as e:
                raise self._block(str(e)) from e
            if self.blocked:  # another thread tripped while we waited for the limiter
                raise FyersBlocked(self.blocked)
            with self._lock:
                self.calls += 1
            fn = getattr(self._model(), method)
            resp: dict[str, Any] = fn(data=data) if data is not None else fn()
            if not isinstance(resp, dict):
                raise FyersError(f"{method}: unexpected response {type(resp).__name__}")
            if resp.get("s") == "ok":
                return resp
            code = resp.get("code")
            if code in self.cfg["retry_codes"]:
                with self._lock:
                    self.minute_violations += 1
                    hits = self.minute_violations
                log.warning("fyers_rate_limited", method=method, code=code, hits=hits)
                if hits >= self.cfg["max_minute_violations"]:
                    raise self._block(
                        "FYERS rate limit hit repeatedly; stopping to avoid a day-long block"
                    )
                self.sleep(60.0)
                continue
            if code in (-8, -15, -16, -17):
                raise FyersUnavailable(f"FYERS token invalid/expired (code {code}); log in again")
            if attempt < self.cfg["max_retries"] and code is None:
                self.sleep(self.cfg["backoff_base_s"] * 2**attempt)
                continue
            raise FyersError(f"{method}: {resp.get('code')} {resp.get('message')}")
        raise FyersError(f"{method}: retries exhausted")
