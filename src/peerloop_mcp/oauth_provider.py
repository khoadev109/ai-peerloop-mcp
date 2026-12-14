"""MCP OAuth authorization server that federates sign-in to a GitHub App."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from peerloop_mcp import activity, env, lifetimes, platforms
from peerloop_mcp.auth_store import AuthStore
from peerloop_mcp.security import redirect_uri_problem


class PeerloopOAuthProvider(OAuthAuthorizationServerProvider):
    """Persistent MCP OAuth provider; GitHub is the end-user login and consent."""

    def __init__(self, store: AuthStore) -> None:
        self.store = store
        self.public_url = env.public_url()
        self.max_clients = int(os.getenv("PEERLOOP_MAX_CLIENTS", "5000"))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = await asyncio.to_thread(self.store.get_json, "oauth_clients", "client_id", client_id, "client_json")
        if not data:
            # "Client ID not found" in a coding tool: it kept a client id this service does not know (a new database).
            activity.emit("oauth_client", logging.WARNING, client=client_id, outcome="unknown_client")
            return None
        client = OAuthClientInformationFull.model_validate(data)
        # A client registered before the allowlist existed is treated as unknown: its address could be anywhere.
        if any(redirect_uri_problem(str(uri)) for uri in client.redirect_uris or []):
            activity.emit("oauth_client", logging.WARNING, client=client_id, outcome="stored_redirect_not_allowed")
            return None
        return client

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        name = " ".join((client_info.client_name or "").split())[:80]
        if not client_info.redirect_uris:
            activity.emit("oauth_register", logging.WARNING, client_name=name, outcome="no_redirect_uris")
            raise RegistrationError(error="invalid_redirect_uri", error_description="redirect_uris is required.")
        for uri in client_info.redirect_uris:
            problem = redirect_uri_problem(str(uri))
            if problem:
                activity.emit("oauth_register", logging.WARNING, client_name=name, outcome="redirect_not_allowed", reason=problem)
                raise RegistrationError(
                    error="invalid_redirect_uri", error_description=f"Redirect address {problem}."
                )
        if await asyncio.to_thread(self.store.count_rows, "oauth_clients") >= self.max_clients:
            activity.emit("oauth_register", logging.ERROR, client_name=name, outcome="too_many_clients")
            raise RegistrationError(
                error="invalid_client_metadata", error_description="Too many registered clients. Try again later."
            )
        await asyncio.to_thread(
            self.store.put_json, "oauth_clients", "client_id", str(client_info.client_id),
            client_info.model_dump(mode="json"), "client_json",
        )
        activity.emit("oauth_register", client=str(client_info.client_id), client_name=name, outcome="ok")

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not platforms.enabled():
            activity.emit("oauth_authorize", logging.ERROR, client=str(client.client_id), outcome="no_platform_configured")
            raise RuntimeError(
                "No code host is set up: fill in the GitHub App (GITHUB_APP_SLUG, GITHUB_APP_CLIENT_ID, "
                "GITHUB_APP_CLIENT_SECRET), GitLab (GITLAB_CLIENT_ID, GITLAB_CLIENT_SECRET) or Bitbucket "
                "(BITBUCKET_CLIENT_ID, BITBUCKET_CLIENT_SECRET)."
            )

        state = secrets.token_urlsafe(32)
        scopes = params.scopes or ["github:read"]
        payload = {
            "client_id": str(client.client_id),
            "client_name": " ".join((client.client_name or "").split())[:80],  # shown on the consent page
            "redirect_uri": str(params.redirect_uri),
            "mcp_state": params.state,
            "code_challenge": params.code_challenge,
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": params.resource or f"{self.public_url}/mcp",
            "scopes": scopes,
        }
        hint = platforms.platform_from_resource(params.resource, self.public_url)
        if hint:
            payload["platform"] = hint  # the entry was made for this platform: it gets its own consent page
        await asyncio.to_thread(self.store.put_pending, state, payload, int(time.time()) + lifetimes.signin_seconds())
        activity.emit("oauth_authorize", client=str(client.client_id), client_name=payload["client_name"],
                      platform=hint or "choose", outcome="started")
        return f"{self.public_url}/oauth/{hint or 'choose'}/consent?state={state}"

    @staticmethod
    def _app_slug() -> str:
        """The App slug from GITHUB_APP_SLUG. Forgiving on purpose: a pasted address
        (https://github.com/settings/apps/<slug> or https://github.com/apps/<slug>) or quotes around it give the slug."""
        raw = os.getenv("GITHUB_APP_SLUG", "").strip().strip("\"'").strip()
        if "/" in raw:
            parts = [p for p in raw.split("?")[0].split("#")[0].split("/") if p and p not in ("installations", "new")]
            raw = parts[-1] if parts else ""
        return raw.lower()

    def _validate_github_app_config(self) -> tuple[str, str, str]:
        app_slug = self._app_slug()
        app_client_id = os.getenv("GITHUB_APP_CLIENT_ID", "").strip()
        app_client_secret = os.getenv("GITHUB_APP_CLIENT_SECRET", "").strip()
        if (not app_slug or not app_client_id or app_client_id == "Iv1.replace_me"
                or not app_client_secret or app_client_secret == "replace_me"):
            raise RuntimeError(
                "GitHub App setup requires GITHUB_APP_SLUG, GITHUB_APP_CLIENT_ID, and "
                "GITHUB_APP_CLIENT_SECRET."
            )
        return app_slug, app_client_id, app_client_secret

    def github_install_link(self) -> str | None:
        """The plain page where the user installs the App or changes its repositories (no handshake state)."""
        slug = self._app_slug()
        return f"https://github.com/apps/{slug}/installations/new" if slug else None

    def github_install_url(self, state: str) -> str:
        app_slug, _, _ = self._validate_github_app_config()
        return f"https://github.com/apps/{app_slug}/installations/new?{urlencode({'state': state})}"

    def github_authorize_url(self, state: str, switch: bool = False) -> str:
        _, app_client_id, _ = self._validate_github_app_config()
        callback = f"{self.public_url}/oauth/github/callback"
        return "https://github.com/login/oauth/authorize?" + urlencode(
            {"client_id": app_client_id, "redirect_uri": callback, "state": state,
             "scope": "offline_access", **({"prompt": "select_account"} if switch else {})}
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = await asyncio.to_thread(
            self.store.get_json, "oauth_codes", "code_hash", self.store.hash(authorization_code), "code_json")
        if not data or data["client_id"] != str(client.client_id) or data["expires_at"] < time.time():
            reason = "unknown_or_used" if not data else ("other_client" if data["client_id"] != str(client.client_id) else "expired")
            activity.emit("oauth_token", logging.WARNING, grant="authorization_code", client=str(client.client_id), outcome=reason)
            return None
        return AuthorizationCode.model_validate(data)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        data = await asyncio.to_thread(
            self.store.pop_json, "oauth_codes", "code_hash", self.store.hash(authorization_code.code), "code_json"
        )
        if not data:
            activity.emit("oauth_token", logging.WARNING, grant="authorization_code", client=str(client.client_id), outcome="already_used")
            raise TokenError(error="invalid_grant", error_description="Authorization code was already used.")
        consumed = AuthorizationCode.model_validate(data)
        if consumed.client_id != str(client.client_id) or not consumed.subject:
            activity.emit("oauth_token", logging.WARNING, grant="authorization_code", client=str(client.client_id), outcome="invalid")
            raise TokenError(error="invalid_grant", error_description="Authorization code is invalid.")
        tokens = await asyncio.to_thread(
            self._issue_tokens, client_id=str(client.client_id), subject=consumed.subject,
            scopes=consumed.scopes, resource=consumed.resource or f"{self.public_url}/mcp",
        )
        activity.emit("oauth_token", grant="authorization_code", client=str(client.client_id),
                      platform=platforms.platform_of(consumed.subject), user=activity.who(consumed.subject), outcome="issued")
        return tokens

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        found = await asyncio.to_thread(self.store.get_oauth_token, refresh_token)
        if not found:
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id), outcome="unknown_or_used")
            return None
        _, data, _, kind = found
        if kind != "refresh" or data["client_id"] != str(client.client_id):
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id),
                          outcome="not_a_refresh_token" if kind != "refresh" else "other_client")
            return None
        if data.get("expires_at") and data["expires_at"] < time.time():
            await asyncio.to_thread(self.store.remove_token, refresh_token)
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id),
                          user=activity.who(data.get("subject")), outcome="expired")
            return None
        return RefreshToken.model_validate(data)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        who = activity.who(refresh_token.subject)
        if refresh_token.client_id != str(client.client_id) or not refresh_token.subject:
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id), user=who, outcome="invalid")
            raise TokenError(error="invalid_grant", error_description="Refresh token is invalid.")
        if not await asyncio.to_thread(self.store.get_github_connection, refresh_token.subject):
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id), user=who,
                          platform=platforms.platform_of(refresh_token.subject), outcome="platform_connection_gone")
            raise TokenError(error="invalid_grant", error_description="GitHub connection is no longer available.")
        found = await asyncio.to_thread(self.store.pop_oauth_token, refresh_token.token)
        if not found:
            activity.emit("oauth_token", logging.WARNING, grant="refresh_token", client=str(client.client_id), user=who, outcome="already_used")
            raise TokenError(error="invalid_grant", error_description="Refresh token was already used.")
        await asyncio.to_thread(self.store.revoke_family, found[2])
        tokens = await asyncio.to_thread(
            self._issue_tokens, client_id=str(client.client_id), subject=refresh_token.subject,
            scopes=scopes or refresh_token.scopes,
            resource=refresh_token.resource or f"{self.public_url}/mcp",
        )
        activity.emit("oauth_token", grant="refresh_token", client=str(client.client_id), user=who, outcome="issued")
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = await asyncio.to_thread(self.store.get_oauth_token, token)
        if not found:
            activity.emit("access_token", logging.WARNING, outcome="unknown")  # a 401 the tool sees: revoked, wiped or never issued
            return None
        _, data, _, kind = found
        if kind != "access" or data.get("expires_at", 0) < time.time():
            activity.emit("access_token", logging.WARNING, client=data.get("client_id"), user=activity.who(data.get("subject")),
                          outcome="not_an_access_token" if kind != "access" else "expired")
            return None
        return AccessToken.model_validate(data)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        found = await asyncio.to_thread(self.store.get_oauth_token, token.token)
        if found:
            await asyncio.to_thread(self.store.revoke_family, found[2])
        activity.emit("oauth_revoke", client=token.client_id, user=activity.who(token.subject), outcome="revoked" if found else "unknown")

    def complete_github_authorization(
        self, pending: dict[str, Any], github_subject: str
    ) -> str:
        code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=code,
            scopes=pending["scopes"],
            expires_at=time.time() + lifetimes.auth_code_seconds(),
            client_id=pending["client_id"],
            code_challenge=pending["code_challenge"],
            redirect_uri=pending["redirect_uri"],
            redirect_uri_provided_explicitly=pending["redirect_uri_provided_explicitly"],
            resource=pending["resource"],
            subject=github_subject,
        )
        self.store.put_json(
            "oauth_codes", "code_hash", self.store.hash(code),
            auth_code.model_dump(mode="json"), "code_json",
        )
        return construct_redirect_uri(
            pending["redirect_uri"], code=code, state=pending.get("mcp_state")
        )

    @staticmethod
    def complete_github_authorization_error(pending: dict[str, Any], error: str) -> str:
        return construct_redirect_uri(
            pending["redirect_uri"],
            error="access_denied" if error else "server_error",
            state=pending.get("mcp_state"),
        )

    def _issue_tokens(
        self, client_id: str, subject: str, scopes: list[str], resource: str | None
    ) -> OAuthToken:
        now = int(time.time())
        family_id = secrets.token_urlsafe(24)
        access_value = secrets.token_urlsafe(40)
        refresh_value = secrets.token_urlsafe(40)
        access = AccessToken(
            token=access_value, client_id=client_id, scopes=scopes,
            expires_at=now + lifetimes.access_token_seconds(), resource=resource, subject=subject,
        )
        refresh = RefreshToken(
            token=refresh_value, client_id=client_id, scopes=scopes,
            expires_at=now + lifetimes.refresh_token_seconds(), resource=resource, subject=subject,
        )
        self.store.put_oauth_token(access_value, "access", access.model_dump(mode="json"), family_id)
        self.store.put_oauth_token(refresh_value, "refresh", refresh.model_dump(mode="json"), family_id)
        return OAuthToken(
            access_token=access_value,
            token_type="Bearer",
            expires_in=lifetimes.access_token_seconds(),
            refresh_token=refresh_value,
            scope=" ".join(scopes),
        )


async def exchange_github_code(
    code: str, callback_url: str
) -> tuple[str, str, str, str | None, int | None]:
    """Exchange GitHub App OAuth code and return user/token details."""
    client_id = os.getenv("GITHUB_APP_CLIENT_ID", "").strip()
    client_secret = os.getenv("GITHUB_APP_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret or client_secret == "replace_me":
        raise RuntimeError("GitHub App credentials are not configured.")
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, verify=platforms.SSL_CONTEXT) as client:
        response = await client.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={"client_id": client_id, "client_secret": client_secret,
                  "code": code, "redirect_uri": callback_url},
        )
        response.raise_for_status()
        result = response.json()
        if result.get("error") or not result.get("access_token"):
            raise RuntimeError("GitHub did not return an access token.")
        access = result["access_token"]
        profile_response = await client.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {access}", "Accept": "application/vnd.github+json"},
        )
        profile_response.raise_for_status()
        profile = profile_response.json()
        expires_at = int(time.time()) + int(result["expires_in"]) if result.get("expires_in") else None
        return (
            str(profile["id"]), str(profile["login"]), access,
            result.get("refresh_token"), expires_at,
        )
