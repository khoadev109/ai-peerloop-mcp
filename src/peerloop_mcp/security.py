"""Hardening for a service that anyone on the internet can reach.

* `redirect_uri_problem`   which redirect addresses a client may register (an allowlist, not a blocklist).
* `RateLimitMiddleware`    per-IP request limits on the OAuth and MCP routes, plus a size cap on registration bodies.
* `RedactQueryFilter`      keeps `?code=...&state=...` out of the access log.
* `RequestLogMiddleware`   one `event=request` line per HTTP request: who (address, proxy headers, user agent) asked for what.
* `new_token` / `same`     the CSRF token of the consent page.
"""

from __future__ import annotations

import collections
import copy
import hmac
import json
import logging
import math
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from starlette.responses import JSONResponse, PlainTextResponse

from peerloop_mcp import activity

# ---------------------------------------------------------------- redirect addresses

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# Hosted coding tools whose OAuth callback lives on their own https host. Exact host names, no wildcards.
DEFAULT_HTTPS_HOSTS = ("claude.ai", "claude.com", "chatgpt.com", "vscode.dev", "insiders.vscode.dev")
# Custom schemes of coding tools that are known to use one (Cursor's `cursor://`). Built in, so a user never has to configure
# anything; the other tools checked (Claude Code, Codex, Devin, Copilot CLI, VS Code) use the loopback or https addresses above.
DEFAULT_SCHEMES = ("cursor",)
NEVER_SCHEMES = {"javascript", "data", "file", "vbscript", "blob", "about", "ftp", "http", "https"}


_LOG = logging.getLogger("peerloop.security")


def _csv(name: str) -> set[str]:
    return {item.strip().lower() for item in os.getenv(name, "").split(",") if item.strip()}


def allowed_https_hosts() -> set[str]:
    return set(DEFAULT_HTTPS_HOSTS) | _csv("PEERLOOP_ALLOWED_REDIRECT_HOSTS")


def redirect_uri_problem(uri: str) -> str | None:
    """Why a redirect address is refused, or None when a client may use it.

    Allowed: `http://localhost|127.0.0.1|[::1]:<any port>/<any path>` (a coding tool on the user's own machine),
    `https://<host>/...` for the hosts in DEFAULT_HTTPS_HOSTS plus PEERLOOP_ALLOWED_REDIRECT_HOSTS, and a custom scheme
    only when it is in DEFAULT_SCHEMES (`cursor`) or listed in PEERLOOP_ALLOWED_REDIRECT_SCHEMES. No fragment, no user info.
    """
    try:
        parts = urlsplit(str(uri).strip())
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return "is not a valid address"
    scheme = parts.scheme.lower()
    if parts.fragment:
        return "must not contain a fragment"
    if scheme in ("http", "https"):
        if "@" in parts.netloc:
            return "must not contain a user name or password"
        if not host:
            return "has no host"
        if scheme == "http":
            return None if host in LOOPBACK_HOSTS else "may use http only for localhost, 127.0.0.1 or [::1]"
        if host in allowed_https_hosts():
            return None
        return f"host {host} is not an allowed redirect host (set PEERLOOP_ALLOWED_REDIRECT_HOSTS to add one)"
    if scheme and scheme not in NEVER_SCHEMES and scheme in (set(DEFAULT_SCHEMES) | _csv("PEERLOOP_ALLOWED_REDIRECT_SCHEMES")):
        return None
    _LOG.warning("A client asked for a redirect address that is not allowed: scheme=%s host=%s "
                 "(add the scheme to PEERLOOP_ALLOWED_REDIRECT_SCHEMES or the https host to PEERLOOP_ALLOWED_REDIRECT_HOSTS "
                 "if this is a coding tool you trust)", scheme or "?", host or "?")
    return f"scheme '{scheme or '?'}' is not allowed"


# ---------------------------------------------------------------- consent page token

def new_token() -> str:
    return secrets.token_urlsafe(32)


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


# ---------------------------------------------------------------- rate limits

@dataclass(frozen=True)
class Rule:
    name: str
    prefix: str
    limit: int  # requests ...
    window: float  # ... per this many seconds, per client address
    method: str | None = None
    max_body: int | None = None  # refuse a larger Content-Length with 413


def _register_limit() -> int:
    """Registrations per hour per client address (PEERLOOP_RATE_LIMIT_REGISTER_PER_HOUR, default 10). One person who signs in
    with a few coding tools and platforms (and retries a failed sign-in) registers several clients, and an office shares one
    address, so a service with many users usually wants more than 10."""
    try:
        return max(1, int(os.getenv("PEERLOOP_RATE_LIMIT_REGISTER_PER_HOUR", "10")))
    except ValueError:
        return 10


def default_rules() -> list[Rule]:
    return [
        Rule("register", "/register", _register_limit(), 3600, method="POST", max_body=64 * 1024),
        Rule("token", "/token", 60, 60, method="POST", max_body=64 * 1024),
        Rule("authorize", "/authorize", 30, 60),
        Rule("choose-oauth", "/oauth/choose", 60, 60),
        Rule("github-oauth", "/oauth/github", 60, 60),
        Rule("gitlab-oauth", "/oauth/gitlab", 60, 60),
        Rule("bitbucket-oauth", "/oauth/bitbucket", 60, 60),
        Rule("webhooks", "/webhooks", 120, 60, method="POST", max_body=1024 * 1024),
        Rule("mcp", "/mcp", 600, 60),
    ]


class RateLimiter:
    """A sliding window of request times per (rule, client). In memory: one service instance, see the README."""

    MAX_KEYS = 20000

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[tuple[str, str], collections.deque[float]] = {}

    def check(self, rule: Rule, client: str) -> float:
        """0 when the request is allowed (and counted); otherwise the seconds until it would be."""
        now = self._clock()
        if len(self._hits) > self.MAX_KEYS:
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 3600}
        hits = self._hits.setdefault((rule.name, client), collections.deque())
        while hits and now - hits[0] >= rule.window:
            hits.popleft()
        if len(hits) >= rule.limit:
            return max(rule.window - (now - hits[0]), 1.0)
        hits.append(now)
        return 0.0


class RateLimitMiddleware:
    """Pure ASGI (it must not buffer the streaming /mcp responses)."""

    def __init__(self, app, rules: list[Rule] | None = None, limiter: RateLimiter | None = None) -> None:
        self.app = app
        self.rules = default_rules() if rules is None else rules
        self.limiter = limiter or RateLimiter()

    def _rule_for(self, method: str, path: str) -> Rule | None:
        for rule in self.rules:
            if rule.method and rule.method != method:
                continue
            if path == rule.prefix or path.startswith(rule.prefix.rstrip("/") + "/"):
                return rule
        return None

    @staticmethod
    async def _too_large(scope, receive, send):
        return await JSONResponse(
            {"error": "invalid_request", "error_description": "The request body is too large."}, status_code=413
        )(scope, receive, send)

    @staticmethod
    async def _capped_body(receive, limit: int):
        """The whole body of a request that has no Content-Length (chunked), read only up to `limit` bytes.
        Returns the body, or None when it is longer than `limit` or the client left."""
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return None
            body += message.get("body", b"")
            if len(body) > limit:
                return None
            if not message.get("more_body", False):
                return body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rule = self._rule_for(scope["method"], scope["path"])
        if rule is None:
            return await self.app(scope, receive, send)
        has_length = False
        if rule.max_body is not None:
            length = dict(scope["headers"]).get(b"content-length")
            has_length = length is not None and length.isdigit()
            if has_length and int(length) > rule.max_body:
                return await self._too_large(scope, receive, send)
        client = (scope.get("client") or ("unknown", 0))[0]
        wait = self.limiter.check(rule, client)
        if wait:
            headers = {"Retry-After": str(math.ceil(wait))}
            if rule.prefix.startswith("/oauth/"):
                response = PlainTextResponse("Too many requests. Wait a moment and try again.", 429, headers)
            else:
                response = JSONResponse(
                    {"error": "rate_limited", "error_description": "Too many requests. Wait a moment and try again."},
                    status_code=429, headers=headers,
                )
            return await response(scope, receive, send)
        app_receive = receive
        # A body sent in chunks has no Content-Length to look at, and the registration body is checked before the SDK sees
        # it: both are read here, up to the cap, and handed on.
        chunked = rule.max_body is not None and not has_length and scope["method"] in {"POST", "PUT", "PATCH"}
        if chunked or (rule.name == "register" and rule.max_body is not None):
            body = await self._capped_body(receive, rule.max_body)
            if body is None:
                return await self._too_large(scope, receive, send)
            if rule.name == "register":
                # The registration handler of the MCP SDK does not catch a body that is not JSON: an unhandled error (its own
                # error middleware sends HTTP 500 and a traceback goes to the log for every such request). It is a bad request.
                try:
                    json.loads(body)
                except ValueError:  # JSONDecodeError and UnicodeDecodeError
                    return await JSONResponse(
                        {"error": "invalid_client_metadata", "error_description": "The request body is not valid JSON."},
                        status_code=400,
                    )(scope, receive, send)
            sent = False

            async def app_receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()  # after the body: the client's disconnect
        return await self.app(scope, app_receive, send)


# ---------------------------------------------------------------- logs

class RedactQueryFilter(logging.Filter):
    """uvicorn's access line is `client - "GET /path?query HTTP/1.1" 200`: the query holds OAuth codes and states."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (*args[:2], args[2].split("?", 1)[0] + "?[redacted]", *args[3:])
        return True


def uvicorn_log_config() -> dict:
    """uvicorn's own logging set-up plus the filter above on the access handler."""
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact_query"] = {"()": f"{__name__}.RedactQueryFilter"}
    config["handlers"]["access"]["filters"] = ["redact_query"]
    return config


class DropClientHangups(logging.Filter):
    """A client that closes its connection while the server still writes (a browser tab, an MCP client that restarted)
    makes the Windows event loop log `ConnectionResetError [WinError 10054]` with a long traceback for every one. It is
    harmless and not an error of this service, so those records are dropped; every other asyncio record stays."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, (ConnectionResetError, ConnectionAbortedError))


def quiet_client_logs() -> None:
    """httpx logs every request URL at INFO (repository names of the users); nobody needs that in a service log."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    asyncio_log = logging.getLogger("asyncio")
    if not any(isinstance(f, DropClientHangups) for f in asyncio_log.filters):
        asyncio_log.addFilter(DropClientHangups())


class RequestLogMiddleware:
    """One `event=request` line per HTTP request, written when the response is finished (a streamed /mcp call: when it ends):

        event=request ip=203.0.113.7 country=VN method=POST path=/mcp status=200 ms=412 ua=claude-code/2.1 ...

    Where the request came from: `ip` is the address the service trusts (uvicorn already looked behind the proxy named by
    PEERLOOP_FORWARDED_ALLOW_IPS); `cf_ip` and `xff` are the raw proxy headers, for checking that set-up; `country` is
    Cloudflare's. Never logged: the query string (OAuth codes), the Authorization header, cookies, a body.
    Switch off with PEERLOOP_LOG_REQUESTS=off. Pure ASGI, so a streamed response is not buffered."""

    def __init__(self, app) -> None:
        self.app = app

    @staticmethod
    def fields(scope) -> dict[str, object]:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        client = scope.get("client") or (None, 0)
        return {
            "ip": client[0], "port": client[1] or None,
            "country": headers.get("cf-ipcountry"), "cf_ip": headers.get("cf-connecting-ip"),
            "xff": headers.get("x-forwarded-for"), "host": headers.get("host"),
            "ua": headers.get("user-agent"), "origin": headers.get("origin"), "referer": _no_query(headers.get("referer")),
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.monotonic()
        status = 0

        async def send_logged(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            return await self.app(scope, receive, send_logged)
        except BaseException:
            status = status or 500
            raise
        finally:
            level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
            activity.emit("request", level, method=scope["method"], path=scope["path"], status=status or "none",
                          ms=round((time.monotonic() - started) * 1000), **self.fields(scope))


def _no_query(url: str | None) -> str | None:
    """A Referer can carry `?code=...`: keep the part before the query and the fragment only."""
    return url.split("?", 1)[0].split("#", 1)[0] if url else url


def log_requests_enabled() -> bool:
    return os.getenv("PEERLOOP_LOG_REQUESTS", "on").strip().lower() not in {"off", "0", "false", "no"}
