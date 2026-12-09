"""Daily broker access tokens: data/state/tokens/<broker>.json (chmod 600, never logged).

Kite and FYERS tokens expire every morning (config tokens.<broker>_reset, IST). A token issued
before today's reset time is treated as stale, so recorders wait for a fresh login instead of
failing mid-session.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, time, timedelta
from pathlib import Path

from engine.data.common import IST, Paths, data_cfg


def _path(paths: Paths, broker: str) -> Path:
    return paths.state / "tokens" / f"{broker}.json"


def save(paths: Paths, broker: str, access_token: str, now: datetime | None = None) -> Path:
    p = _path(paths, broker)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    issued = (now or datetime.now(IST)).astimezone(IST)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"access_token": access_token, "issued_at": issued.isoformat()}, f)
    os.replace(tmp, p)
    return p


def reset_time(broker: str) -> time:
    hh, mm = data_cfg()["tokens"][f"{broker}_reset"].split(":")
    return time(int(hh), int(mm))


def load(paths: Paths, broker: str, now: datetime | None = None) -> str | None:
    """Today's valid token, or None. Env var (KITE_ACCESS_TOKEN / FYERS_ACCESS_TOKEN) wins."""
    env = os.environ.get(f"{broker.upper()}_ACCESS_TOKEN")
    if env:
        return env
    p = _path(paths, broker)
    if not p.exists():
        return None
    d = json.loads(p.read_text())
    issued = datetime.fromisoformat(d["issued_at"]).astimezone(IST)
    now = (now or datetime.now(IST)).astimezone(IST)
    boundary = datetime.combine(now.date(), reset_time(broker), tzinfo=IST)
    if now < boundary:  # before today's reset, a token issued after yesterday's reset is valid
        boundary -= timedelta(days=1)
    return str(d["access_token"]) if issued >= boundary else None
