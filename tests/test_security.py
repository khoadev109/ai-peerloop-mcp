"""Tests of the hardening: redirect allowlist, consent page + CSRF, browser binding, rate limits, log redaction.

The OAuth flow is walked end to end with a TestClient; GitHub is replaced by a stub, nothing reaches the network.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import support  # noqa: F401  (sets the environment: it must come before the service is imported)

from starlette.testclient import TestClient  # noqa: E402

from peerloop_mcp import security, server  # noqa: E402

LOCAL = "http://127.0.0.1:53682/callback"
VERIFIER = "v" * 64


def challenge(verifier: str = VERIFIER) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class RedirectAllowlistTests(unittest.TestCase):
    def test_what_a_coding_tool_really_uses_is_allowed(self):
        for uri in (
            "http://127.0.0.1:53682/callback", "http://localhost:8080/oauth/callback", "http://[::1]:9000/cb",
            "http://localhost/cb", "https://claude.ai/api/mcp/auth_callback", "https://chatgpt.com/connector_platform_oauth_redirect",
        ):
            self.assertIsNone(security.redirect_uri_problem(uri), uri)

    def test_everything_else_is_refused(self):
        for uri in (
            "https://evil.example/cb", "http://evil.example/cb", "http://localhost.evil.com/cb",
            "http://127.0.0.1@evil.com/cb", "https://claude.ai.evil.com/cb", "https://claude.ai@evil.com/cb",
            "javascript:alert(1)", "data:text/html,<script>1</script>", "file:///etc/passwd",
            "http://127.0.0.1:53682/cb#fragment", "http://127.0.0.1:99999/cb", "unknown-app://x/cb", "", "/relative",
            "http://0.0.0.0:8000/cb", "http://127.0.0.2:8000/cb",
        ):
            self.assertIsNotNone(security.redirect_uri_problem(uri), f"{uri!r} must be refused")

    def test_cursor_works_without_any_setting(self):
        with mock.patch.dict(os.environ, {"PEERLOOP_ALLOWED_REDIRECT_SCHEMES": ""}):
            self.assertIsNone(security.redirect_uri_problem("cursor://anysphere.cursor-retrieval/oauth/user-x/callback"))

    def test_a_site_owner_can_add_hosts_and_schemes_but_never_a_dangerous_one(self):
        with mock.patch.dict(os.environ, {
            "PEERLOOP_ALLOWED_REDIRECT_HOSTS": "Tools.Example.com", "PEERLOOP_ALLOWED_REDIRECT_SCHEMES": "cursor, javascript",
        }):
            self.assertIsNone(security.redirect_uri_problem("https://tools.example.com/cb"))
            self.assertIsNotNone(security.redirect_uri_problem("https://example.com/cb"), "exact host, no suffix match")
            self.assertIsNone(security.redirect_uri_problem("cursor://anysphere.cursor/cb"))
            self.assertIsNotNone(security.redirect_uri_problem("javascript:alert(1)"), "never, even when listed")


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.http = TestClient(server.build_app(), base_url="http://localhost:8000")

    def register(self, uris, name="probe"):
        return self.http.post("/register", json={
            "client_name": name, "redirect_uris": uris, "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"})

    def test_an_unknown_address_cannot_be_registered(self):
        for uri in ("https://evil.example/cb", "http://evil.example/cb", "javascript:alert(1)"):
            response = self.register([uri])
            self.assertEqual(response.status_code, 400, uri)
            self.assertEqual(response.json()["error"], "invalid_redirect_uri")

    def test_one_bad_address_in_a_list_refuses_the_whole_registration(self):
        self.assertEqual(self.register([LOCAL, "https://evil.example/cb"]).status_code, 400)

    def test_a_local_address_is_registered(self):
        self.assertEqual(self.register([LOCAL]).status_code, 201)

    def test_a_client_registered_before_the_allowlist_is_not_trusted(self):
        data = {"client_id": "legacy-1", "redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        server.STORE.put_json("oauth_clients", "client_id", "legacy-1", data, "client_json")
        import asyncio
        self.assertIsNone(asyncio.run(server.OAUTH.get_client("legacy-1")))

    def test_the_number_of_clients_is_capped(self):
        before = server.OAUTH.max_clients
        server.OAUTH.max_clients = server.STORE.count_rows("oauth_clients")
        try:
            response = self.register([LOCAL])
        finally:
            server.OAUTH.max_clients = before
        self.assertEqual(response.status_code, 400)
        self.assertIn("Too many", response.json()["error_description"])


class ConsentFlowTests(unittest.TestCase):
    """What a coding tool starts, what the user sees and clicks, and what comes back."""

    def setUp(self):
        self.http = TestClient(server.build_app(), base_url="http://localhost:8000")

    def start(self, name="Claude Code"):
        client = self.http.post("/register", json={
            "client_name": name, "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}).json()
        self.client_id = client["client_id"]
        response = self.http.get("/authorize", params={
            "response_type": "code", "client_id": self.client_id, "redirect_uri": LOCAL, "code_challenge": challenge(),
            "code_challenge_method": "S256", "scope": "github:read", "state": "tool-state"}, follow_redirects=False)
        self.assertEqual(response.status_code, 302, response.text)
        return response.headers["location"]

    def open_consent(self, name="Claude Code"):
        location = self.start(name)
        self.assertIn("/oauth/choose/consent?state=", location)
        page = self.http.get(location)
        self.assertEqual(page.status_code, 200)
        state = location.split("state=")[1]
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        return state, csrf, page

    def post(self, state, csrf, action, **kwargs):
        return self.http.post("/oauth/choose/consent", data={"state": state, "csrf": csrf, "action": action},
                              follow_redirects=False, **kwargs)

    def test_the_mcp_endpoint_asks_for_a_token_and_says_where_to_get_one(self):
        response = self.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                                  headers={"Accept": "application/json, text/event-stream"})
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata", response.headers["www-authenticate"])

    def test_the_consent_page_says_who_asks_and_where_the_answer_goes(self):
        _, _, page = self.open_consent("Claude Code")
        for text in ("Claude Code", LOCAL, "<dt>Access</dt><dd><code>read-only</code>", "Continue with GitHub", "Use a different account",
                     "Cancel", "Contents", "Issues", "Checks"):
            self.assertIn(text, page.text)
        self.assertIn('method="post"', page.text)
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])

    def test_a_client_name_cannot_inject_html(self):
        _, _, page = self.open_consent('<script>alert("x")</script><img src=x onerror=1>')
        self.assertNotIn("<script>alert", page.text)
        self.assertNotIn("<img src=x", page.text)
        self.assertIn("&lt;script&gt;", page.text)

    def test_get_routes_that_used_to_skip_the_page_are_gone(self):
        state, _, _ = self.open_consent()
        for path in ("/oauth/github/start", "/oauth/github/install"):
            self.assertEqual(self.http.get(path, params={"state": state}, follow_redirects=False).status_code, 404)

    def test_the_consent_choice_needs_the_csrf_token_of_the_page(self):
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post(state, "", "start").status_code, 403)
        self.assertEqual(self.post(state, "guess", "start").status_code, 403)
        fresh = TestClient(server.build_app(), base_url="http://localhost:8000")  # another browser: no cookie
        other = fresh.post("/oauth/choose/consent", data={"state": state, "csrf": csrf, "action": "start"}, follow_redirects=False)
        self.assertEqual(other.status_code, 403)
        self.assertIsNotNone(server.STORE.get_pending(state, int(time.time())), "refusals leave the request alone")

    def test_a_form_posted_from_another_site_is_refused(self):
        state, csrf, _ = self.open_consent()
        response = self.post(state, csrf, "start", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.post(state, csrf, "start", headers={"Origin": "http://localhost:8000"}).status_code, 303)

    def test_the_consent_page_lets_the_browser_send_its_origin(self):
        """`no-referrer` makes browsers send `Origin: null` on the form POST, which the check refuses: the user's own click."""
        state, csrf, _ = self.open_consent()
        page = self.http.get("/oauth/choose/consent", params={"state": state})
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        self.assertEqual(self.post(state, csrf, "start", headers={"Origin": "null"}).status_code, 403, "a real null origin stays refused")

    def test_a_pasted_address_or_quotes_in_the_app_slug_still_give_the_slug(self):
        provider = server.OAUTH
        for raw in ("ai-peerloop", '"ai-peerloop"', "https://github.com/settings/apps/ai-peerloop",
                    "https://github.com/settings/apps/ai-peerloop\"", "https://github.com/apps/ai-peerloop/installations/new?x=1", "AI-Peerloop"):
            with mock.patch.dict(os.environ, {"GITHUB_APP_SLUG": raw}):
                self.assertEqual(provider.github_install_link(), "https://github.com/apps/ai-peerloop/installations/new", raw)

    def test_install_and_start_send_the_user_to_github(self):
        state, csrf, _ = self.open_consent()
        install = self.post(state, csrf, "install")
        self.assertEqual(install.status_code, 303)
        self.assertEqual(install.headers["location"].split("?")[0], "https://github.com/apps/peerloop-test/installations/new")
        state, csrf, _ = self.open_consent()
        start = self.post(state, csrf, "start")
        self.assertTrue(start.headers["location"].startswith("https://github.com/login/oauth/authorize?client_id=Iv1.test"))
        self.assertIn("peerloop_flow=", start.headers["set-cookie"])
        self.assertIn("HttpOnly", start.headers["set-cookie"])

    def test_cancel_sends_access_denied_to_the_tool_and_ends_the_request(self):
        state, csrf, _ = self.open_consent()
        response = self.post(state, csrf, "deny")
        query = parse_qs(urlsplit(response.headers["location"]).query)
        self.assertEqual(response.headers["location"].split("?")[0], LOCAL)
        self.assertEqual((query["error"], query["state"]), (["access_denied"], ["tool-state"]))
        self.assertIsNone(server.STORE.get_pending(state, int(time.time())))

    def test_a_bad_or_expired_state_is_refused(self):
        self.assertEqual(self.http.get("/oauth/choose/consent", params={"state": "bogus"}).status_code, 400)
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post("bogus", csrf, "start").status_code, 400)
        self.assertEqual(self.post(state, csrf, "something-else").status_code, 400)

    def test_the_github_callback_only_works_in_the_browser_that_confirmed(self):
        state, csrf, _ = self.open_consent()
        callback = {"state": state, "code": "gh-code"}
        stranger = TestClient(server.build_app(), base_url="http://localhost:8000")
        self.assertEqual(stranger.get("/oauth/github/callback", params=callback, follow_redirects=False).status_code, 400)
        self.assertEqual(self.http.get("/oauth/github/callback", params=callback, follow_redirects=False).status_code, 400,
                         "no confirmation yet in this browser either")
        self.assertIsNotNone(server.STORE.get_pending(state, int(time.time())), "a refused callback keeps the request")

    def test_the_whole_connection_then_the_token_with_pkce(self):
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post(state, csrf, "start").status_code, 303)
        github_user = ("4242", "khoa", "gho_access", "ghr_refresh", int(time.time()) + 3600)

        async def fake_exchange(code, callback_url):
            return github_user

        async def installed(_token):
            return [{"account": "khoa", "repository_selection": "all", "repositories": []}]

        with mock.patch.object(server, "exchange_github_code", fake_exchange), \
                mock.patch.object(server, "_installations_overview", installed):
            back = self.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code"}, follow_redirects=False)
        self.assertEqual(back.status_code, 307)
        target = urlsplit(back.headers["location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", LOCAL)
        query = parse_qs(target.query)
        self.assertEqual(query["state"], ["tool-state"])
        self.assertIn("peerloop_flow=", back.headers["set-cookie"])
        self.assertIn("Max-Age=0", back.headers["set-cookie"], "the browser binding is dropped once it did its job")
        self.assertEqual(server.STORE.get_github_connection("4242")["login"], "khoa")

        token_url, form = "/token", {
            "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": LOCAL,
            "client_id": self.client_id, "code_verifier": VERIFIER}
        wrong = self.http.post(token_url, data={**form, "code_verifier": "w" * 64})
        self.assertEqual(wrong.status_code, 400, "PKCE: a wrong verifier does not get a token")
        good = self.http.post(token_url, data=form)
        self.assertEqual(good.status_code, 200, good.text)
        self.assertTrue(good.json()["access_token"])
        self.assertEqual(self.http.post(token_url, data=form).status_code, 400, "an authorization code works once")

        import asyncio
        first = good.json()
        self.assertIsNotNone(asyncio.run(server.OAUTH.load_access_token(first["access_token"])), "the new token is valid")
        self.assertIsNone(asyncio.run(server.OAUTH.load_access_token(first["refresh_token"])), "a refresh token is no access token")
        refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": self.client_id}
        renewed = self.http.post(token_url, data=refresh)
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertNotEqual(renewed.json()["access_token"], first["access_token"])
        self.assertEqual(self.http.post(token_url, data=refresh).status_code, 400, "a refresh token works once")
        self.assertIsNone(asyncio.run(server.OAUTH.load_access_token(first["access_token"])), "the old family is revoked")
        server.STORE.delete_github_connection("4242")

    def test_signed_in_without_the_app_installed_goes_to_the_install_page_once(self):
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post(state, csrf, "start").status_code, 303)
        github_user = ("4343", "nokhoa", "gho_x", "ghr_x", int(time.time()) + 3600)
        calls = {"n": 0}

        async def fake_exchange(code, callback_url):
            return github_user

        async def nowhere(_token):
            calls["n"] += 1
            return []

        with mock.patch.object(server, "exchange_github_code", fake_exchange), \
                mock.patch.object(server, "_installations_overview", nowhere):
            first = self.http.get("/oauth/github/callback", params={"state": state, "code": "c1"}, follow_redirects=False)
            self.assertEqual(urlsplit(first.headers["location"]).path, "/apps/peerloop-test/installations/new")
            self.assertEqual(urlsplit(first.headers["location"]).netloc, "github.com")
            self.assertEqual(parse_qs(urlsplit(first.headers["location"]).query)["state"], [state])
            self.assertIsNotNone(server.STORE.get_pending(state, int(time.time())), "the request waits for the install")
            # GitHub sends the user back to the Setup URL, which signs in again; the second callback must not loop.
            setup = self.http.get("/oauth/github/installed", params={"state": state, "installation_id": "1", "setup_action": "install"},
                                  follow_redirects=False)
            self.assertEqual(urlsplit(setup.headers["location"]).path, "/login/oauth/authorize")
            second = self.http.get("/oauth/github/callback", params={"state": state, "code": "c2"}, follow_redirects=False)
        self.assertEqual(second.status_code, 307, "back to the coding tool, not to the install page again")
        self.assertEqual(calls["n"], 1, "the installation is checked once per connection")
        server.STORE.delete_github_connection("4343")

    def test_installed_on_selected_repositories_only_shows_them_with_a_manage_link_then_continues(self):
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post(state, csrf, "start").status_code, 303)
        github_user = ("4444", "partial", "gho_p", "ghr_p", int(time.time()) + 3600)

        async def fake_exchange(code, callback_url):
            return github_user

        async def partial(_token):
            return [{"account": "khoadev109", "repository_selection": "selected", "repositories": ["khoadev109/real-estate-agent"],
                     "truncated": False, "manage_url": "https://github.com/settings/installations/9"},
                    {"account": "evil", "repository_selection": "selected", "repositories": ["<b>x</b>"],
                     "manage_url": "javascript:alert(1)"}]

        with mock.patch.object(server, "exchange_github_code", fake_exchange), \
                mock.patch.object(server, "_installations_overview", partial):
            page = self.http.get("/oauth/github/callback", params={"state": state, "code": "c"}, follow_redirects=False)
        self.assertEqual(page.status_code, 200, "a page, not a redirect: the user sees what Peerloop can read")
        self.assertIn("khoadev109/real-estate-agent", page.text)
        self.assertIn('href="https://github.com/settings/installations/9"', page.text)
        self.assertNotIn("javascript:", page.text, "only github.com addresses become links")
        self.assertNotIn("<b>x</b>", page.text)
        new_csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        post = lambda **kw: self.http.post("/oauth/github/continue", data={"state": state, "csrf": new_csrf, "action": "continue"},
                                           follow_redirects=False, **kw)
        self.assertEqual(post(headers={"Origin": "http://evil.example"}).status_code, 403)
        done = post()
        self.assertEqual(done.status_code, 303)
        self.assertEqual(done.headers["location"].split("?")[0], LOCAL)
        self.assertIn("code=", done.headers["location"])
        self.assertIn(post().status_code, {400, 403}, "the request is spent: the same page cannot be used twice")
        server.STORE.delete_github_connection("4444")

    def test_repositories_page_names_the_account_refreshes_checks_a_repository_and_can_switch_account(self):
        state, csrf, _ = self.open_consent()
        self.assertEqual(self.post(state, csrf, "start").status_code, 303)

        async def fake_exchange(code, callback_url):
            return ("4545", "ndkien10916", "gho_r", "ghr_r", int(time.time()) + 3600)

        listing = {"now": [{"account": "ndkien10916", "repository_selection": "selected", "repositories": ["ndkien10916/real-estate-api"],
                            "manage_url": "https://github.com/settings/installations/9"}]}

        async def overview(_token):
            return listing["now"]

        readable = {"ndkien10916/real-estate-front-site": False}

        class FakeClient:
            def __init__(self, token):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get_repository(self, owner, repo):
                if not readable.get(f"{owner}/{repo}"):
                    error = server.GitHubAPIError("not found")
                    error.status = 404
                    raise error
                return {}

        with mock.patch.object(server, "exchange_github_code", fake_exchange),                 mock.patch.object(server, "_installations_overview", overview),                 mock.patch.object(server, "GitHubClient", FakeClient):
            page = self.http.get("/oauth/github/callback", params={"state": state, "code": "c"}, follow_redirects=False)
            self.assertIn("ndkien10916</strong>", page.text.split("<ul>")[0], "the signed-in account is named in the title")
            self.assertIn("Choose repositories on GitHub", page.text)
            new_csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            send = lambda action, **extra: self.http.post(
                "/oauth/github/continue", data={"state": state, "csrf": new_csrf, "action": action, **extra}, follow_redirects=False)

            missing = send("refresh", repo="https://github.com/ndkien10916/real-estate-front-site")
            self.assertEqual(missing.status_code, 200)
            self.assertIn("cannot read", missing.text)
            self.assertIn('value="ndkien10916/real-estate-front-site"', missing.text, "what the user typed stays in the box")

            readable["ndkien10916/real-estate-front-site"] = True  # the user pressed Save on GitHub
            listing["now"] = [{"account": "ndkien10916", "repository_selection": "all", "repositories": []}]
            found = send("refresh", repo="ndkien10916/real-estate-front-site")
            self.assertEqual(found.status_code, 200, "the page can be refreshed any number of times")
            self.assertIn("✔", found.text)
            self.assertIn("all repositories", found.text)

            bad = send("refresh", repo="not a repo!!<script>")
            self.assertNotIn("<script>", bad.text)
            self.assertIn("owner/name", bad.text)

            steps = send("switch")  # the one page first, request still alive
            self.assertEqual(steps.status_code, 200)
            self.assertIn("https://github.com/logout", steps.text)
            self.assertIn('value="switch_go"', steps.text)
            switched = send("switch_go")
            self.assertEqual(switched.status_code, 303)
            self.assertIn("prompt=select_account", switched.headers["location"])
            self.assertEqual(send("refresh").status_code, 200, "still not spent by refresh or switch")

            done = send("continue")
        self.assertEqual(done.status_code, 303)
        self.assertIn("code=", done.headers["location"])
        self.assertIn(send("continue").status_code, {400, 403})
        server.STORE.delete_github_connection("4545")

    def test_an_install_started_on_github_directly_ends_on_a_friendly_page(self):
        done = self.http.get("/oauth/github/installed", params={"installation_id": "1", "setup_action": "install"}, follow_redirects=False)
        self.assertEqual(done.status_code, 200)
        self.assertIn("is installed", done.text)
        bad = self.http.get("/oauth/github/installed", params={"state": "bogus", "installation_id": "1", "setup_action": "install"})
        self.assertEqual(bad.status_code, 400, "a state we do not know is still refused")
        self.assertEqual(self.http.get("/oauth/github/installed", params={"installation_id": "x"}).status_code, 400)

    def test_the_authorization_server_metadata_is_also_served_with_the_resource_path(self):
        plain = self.http.get("/.well-known/oauth-authorization-server")
        self.assertEqual(plain.status_code, 200)
        for platform in ("github", "gitlab", "bitbucket"):
            inserted = self.http.get(f"/.well-known/oauth-authorization-server/mcp/{platform}")
            self.assertEqual(inserted.status_code, 200, platform)
            self.assertEqual(inserted.json(), plain.json())

    def test_authorize_without_a_code_challenge_is_refused(self):
        self.start()
        response = self.http.get("/authorize", params={
            "response_type": "code", "client_id": self.client_id, "redirect_uri": LOCAL, "state": "x"}, follow_redirects=False)
        self.assertNotIn("/oauth/choose/consent", response.headers.get("location", ""))


class McpEndpointTests(unittest.TestCase):
    """The MCP endpoint itself, with a real token from the flow: this needs the lifespan of the MCP session manager."""

    def test_a_token_from_the_flow_opens_the_mcp_endpoint(self):
        client_info = {"client_id": "mcp-client", "redirect_uris": [LOCAL], "token_endpoint_auth_method": "none",
                       "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        server.STORE.put_json("oauth_clients", "client_id", "mcp-client", client_info, "client_json")
        server.STORE.save_github_connection("808", "lin", "gho_a", "ghr_r", int(time.time()) + 3600, int(time.time()))
        issued = server.OAUTH._issue_tokens("mcp-client", "808", ["github:read"], f"{server.PUBLIC_URL}/mcp")
        headers = {"Authorization": f"Bearer {issued.access_token}", "Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}

        def rpc(http, body, extra=None):
            response = http.post("/mcp", json=body, headers={**headers, **(extra or {})})
            text = response.text
            data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
            return response, json.loads(data[-1] if data else text or "null")

        with TestClient(server.build_app(), base_url="http://localhost:8000") as http:
            response, init = rpc(http, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(init["result"]["serverInfo"]["name"], "Peerloop MCP")
            session = {"mcp-session-id": response.headers["mcp-session-id"]}
            http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers={**headers, **session})
            _, tools = rpc(http, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
            self.assertEqual(len(tools["result"]["tools"]), 18)
            _, call = rpc(http, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "disconnect_github", "arguments": {}}}, session)
            self.assertFalse(call["result"].get("isError"), call)
        self.assertIsNone(server.STORE.get_github_connection("808"), "the token's subject reached the tool")


class RateLimitTests(unittest.TestCase):
    def app(self, *rules):
        return TestClient(server.build_app(rate_rules=list(rules)), base_url="http://localhost:8000")

    def test_registration_is_limited_per_address(self):
        http = self.app(security.Rule("register", "/register", 3, 3600, method="POST"))
        body = {"client_name": "x", "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none"}
        self.assertEqual([http.post("/register", json=body).status_code for _ in range(3)], [201, 201, 201])
        blocked = http.post("/register", json=body)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["error"], "rate_limited")
        self.assertGreaterEqual(int(blocked.headers["retry-after"]), 1)

    def test_a_limit_applies_to_its_own_route_only(self):
        http = self.app(security.Rule("github", "/oauth/github", 2, 60))
        self.assertEqual([http.get("/oauth/github/consent", params={"state": "x"}).status_code for _ in range(3)], [400, 400, 429])
        self.assertEqual(http.get("/.well-known/oauth-authorization-server").status_code, 200)

    def test_the_window_slides(self):
        clock = [0.0]
        limiter = security.RateLimiter(clock=lambda: clock[0])
        rule = security.Rule("r", "/x", 2, 10)
        self.assertEqual([limiter.check(rule, "1.1.1.1") for _ in range(2)], [0.0, 0.0])
        self.assertGreater(limiter.check(rule, "1.1.1.1"), 0)
        self.assertEqual(limiter.check(rule, "2.2.2.2"), 0.0, "another address has its own count")
        clock[0] = 10.5
        self.assertEqual(limiter.check(rule, "1.1.1.1"), 0.0)

    def test_an_oversized_registration_body_is_refused(self):
        http = self.app(security.Rule("register", "/register", 100, 60, method="POST", max_body=1024))
        response = http.post("/register", content=b"x" * 5000, headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 413)

    def test_an_oversized_body_without_content_length_is_refused_too(self):
        """A body sent in chunks has no Content-Length: the cap must still hold (it used to read it all)."""
        http = self.app(security.Rule("register", "/register", 100, 60, method="POST", max_body=1024))

        def chunks():
            for _ in range(10):
                yield b"x" * 500
        response = http.post("/register", content=chunks(), headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 413)

    def test_a_small_body_sent_in_chunks_reaches_the_service_intact(self):
        http = self.app(security.Rule("register", "/register", 100, 60, method="POST", max_body=64 * 1024))
        body = json.dumps({"client_name": "x", "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
                           "response_types": ["code"], "token_endpoint_auth_method": "none"}).encode()

        def chunks():
            yield body[:20]
            yield body[20:]
        response = http.post("/register", content=chunks(), headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 201, response.text)

    def test_a_chunked_body_counts_against_the_rate_limit_before_it_is_read(self):
        http = self.app(security.Rule("register", "/register", 1, 60, method="POST", max_body=1024))

        def chunks():
            yield b"{}"
        statuses = [http.post("/register", content=chunks(), headers={"Content-Type": "application/json"}).status_code
                    for _ in range(2)]
        self.assertEqual(statuses[1], 429)

    def test_a_registration_that_is_not_json_is_a_400_not_a_500(self):
        http = self.app(security.Rule("register", "/register", 100, 60, method="POST", max_body=64 * 1024))
        for content in (b"not json", bytes([0xFF, 0xFE, 0x00]) + b"bad utf8", b""):
            with self.subTest(content=content):
                response = http.post("/register", content=content, headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["error"], "invalid_client_metadata")

    def test_the_default_rules_cover_the_public_routes(self):
        names = {rule.name for rule in security.default_rules()}
        self.assertLessEqual({"register", "token", "authorize", "github-oauth", "mcp"}, names)


class LogRedactionTests(unittest.TestCase):
    def record(self, path):
        return logging.LogRecord("uvicorn.access", logging.INFO, "x", 1, '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1:1", "GET", path, "1.1", 302), None)

    def test_oauth_codes_and_states_never_reach_the_access_log(self):
        record = self.record("/oauth/github/callback?code=SECRETCODE&state=SECRETSTATE")
        self.assertTrue(security.RedactQueryFilter().filter(record))
        line = record.getMessage()
        self.assertNotIn("SECRETCODE", line)
        self.assertNotIn("SECRETSTATE", line)
        self.assertIn("/oauth/github/callback?[redacted]", line)

    def test_a_path_without_a_query_is_left_alone(self):
        record = self.record("/mcp")
        security.RedactQueryFilter().filter(record)
        self.assertIn('"GET /mcp HTTP/1.1"', record.getMessage())

    def test_the_server_uses_the_filter_on_uvicorn_access_logs(self):
        config = security.uvicorn_log_config()
        self.assertEqual(config["handlers"]["access"]["filters"], ["redact_query"])
        self.assertTrue(config["filters"]["redact_query"]["()"].endswith("RedactQueryFilter"))

    def test_http_client_logs_are_quiet(self):
        security.quiet_client_logs()
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)


if __name__ == "__main__":
    unittest.main()


class ClientHangupLogTests(unittest.TestCase):
    def _record(self, exc):
        try:
            raise exc
        except Exception:
            import sys
            return logging.LogRecord("asyncio", logging.ERROR, __file__, 1, "Exception in callback", (), sys.exc_info())

    def test_connection_reset_is_dropped_but_other_errors_stay(self):
        f = security.DropClientHangups()
        self.assertFalse(f.filter(self._record(ConnectionResetError(10054, "forcibly closed"))))
        self.assertFalse(f.filter(self._record(ConnectionAbortedError())))
        self.assertTrue(f.filter(self._record(ValueError("a real bug"))))
        self.assertTrue(f.filter(logging.LogRecord("asyncio", logging.WARNING, __file__, 1, "no exception", (), None)))

    def test_quiet_client_logs_installs_the_filter_once(self):
        log = logging.getLogger("asyncio")
        before = list(log.filters)
        try:
            security.quiet_client_logs()
            security.quiet_client_logs()
            self.assertEqual(sum(isinstance(x, security.DropClientHangups) for x in log.filters), 1)
        finally:
            log.filters[:] = before
