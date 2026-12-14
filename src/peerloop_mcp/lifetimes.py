"""How long things live, in one place. Every value can be set in the environment / `.env`; a missing, non-numeric or
too small value falls back to the default (a typo must never make every sign-in link expire at once).

Read at the moment of use (not at import), so the `.env` file is always loaded first."""

from __future__ import annotations

import os


def _number(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if value >= minimum else default


def signin_seconds() -> int:
    """A sign-in in progress (the 'handshake' behind the consent page link), counted from the moment the coding tool starts it.
    Each later step (back from the platform, Refresh, 'Use a different account') gives the same time again. The CSRF cookie of
    the pages follows it."""
    return int(_number("PEERLOOP_SIGNIN_TTL_SECONDS", 600, 60))


def flow_cookie_seconds() -> int:
    """The cookie that proves the platform's callback comes back to the browser that pressed the button on the consent page."""
    return int(_number("PEERLOOP_FLOW_COOKIE_SECONDS", 3600, 60))


def auth_code_seconds() -> int:
    """The one-time code handed to the coding tool after the sign-in; the tool exchanges it for tokens within seconds."""
    return int(_number("PEERLOOP_AUTH_CODE_SECONDS", 300, 30))


def access_token_seconds() -> int:
    """MCP access token the coding tool sends on every call; the tool renews it with the refresh token."""
    return int(_number("PEERLOOP_ACCESS_TOKEN_SECONDS", 3600, 60))


def refresh_token_seconds() -> int:
    """MCP refresh token; when it expires the user signs in again."""
    return int(_number("PEERLOOP_REFRESH_TOKEN_DAYS", 30, 1) * 86400)


def purge_interval_seconds() -> int:
    """How often expired rows are swept out of the database (they are refused from the moment they expire, sweeping only frees space)."""
    return int(_number("PEERLOOP_PURGE_INTERVAL_SECONDS", 600, 10))
