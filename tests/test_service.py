"""Tests of the Peerloop MCP service: tools, status, refresh, errors, purge, .env. No network, no GitHub App.

Run:  uv run python -m unittest discover -s tests -v
(Set TMP to a folder of your choice to decide where the temporary database goes.)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx

import support  # noqa: F401  (sets the environment: it must come before the service is imported)

_TMP = support.TMP

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from peerloop_mcp import env as env_loader  # noqa: E402
from peerloop_mcp import server  # noqa: E402
from peerloop_mcp.github_api import GitHubAPIError, GitHubClient  # noqa: E402

REAL_ASYNC_CLIENT = httpx.AsyncClient


def github(handler):
    """A GitHubClient whose HTTP goes to `handler(request) -> httpx.Response` instead of api.github.com."""
    return GitHubClient("token", transport=httpx.MockTransport(handler))


def json_response(data, status=200):
    return httpx.Response(status, json=data)


def routes(table):
    def handler(request: httpx.Request) -> httpx.Response:
        for path, data in table.items():
            if request.url.path == path:
                return data if isinstance(data, httpx.Response) else json_response(data)
        return json_response({"message": "Not Found"}, 404)
    return handler


def entry(name, kind="file", path=None):
    return {"name": name, "path": path or name, "type": kind, "size": 1, "sha": "abc"}


FILE = {"type": "file", "encoding": "base64", "path": "README.md", "sha": "s", "html_url": "u",
        "content": base64.b64encode(b"hello").decode()}


class GitHubClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_directory_root_folder_and_file(self):
        handler = routes({
            "/repos/o/r/contents": [entry("src", "dir"), entry("README.md")],
            "/repos/o/r/contents/src/app": [entry("page.tsx", path="src/app/page.tsx")],
            "/repos/o/r/contents/README.md": FILE,
        })
        async with github(handler) as client:
            root = await client.list_directory("o", "r")
            self.assertEqual([e["name"] for e in root["entries"]], ["src", "README.md"])
            self.assertEqual(root["path"], "")
            sub = await client.list_directory("o", "r", "/src/app/", ref="main")
            self.assertEqual(sub["entries"][0]["path"], "src/app/page.tsx")
            with self.assertRaisesRegex(GitHubAPIError, "get_file_contents"):
                await client.list_directory("o", "r", "README.md")

    async def test_file_contents_on_a_folder_points_to_list_directory(self):
        async with github(routes({"/repos/o/r/contents/src": [entry("a")]})) as client:
            with self.assertRaisesRegex(GitHubAPIError, "list_directory"):
                await client.get_file_contents("o", "r", "src")

    async def test_list_branches(self):
        rows = [{"name": "main", "commit": {"sha": "1"}, "protected": True}, {"name": "dev", "commit": {"sha": "2"}}]
        async with github(routes({"/repos/o/r/branches": rows})) as client:
            data = await client.list_branches("o", "r", per_page=2)
        self.assertEqual([b["name"] for b in data["branches"]], ["main", "dev"])
        self.assertTrue(data["has_more"])
        self.assertFalse(data["branches"][1]["protected"])

    async def test_list_installations(self):
        handler = routes({
            "/user/installations": {"total_count": 1, "installations": [
                {"id": 7, "account": {"login": "khoadev109", "type": "User"}, "repository_selection": "selected"}]},
            "/user/installations/7/repositories": {"total_count": 2, "repositories": [
                {"full_name": "khoadev109/real-estate-front-site"}, {"full_name": "khoadev109/other"}]},
        })
        async with github(handler) as client:
            data = await client.list_installations()
        self.assertEqual(data[0]["account"], "khoadev109")
        self.assertEqual(data[0]["repositories"][0], "khoadev109/real-estate-front-site")
        self.assertFalse(data[0]["truncated"])


class ServerToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.STORE.save_github_connection("42", "khoa", "gho_access", "ghr_refresh", int(time.time()) + 3600, int(time.time()))
        self.addCleanup(server.STORE.delete_github_connection, "42")
        server.DIFF_CACHE.clear()  # a diff remembered by another test must not answer this one
        patcher = mock.patch.object(server, "_subject", return_value="42")
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_github(self, table):
        @asynccontextmanager
        async def fake_client():
            async with github(routes(table)) as client:
                yield client
        patcher = mock.patch.object(server, "_client", fake_client)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def call(self, name, **arguments):
        content = await server.mcp.call_tool(name, arguments)
        blocks = content[0] if isinstance(content, tuple) else content  # (blocks, structured) in newer SDKs
        text = blocks[0].text if isinstance(blocks, list) else blocks
        return json.loads(text) if str(text).lstrip().startswith(("{", "[")) else text

    async def test_the_service_offers_the_review_tools(self):
        names = {t.name for t in await server.mcp.list_tools()}
        self.assertEqual(len(names), 18)
        self.assertLessEqual({"list_directory", "list_branches", "github_connection_status", "get_pull_request",
                              "get_file_contents", "search_code", "get_ci_checks"}, names)

    async def test_status_names_the_account_the_installations_and_the_install_link(self):
        self.use_github({
            "/user/installations": {"total_count": 1, "installations": [
                {"id": 7, "account": {"login": "khoa", "type": "User"}, "repository_selection": "selected"}]},
            "/user/installations/7/repositories": {"total_count": 1, "repositories": [{"full_name": "khoa/shop"}]},
        })
        status = await self.call("github_connection_status")
        self.assertTrue(status["connected"])
        self.assertEqual(status["github_login"], "khoa")
        self.assertEqual(status["install_url"], "https://github.com/apps/peerloop-test/installations/new")
        self.assertEqual(status["installations"][0]["repositories"], ["khoa/shop"])
        self.assertIn("All repositories", status["next"], "selected repositories only: say how to add more")

    async def test_status_has_no_hint_when_the_app_reads_all_repositories(self):
        self.use_github({
            "/user/installations": {"total_count": 1, "installations": [
                {"id": 7, "account": {"login": "khoa", "type": "User"}, "repository_selection": "all"}]},
            "/user/installations/7/repositories": {"total_count": 1, "repositories": [{"full_name": "khoa/shop"}]},
        })
        status = await self.call("github_connection_status")
        self.assertNotIn("next", status)

    async def test_status_says_so_when_the_app_is_installed_nowhere(self):
        self.use_github({"/user/installations": {"total_count": 0, "installations": []}})
        status = await self.call("github_connection_status")
        self.assertEqual(status["installations"], [])
        self.assertIn("install_url", status["next"])

    async def test_status_still_answers_when_the_installation_lookup_fails(self):
        self.use_github({"/user/installations": json_response({"message": "Bad credentials"}, 401)})
        status = await self.call("github_connection_status")
        self.assertTrue(status["connected"])
        self.assertIn("revoked", status["installations_error"])

    async def test_status_when_nothing_is_linked(self):
        server.STORE.delete_github_connection("42")
        status = await self.call("github_connection_status")
        self.assertFalse(status["connected"])
        self.assertIn("Reconnect", status["next"])

    async def test_errors_are_tool_errors_not_normal_answers(self):
        self.use_github({})  # every GitHub call answers 404
        with self.assertRaisesRegex(ToolError, "GitHub error: GitHub resource was not found"):
            await self.call("get_repository", owner="o", repo="r")
        with self.assertRaisesRegex(ToolError, "Input error: state must be"):
            await self.call("list_pull_requests", owner="o", repo="r", state="nope")
        with self.assertRaisesRegex(ToolError, "Input error: pull_number"):
            await self.call("get_pull_request", owner="o", repo="r", pull_number=0)

    async def test_a_github_404_tells_to_install_the_app_and_gives_the_link(self):
        self.use_github({})  # every GitHub call answers 404
        with self.assertRaises(ToolError) as caught:
            await self.call("get_repository", owner="o", repo="r")
        text = str(caught.exception)
        self.assertIn("https://github.com/apps/peerloop-test/installations/new", text)
        self.assertIn("All repositories", text)

    async def test_list_directory_and_branches_through_the_tools(self):
        self.use_github({
            "/repos/o/r/contents": [entry("src", "dir")],
            "/repos/o/r/branches": [{"name": "main", "commit": {"sha": "1"}}],
        })
        self.assertEqual((await self.call("list_directory", owner="o", repo="r"))["entries"][0]["name"], "src")
        self.assertEqual((await self.call("list_branches", owner="o", repo="r"))["branches"][0]["name"], "main")

    async def test_disconnect_removes_the_connection(self):
        await self.call("disconnect_github")
        self.assertIsNone(server.STORE.get_github_connection("42"))


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.expired = int(time.time()) - 10
        server.STORE.save_github_connection("77", "kim", "old_access", "old_refresh", self.expired, int(time.time()))
        self.addCleanup(server.STORE.delete_github_connection, "77")
        self.addCleanup(server._REFRESH_LOCKS.clear)

    def github_answers(self, handler):
        patcher = mock.patch.object(
            server.httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_two_calls_at_once_refresh_only_once(self):
        calls = []

        async def handler(request):
            calls.append(request.content)
            await asyncio.sleep(0.05)  # a second caller arrives while the first one is still refreshing
            return json_response({"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 28800})

        self.github_answers(handler)
        first, second = await asyncio.gather(server._github_access_token("77"), server._github_access_token("77"))
        self.assertEqual((first, second), ("new_access", "new_access"))
        self.assertEqual(len(calls), 1, "the single-use refresh token was spent once")
        stored = server.STORE.get_github_connection("77")
        self.assertEqual((stored["access_token"], stored["refresh_token"]), ("new_access", "new_refresh"))

    async def test_a_temporary_failure_keeps_the_connection(self):
        for answer in (httpx.Response(502, text="bad gateway"), httpx.ConnectError("down")):
            def handler(request, answer=answer):
                if isinstance(answer, Exception):
                    raise answer
                return answer
            patcher = mock.patch.object(
                server.httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw)
            )
            patcher.start()
            try:
                with self.assertRaisesRegex(GitHubAPIError, "Try again"):
                    await server._github_access_token("77")
            finally:
                patcher.stop()
            self.assertIsNotNone(server.STORE.get_github_connection("77"), "a temporary error must not unlink the user")

    async def test_a_dead_refresh_token_removes_the_connection(self):
        self.github_answers(lambda request: json_response({"error": "bad_refresh_token"}))
        with self.assertRaisesRegex(GitHubAPIError, "Reconnect GitHub"):
            await server._github_access_token("77")
        self.assertIsNone(server.STORE.get_github_connection("77"))

    async def test_a_service_setup_problem_is_not_a_reason_to_unlink(self):
        self.github_answers(lambda request: json_response({"error": "incorrect_client_credentials"}))
        with self.assertRaisesRegex(GitHubAPIError, "Try again"):
            await server._github_access_token("77")
        self.assertIsNotNone(server.STORE.get_github_connection("77"))

    async def test_a_fresh_token_is_returned_without_calling_github(self):
        server.STORE.save_github_connection("77", "kim", "fresh", "r", int(time.time()) + 3600, int(time.time()))
        self.github_answers(lambda request: self.fail("GitHub must not be called"))
        self.assertEqual(await server._github_access_token("77"), "fresh")


class StoreTests(unittest.TestCase):
    def test_get_pending_reads_without_consuming_and_pop_consumes(self):
        store = server.STORE
        now = int(time.time())
        store.put_pending("state-a", {"x": 1}, now + 600)
        self.assertEqual(store.get_pending("state-a", now), {"x": 1})
        self.assertEqual(store.get_pending("state-a", now), {"x": 1}, "reading twice works")
        self.assertEqual(store.pop_pending("state-a", now), {"x": 1})
        self.assertIsNone(store.get_pending("state-a", now))
        store.put_pending("state-b", {"x": 2}, now - 1)
        self.assertIsNone(store.get_pending("state-b", now), "expired")

    def test_purge_removes_expired_rows_only(self):
        store = server.STORE
        now = int(time.time())
        store.purge_expired(now)  # rows other tests left behind
        store.put_pending("old-p", {}, now - 5)
        store.put_pending("new-p", {}, now + 500)
        store.put_json("oauth_codes", "code_hash", "old-c", {"expires_at": now - 5.5}, "code_json")
        store.put_json("oauth_codes", "code_hash", "new-c", {"expires_at": now + 300.5}, "code_json")
        store.put_oauth_token("old-t", "access", {"expires_at": now - 5}, "fam-old")
        store.put_oauth_token("new-t", "access", {"expires_at": now + 3600}, "fam-new")
        store.save_github_connection("99", "x", "a", None, now - 1000, now)
        store.put_json("oauth_clients", "client_id", "cl-1", {"client_id": "cl-1"}, "client_json")
        removed = store.purge_expired(now)
        self.assertEqual(removed, {"github_pending": 1, "oauth_codes": 1, "oauth_tokens": 1})
        self.assertIsNotNone(store.get_pending("new-p", now))
        self.assertIsNotNone(store.get_json("oauth_codes", "code_hash", "new-c", "code_json"))
        self.assertIsNone(store.get_oauth_token("old-t"))
        self.assertIsNotNone(store.get_oauth_token("new-t"))
        self.assertIsNotNone(store.get_github_connection("99"), "connections are not time-limited")
        self.assertIsNotNone(store.get_json("oauth_clients", "client_id", "cl-1", "client_json"), "clients are kept")
        store.delete_github_connection("99")


class EnvFileTests(unittest.TestCase):
    def test_env_file_fills_unset_values_and_never_overrides(self):
        path = Path(_TMP) / "sample.env"
        path.write_text(
            "# a comment\n\nPL_A=one\nexport PL_B=\"two words\"\nPL_C='three' \nPL_D=four # inline\nPL_E=keep-me\nnot a line\n",
            encoding="utf-8",
        )
        keys = ["PL_A", "PL_B", "PL_C", "PL_D", "PL_E"]
        with mock.patch.dict(os.environ, {"PL_E": "from-environment"}):
            for key in keys[:4]:
                os.environ.pop(key, None)
            self.assertEqual(env_loader.load(path), path)
            self.assertEqual([os.environ[k] for k in keys], ["one", "two words", "three", "four", "from-environment"])
            for key in keys[:4]:
                os.environ.pop(key, None)

    def test_a_missing_file_is_not_an_error(self):
        self.assertIsNone(env_loader.load(Path(_TMP) / "nope.env"))


def paged(rows_by_page):
    """A handler that answers with `rows_by_page[page]` (an empty list past the end) and remembers the requests."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        page = int(request.url.params.get("page", "1"))
        return json_response(rows_by_page.get(page, []))
    return handler, seen


def pr_file(n):
    return {"filename": f"src/f{n}.ts", "status": "modified", "additions": 1, "deletions": 0, "patch": f"@@ {n} @@"}


def pull_request_routes(files_by_page, total=250):
    pr = {"number": 5, "title": "t", "body": "b", "state": "open", "draft": False, "user": {"login": "u"},
          "head": {"ref": "h", "sha": "1"}, "base": {"ref": "m", "sha": "2"}, "html_url": "x", "changed_files": total}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/r/pulls/5":
            return json_response(pr)
        if request.url.path == "/repos/o/r/pulls/5/files":
            return json_response(files_by_page.get(int(request.url.params.get("page", "1")), []))
        return json_response({"message": "Not Found"}, 404)
    return handler


DIFF = (
    "diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-old a\n+new a\n"
    "diff --git a/src/b.ts b/src/b.ts\n--- a/src/b.ts\n+++ b/src/b.ts\n@@ -1 +1 @@\n-old b\n+new b\n"
)


class PaginationTests(unittest.IsolatedAsyncioTestCase):
    """A big pull request must be readable to the end: every capped answer says how to ask for the rest."""

    async def test_pull_request_files_go_on_page_by_page(self):
        files = {1: [pr_file(n) for n in range(100)], 2: [pr_file(n) for n in range(100, 200)], 3: [pr_file(200)]}
        async with github(pull_request_routes(files)) as client:
            first = await client.get_pull_request("o", "r", 5)
            self.assertEqual((first["files_page"], first["files_has_more"], first["files_next_page"]), (1, True, 2))
            self.assertEqual(first["changed_files_total"], 250)
            last = await client.get_pull_request("o", "r", 5, files_page=3)
        self.assertEqual((len(last["changed_files"]), last["files_has_more"], last["files_next_page"]), (1, False, None))

    async def test_files_can_be_listed_without_their_patches(self):
        async with github(pull_request_routes({1: [pr_file(1)]})) as client:
            data = await client.get_pull_request("o", "r", 5, include_patches=False)
        self.assertNotIn("patch", data["changed_files"][0])
        self.assertEqual(data["changed_files"][0]["filename"], "src/f1.ts")

    async def test_diff_is_read_in_windows_with_an_offset(self):
        big = "x" * 120
        async with github(lambda request: httpx.Response(200, text=big)) as client:
            whole = await client.get_pull_request_diff("o", "r", 5)
            first = await client.get_pull_request_diff("o", "r", 5, max_chars=50)
            second = await client.get_pull_request_diff("o", "r", 5, offset=first["next_offset"], max_chars=50)
            third = await client.get_pull_request_diff("o", "r", 5, offset=second["next_offset"], max_chars=50)
        self.assertEqual((whole["truncated"], whole["next_offset"]), (False, None))
        self.assertEqual((first["truncated"], first["next_offset"], first["total_chars"]), (True, 50, 120))
        self.assertEqual((second["truncated"], second["next_offset"]), (True, 100))
        self.assertEqual((third["truncated"], third["next_offset"], len(third["diff"])), (False, None, 20))
        self.assertEqual(first["diff"] + second["diff"] + third["diff"], big, "the windows add up to the whole diff")

    async def test_diff_of_one_file(self):
        async with github(lambda request: httpx.Response(200, text=DIFF)) as client:
            only_b = await client.get_pull_request_diff("o", "r", 5, path="/src/b.ts")
            self.assertIn("new b", only_b["diff"])
            self.assertNotIn("new a", only_b["diff"])
            with self.assertRaisesRegex(GitHubAPIError, "no change to that path"):
                await client.get_pull_request_diff("o", "r", 5, path="src/missing.ts")

    async def test_conversation_pages_say_which_list_goes_on(self):
        def comment(n):
            return {"id": n, "user": {"login": "u"}, "body": "b", "created_at": "t", "html_url": "x"}

        def handler(request):
            page = int(request.url.params.get("page", "1"))
            if request.url.path.endswith("/issues/5/comments"):
                return json_response([comment(n) for n in range(100)] if page == 1 else [comment(500)])
            return json_response([])
        async with github(handler) as client:
            first = await client.get_pull_request_conversation("o", "r", 5)
            second = await client.get_pull_request_conversation("o", "r", 5, page=2)
        self.assertEqual(first["has_more"], {"reviews": False, "review_comments": False, "issue_comments": True})
        self.assertEqual(first["next_page"], 2)
        self.assertEqual((len(second["issue_comments"]), second["next_page"]), (1, None))

    async def test_file_contents_are_read_in_windows(self):
        text = "line\n" * 30
        data = {"type": "file", "encoding": "base64", "path": "big.txt", "sha": "s", "html_url": "u",
                "content": base64.b64encode(text.encode()).decode()}
        async with github(routes({"/repos/o/r/contents/big.txt": data})) as client:
            first = await client.get_file_contents("o", "r", "big.txt", max_chars=100)
            rest = await client.get_file_contents("o", "r", "big.txt", offset=first["next_offset"], max_chars=100)
        self.assertEqual((first["truncated"], first["next_offset"], first["total_chars"]), (True, 100, 150))
        self.assertEqual((rest["truncated"], rest["next_offset"]), (False, None))
        self.assertEqual(first["content"] + rest["content"], text)

    async def test_lists_carry_page_information(self):
        pull = {"number": 1, "title": "t", "state": "open", "draft": False, "user": {"login": "u"},
                "head": {"ref": "h"}, "base": {"ref": "b"}, "html_url": "x", "updated_at": "t"}
        handler, seen = paged({1: [pull, pull], 2: [pull]})
        async with github(handler) as client:
            first = await client.list_pull_requests("o", "r", per_page=2)
            second = await client.list_pull_requests("o", "r", per_page=2, page=2)
        self.assertEqual((first["has_more"], first["next_page"], len(first["items"])), (True, 2, 2))
        self.assertEqual((second["has_more"], second["next_page"], len(second["items"])), (False, None, 1))
        self.assertEqual(seen[1].url.params["page"], "2")

    async def test_ci_checks_and_commit_files_page(self):
        run = {"name": "build", "status": "completed", "conclusion": "success"}
        async with github(lambda request: json_response({"total_count": 101, "check_runs": [run] * 100})) as client:
            checks = await client.get_ci_checks("o", "r", "abc")
        self.assertEqual((checks["has_more"], checks["next_page"]), (True, 2))
        commit = {"sha": "abc", "commit": {"message": "m"}, "html_url": "x", "files": [
            {"filename": f"f{n}", "status": "added", "additions": 1, "deletions": 0} for n in range(100)]}
        async with github(lambda request: json_response(commit)) as client:
            data = await client.get_commit("o", "r", "abc", files_page=2)
        self.assertEqual((data["files_page"], data["files_has_more"], data["files_next_page"]), (2, True, 3))


if __name__ == "__main__":
    unittest.main()


class IdleConnectionTests(unittest.TestCase):
    """A connection nobody used for a long time is forgotten; one in use is never touched."""

    def test_only_idle_users_are_forgotten_with_their_mcp_tokens(self):
        store = server.STORE
        now = int(time.time())
        store.save_github_connection("7001", "idle", "a", None, now + 3600, now - 91 * 86400)
        store.save_github_connection("7002", "active", "a", None, now + 3600, now - 5 * 86400)
        store.put_oauth_token("t-idle", "access", {"subject": "7001", "expires_at": now + 3600}, "fam-idle")
        store.put_oauth_token("t-active", "access", {"subject": "7002", "expires_at": now + 3600}, "fam-active")
        self.addCleanup(store.delete_subject, "7001")
        self.addCleanup(store.delete_subject, "7002")
        self.assertEqual(store.purge_idle_connections(now, days=90), 1)
        self.assertIsNone(store.get_github_connection("7001"))
        self.assertIsNone(store.get_oauth_token("t-idle"))
        self.assertIsNotNone(store.get_github_connection("7002"))
        self.assertIsNotNone(store.get_oauth_token("t-active"))

    def test_zero_days_switches_the_clean_up_off_and_the_default_is_ninety(self):
        store = server.STORE
        now = int(time.time())
        store.save_github_connection("7003", "old", "a", None, now + 3600, now - 400 * 86400)
        self.addCleanup(store.delete_subject, "7003")
        self.assertEqual(store.purge_idle_connections(now, days=0), 0)
        self.assertIsNotNone(store.get_github_connection("7003"))
        with mock.patch.dict(os.environ, {"PEERLOOP_CONNECTION_IDLE_DAYS": "0"}):
            self.assertEqual(store.idle_days(), 0)
        with mock.patch.dict(os.environ, {"PEERLOOP_CONNECTION_IDLE_DAYS": ""}):
            self.assertEqual(store.idle_days(), 90)
        with mock.patch.dict(os.environ, {"PEERLOOP_CONNECTION_IDLE_DAYS": "x"}):
            self.assertEqual(store.idle_days(), 90)
