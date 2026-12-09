"""One long-lived HTTP connection pool per platform API, shared by every tool call.

Before this, each tool call built its own `httpx.AsyncClient`: a new TCP + TLS handshake to the platform for every call
(50-250 ms from here) and the pool thrown away at once. The pool lives here instead; a call only brings its own token.
The token is NEVER stored on the shared client: it travels in the headers of each request (`TokenSession`), so one
user's token cannot reach another user's call.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import weakref
from typing import Any

import httpx

from peerloop_mcp import platforms

# Idle connections are dropped before the platforms' own idle limits (GitHub, Bitbucket and Cloudflare close at about
# 60 s), so a pooled connection is not found dead at the moment it is reused.
_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=20.0)
# Measured on this deployment (2026-12-08, 40 sequential calls): Bitbucket stalls about 1 s on 15-30 % of the calls that
# REUSE a connection (mean 441-552 ms against 345-366 ms with a new connection each time; plain httpx does the same).
# GitHub and GitLab gain from reuse (GitHub 116-276 -> 71-82 ms, GitLab 142-176 -> 55-60 ms). So Bitbucket keeps the
# shared client and the shared SSL context but not the connection.
_LIMITS_NO_KEEPALIVE = httpx.Limits(max_connections=100, max_keepalive_connections=0)

# event loop -> {(base_url, follow_redirects): AsyncClient}. A client is bound to the loop it first ran on.
_POOLS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, bool, int, bool], httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)


def shared_client(
    base_url: str, follow_redirects: bool = False, max_redirects: int = 20, keepalive: bool = True
) -> httpx.AsyncClient:
    """The pooled client of one API address on the running event loop (created on first use)."""
    pools = _POOLS.setdefault(asyncio.get_running_loop(), {})
    key = (base_url, follow_redirects, max_redirects, keepalive)
    client = pools.get(key)
    if client is None or client.is_closed:
        client = pools[key] = httpx.AsyncClient(
            base_url=base_url,
            transport=httpx.AsyncHTTPTransport(  # retries: connect errors only
                verify=platforms.SSL_CONTEXT, limits=_LIMITS if keepalive else _LIMITS_NO_KEEPALIVE, retries=1),
            timeout=httpx.Timeout(30.0),
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
        )
        # The pool is shared by every user: a cookie a platform sets for one user's call must never travel with another
        # user's call (httpx keeps cookies per client). The tokens are the only credential, so no cookie is accepted.
        client.cookies.jar.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    return client


async def close_all() -> None:
    """Close every pool of the running loop (service shutdown)."""
    pools = _POOLS.pop(asyncio.get_running_loop(), {})
    for client in pools.values():
        await client.aclose()


class TokenSession:
    """What an API client talks through: the shared pool plus this call's own headers (the token).

    Only the part of the httpx client the API classes use: `get` and `aclose` (which leaves the shared pool open).
    """

    def __init__(self, http: httpx.AsyncClient, headers: dict[str, str]) -> None:
        self._http = http
        self._headers = headers

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        headers = {**self._headers, **(kwargs.pop("headers", None) or {})}
        return await self._http.get(url, headers=headers, **kwargs)

    async def aclose(self) -> None:
        """Nothing to close: the pool is shared."""
