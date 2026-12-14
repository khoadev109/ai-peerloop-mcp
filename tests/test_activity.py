"""Tests of the activity log (activity.py): what is written for a tool call and an OAuth step, and what never is.

Run:  uv run python -m unittest discover -s tests -v
"""

from __future__ import annotations

import logging
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import support  # noqa: F401  (sets the environment: it must come before the service is imported)

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from peerloop_mcp import activity, security, server  # noqa: E402
from peerloop_mcp.github_api import GitHubAPIError, GitHubClient  # noqa: E402


class LineTests(unittest.TestCase):
    def test_a_line_is_key_value_pairs_and_leaves_out_none(self):
        self.assertEqual(activity.line("tool", tool="get_issue", ms=12, reason=None), "event=tool tool=get_issue ms=12")

    def test_a_value_with_spaces_or_quotes_is_quoted_and_a_newline_cannot_split_the_record(self):
        out = activity.line("x", reason='bad "thing"\nsecond line')
        self.assertNotIn("\n", out)
        self.assertIn('reason="bad \\"thing\\" second line"', out)

    def test_a_long_value_is_cut(self):
        self.assertLess(len(activity.line("x", reason="a" * 1000)), 200)

    def test_the_user_is_a_short_hash_never_the_subject(self):
        self.assertEqual(len(activity.who("12345")), 8)
        self.assertNotIn("12345", activity.who("12345"))
        self.assertEqual(activity.who("12345"), activity.who("12345"))
        self.assertEqual(activity.who(None), "-")


class ToolLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        token = SimpleNamespace(subject="gitlab:77", client_id="client-abc")
        patcher = mock.patch.object(server, "get_access_token", return_value=token)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(server, "_subject", return_value="gitlab:77")
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, handler):
        @asynccontextmanager
        async def fake_client():
            async with GitHubClient("t", transport=httpx.MockTransport(handler)) as client:
                yield client
        patcher = mock.patch.object(server, "_client", fake_client)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_good_call_logs_tool_platform_user_client_outcome_and_time_but_no_repository(self):
        self.use(lambda request: httpx.Response(200, json={"full_name": "secret-owner/secret-repo", "default_branch": "main", "private": True, "html_url": "u"}))
        with self.assertLogs("peerloop", "INFO") as logs:
            await server.mcp.call_tool("get_repository", {"owner": "secret-owner", "repo": "secret-repo"})
        text = "\n".join(logs.output)
        for part in ("event=tool", "tool=get_repository", "platform=gitlab", f"user={activity.who('gitlab:77')}",
                     "client=client-abc", "outcome=ok", "ms="):
            self.assertIn(part, text)
        self.assertNotIn("secret-owner", text)
        self.assertNotIn("secret-repo", text)
        self.assertNotIn("gitlab:77", text)

    async def test_a_platform_error_is_a_warning_with_the_reason_shown_to_the_caller(self):
        self.use(lambda request: httpx.Response(404, json={"message": "Not Found"}))
        with self.assertLogs("peerloop", "INFO") as logs:
            with self.assertRaises(ToolError):
                await server.mcp.call_tool("get_repository", {"owner": "o", "repo": "r"})
        self.assertTrue(any("outcome=platform_error" in line and line.startswith("WARNING") for line in logs.output))

    async def test_a_github_404_on_another_accounts_repository_tells_the_user_to_switch_account(self):
        self.use(lambda request: httpx.Response(404, json={"message": "Not Found"}))
        with mock.patch.object(server, "STORE") as store, \
                mock.patch.object(server.OAUTH, "github_install_link", return_value="https://github.com/apps/x/installations/new"):
            store.get_github_connection.return_value = {"login": "account-a"}
            with self.assertRaises(ToolError) as caught:
                await server.mcp.call_tool("get_repository", {"owner": "account-b", "repo": "r"})
        text = str(caught.exception)
        for part in ("'account-a'", "'account-b'", "`disconnect`", "Use a different account", "installations/new"):
            self.assertIn(part, text)

    async def test_a_github_404_on_the_linked_accounts_own_repository_keeps_the_install_hint(self):
        self.use(lambda request: httpx.Response(404, json={"message": "Not Found"}))
        with mock.patch.object(server, "STORE") as store, \
                mock.patch.object(server.OAUTH, "github_install_link", return_value="https://github.com/apps/x/installations/new"):
            store.get_github_connection.return_value = {"login": "Account-A"}
            with self.assertRaises(ToolError) as caught:
                await server.mcp.call_tool("get_repository", {"owner": "account-a", "repo": "r"})
        text = str(caught.exception)
        self.assertIn("probably not installed on its owner", text)
        self.assertNotIn("Use a different account", text)

    async def test_a_platform_error_names_the_account_it_was_made_with(self):
        self.use(lambda request: httpx.Response(404, json={"message": "Not Found"}))
        with mock.patch.object(server, "STORE") as store:
            store.get_github_connection.return_value = {"login": "account-a"}
            with self.assertRaises(ToolError) as caught:
                await server.mcp.call_tool("get_repository", {"owner": "o", "repo": "r"})
        self.assertIn("(account account-a)", str(caught.exception))

    async def test_an_input_error_is_logged_as_input_error(self):
        with self.assertLogs("peerloop", "INFO") as logs:
            with self.assertRaises(ToolError):
                await server.mcp.call_tool("list_pull_requests", {"owner": "o", "repo": "r", "per_page": 0})
        self.assertIn("outcome=input_error", "\n".join(logs.output))

    async def test_a_bug_in_the_service_is_an_error_line_with_a_traceback(self):
        @asynccontextmanager
        async def broken():
            raise KeyError("boom")
            yield  # pragma: no cover
        with mock.patch.object(server, "_client", broken), self.assertLogs("peerloop", "INFO") as logs:
            with self.assertRaises(Exception):
                await server.mcp.call_tool("get_repository", {"owner": "o", "repo": "r"})
        text = "\n".join(logs.output)
        self.assertIn("outcome=exception", text)
        self.assertIn("KeyError", text)
        self.assertIn("Traceback", text)


class OAuthLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_unknown_client_id_is_logged_with_the_id(self):
        with self.assertLogs("peerloop", "INFO") as logs:
            self.assertIsNone(await server.OAUTH.get_client("stale-client-id"))
        text = "\n".join(logs.output)
        self.assertIn("outcome=unknown_client", text)
        self.assertIn("client=stale-client-id", text)

    async def test_an_unknown_access_token_is_logged_but_never_the_token(self):
        with self.assertLogs("peerloop", "INFO") as logs:
            self.assertIsNone(await server.OAUTH.load_access_token("super-secret-token-value"))
        text = "\n".join(logs.output)
        self.assertIn("event=access_token", text)
        self.assertNotIn("super-secret-token-value", text)

    async def test_a_registration_with_a_bad_redirect_is_logged(self):
        from mcp.server.auth.provider import RegistrationError
        from mcp.shared.auth import OAuthClientInformationFull
        info = OAuthClientInformationFull(client_id="c1", client_name="Evil", redirect_uris=["http://evil.example/cb"])
        with self.assertLogs("peerloop", "INFO") as logs:
            with self.assertRaises(RegistrationError):
                await server.OAUTH.register_client(info)
        self.assertIn("outcome=redirect_not_allowed", "\n".join(logs.output))


class SetupTests(unittest.TestCase):
    def test_the_log_file_gets_the_lines(self):
        logger = logging.getLogger("peerloop")
        before = (list(logger.handlers), logger.propagate, logger.level, getattr(logger, "_peerloop_ready", False))
        path = Path(support.TMP) / "logs" / "peerloop.log"
        try:
            logger._peerloop_ready = False  # type: ignore[attr-defined]
            with mock.patch.dict(os.environ, {"PEERLOOP_LOG_FILE": str(path)}):
                activity.setup()
            activity.emit("probe", outcome="ok")
            for handler in logger.handlers:
                handler.flush()
            self.assertIn("event=probe outcome=ok", path.read_text(encoding="utf-8"))
        finally:
            for handler in list(logger.handlers):
                if handler not in before[0]:
                    logger.removeHandler(handler)
                    handler.close()
            logger.propagate, logger._peerloop_ready = before[1], before[3]  # type: ignore[attr-defined]
            logger.setLevel(before[2])


class RequestLogTests(unittest.TestCase):
    def get(self, path="/.well-known/oauth-authorization-server", **headers):
        from starlette.testclient import TestClient

        http = TestClient(server.build_app(), base_url="http://localhost:8000")
        with self.assertLogs("peerloop", "INFO") as logs:
            response = http.get(path, headers=headers)
        return response, chr(10).join(logs.output)

    def test_a_request_logs_address_proxy_headers_agent_path_status_and_time(self):
        _, text = self.get(**{"CF-Connecting-IP": "203.0.113.7", "CF-IPCountry": "VN", "X-Forwarded-For": "203.0.113.7",
                              "User-Agent": "claude-code/2.1"})
        for part in ("event=request", "method=GET", "path=/.well-known/oauth-authorization-server", "status=200", "ms=",
                     "ip=testclient", "cf_ip=203.0.113.7", "country=VN", "xff=203.0.113.7", "ua=claude-code/2.1"):
            self.assertIn(part, text)

    def test_the_query_the_authorization_header_and_cookies_are_never_logged(self):
        _, text = self.get("/oauth/github/callback?code=SECRETCODE&state=SECRETSTATE", Authorization="Bearer SECRETTOKEN",
                           Cookie="session=SECRETCOOKIE", Referer="https://github.com/login?code=SECRETREFERER#frag")
        for secret in ("SECRETCODE", "SECRETSTATE", "SECRETTOKEN", "SECRETCOOKIE", "SECRETREFERER", "frag"):
            self.assertNotIn(secret, text)
        self.assertIn("referer=https://github.com/login", text)

    def test_a_4xx_answer_is_logged_as_a_warning(self):
        _, text = self.get("/nothing-here")
        self.assertIn("WARNING:peerloop.events:event=request", text)
        self.assertIn("status=404", text)

    def test_it_can_be_switched_off(self):
        from starlette.testclient import TestClient

        with mock.patch.dict(os.environ, {"PEERLOOP_LOG_REQUESTS": "off"}):
            http = TestClient(server.build_app(), base_url="http://localhost:8000")
        with self.assertNoLogs("peerloop", "INFO"):
            http.get("/nothing-here")


if __name__ == "__main__":
    unittest.main()


class LoginPageIdentityTests(unittest.TestCase):
    """Every page of the sign-in names the coding tool that opened the link and the code host account (or says which one it will be)."""

    pending = {"client_name": "Codex <b>", "redirect_uri": "http://127.0.0.1:5/callback", "client_id": "c"}

    def test_the_consent_page_names_the_tool_and_says_where_the_account_comes_from(self):
        page = server._consent_page(self.pending, "s", "c", "github")
        self.assertIn("Codex &lt;b&gt;", page)
        self.assertNotIn("Codex <b>", page)
        self.assertIn("GitHub account", page)
        self.assertIn("named after you sign in", page)

    def test_the_pages_after_the_sign_in_name_the_tool_and_the_account(self):
        pages = (server._account_page("gitlab", "acc-b", "s", "c", self.pending),
                 server._repositories_page([], "s", "c", "acc-b", pending=self.pending),
                 server._switch_page("github", "s", "c", "/x", "go", self.pending, "acc-b"))
        for page in pages:
            self.assertIn("Codex &lt;b&gt;", page)
            self.assertIn("acc-b", page)

    def test_the_switch_page_before_the_sign_in_says_the_account_is_not_known_yet(self):
        page = server._switch_page("bitbucket", "s", "c", "/x", "go", self.pending)
        self.assertIn("Codex &lt;b&gt;", page)
        self.assertIn("named after you sign in", page)
