"""GitLab and Bitbucket Cloud: the API clients, the tools on top of them, the token refresh and the sign-in.

No network: every platform answer comes from a mock transport, like the GitHub tests.
"""

from __future__ import annotations

import base64
import json
import os
import time
import unittest
from contextlib import asynccontextmanager
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx

import support  # noqa: F401  (sets the environment: it must come before the service is imported)

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from peerloop_mcp import platforms, server  # noqa: E402
from peerloop_mcp.bitbucket_api import BitbucketAPIError, BitbucketClient  # noqa: E402
from peerloop_mcp.gitlab_api import GitLabAPIError, GitLabClient  # noqa: E402
from test_security import LOCAL, challenge  # noqa: E402

REAL_ASYNC_CLIENT = httpx.AsyncClient


def answer(data, status=200):
    return data if isinstance(data, httpx.Response) else httpx.Response(status, json=data)


def table(rows, seen=None):
    """A handler: `rows` maps a decoded URL path to an answer; `seen` collects the requests."""
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        for path, data in rows.items():
            if request.url.path == path:
                return answer(data)
        return answer({"message": "404 Not Found"}, 404)
    return handler


def gitlab(rows, seen=None):
    return GitLabClient("glpat", transport=httpx.MockTransport(table(rows, seen)), base="https://gitlab.com")


def bitbucket(rows, seen=None):
    return BitbucketClient("bbt", transport=httpx.MockTransport(table(rows, seen)))


P = "/api/v4/projects/grp/sub/proj"  # the path as the mock sees it (decoded); the wire form is grp%2Fsub%2Fproj
B = "/2.0/repositories/acme/shop"


class PlatformBasicsTests(unittest.TestCase):
    def test_the_subject_says_which_platform_it_belongs_to(self):
        self.assertEqual(platforms.platform_of("4242"), "github", "a plain id is a GitHub user, as before")
        self.assertEqual(platforms.platform_of("gitlab:7"), "gitlab")
        self.assertEqual(platforms.platform_of("bitbucket:{abc}"), "bitbucket")
        self.assertEqual(platforms.platform_of("other:1"), "github")

    def test_a_platform_is_offered_only_when_it_is_set_up(self):
        self.assertEqual(platforms.enabled(), ["github", "gitlab", "bitbucket"])
        with mock.patch.dict(os.environ, {"GITLAB_CLIENT_SECRET": "replace_me", "BITBUCKET_CLIENT_ID": ""}):
            self.assertEqual(platforms.enabled(), ["github"])

    def test_the_gitlab_address_is_checked(self):
        with mock.patch.dict(os.environ, {"GITLAB_BASE_URL": "https://git.example.com/"}):
            self.assertEqual(platforms.gitlab_base(), "https://git.example.com")
        for bad in ("http://git.example.com", "ftp://x", "https://u:p@git.example.com", "git.example.com"):
            with mock.patch.dict(os.environ, {"GITLAB_BASE_URL": bad}), self.assertRaises(RuntimeError, msg=bad):
                platforms.gitlab_base()
        with mock.patch.dict(os.environ, {"GITLAB_BASE_URL": "http://localhost:8929"}):
            self.assertEqual(platforms.gitlab_base(), "http://localhost:8929")


class GitLabClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_project_path_is_one_url_segment_and_states_are_translated(self):
        seen = []
        rows = {P + "/merge_requests": [
            {"iid": 3, "title": "Fix", "state": "opened", "draft": True, "author": {"username": "kim"},
             "source_branch": "fix", "target_branch": "main", "web_url": "u", "updated_at": "t"}]}
        async with gitlab(rows, seen) as client:
            data = await client.list_pull_requests("grp/sub", "proj", state="open", per_page=1)
        self.assertIn("/projects/grp%2Fsub%2Fproj/merge_requests", seen[0].url.raw_path.decode())
        self.assertEqual(seen[0].url.params["state"], "opened")
        self.assertEqual(data["items"][0], {"number": 3, "title": "Fix", "state": "opened", "draft": True, "author": "kim",
                                            "head": "fix", "base": "main", "html_url": "u", "updated_at": "t"})
        self.assertTrue(data["has_more"])
        self.assertEqual(data["next_page"], 2)

    async def test_a_merge_request_lists_its_files_with_counts_and_statuses(self):
        rows = {
            P + "/merge_requests/5": {"iid": 5, "title": "T", "description": "d", "state": "opened", "author": {"username": "kim"},
                                      "source_branch": "f", "target_branch": "main", "web_url": "u", "changes_count": "2",
                                      "diff_refs": {"head_sha": "H", "base_sha": "B"}},
            P + "/merge_requests/5/diffs": [
                {"old_path": "a.ts", "new_path": "a.ts", "diff": "@@ -1 +1,2 @@\n-old\n+new\n+more\n"},
                {"old_path": "b.ts", "new_path": "c.ts", "renamed_file": True, "diff": ""},
                {"old_path": "d.ts", "new_path": "d.ts", "new_file": True, "diff": "@@ -0,0 +1 @@\n+x\n"}],
        }
        async with gitlab(rows) as client:
            full = await client.get_pull_request("grp/sub", "proj", 5)
            slim = await client.get_pull_request("grp/sub", "proj", 5, include_patches=False)
        self.assertEqual((full["head"]["sha"], full["base"]["sha"], full["changed_files_total"]), ("H", "B", 2))
        self.assertEqual([(f["filename"], f["status"], f["additions"], f["deletions"]) for f in full["changed_files"]],
                         [("a.ts", "modified", 2, 1), ("c.ts", "renamed", 0, 0), ("d.ts", "added", 1, 0)])
        self.assertIn("patch", full["changed_files"][0])
        self.assertNotIn("patch", slim["changed_files"][0])
        self.assertFalse(full["files_has_more"])

    async def test_the_diff_comes_in_windows_and_can_be_cut_to_one_file(self):
        diff = "diff --git a/a.ts b/a.ts\n+one\ndiff --git a/b.ts b/b.ts\n+two\n"
        async with gitlab({P + "/merge_requests/5/raw_diffs": httpx.Response(200, text=diff)}) as client:
            one = await client.get_pull_request_diff("grp/sub", "proj", 5, path="b.ts")
            window = await client.get_pull_request_diff("grp/sub", "proj", 5, max_chars=10)
            with self.assertRaisesRegex(GitLabAPIError, "no change to that path"):
                await client.get_pull_request_diff("grp/sub", "proj", 5, path="zzz")
        self.assertEqual(one["diff"], "diff --git a/b.ts b/b.ts\n+two\n")
        self.assertTrue(window["truncated"])
        self.assertEqual(window["next_offset"], 10)

    async def test_a_file_is_read_at_the_default_branch_and_a_folder_gets_a_hint(self):
        seen = []
        rows = {
            P: {"default_branch": "trunk"},
            P + "/repository/files/src/app.ts": {"encoding": "base64", "file_path": "src/app.ts", "blob_id": "b1",
                                                 "content": base64.b64encode(b"hello").decode()},
        }
        async with gitlab(rows, seen) as client:
            data = await client.get_file_contents("grp/sub", "proj", "src/app.ts")
            self.assertEqual((data["content"], data["sha"]), ("hello", "b1"))
            self.assertEqual(data["html_url"], "https://gitlab.com/grp/sub/proj/-/blob/trunk/src/app.ts")
            with self.assertRaisesRegex(GitLabAPIError, "list_directory"):
                await client.get_file_contents("grp/sub", "proj", "src", ref="trunk")
        files_call = [r for r in seen if "repository/files" in r.url.raw_path.decode()][0]
        self.assertIn("src%2Fapp.ts", files_call.url.raw_path.decode(), "a file path is one URL segment")
        self.assertEqual(files_call.url.params["ref"], "trunk")

    async def test_a_folder_is_listed_with_our_entry_kinds(self):
        rows = {P + "/repository/tree": [{"id": "1", "name": "src", "type": "tree", "path": "src"},
                                         {"id": "2", "name": "a.md", "type": "blob", "path": "a.md"}]}
        async with gitlab(rows) as client:
            data = await client.list_directory("grp/sub", "proj")
        self.assertEqual([(e["name"], e["type"]) for e in data["entries"]], [("src", "dir"), ("a.md", "file")])
        self.assertFalse(data["truncated"])

    async def test_branches_commits_search_and_issues(self):
        rows = {
            P + "/repository/branches": [{"name": "main", "commit": {"id": "c1"}, "protected": True}],
            P + "/repository/commits": [{"id": "c1", "title": "Add", "author_name": "Kim", "authored_date": "d", "web_url": "w"}],
            P + "/search": [{"filename": "src/a.ts", "path": "src/a.ts", "ref": "main", "startline": 7, "data": "foo()"}],
            P + "/issues": [{"iid": 2, "title": "Bug", "state": "opened", "author": {"username": "kim"}, "description": "x",
                             "web_url": "w", "user_notes_count": 1, "updated_at": "t"}],
            P + "/issues/2": {"iid": 2, "title": "Bug", "state": "opened", "author": {"username": "kim"}, "description": "x", "web_url": "w"},
            P + "/issues/2/notes": [{"id": 1, "author": {"username": "lee"}, "body": "me too", "created_at": "t"},
                                    {"id": 2, "author": {"username": "bot"}, "body": "changed label", "system": True}],
        }
        async with gitlab(rows) as client:
            self.assertEqual((await client.list_branches("grp/sub", "proj"))["branches"][0]["sha"], "c1")
            self.assertEqual((await client.list_commits("grp/sub", "proj"))["items"][0]["author"], "Kim")
            found = (await client.search_code("grp/sub", "proj", "foo"))["items"][0]
            self.assertEqual((found["path"], found["line"]), ("src/a.ts", 7))
            self.assertTrue(found["html_url"].endswith("/-/blob/main/src/a.ts#L7"))
            self.assertEqual((await client.list_issues("grp/sub", "proj"))["items"][0]["number"], 2)
            issue = await client.get_issue("grp/sub", "proj", 2)
        self.assertEqual([c["user"] for c in issue["comments"]], ["lee"], "system notes are not comments")

    async def test_the_conversation_separates_inline_and_general_comments(self):
        rows = {
            P + "/merge_requests/5/discussions": [
                {"notes": [{"id": 1, "type": "DiffNote", "author": {"username": "kim"}, "body": "rename",
                            "position": {"new_path": "a.ts", "new_line": 4}},
                           {"id": 2, "author": {"username": "lee"}, "body": "agree"}]},
                {"notes": [{"id": 3, "system": True, "author": {"username": "bot"}, "body": "assigned"}]},
                {"notes": [{"id": 4, "author": {"username": "kim"}, "body": "LGTM", "created_at": "t"}]}],
            P + "/merge_requests/5/approvals": {"approved_by": [{"user": {"id": 9, "username": "lee"}}]},
        }
        async with gitlab(rows) as client:
            data = await client.get_pull_request_conversation("grp/sub", "proj", 5)
        self.assertEqual([(c["path"], c["line"]) for c in data["review_comments"]], [("a.ts", 4)])
        self.assertEqual([c["body"] for c in data["issue_comments"]], ["agree", "LGTM"])
        self.assertEqual([(r["user"], r["state"]) for r in data["reviews"]], [("lee", "APPROVED")])
        self.assertIsNone(data["next_page"])

    async def test_ci_checks_are_the_jobs_of_the_newest_pipeline(self):
        seen = []
        rows = {
            P + "/pipelines": [{"id": 70, "status": "failed", "web_url": "pw"}],
            P + "/pipelines/70/jobs": [
                {"name": "test", "stage": "test", "status": "failed", "started_at": "s", "finished_at": "f", "web_url": "j1"},
                {"name": "deploy", "stage": "deploy", "status": "running", "web_url": "j2"},
                {"name": "lint", "stage": "test", "status": "canceled", "web_url": "j3"}],
        }
        async with gitlab(rows, seen) as client:
            by_sha = await client.get_ci_checks("grp/sub", "proj", "a" * 40)
            await client.get_ci_checks("grp/sub", "proj", "main")
        self.assertEqual([(c["name"], c["status"], c["conclusion"]) for c in by_sha["check_runs"]],
                         [("test", "completed", "failure"), ("deploy", "in_progress", None), ("lint", "completed", "cancelled")])
        self.assertEqual(by_sha["pipeline"]["id"], 70)
        pipelines = [r for r in seen if r.url.path.endswith("/pipelines")]
        self.assertIn("sha", pipelines[0].url.params)
        self.assertIn("ref", pipelines[1].url.params)

    async def test_errors_name_gitlab(self):
        async with gitlab({}) as client:
            with self.assertRaisesRegex(GitLabAPIError, "GitLab resource was not found"):
                await client.get_repository("grp", "none")
        for status, text in ((401, "revoked"), (403, "denied"), (500, "HTTP 500")):
            async with gitlab({P: httpx.Response(status, json={})}) as client:
                with self.assertRaisesRegex(GitLabAPIError, text):
                    await client.get_repository("grp/sub", "proj")


class BitbucketClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_pull_request_states_and_paging(self):
        seen = []
        rows = {B + "/pullrequests": {"next": "https://api.bitbucket.org/2.0/x?page=2", "values": [
            {"id": 8, "title": "T", "state": "OPEN", "author": {"nickname": "kim"}, "links": {"html": {"href": "u"}},
             "source": {"branch": {"name": "f"}}, "destination": {"branch": {"name": "main"}}, "updated_on": "t"}]}}
        async with bitbucket(rows, seen) as client:
            data = await client.list_pull_requests("acme", "shop", state="closed", per_page=1)
        self.assertEqual(seen[0].url.params.get_list("state"), ["MERGED", "DECLINED", "SUPERSEDED"])
        self.assertEqual(seen[0].url.params["pagelen"], "1")
        self.assertEqual((data["items"][0]["number"], data["items"][0]["state"], data["items"][0]["author"]), (8, "open", "kim"))
        self.assertEqual((data["has_more"], data["next_page"]), (True, 2))

    async def test_a_pull_request_gets_its_patches_from_the_whole_diff(self):
        diff = "diff --git a/a.ts b/a.ts\n+one\ndiff --git a/b.ts b/b.ts\n+two\n"
        rows = {
            B + "/pullrequests/8": {"id": 8, "title": "T", "description": "d", "state": "OPEN", "author": {"nickname": "kim"},
                                    "links": {"html": {"href": "u"}}, "source": {"branch": {"name": "f"}, "commit": {"hash": "H"}},
                                    "destination": {"branch": {"name": "main"}, "commit": {"hash": "B"}}},
            B + "/pullrequests/8/diffstat": {"size": 2, "values": [
                {"status": "modified", "lines_added": 1, "lines_removed": 0, "old": {"path": "a.ts"}, "new": {"path": "a.ts"}},
                {"status": "added", "lines_added": 1, "lines_removed": 0, "old": None, "new": {"path": "b.ts"}}]},
            B + "/pullrequests/8/diff": httpx.Response(200, text=diff),
        }
        async with bitbucket(rows) as client:
            full = await client.get_pull_request("acme", "shop", 8)
            slim = await client.get_pull_request("acme", "shop", 8, include_patches=False)
            one = await client.get_pull_request_diff("acme", "shop", 8, path="b.ts")
        self.assertEqual((full["head"]["sha"], full["changed_files_total"]), ("H", 2))
        self.assertEqual([f["patch"] for f in full["changed_files"]],
                         ["diff --git a/a.ts b/a.ts\n+one\n", "diff --git a/b.ts b/b.ts\n+two\n"])
        self.assertNotIn("patch", slim["changed_files"][0])
        self.assertEqual(one["diff"], "diff --git a/b.ts b/b.ts\n+two\n")

    async def test_a_pull_request_diff_that_redirects_is_followed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == B + "/pullrequests/8/diff":
                return httpx.Response(302, headers={"Location": "https://api.bitbucket.org/2.0/repositories/acme/shop/diff/x"})
            return httpx.Response(200, text="diff --git a/a b/a\n+x\n")
        async with BitbucketClient("t", transport=httpx.MockTransport(handler)) as client:
            data = await client.get_pull_request_diff("acme", "shop", 8)
        self.assertIn("+x", data["diff"])

    async def test_a_file_needs_a_ref_and_a_folder_is_not_a_file(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            path = request.url.path
            if path == B:
                return answer({"mainbranch": {"name": "main"}})
            if path == B + "/src/main/README.md":
                if request.url.params.get("format") == "meta":
                    return answer({"type": "commit_file", "path": "README.md", "commit": {"hash": "c1"},
                                   "links": {"html": {"href": "https://bitbucket.org/acme/shop/src/main/README.md"}}})
                return httpx.Response(200, text="hello")
            if path == B + "/src/main/src":
                return answer({"type": "commit_directory", "path": "src"})
            return answer({}, 404)

        async with BitbucketClient("t", transport=httpx.MockTransport(handler)) as client:
            data = await client.get_file_contents("acme", "shop", "README.md")
            with self.assertRaisesRegex(BitbucketAPIError, "list_directory"):
                await client.get_file_contents("acme", "shop", "src", ref="main")
        self.assertEqual((data["content"], data["sha"]), ("hello", "c1"))

    async def test_a_folder_listing(self):
        rows = {B: {"mainbranch": {"name": "main"}},
                B + "/src/main/": {"values": [{"path": "src", "type": "commit_directory", "commit": {"hash": "c"}},
                                              {"path": "README.md", "type": "commit_file", "size": 5, "commit": {"hash": "c"}}]}}
        async with bitbucket(rows) as client:
            data = await client.list_directory("acme", "shop")
        self.assertEqual([(e["name"], e["type"], e["size"]) for e in data["entries"]], [("src", "dir", None), ("README.md", "file", 5)])

    async def test_a_folder_listing_pages_with_the_token_of_next_never_with_a_number(self):
        """Bitbucket's `src` listing answers `400 Invalid page` to `page=1`; its `next` link carries an opaque token."""
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(dict(request.url.params))
            path = request.url.path
            if path == B:
                return answer({"mainbranch": {"name": "main"}})
            if path == B + "/src/main/db/migrations/":
                page = request.url.params.get("page")
                if page is not None and not page.isalpha():
                    return httpx.Response(400, json={"type": "error", "error": {"message": "Invalid page"}})
                if page is None:
                    return answer({"values": [{"path": "db/migrations/001.sql", "type": "commit_file", "size": 1, "commit": {"hash": "c"}}],
                                   "next": B + "/src/main/db/migrations/?pagelen=100&page=ByUK"})
                return answer({"values": [{"path": "db/migrations/002.sql", "type": "commit_file", "size": 2, "commit": {"hash": "c"}}]})
            return answer({}, 404)

        async with BitbucketClient("t", transport=httpx.MockTransport(handler)) as client:
            data = await client.list_directory("acme", "shop", "db/migrations")
        self.assertEqual([e["name"] for e in data["entries"]], ["001.sql", "002.sql"])
        self.assertFalse(data["truncated"])
        listing = [p for p in seen if "pagelen" in p]
        self.assertNotIn("page", listing[0])
        self.assertEqual(listing[1]["page"], "ByUK")

    async def test_a_bitbucket_400_says_what_bitbucket_said(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"type": "error", "error": {"message": "Invalid page"}})

        async with BitbucketClient("t", transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(BitbucketAPIError, "rejected the request: Invalid page"):
                await client.get_repository("acme", "shop")

    async def test_comments_reviews_and_build_statuses(self):
        rows = {
            B + "/pullrequests/8/comments": {"values": [
                {"id": 1, "user": {"nickname": "kim"}, "content": {"raw": "rename"}, "inline": {"path": "a.ts", "to": 4},
                 "links": {"html": {"href": "c1"}}},
                {"id": 2, "user": {"nickname": "lee"}, "content": {"raw": "ok"}, "created_on": "t", "links": {"html": {"href": "c2"}}},
                {"id": 3, "deleted": True, "user": {"nickname": "x"}, "content": {"raw": "gone"}}]},
            B + "/pullrequests/8": {"links": {"html": {"href": "pr"}}, "participants": [
                {"user": {"nickname": "lee", "uuid": "{u}"}, "state": "approved", "approved": True},
                {"user": {"nickname": "kim", "uuid": "{k}"}, "state": None, "approved": False}]},
            B + "/commit/main": {"hash": "H1"},
            B + "/commit/H1/statuses": {"size": 2, "values": [
                {"name": "build", "key": "pipelines", "state": "SUCCESSFUL", "url": "u1", "created_on": "a", "updated_on": "b"},
                {"name": "deploy", "key": "pipelines", "state": "INPROGRESS", "url": "u2", "created_on": "a", "updated_on": "b"}]},
        }
        async with bitbucket(rows) as client:
            talk = await client.get_pull_request_conversation("acme", "shop", 8)
            ci = await client.get_ci_checks("acme", "shop", "main")
        self.assertEqual([(c["path"], c["line"]) for c in talk["review_comments"]], [("a.ts", 4)])
        self.assertEqual([c["body"] for c in talk["issue_comments"]], ["ok"])
        self.assertEqual([(r["user"], r["state"]) for r in talk["reviews"]], [("lee", "APPROVED")])
        self.assertEqual([(c["name"], c["status"], c["conclusion"]) for c in ci["check_runs"]],
                         [("build", "completed", "success"), ("deploy", "in_progress", None)])
        self.assertIsNone(ci["check_runs"][1]["completed_at"])

    async def test_commits_issues_and_a_disabled_issue_tracker(self):
        rows = {
            B + "/commits": {"values": [{"hash": "c1", "message": "Add", "date": "d", "author": {"raw": "Kim <k@x>"},
                                         "links": {"html": {"href": "w"}}}]},
            B + "/issues": {"values": [{"id": 4, "title": "Bug", "state": "open", "reporter": {"nickname": "kim"},
                                        "content": {"raw": "x"}, "links": {"html": {"href": "w"}}, "updated_on": "t"}]},
        }
        seen = []
        async with bitbucket(rows, seen) as client:
            self.assertEqual((await client.list_commits("acme", "shop"))["items"][0]["author"], "Kim <k@x>")
            self.assertEqual((await client.list_issues("acme", "shop", state="open"))["items"][0]["number"], 4)
        self.assertIn('state="open"', seen[-1].url.params["q"])
        async with bitbucket({}) as client:
            with self.assertRaisesRegex(BitbucketAPIError, "no issue tracker"):
                await client.list_issues("acme", "shop")

    async def test_code_search_failure_says_what_to_do_instead(self):
        async with bitbucket({}) as client:
            with self.assertRaisesRegex(BitbucketAPIError, "get_file_contents"):
                await client.search_code("acme", "shop", "foo")


class ToolsOnOtherPlatformsTests(unittest.IsolatedAsyncioTestCase):
    """The same MCP tools, with an account of another platform signed in."""

    def use(self, subject, client_class, rows):
        server.STORE.save_github_connection(subject, "kim", "access", "refresh", int(time.time()) + 3600, int(time.time()))
        self.addCleanup(server.STORE.delete_github_connection, subject)
        patcher = mock.patch.object(server, "_subject", return_value=subject)
        patcher.start()
        self.addCleanup(patcher.stop)
        make = {GitLabClient: lambda token: GitLabClient(token, transport=httpx.MockTransport(table(rows)), base="https://gitlab.com"),
                BitbucketClient: lambda token: BitbucketClient(token, transport=httpx.MockTransport(table(rows)))}[client_class]
        platform = platforms.platform_of(subject)
        patcher = mock.patch.dict(server._CLIENTS, {platform: make})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def call(self, name, **arguments):
        content = await server.mcp.call_tool(name, arguments)
        blocks = content[0] if isinstance(content, tuple) else content
        text = blocks[0].text if isinstance(blocks, list) else blocks
        return json.loads(text) if str(text).lstrip().startswith(("{", "[")) else text

    async def test_a_gitlab_account_reads_merge_requests_through_the_same_tools(self):
        self.use("gitlab:7", GitLabClient, {P + "/merge_requests": [
            {"iid": 3, "title": "Fix", "state": "opened", "author": {"username": "kim"}, "source_branch": "f",
             "target_branch": "main", "web_url": "u", "updated_at": "t"}]})
        data = await self.call("list_pull_requests", owner="grp/sub", repo="proj")
        self.assertEqual(data["items"][0]["number"], 3)

    async def test_a_bitbucket_account_reads_through_the_same_tools(self):
        self.use("bitbucket:{acc}", BitbucketClient, {B: {"full_name": "acme/shop", "mainbranch": {"name": "main"},
                                                          "is_private": True, "links": {"html": {"href": "u"}}}})
        data = await self.call("get_repository", owner="acme", repo="shop")
        self.assertEqual((data["full_name"], data["default_branch"], data["private"]), ("acme/shop", "main", True))

    async def test_a_tool_error_names_the_platform_that_answered(self):
        self.use("gitlab:7", GitLabClient, {})
        with self.assertRaisesRegex(ToolError, "GitLab error: GitLab resource was not found"):
            await self.call("get_repository", owner="grp", repo="none")
        self.use("bitbucket:{acc}", BitbucketClient, {})
        with self.assertRaisesRegex(ToolError, "Bitbucket error: Bitbucket resource was not found"):
            await self.call("get_repository", owner="acme", repo="none")

    async def test_the_status_names_the_platform_and_the_account(self):
        self.use("gitlab:7", GitLabClient, {})
        status = await self.call("connection_status")
        self.assertEqual((status["platform"], status["connected"], status["login"], status["host"]),
                         ("gitlab", True, "kim", "https://gitlab.com"))
        self.assertNotIn("install_url", status)
        self.assertEqual(await self.call("github_connection_status"), status, "the old name answers the same")

    async def test_disconnect_works_for_any_platform(self):
        self.use("bitbucket:{acc}", BitbucketClient, {})
        await self.call("disconnect")
        self.assertIsNone(server.STORE.get_github_connection("bitbucket:{acc}"))


class RefreshOtherPlatformsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(server._REFRESH_LOCKS.clear)

    def answers(self, handler):
        patcher = mock.patch.object(
            server.httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def expired(self, subject):
        server.STORE.save_github_connection(subject, "kim", "old", "old_refresh", int(time.time()) - 10, int(time.time()))
        self.addCleanup(server.STORE.delete_github_connection, subject)

    async def test_gitlab_refresh_goes_to_gitlab_with_the_client_in_the_form(self):
        self.expired("gitlab:7")
        seen = []

        def handler(request):
            seen.append(request)
            return answer({"access_token": "new", "refresh_token": "new_r", "expires_in": 7200})

        self.answers(handler)
        self.assertEqual(await server._github_access_token("gitlab:7"), "new")
        self.assertEqual(str(seen[0].url), "https://gitlab.com/oauth/token")
        form = parse_qs(seen[0].content.decode())
        self.assertEqual((form["grant_type"], form["client_id"], form["client_secret"], form["refresh_token"]),
                         (["refresh_token"], ["gl-id"], ["gl-secret"], ["old_refresh"]))
        self.assertEqual(server.STORE.get_github_connection("gitlab:7")["refresh_token"], "new_r")

    async def test_bitbucket_refresh_uses_basic_auth(self):
        self.expired("bitbucket:{acc}")
        seen = []

        def handler(request):
            seen.append(request)
            return answer({"access_token": "new", "refresh_token": "old_refresh", "expires_in": 7200})

        self.answers(handler)
        self.assertEqual(await server._github_access_token("bitbucket:{acc}"), "new")
        self.assertEqual(str(seen[0].url), "https://bitbucket.org/site/oauth2/access_token")
        self.assertEqual(seen[0].headers["authorization"], "Basic " + base64.b64encode(b"bb-id:bb-secret").decode())
        self.assertNotIn("client_secret", seen[0].content.decode())

    async def test_a_dead_refresh_token_unlinks_and_names_the_platform(self):
        self.expired("gitlab:7")
        self.answers(lambda request: answer({"error": "invalid_grant"}, 400))
        with self.assertRaisesRegex(GitLabAPIError, "Reconnect GitLab"):
            await server._github_access_token("gitlab:7")
        self.assertIsNone(server.STORE.get_github_connection("gitlab:7"))

    async def test_a_temporary_failure_keeps_the_connection(self):
        self.expired("bitbucket:{acc}")
        self.answers(lambda request: httpx.Response(502, text="bad gateway"))
        with self.assertRaisesRegex(BitbucketAPIError, "Try again"):
            await server._github_access_token("bitbucket:{acc}")
        self.assertIsNotNone(server.STORE.get_github_connection("bitbucket:{acc}"))

    async def test_nothing_linked_names_the_platform(self):
        with self.assertRaisesRegex(GitLabAPIError, "No GitLab account is linked"):
            await server._github_access_token("gitlab:404")


class ExchangeCodeTests(unittest.IsolatedAsyncioTestCase):
    def answers(self, handler):
        patcher = mock.patch.object(
            platforms.httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_gitlab_code_becomes_a_gitlab_subject(self):
        def handler(request):
            if request.url.path == "/oauth/token":
                form = parse_qs(request.content.decode())
                assert form["code"] == ["the-code"] and form["redirect_uri"] == ["http://localhost:8000/oauth/gitlab/callback"]
                return answer({"access_token": "a", "refresh_token": "r", "expires_in": 7200})
            assert request.headers["authorization"] == "Bearer a"
            return answer({"id": 55, "username": "kim"})

        self.answers(handler)
        subject, login, access, refresh, expires = await platforms.exchange_code(
            "gitlab", "the-code", "http://localhost:8000/oauth/gitlab/callback")
        self.assertEqual((subject, login, access, refresh), ("gitlab:55", "kim", "a", "r"))
        self.assertGreater(expires, time.time())

    async def test_bitbucket_code_becomes_a_bitbucket_subject(self):
        def handler(request):
            if request.url.host == "bitbucket.org":
                assert request.headers["authorization"].startswith("Basic ")
                return answer({"access_token": "a", "refresh_token": "r", "expires_in": 7200})
            return answer({"account_id": "acc1", "uuid": "{u}", "nickname": "kim", "display_name": "Kim N"})

        self.answers(handler)
        subject, login, *_ = await platforms.exchange_code("bitbucket", "c", "http://localhost:8000/oauth/bitbucket/callback")
        self.assertEqual((subject, login), ("bitbucket:acc1", "kim"))

    async def test_a_refusal_is_an_error_without_secrets_in_it(self):
        self.answers(lambda request: answer({"error": "invalid_grant"}))
        with self.assertRaises(RuntimeError) as caught:
            await platforms.exchange_code("gitlab", "bad", "http://localhost:8000/oauth/gitlab/callback")
        self.assertNotIn("gl-secret", str(caught.exception))


class SignInTests(unittest.TestCase):
    """The consent page offers the platforms that are set up and the callbacks bring the account back to the tool."""

    def setUp(self):
        self.http = TestClient(server.build_app(), base_url="http://localhost:8000")

    def open_consent(self):
        client = self.http.post("/register", json={
            "client_name": "Claude Code", "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}).json()
        location = self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"], "redirect_uri": LOCAL, "code_challenge": challenge(),
            "code_challenge_method": "S256", "scope": "github:read", "state": "tool-state"}, follow_redirects=False).headers["location"]
        page = self.http.get(location)
        import re
        return location.split("state=")[1], re.search(r'name="csrf" value="([^"]+)"', page.text).group(1), page

    def post(self, state, csrf, action):
        return self.http.post("/oauth/choose/consent", data={"state": state, "csrf": csrf, "action": action}, follow_redirects=False)

    def test_the_page_offers_every_platform_that_is_set_up(self):
        _, _, page = self.open_consent()
        for text in ("Continue with GitLab", "Continue with Bitbucket", "read_api", "Continue with GitHub"):
            self.assertIn(text, page.text)
        with mock.patch.dict(os.environ, {"GITLAB_CLIENT_ID": "", "BITBUCKET_CLIENT_SECRET": ""}):
            _, _, page = self.open_consent()
        self.assertNotIn("Continue with GitLab", page.text)
        self.assertNotIn("Continue with Bitbucket", page.text)
        self.assertIn("Continue with GitHub", page.text)

    def test_gitlab_sign_in_starts_on_gitlab_with_a_read_only_scope(self):
        state, csrf, _ = self.open_consent()
        response = self.post(state, csrf, "start_gitlab")
        self.assertEqual(response.status_code, 303)
        target = urlsplit(response.headers["location"])
        query = parse_qs(target.query)
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", "https://gitlab.com/oauth/authorize")
        self.assertEqual((query["client_id"], query["scope"], query["response_type"], query["state"]),
                         (["gl-id"], ["read_api"], ["code"], [state]))
        self.assertEqual(query["redirect_uri"], ["http://localhost:8000/oauth/gitlab/callback"])
        self.assertIn("peerloop_flow=", response.headers["set-cookie"])

    def test_a_different_account_can_be_chosen_on_github_and_gitlab(self):
        state, csrf, page = self.open_consent()
        for text in ("GitHub: Use a different account", "GitLab: Use a different account", "private window"):
            self.assertIn(text, page.text)
        steps = self.post(state, csrf, "switch")
        self.assertEqual(steps.status_code, 200, "GitHub: first the one page, no redirect yet")
        self.assertIn('href="https://github.com/logout" target="_blank" rel="noopener noreferrer"', steps.text)
        self.assertIn('name="action" value="go_github"', steps.text)
        self.assertIn("Continue to GitHub", steps.text)
        github = parse_qs(urlsplit(self.post(state, csrf, "go_github").headers["location"]).query)
        self.assertEqual(github["prompt"], ["select_account"])
        state, csrf, _ = self.open_consent()
        steps = self.post(state, csrf, "switch_gitlab")
        self.assertEqual(steps.status_code, 200, "GitLab: first the two steps, no redirect yet")
        self.assertIn('href="https://gitlab.com/" target="_blank" rel="noopener noreferrer"', steps.text)
        self.assertNotIn("sign_out", steps.text, "GitLab signs out only on a POST: a link to it answers 404")
        self.assertNotIn("Step 1 of 2", steps.text, "one page now: the link and the Continue button together")
        self.assertNotIn("next_gitlab", steps.text)
        self.assertIn('name="action" value="go_gitlab"', steps.text)
        self.assertIn("Continue to GitLab", steps.text)
        self.assertEqual(self.post(state, csrf, "next_gitlab").status_code, 400, "the middle step no longer exists")
        gitlab = parse_qs(urlsplit(self.post(state, csrf, "go_gitlab").headers["location"]).query)
        self.assertEqual((gitlab["prompt"], gitlab["scope"]), (["login"], ["read_api"]))
        for action in ("start", "start_gitlab"):
            state, csrf, _ = self.open_consent()
            plain = parse_qs(urlsplit(self.post(state, csrf, action).headers["location"]).query)
            self.assertNotIn("prompt", plain, "the normal button keeps the signed-in account")

    def test_bitbucket_shows_the_two_steps_with_its_sign_out_page(self):
        state, csrf, page = self.open_consent()
        self.assertIn("Bitbucket: Use a different account", page.text)
        steps = self.post(state, csrf, "switch_bitbucket")
        self.assertEqual(steps.status_code, 200)
        self.assertIn('href="https://bitbucket.org/account/signout/" target="_blank" rel="noopener noreferrer"', steps.text)
        self.assertIn("id.atlassian.com", steps.text)
        self.assertNotIn("next_bitbucket", steps.text)
        self.assertIn('name="action" value="go_bitbucket"', steps.text)
        self.assertIn("Continue to Bitbucket", steps.text)
        self.assertEqual(self.http.post("/oauth/gitlab/consent", data={"state": state, "csrf": csrf, "action": "switch"},
                                        follow_redirects=False).status_code, 400, "GitHub's switch is not offered on the GitLab page")
        target = urlsplit(self.post(state, csrf, "go_bitbucket").headers["location"])
        self.assertEqual((target.netloc, target.path), ("bitbucket.org", "/site/oauth2/authorize"))

    def test_bitbucket_sign_in_starts_on_bitbucket(self):
        state, csrf, _ = self.open_consent()
        response = self.post(state, csrf, "start_bitbucket")
        target = urlsplit(response.headers["location"])
        self.assertEqual((target.netloc, target.path), ("bitbucket.org", "/site/oauth2/authorize"))
        self.assertEqual(parse_qs(target.query)["client_id"], ["bb-id"])

    def test_a_platform_that_is_not_set_up_cannot_be_chosen(self):
        state, csrf, _ = self.open_consent()
        with mock.patch.dict(os.environ, {"GITLAB_CLIENT_SECRET": ""}):
            self.assertEqual(self.post(state, csrf, "start_gitlab").status_code, 400)
        self.assertEqual(self.post(state, csrf, "start_nothing").status_code, 400)
        self.assertIsNotNone(server.STORE.get_pending(state, int(time.time())), "a refused choice leaves the request alone")

    def test_the_callback_links_the_account_and_hands_a_code_to_the_tool(self):
        for action, path, account in (("start_gitlab", "/oauth/gitlab/callback", ("gitlab:55", "kim")),
                                      ("start_bitbucket", "/oauth/bitbucket/callback", ("bitbucket:acc1", "lee"))):
            state, csrf, _ = self.open_consent()
            self.assertEqual(self.post(state, csrf, action).status_code, 303)

            async def fake_exchange(platform, code, callback_url, account=account):
                self.assertEqual(callback_url, f"http://localhost:8000/oauth/{platform}/callback")
                return account[0], account[1], "acc_tok", "ref_tok", int(time.time()) + 3600

            with mock.patch.object(server, "exchange_platform_code", fake_exchange):
                back = self.http.get(path, params={"state": state, "code": "c"}, follow_redirects=False)
            self.assertEqual(back.status_code, 200, "a page that names the account, not a redirect")
            self.assertIn(f'<span class="pill">{account[1]}</span>', back.text)
            self.assertIn(f"Yes, continue as {account[1]}", back.text, "the button names the linked account")
            self.assertIn("did not sign out", back.text, "the warning covers a user who forgot to sign out")
            import re
            new_csrf = re.search(r'name="csrf" value="([^"]+)"', back.text).group(1)
            answer = lambda choice: self.http.post("/oauth/github/continue", data={"state": state, "csrf": new_csrf, "action": choice},
                                                   follow_redirects=False)
            steps = answer("switch")  # the user wants another account: first the two steps, request still alive
            self.assertEqual(steps.status_code, 200)
            self.assertIn('value="switch_go"', steps.text, "the Continue button is on the same page as the sign-out link")
            self.assertNotIn("switch_next", steps.text)
            switched = answer("switch_go")  # then back to the platform
            self.assertEqual(switched.status_code, 303)
            self.assertEqual(urlsplit(switched.headers["location"]).netloc, "gitlab.com" if "gitlab" in path else "bitbucket.org")
            self.assertEqual(answer("refresh").status_code, 400, "only the GitHub page has a list to refresh")
            back = answer("continue")
            self.assertEqual(back.status_code, 303, back.text)
            self.assertEqual(urlsplit(back.headers["location"]).netloc, urlsplit(LOCAL).netloc)
            self.assertEqual(parse_qs(urlsplit(back.headers["location"]).query)["state"], ["tool-state"])
            self.assertIn(answer("continue").status_code, {400, 403}, "spent")
            stored = server.STORE.get_github_connection(account[0])
            self.assertEqual((stored["login"], stored["access_token"], stored["refresh_token"]), (account[1], "acc_tok", "ref_tok"))
            self.addCleanup(server.STORE.delete_github_connection, account[0])

    def test_the_callback_only_works_in_the_browser_that_confirmed(self):
        state, _, _ = self.open_consent()
        stranger = TestClient(server.build_app(), base_url="http://localhost:8000")
        for path in ("/oauth/gitlab/callback", "/oauth/bitbucket/callback"):
            self.assertEqual(stranger.get(path, params={"state": state, "code": "c"}, follow_redirects=False).status_code, 400)
            self.assertEqual(self.http.get(path, params={"state": state, "code": "c"}, follow_redirects=False).status_code, 400)

    def test_a_refusal_on_the_platform_keeps_the_link_alive_so_another_account_can_be_tried(self):
        state, csrf, _ = self.open_consent()
        self.post(state, csrf, "start_gitlab")
        back = self.http.get("/oauth/gitlab/callback", params={"state": state, "error": "access_denied"}, follow_redirects=False)
        self.assertEqual(back.status_code, 303)
        target = urlsplit(back.headers["location"])
        self.assertEqual((target.netloc, target.path), ("localhost:8000", "/oauth/choose/consent"), "the consent page of the service, not the tool")
        self.assertEqual(parse_qs(target.query), {"state": [state], "notice": ["refused"]})
        self.assertIsNotNone(server.STORE.get_pending(state, int(time.time())), "the request is still there")
        self.assertNotIn("did not finish", self.http.get(target.path, params={"state": state}).text, "only with the notice")
        page = self.http.get(target.path, params={"state": state, "notice": "refused"}, follow_redirects=False)
        self.assertEqual(page.status_code, 200)
        self.assertIn("did not finish the sign-in", page.text)
        self.assertIn("Use a different account", page.text)
        # and the user can start again, with another account this time
        import re
        fresh_csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        again = self.http.post(target.path, data={"state": state, "csrf": fresh_csrf, "action": "go_gitlab"}, follow_redirects=False)
        self.assertEqual(again.status_code, 303, again.text)
        self.assertEqual(parse_qs(urlsplit(again.headers["location"]).query)["prompt"], ["login"])

    def test_after_too_many_refusals_the_tool_is_told_access_denied(self):
        state, csrf, _ = self.open_consent()
        self.post(state, csrf, "start_gitlab")
        last = None
        for _ in range(server.MAX_REFUSALS):
            last = self.http.get("/oauth/gitlab/callback", params={"state": state, "error": "access_denied"}, follow_redirects=False)
        self.assertEqual(parse_qs(urlsplit(last.headers["location"]).query)["error"], ["access_denied"])
        self.assertIsNone(server.STORE.get_pending(state, int(time.time())), "the request is gone")

    def test_the_github_consent_page_has_one_main_button_and_no_separate_sign_out_link(self):
        _, _, page = self.open_consent()
        self.assertIn("Continue with GitHub", page.text)
        self.assertIn('name="action" value="start"', page.text, "the one button signs in first, then the callback detects the install")
        for gone in ("Already installed?", "Sign out first", "github.com/logout"):
            self.assertNotIn(gone, page.text)
        state, csrf, _ = self.open_consent()
        started = self.post(state, csrf, "start")
        self.assertEqual(started.status_code, 303)
        self.assertIn("login/oauth/authorize", started.headers["location"])
        self.assertNotIn("installations/new", started.headers["location"],
                         "no install page before the sign-in: it is offered after it, only when nothing is installed")

    def test_the_consent_page_warns_that_the_tool_stops_waiting_after_a_few_minutes(self):
        _, _, page = self.open_consent()
        self.assertIn("has stopped waiting", page.text)
        self.assertIn("about 5", page.text)

    def test_a_platform_that_fails_gives_a_plain_error_page(self):
        state, csrf, _ = self.open_consent()
        self.post(state, csrf, "start_bitbucket")

        async def failing(platform, code, callback_url):
            raise RuntimeError("Bitbucket did not return an access token.")

        with mock.patch.object(server, "exchange_platform_code", failing):
            back = self.http.get("/oauth/bitbucket/callback", params={"state": state, "code": "c"}, follow_redirects=False)
        self.assertEqual(back.status_code, 502)
        self.assertIn("Bitbucket", back.text)

    def test_the_new_callbacks_are_rate_limited_like_the_github_one(self):
        names = {rule.name for rule in server.security.default_rules()}
        self.assertLessEqual({"gitlab-oauth", "bitbucket-oauth"}, names)


if __name__ == "__main__":
    unittest.main()


class PerPlatformEntryTests(unittest.TestCase):
    """Each platform has its own MCP address and its own consent page: an entry made for Bitbucket never shows GitHub."""

    def setUp(self):
        self.http = TestClient(server.build_app(), base_url="http://localhost:8000")

    def open_consent(self, platform):
        import re
        client = self.http.post("/register", json={
            "client_name": "Claude Code", "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}).json()
        location = self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"], "redirect_uri": LOCAL, "code_challenge": challenge(),
            "code_challenge_method": "S256", "scope": "github:read", "state": "tool-state",
            "resource": f"http://localhost:8000/mcp/{platform}"}, follow_redirects=False).headers["location"]
        page = self.http.get(location)
        return location, page, re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    def test_every_platform_has_its_own_address_that_asks_for_a_sign_in(self):
        for platform in ("github", "gitlab", "bitbucket"):
            answer = self.http.post(f"/mcp/{platform}", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                                    headers={"accept": "application/json, text/event-stream"})
            self.assertEqual(answer.status_code, 401)
            self.assertIn(f"/.well-known/oauth-protected-resource/mcp/{platform}", answer.headers["www-authenticate"])
            meta = self.http.get(f"/.well-known/oauth-protected-resource/mcp/{platform}").json()
            self.assertEqual(meta["resource"], f"http://localhost:8000/mcp/{platform}")

    def test_the_sign_in_of_an_entry_goes_to_the_consent_page_of_its_platform(self):
        for platform, shown, hidden in (("bitbucket", "Continue with Bitbucket", ("GitHub", "GitLab")),
                                        ("gitlab", "Continue with GitLab", ("GitHub", "Bitbucket")),
                                        ("github", "Continue with GitHub", ("GitLab", "Bitbucket"))):
            location, page, _ = self.open_consent(platform)
            self.assertIn(f"/oauth/{platform}/consent?state=", location)
            self.assertIn(shown, page.text)
            self.assertIn(f"Connect {server.platforms.label(platform)} to Peerloop", page.text)
            for other in hidden:
                self.assertNotIn(other, page.text)
            self.assertNotIn("Choose ONE platform", page.text)
            self.assertNotIn("github:read", page.text)  # Peerloop's internal scope name is never shown as the platform's access

    def test_the_gitlab_page_shows_the_real_gitlab_scope(self):
        _, page, _ = self.open_consent("gitlab")
        self.assertIn("<dt>Access</dt><dd><code>read_api, read-only</code>", page.text)

    def test_the_old_shared_address_still_shows_the_chooser(self):
        client = self.http.post("/register", json={
            "client_name": "Claude Code", "redirect_uris": [LOCAL], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}).json()
        location = self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"], "redirect_uri": LOCAL, "code_challenge": challenge(),
            "code_challenge_method": "S256", "scope": "github:read", "state": "s",
            "resource": "http://localhost:8000/mcp"}, follow_redirects=False).headers["location"]
        self.assertIn("/oauth/choose/consent?state=", location)

    def test_a_page_of_another_platform_sends_the_user_to_the_right_one(self):
        location, _, csrf = self.open_consent("bitbucket")
        state = location.split("state=")[1]
        moved = self.http.get("/oauth/github/consent", params={"state": state}, follow_redirects=False)
        self.assertEqual(moved.status_code, 303)
        self.assertIn(f"/oauth/bitbucket/consent?state={state}", moved.headers["location"])
        wrong = self.http.post("/oauth/github/consent", data={"state": state, "csrf": csrf, "action": "start"}, follow_redirects=False)
        self.assertEqual(wrong.status_code, 400)

    def test_a_platform_page_accepts_only_its_own_choices(self):
        location, _, csrf = self.open_consent("bitbucket")
        state = location.split("state=")[1]
        self.assertEqual(self.http.post("/oauth/bitbucket/consent", data={"state": state, "csrf": csrf, "action": "start_gitlab"},
                                        follow_redirects=False).status_code, 400)
        ok = self.http.post("/oauth/bitbucket/consent", data={"state": state, "csrf": csrf, "action": "start_bitbucket"},
                            follow_redirects=False)
        self.assertEqual(ok.status_code, 303)
        self.assertEqual(urlsplit(ok.headers["location"]).netloc, "bitbucket.org")

    def test_an_unknown_platform_page_is_not_found(self):
        self.assertEqual(self.http.get("/oauth/azure/consent", params={"state": "x"}).status_code, 404)


class WebhookTests(unittest.TestCase):
    """GitHub tells Peerloop when a user revokes it: that user's tokens go, nobody else's."""

    SECRET = "whsec-test"

    def setUp(self):
        import hashlib
        import hmac
        import json as _json
        self._hashlib, self._hmac, self._json = hashlib, hmac, _json
        self.http = TestClient(server.build_app(), base_url="http://localhost:8000")
        patcher = mock.patch.dict(os.environ, {"GITHUB_WEBHOOK_SECRET": self.SECRET})
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, event, payload, secret=None, sign=True):
        body = self._json.dumps(payload).encode()
        headers = {"x-github-event": event, "content-type": "application/json"}
        if sign:
            digest = self._hmac.new((secret or self.SECRET).encode(), body, self._hashlib.sha256).hexdigest()
            headers["x-hub-signature-256"] = f"sha256={digest}"
        return self.http.post("/webhooks/github", content=body, headers=headers)

    def link(self, subject):
        server.STORE.save_github_connection(subject, f"user{subject}", "acc", "ref", int(time.time()) + 3600, int(time.time()))
        server.OAUTH._issue_tokens("mcp-client", subject, ["github:read"], "http://localhost:8000/mcp/github")
        self.addCleanup(server.STORE.delete_subject, subject)

    def test_a_revoked_authorization_deletes_that_users_tokens_only(self):
        self.link("9001")
        self.link("9002")
        answer = self.send("github_app_authorization", {"action": "revoked", "sender": {"id": 9001, "login": "a"}})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertIsNone(server.STORE.get_github_connection("9001"))
        self.assertIsNotNone(server.STORE.get_github_connection("9002"))
        with server.STORE._connect() as db:
            left = [r[0] for r in db.execute("SELECT json_extract(token_json, '$.subject') FROM oauth_tokens").fetchall()]
        self.assertNotIn("9001", left)
        self.assertIn("9002", left)

    def test_a_wrong_or_missing_signature_changes_nothing(self):
        self.link("9003")
        payload = {"action": "revoked", "sender": {"id": 9003}}
        self.assertEqual(self.send("github_app_authorization", payload, secret="other").status_code, 401)
        self.assertEqual(self.send("github_app_authorization", payload, sign=False).status_code, 401)
        self.assertIsNotNone(server.STORE.get_github_connection("9003"))

    def test_without_a_secret_the_endpoint_is_off(self):
        with mock.patch.dict(os.environ, {"GITHUB_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.send("ping", {}).status_code, 503)

    def test_ping_and_other_events_are_acknowledged_and_ignored(self):
        self.link("9004")
        self.assertEqual(self.send("ping", {"zen": "x"}).status_code, 200)
        self.assertEqual(self.send("installation", {"action": "deleted", "sender": {"id": 9004}}).status_code, 202)
        self.assertEqual(self.send("github_app_authorization", {"action": "other", "sender": {"id": 9004}}).status_code, 202)
        self.assertIsNotNone(server.STORE.get_github_connection("9004"))

    def test_a_revocation_without_a_user_is_refused(self):
        self.assertEqual(self.send("github_app_authorization", {"action": "revoked"}).status_code, 400)
