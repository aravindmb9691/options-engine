"""Daily login for Kite and FYERS (headless-friendly: works over SSH on the server).

1. `python -m engine.data login kite` prints a URL; open it in any browser and log in (2FA).
2. The browser lands on the redirect URL (it may show "can't connect" - that's fine).
3. Paste that whole address back into the prompt. The token is saved to
   data/state/tokens/<broker>.json (chmod 600) and is valid until the next morning reset.
Secrets come from .env; nothing is printed except the login URL and a success line.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from engine.data import tokens
from engine.data.common import Paths


def param_from(pasted: str, name: str) -> str:
    """Accept either the bare value or the full redirect URL containing ?name=...."""
    pasted = pasted.strip()
    if "://" in pasted or "?" in pasted or "=" in pasted:
        q = parse_qs(urlparse(pasted).query)
        if name not in q:
            raise ValueError(f"no '{name}' in the pasted URL")
        return q[name][0]
    return pasted


def _env(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise RuntimeError(f"{name} missing in .env")
    return v


# --- Kite --------------------------------------------------------------------------------------
def kite_client() -> Any:
    from kiteconnect import KiteConnect

    return KiteConnect(api_key=_env("KITE_API_KEY"))


def kite_login_url(kite: Any | None = None) -> str:
    return str((kite or kite_client()).login_url())


def kite_exchange(pasted: str, paths: Paths, kite: Any | None = None) -> str:
    kite = kite or kite_client()
    req = param_from(pasted, "request_token")
    session = kite.generate_session(req, api_secret=_env("KITE_API_SECRET"))
    tokens.save(paths, "kite", session["access_token"])
    return str(session.get("user_name") or session.get("user_id") or "ok")


# --- FYERS -------------------------------------------------------------------------------------
def fyers_session() -> Any:
    from fyers_apiv3 import fyersModel

    return fyersModel.SessionModel(
        client_id=_env("FYERS_APP_ID"),
        secret_key=_env("FYERS_SECRET_KEY"),
        redirect_uri=_env("FYERS_REDIRECT_URL"),
        response_type="code",
        grant_type="authorization_code",
        state="options-engine",
    )


def fyers_login_url(session: Any | None = None) -> str:
    return str((session or fyers_session()).generate_authcode())


def fyers_exchange(pasted: str, paths: Paths, session: Any | None = None) -> str:
    session = session or fyers_session()
    session.set_token(param_from(pasted, "auth_code"))
    resp = session.generate_token()
    token = resp.get("access_token") if isinstance(resp, dict) else None
    if not token:
        msg = resp.get("message") if isinstance(resp, dict) else resp
        raise RuntimeError(f"FYERS token exchange failed: {msg}")
    tokens.save(paths, "fyers", token)
    return "ok"
