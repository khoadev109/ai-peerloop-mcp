"""Tests of the speed-ups: the shared connection pool, the short-lived diff cache and its use by the tools.

No network: every HTTP call goes to an httpx.MockTransport.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from contextlib import asynccontextmanager
from unittest import mock

import httpx

import support  # noqa: F401  (sets the environment: it must come before the service is imported)

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from peerloop_mcp import http_pool, server  # noqa: E402
from peerloop_mcp.bitbucket_api import BitbucketClient  # noqa: E402
from peerloop_mcp.diff_cache import DiffCache  # noqa: E402
from peerloop_mcp.github_api import GitHubClient  # noqa: E402
from peerloop_mcp.gitlab_api import GitLabClient  # noqa: E402

DIFF = ("diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-old a\n+new a\n"
        "diff --git a/src/b.ts b/src/b.ts\n--- a/src/b.ts\n+++ b/src/b.ts\n@@ -1 +1 @@\n-old b\n+new b\n")


class DiffCacheTests(unittest.IsolatedAsyncioTestCase):
    def counter(self, text="diff"):
        calls = []

        async def load():
            calls.append(1)
            return text
        return calls, load

    async def test_the_second_read_comes_from_memory(self):
        cache, (calls, load) = DiffCache(), self.counter()
        k = cache.key("42", "o", "r", 5)
        self.assertEqual(await cache.get(k, load), "diff")
        self.assertEqual(await cache.get(k, load), "diff")
        self.assertEqual(len(calls), 1)

    async def test_refresh_downloads_again_and_replaces_the_text(self):
        cache = DiffCache()
        k = cache.key("42", "o", "r", 5)
        calls, load = self.counter("old")
        await cache.get(k, load)
        _, load_new = self.counter("new")
        self.assertEqual(await cache.get(k, load_new, refresh=True), "new")
        self.assertEqual(await cache.get(k, load), "new", "the refreshed text is the one kept")

    async def test_an_entry_expires(self):
        now = [1000.0]
        cache, (calls, load) = DiffCache(ttl=60, clock=lambda: now[0]), self.counter()
        k = cache.key("42", "o", "r", 5)
        await cache.get(k, load)
        now[0] = 1059.0
        await cache.get(k, load)
        self.assertEqual(len(calls), 1, "still fresh after 59 s")
        now[0] = 1061.0
        await cache.get(k, load)
        self.assertEqual(len(calls), 2, "expired after 60 s")

    async def test_one_account_never_gets_the_diff_of_another(self):
        cache = DiffCache()
        _, mine = self.counter("secret of 42")
        _, theirs = self.counter("secret of 43")
        self.assertEqual(await cache.get(cache.key("42", "o", "r", 5), mine), "secret of 42")
        self.assertEqual(await cache.get(cache.key("43", "o", "r", 5), theirs), "secret of 43")

    async def test_a_failed_download_is_not_kept(self):
        cache = DiffCache()
        k = cache.key("42", "o", "r", 5)

        async def boom():
            raise RuntimeError("down")
        with self.assertRaises(RuntimeError):
            await cache.get(k, boom)
        calls, load = self.counter()
        self.assertEqual(await cache.get(k, load), "diff")
        self.assertEqual(len(calls), 1)

    async def test_callers_that_ask_together_share_one_download(self):
        cache, calls = DiffCache(), []

        async def slow():
            calls.append(1)
            await asyncio.sleep(0.05)
            return "diff"
        k = cache.key("42", "o", "r", 5)
        results = await asyncio.gather(*(cache.get(k, slow) for _ in range(5)))
        self.assertEqual(results, ["diff"] * 5)
        self.assertEqual(len(calls), 1)

    async def test_a_caller_that_gives_up_does_not_cancel_the_download_of_the_others(self):
        cache, calls = DiffCache(), []

        async def slow():
            calls.append(1)
            await asyncio.sleep(0.05)
            return "diff"
        k = cache.key("42", "o", "r", 5)
        first = asyncio.ensure_future(cache.get(k, slow))
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(cache.get(k, slow))
        await asyncio.sleep(0.01)
        first.cancel()
        self.assertEqual(await second, "diff")
        self.assertEqual(len(calls), 1)

    async def test_the_oldest_entries_go_first_when_there_are_too_many(self):
        cache = DiffCache(max_entries=2)
        for n in range(3):
            _, load = self.counter(f"d{n}")
            await cache.get(cache.key("42", "o", "r", n), load)
        calls, load = self.counter("again")
        await cache.get(cache.key("42", "o", "r", 0), load)
        self.assertEqual(len(calls), 1, "entry 0 was the oldest and is gone")
        calls, load = self.counter("again")
        await cache.get(cache.key("42", "o", "r", 2), load)
        self.assertEqual(len(calls), 0, "entry 2 is still there")

    async def test_the_total_size_is_capped_and_a_huge_diff_is_not_kept(self):
        cache = DiffCache(max_chars=100)
        for n in range(3):
            _, load = self.counter("x" * 60)
            await cache.get(cache.key("42", "o", "r", n), load)
        self.assertLessEqual(cache._chars, 100)
        _, load = self.counter("y" * 500)
        await cache.get(cache.key("42", "o", "r", 9), load)
        calls, load = self.counter("y" * 500)
        await cache.get(cache.key("42", "o", "r", 9), load)
        self.assertEqual(len(calls), 1, "a diff over the cap is returned but not stored")

    async def test_ttl_zero_turns_the_cache_off(self):
        cache = DiffCache(ttl=0)
        calls, load = self.counter()
        k = cache.key("42", "o", "r", 5)
        await cache.get(k, load)
        await cache.get(k, load)
        self.assertEqual(len(calls), 2)

    async def test_drop_subject_and_invalidate(self):
        cache = DiffCache()
        for subject in ("42", "43"):
            _, load = self.counter(subject)
            await cache.get(cache.key(subject, "o", "r", 5), load)
        cache.drop_subject("42")
        calls, load = self.counter()
        await cache.get(cache.key("42", "o", "r", 5), load)
        await cache.get(cache.key("43", "o", "r", 5), load)
        self.assertEqual(len(calls), 1, "only the account that left lost its diffs")
        cache.invalidate(cache.key("43", "o", "r", 5))
        await cache.get(cache.key("43", "o", "r", 5), load)
        self.assertEqual(len(calls), 2)


class SharedPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.url.host == "elsewhere.example":
                return httpx.Response(200, text="diff --git a/x b/x\n+x\n")
            if request.url.path.endswith("/redirect"):
                return httpx.Response(302, headers={"Location": "https://elsewhere.example/diff"})
            return httpx.Response(200, json={"full_name": "o/r", "description": None, "default_branch": "main",
                                             "private": True, "html_url": "u"})
        self.transports: list[dict] = []

        def make_transport(**kw):
            self.transports.append(kw)
            return httpx.MockTransport(handler)
        patcher = mock.patch.object(http_pool.httpx, "AsyncHTTPTransport", make_transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await http_pool.close_all()

    async def test_the_service_clients_use_the_shared_pool_and_tests_keep_their_own(self):
        self.assertIsInstance(GitHubClient("t")._client, http_pool.TokenSession)
        self.assertIsInstance(GitLabClient("t", base="https://gitlab.com")._client, http_pool.TokenSession)
        self.assertIsInstance(BitbucketClient("t")._client, http_pool.TokenSession)
        own = GitHubClient("t", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        self.assertIsInstance(own._client, httpx.AsyncClient)
        await own._client.aclose()

    async def test_every_call_uses_the_same_pool(self):
        self.assertIs(http_pool.shared_client("https://api.github.com"), http_pool.shared_client("https://api.github.com"))
        self.assertIsNot(http_pool.shared_client("https://api.github.com"), http_pool.shared_client("https://gitlab.com/api/v4"))

    async def test_each_call_sends_its_own_token_and_the_pool_keeps_none(self):
        async with GitHubClient("token-of-alice") as alice:
            await alice.get_repository("o", "r")
        async with GitHubClient("token-of-bob") as bob:
            await bob.get_repository("o", "r")
        self.assertEqual([r.headers["Authorization"] for r in self.seen], ["Bearer token-of-alice", "Bearer token-of-bob"])
        pool = http_pool.shared_client("https://api.github.com")
        self.assertNotIn("authorization", {k.lower() for k in pool.headers}, "the shared client never holds a token")

    async def test_a_closed_client_leaves_the_pool_open(self):
        async with GitHubClient("t") as client:
            await client.get_repository("o", "r")
        async with GitHubClient("t") as client:  # the pool outlived the first call
            await client.get_repository("o", "r")
        self.assertFalse(http_pool.shared_client("https://api.github.com").is_closed)

    async def test_a_cookie_set_for_one_user_never_travels_with_another_users_call(self):
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.headers.get("cookie"))
            return httpx.Response(200, json={"full_name": "o/r", "description": None, "default_branch": "m",
                                             "private": True, "html_url": "u"},
                                  headers={"Set-Cookie": "session=ALICE; Path=/"})
        with mock.patch.object(http_pool.httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(handler)):
            await http_pool.close_all()
            async with GitHubClient("alice") as alice:
                await alice.get_repository("o", "r")
            async with GitHubClient("bob") as bob:
                await bob.get_repository("o", "r")
        self.assertEqual(sent, [None, None], "the second user's request carries no cookie of the first")

    async def test_the_bitbucket_token_does_not_follow_a_redirect_to_another_host(self):
        async with BitbucketClient("secret-token") as client:
            text = (await client._client.get("/redirect")).text
        self.assertIn("diff --git", text)
        self.assertEqual(self.seen[0].headers["Authorization"], "Bearer secret-token")
        self.assertNotIn("Authorization", self.seen[1].headers, "the redirect left api.bitbucket.org: no token")

    async def test_close_all_closes_the_pools_and_a_new_one_is_made_afterwards(self):
        first = http_pool.shared_client("https://api.github.com")
        await http_pool.close_all()
        self.assertTrue(first.is_closed)
        self.assertIsNot(http_pool.shared_client("https://api.github.com"), first)

    async def test_bitbucket_does_not_keep_connections_but_github_and_gitlab_do(self):
        GitHubClient("t")
        GitLabClient("t", base="https://gitlab.com")
        BitbucketClient("t")
        keep = {c["limits"].max_keepalive_connections for c in self.transports}
        self.assertEqual(len(self.transports), 3)
        self.assertEqual(self.transports[0]["limits"].max_keepalive_connections, 20, "GitHub reuses connections")
        self.assertEqual(self.transports[1]["limits"].max_keepalive_connections, 20, "GitLab reuses connections")
        self.assertEqual(self.transports[2]["limits"].max_keepalive_connections, 0, "Bitbucket stalls on reused ones")
        self.assertEqual(keep, {0, 20})

    async def test_a_new_event_loop_gets_its_own_pool(self):
        here = http_pool.shared_client("https://api.github.com")
        other = await asyncio.get_running_loop().run_in_executor(
            None, lambda: asyncio.run(self._client_in_new_loop()))
        self.assertIsNot(here, other)

    @staticmethod
    async def _client_in_new_loop():
        client = http_pool.shared_client("https://api.github.com")
        await http_pool.close_all()
        return client


class DiffToolTests(unittest.IsolatedAsyncioTestCase):
    """get_pull_request_diff / get_pull_request through the service tools, counting the downloads."""

    def setUp(self):
        server.DIFF_CACHE.clear()
        self.addCleanup(server.DIFF_CACHE.clear)
        self.downloads = 0
        self.subject = "42"
        self.diff = DIFF

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("accept") == "application/vnd.github.diff":
                self.downloads += 1
                return httpx.Response(200, text=self.diff)
            if request.url.path.endswith("/pulls/5"):
                return httpx.Response(200, json={
                    "number": 5, "title": "t", "body": "", "state": "open", "draft": False, "user": {"login": "u"},
                    "head": {"ref": "h", "sha": "H"}, "base": {"ref": "b", "sha": "B"}, "html_url": "u", "changed_files": 0})
            return httpx.Response(200, json=[])
        self.handler = handler

        @asynccontextmanager
        async def fake_client():
            async with GitHubClient("token", transport=httpx.MockTransport(handler)) as client:
                yield client
        for target, value in (("_client", fake_client), ("_subject", lambda: self.subject)):
            patcher = mock.patch.object(server, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def call(self, name, **arguments):
        content = await server.mcp.call_tool(name, arguments)
        blocks = content[0] if isinstance(content, tuple) else content
        text = blocks[0].text
        return json.loads(text) if text.lstrip().startswith(("{", "[")) else text

    async def test_windows_of_one_diff_download_it_once(self):
        first = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.assertEqual(self.downloads, 1)
        again = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, offset=10)
        self.assertEqual(self.downloads, 1, "a later window is cut from memory")
        self.assertEqual(again["diff"], DIFF[10:])
        self.assertEqual(first["diff"], DIFF)

    async def test_files_of_one_diff_download_it_once(self):
        a = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/a.ts")
        b = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/b.ts")
        self.assertEqual(self.downloads, 1)
        self.assertIn("new a", a["diff"])
        self.assertIn("new b", b["diff"])
        self.assertNotIn("new a", b["diff"])

    async def test_a_new_read_from_the_start_downloads_again(self):
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.diff = DIFF + "diff --git a/src/c.ts b/src/c.ts\n+new c\n"  # the author pushed
        again = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.assertEqual(self.downloads, 2)
        self.assertIn("new c", again["diff"])

    async def test_looking_at_the_pull_request_again_drops_the_remembered_diff(self):
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.diff = DIFF + "diff --git a/src/c.ts b/src/c.ts\n+new c\n"
        await self.call("get_pull_request", owner="o", repo="r", pull_number=5, include_patches=False)
        one = await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/c.ts")
        self.assertEqual(self.downloads, 2)
        self.assertIn("new c", one["diff"])

    async def test_another_pull_request_or_repository_has_its_own_entry(self):
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        await self.call("get_pull_request_diff", owner="o", repo="r2", pull_number=5, path="src/a.ts")
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=6, path="src/a.ts")
        self.assertEqual(self.downloads, 3)

    async def test_another_account_never_reads_the_diff_of_the_first(self):
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.subject = "43"
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/a.ts")
        self.assertEqual(self.downloads, 2, "the second account downloaded with its own access")

    async def test_a_path_that_is_not_in_the_diff_is_still_an_error(self):
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        with self.assertRaises(ToolError):
            await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/missing.ts")

    async def test_a_platform_error_is_not_remembered(self):
        def failing(request):
            self.downloads += 1
            return httpx.Response(404, json={"message": "Not Found"})

        @asynccontextmanager
        async def broken_client():
            async with GitHubClient("token", transport=httpx.MockTransport(failing)) as client:
                yield client
        with mock.patch.object(server, "_client", broken_client):
            for _ in range(2):
                with self.assertRaises(ToolError):
                    await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        self.assertEqual(self.downloads, 2)

    async def test_disconnect_forgets_the_diffs_of_the_account(self):
        server.STORE.save_github_connection("42", "khoa", "gho_a", "ghr_r", int(time.time()) + 3600, int(time.time()))
        self.addCleanup(server.STORE.delete_github_connection, "42")
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
        await self.call("disconnect")
        await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/a.ts")
        self.assertEqual(self.downloads, 2)

    async def test_the_cache_can_be_switched_off(self):
        with mock.patch.object(server, "DIFF_CACHE", DiffCache(ttl=0)):
            await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5)
            await self.call("get_pull_request_diff", owner="o", repo="r", pull_number=5, path="src/a.ts")
        self.assertEqual(self.downloads, 2)


class DiffWindowOfAGivenDiffTests(unittest.IsolatedAsyncioTestCase):
    """The three clients cut a window out of a diff they are handed, with no download."""

    async def test_no_request_is_made_when_the_diff_is_given(self):
        def refuse(request):
            raise AssertionError("downloaded")
        clients = [GitHubClient("t", transport=httpx.MockTransport(refuse)),
                   GitLabClient("t", transport=httpx.MockTransport(refuse), base="https://gitlab.com"),
                   BitbucketClient("t", transport=httpx.MockTransport(refuse))]
        for client in clients:
            async with client:
                one = await client.get_pull_request_diff("o", "r", 5, path="src/b.ts", diff=DIFF)
                window = await client.get_pull_request_diff("o", "r", 5, offset=0, max_chars=10, diff=DIFF)
            self.assertEqual(one["diff"], DIFF[DIFF.index("diff --git a/src/b.ts"):])
            self.assertEqual((window["truncated"], window["next_offset"], window["total_chars"]), (True, 10, len(DIFF)))



class NamesCannotClimbOutTests(unittest.IsolatedAsyncioTestCase):
    """`owner`, `repo` and `path` must not carry `.` or `..` parts: the tool refuses before any request is made."""

    def setUp(self):
        self.requests = 0

        def handler(request):
            self.requests += 1
            return httpx.Response(404, json={})

        @asynccontextmanager
        async def fake_client():
            async with GitHubClient("token", transport=httpx.MockTransport(handler)) as client:
                yield client
        for target, value in (("_client", fake_client), ("_subject", lambda: "42")):
            patcher = mock.patch.object(server, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def call(self, name, **arguments):
        return await server.mcp.call_tool(name, arguments)

    async def test_dot_parts_are_refused_without_a_request(self):
        cases = [("get_repository", {"owner": "..", "repo": "user"}),
                 ("get_repository", {"owner": "o", "repo": ".."}),
                 ("get_repository", {"owner": " .. ", "repo": "r"}),
                 ("get_file_contents", {"owner": "o", "repo": "r", "path": "../../../user"}),
                 ("get_file_contents", {"owner": "o", "repo": "r", "path": "src/./x"}),
                 ("get_file_contents", {"owner": "o", "repo": "r", "path": "src\\..\\x"}),
                 ("list_directory", {"owner": "o", "repo": "r", "path": "a/../.."}),
                 ("get_pull_request_diff", {"owner": "o", "repo": "r", "pull_number": 1, "path": "../x"})]
        for name, arguments in cases:
            with self.subTest(name=name, arguments=arguments):
                with self.assertRaises(ToolError):
                    await self.call(name, **arguments)
        self.assertEqual(self.requests, 0)

    async def test_ordinary_names_still_pass(self):
        for arguments in ({"owner": "my.org", "repo": "repo.name"}, {"owner": "group/sub", "repo": "p..q"},
                          {"owner": "o", "repo": ".github"}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ToolError) as caught:  # the fake platform answers 404: a platform error, not an input error
                    await self.call("get_repository", **arguments)
                self.assertNotIn("Input error", str(caught.exception))
        self.assertEqual(self.requests, 3)


if __name__ == "__main__":
    unittest.main()
