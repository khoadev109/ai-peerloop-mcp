"""The code hosts Peerloop can connect to, and how each one signs a user in.

GitHub keeps its own code (a GitHub App, see oauth_provider.py). GitLab and Bitbucket Cloud are plain OAuth 2
applications: the user signs in, Peerloop stores the encrypted token, and the tools read through the platform's REST API
with that token (read-only scopes).

One sign-in links ONE account on ONE platform; the MCP subject says which:

* GitHub     `<numeric user id>`   (as before: connections stored before GitLab existed keep working)
* GitLab     `gitlab:<numeric user id>`
* Bitbucket  `bitbucket:<account id>`

To reach two platforms, add the MCP server twice in the coding tool (two names, one address) and sign in once for each.
"""

from __future__ import annotations

import os
from urllib.parse import urlencode, urlsplit

import httpx

# ONE TLS context for every outgoing call. Building one (loading the CA certificates) costs 100-150 ms of CPU, up to seconds on a
# busy Windows machine, and httpx builds a new one for every AsyncClient: with one client per tool call that froze the whole
# single-process service (measured by the load test, 2026-12-08). A context is safe to share between clients and threads.
SSL_CONTEXT = httpx.create_ssl_context()

GITHUB, GITLAB, BITBUCKET = "github", "gitlab", "bitbucket"
ALL = (GITHUB, GITLAB, BITBUCKET)
LABELS = {GITHUB: "GitHub", GITLAB: "GitLab", BITBUCKET: "Bitbucket"}

GITLAB_SCOPE = "read_api"  # read-only: projects, merge requests, issues, pipelines, files. Nothing can be written.
BITBUCKET_API = "https://api.bitbucket.org/2.0"
BITBUCKET_AUTHORIZE = "https://bitbucket.org/site/oauth2/authorize"
BITBUCKET_TOKEN = "https://bitbucket.org/site/oauth2/access_token"


def label(platform: str) -> str:
    return LABELS.get(platform, "GitHub")


def platform_from_resource(resource: str | None, public_url: str) -> str | None:
    """The platform an MCP entry was made for: each platform has its own address, `<public>/mcp/<platform>`, and the
    tool names it as the OAuth `resource` of the sign-in. None for the plain `<public>/mcp` (the old shared address)."""
    base = public_url.rstrip("/") + "/mcp/"
    if resource and resource.startswith(base):
        tail = resource[len(base):].strip("/")
        if tail in ALL:
            return tail
    return None


def platform_of(subject: str) -> str:
    """Which platform an MCP subject belongs to (see the module text)."""
    prefix, sep, _ = subject.partition(":")
    return prefix if sep and prefix in (GITLAB, BITBUCKET) else GITHUB


def _env(name: str) -> str:
    return os.getenv(name, "").strip().strip("\"'").strip()


def _placeholder(value: str) -> bool:
    return not value or value == "replace_me" or value.endswith("replace_me")


def gitlab_base() -> str:
    """The GitLab site: gitlab.com, or the address of a self-managed GitLab (GITLAB_BASE_URL)."""
    raw = _env("GITLAB_BASE_URL").rstrip("/") or "https://gitlab.com"
    parts = urlsplit(raw)
    local = (parts.hostname or "") in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.query or parts.fragment or "@" in parts.netloc:
        raise RuntimeError("GITLAB_BASE_URL must be an address such as https://gitlab.example.com")
    if parts.scheme == "http" and not local:
        raise RuntimeError("GITLAB_BASE_URL must use https (http is only accepted for localhost).")
    return raw


def credentials(platform: str) -> tuple[str, str]:
    prefix = {GITHUB: "GITHUB_APP", GITLAB: "GITLAB", BITBUCKET: "BITBUCKET"}[platform]
    return _env(f"{prefix}_CLIENT_ID"), _env(f"{prefix}_CLIENT_SECRET")


def configured(platform: str) -> bool:
    """Has the operator filled in what this platform needs? A platform that is not configured is not offered."""
    client_id, secret = credentials(platform)
    if _placeholder(client_id) or _placeholder(secret) or client_id == "Iv1.replace_me":
        return False
    if platform == GITHUB:
        return bool(_env("GITHUB_APP_SLUG"))
    if platform == GITLAB:
        try:
            gitlab_base()
        except RuntimeError:
            return False
    return True


def enabled() -> list[str]:
    return [p for p in ALL if configured(p)]


def authorize_url(platform: str, state: str, callback_url: str, switch: bool = False) -> str:
    """The platform's sign-in page (GitLab and Bitbucket; GitHub builds its own in oauth_provider.py).
    `switch` asks GitLab to sign in again, so the user can pick another account (Bitbucket has no such parameter)."""
    client_id, _ = credentials(platform)
    if platform == GITLAB:
        return f"{gitlab_base()}/oauth/authorize?" + urlencode({
            "client_id": client_id, "redirect_uri": callback_url, "response_type": "code",
            "state": state, "scope": GITLAB_SCOPE, **({"prompt": "login"} if switch else {})})
    if platform == BITBUCKET:
        return BITBUCKET_AUTHORIZE + "?" + urlencode({
            "client_id": client_id, "redirect_uri": callback_url, "response_type": "code", "state": state})
    raise ValueError("GitHub builds its own sign-in address.")


def token_request(platform: str, grant: dict) -> tuple[str, dict, tuple[str, str] | None]:
    """(url, form data, HTTP basic auth or None) of a token call: the code exchange or a refresh."""
    client_id, secret = credentials(platform)
    if platform == GITLAB:
        return f"{gitlab_base()}/oauth/token", {"client_id": client_id, "client_secret": secret, **grant}, None
    if platform == BITBUCKET:
        return BITBUCKET_TOKEN, dict(grant), (client_id, secret)  # Bitbucket wants the client in HTTP basic auth
    return "https://github.com/login/oauth/access_token", {"client_id": client_id, "client_secret": secret, **grant}, None


async def exchange_code(platform: str, code: str, callback_url: str) -> tuple[str, str, str, str | None, int | None]:
    """Trade the sign-in code for tokens and name the account: (subject, login, access, refresh, expires_at).

    Raises RuntimeError (never with a token in its text) when the platform refuses or is not configured.
    """
    import time

    if not configured(platform) or platform == GITHUB:
        raise RuntimeError(f"{label(platform)} credentials are not configured.")
    url, data, auth = token_request(platform, {"grant_type": "authorization_code", "code": code, "redirect_uri": callback_url})
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, verify=SSL_CONTEXT) as client:
        response = await client.post(url, headers={"Accept": "application/json"}, data=data, auth=auth)
        response.raise_for_status()
        result = response.json()
        access = result.get("access_token")
        if result.get("error") or not access:
            raise RuntimeError(f"{label(platform)} did not return an access token.")
        headers = {"Authorization": f"Bearer {access}", "Accept": "application/json"}
        if platform == GITLAB:
            profile = (await client.get(f"{gitlab_base()}/api/v4/user", headers=headers))
            profile.raise_for_status()
            who = profile.json()
            subject, login = f"gitlab:{who['id']}", str(who["username"])
        else:
            profile = (await client.get(f"{BITBUCKET_API}/user", headers=headers))
            profile.raise_for_status()
            who = profile.json()
            account = who.get("account_id") or who["uuid"]
            subject, login = f"bitbucket:{account}", str(who.get("nickname") or who.get("display_name") or account)
    expires_at = int(time.time()) + int(result["expires_in"]) if result.get("expires_in") else None
    return subject, login, access, result.get("refresh_token"), expires_at
