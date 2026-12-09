"""Read-only Bitbucket Cloud REST API client (2.0) using one user's delegated token.

Same answers and shapes as GitHubClient. `owner` is the workspace and `repo` the repository slug. Bitbucket pages with
`pagelen`/`page` and says `next` when there is more.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from peerloop_mcp import http_pool, platforms
from peerloop_mcp.github_api import GitHubAPIError, GitHubClient, diff_of_path, diff_sections

_OPEN_ISSUE = ["new", "open", "on hold"]
_CLOSED_ISSUE = ["resolved", "invalid", "duplicate", "wontfix", "closed"]
_BUILD = {"SUCCESSFUL": ("completed", "success"), "FAILED": ("completed", "failure"),
          "STOPPED": ("completed", "cancelled"), "INPROGRESS": ("in_progress", None)}


class BitbucketAPIError(GitHubAPIError):
    label = "Bitbucket"


def _who(user: dict[str, Any] | None) -> str | None:
    user = user or {}
    return user.get("nickname") or user.get("display_name")


def _page_token(next_url: str | None) -> str | None:
    """The `page` of a `next` link. The `src` listing pages with an opaque token (`page=ByUK`), never a number:
    Bitbucket answers `400 Invalid page` to `page=1`."""
    return (parse_qs(urlsplit(next_url or "").query).get("page") or [None])[0]


def _href(row: dict[str, Any]) -> str | None:
    return ((row.get("links") or {}).get("html") or {}).get("href")


def _file(stat: dict[str, Any], patches: dict[str, str] | None = None) -> dict[str, Any]:
    name = (stat.get("new") or stat.get("old") or {}).get("path")
    row = {"filename": name, "status": stat.get("status", "modified"),
           "additions": stat.get("lines_added", 0), "deletions": stat.get("lines_removed", 0)}
    if patches is not None:
        row["patch"] = patches.get(name)
    return row


def _patches(diff: str) -> dict[str, str]:
    """The sections of a unified diff keyed by file name (the `b/` side of each section's first line)."""
    found: dict[str, str] = {}
    for section in diff_sections(diff):
        first = section.split("\n", 1)[0]
        if " b/" in first:
            found[first.rsplit(" b/", 1)[1]] = section
    return found


class BitbucketClient:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "Peerloop-MCP/0.3.0"}
        # Bitbucket answers a pull request diff with a redirect to the repository diff; httpx drops the
        # Authorization header when a redirect leaves the host, so a token never travels to another site
        # (also with the shared pool: the token is in the headers of the request, not of the client).
        if transport is None:  # the service: the shared connection pool, this call's token in each request
            self._client = http_pool.TokenSession(
                http_pool.shared_client(platforms.BITBUCKET_API, follow_redirects=True, max_redirects=3, keepalive=False), headers)
        else:  # tests pass a mock transport
            self._client = httpx.AsyncClient(
                transport=transport, base_url=platforms.BITBUCKET_API, headers=headers,
                timeout=httpx.Timeout(30.0), follow_redirects=True, max_redirects=3, verify=platforms.SSL_CONTEXT,
            )

    async def __aenter__(self) -> "BitbucketClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.is_success:
            return
        messages = {
            401: "Bitbucket authorization expired or was revoked. Reconnect Bitbucket to Peerloop.",
            403: "Bitbucket denied access. Check the repository access and that the OAuth client has the read scopes.",
            404: "Bitbucket resource was not found or this Bitbucket account cannot access it.",
            429: "Bitbucket rate limit reached. Try again in a minute.",
        }
        if response.status_code == 400:
            try:
                detail = (response.json().get("error") or {}).get("message")
            except ValueError:
                detail = response.text[:120]
            messages[400] = f"Bitbucket rejected the request{f': {detail}' if detail else ''}."
        raise BitbucketAPIError(messages.get(response.status_code, f"Bitbucket API returned HTTP {response.status_code}."))

    async def _get(self, endpoint: str, **params: Any) -> httpx.Response:
        response = await self._client.get(endpoint, params={k: v for k, v in params.items() if v is not None})
        self._raise_for_status(response)
        return response

    async def _get_json(self, endpoint: str, **params: Any) -> Any:
        return (await self._get(endpoint, **params)).json()

    @staticmethod
    def _repo(owner: str, repo: str) -> str:
        return f"/repositories/{quote(owner.strip().strip('/'), safe='')}/{quote(repo.strip(), safe='')}"

    @staticmethod
    def _page_info(page: int, data: dict[str, Any]) -> dict[str, Any]:
        more = bool(data.get("next"))
        return {"page": page, "has_more": more, "next_page": page + 1 if more else None}

    async def _default_branch(self, owner: str, repo: str) -> str:
        data = await self._get_json(self._repo(owner, repo))
        branch = (data.get("mainbranch") or {}).get("name")
        if not branch:
            raise BitbucketAPIError("This Bitbucket repository has no branch yet.")
        return branch

    # ------------------------------------------------------------------ repository

    async def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        data = await self._get_json(self._repo(owner, repo))
        return {"full_name": data["full_name"], "description": data.get("description"),
                "default_branch": (data.get("mainbranch") or {}).get("name"),
                "private": data.get("is_private", True), "html_url": _href(data)}

    async def get_file_contents(
        self, owner: str, repo: str, path: str, ref: str | None = None, offset: int = 0, max_chars: int = 40000
    ) -> dict[str, Any]:
        clean = path.strip().strip("/")
        ref = ref or await self._default_branch(owner, repo)
        endpoint = f"{self._repo(owner, repo)}/src/{quote(ref, safe='')}/{quote(clean, safe='/')}"
        meta = await self._get_json(endpoint, format="meta")  # says file or folder without sending the content
        if meta.get("type") != "commit_file":
            raise BitbucketAPIError("The requested Bitbucket path is not a file. Use list_directory for a folder.")
        content = (await self._get(endpoint)).content.decode("utf-8", errors="replace")
        return {"path": meta.get("path", clean), "sha": (meta.get("commit") or {}).get("hash"),
                "html_url": _href(meta) or f"https://bitbucket.org/{owner.strip('/')}/{repo}/src/{ref}/{clean}",
                **GitHubClient._slice(content, offset, max_chars)}

    async def list_directory(
        self, owner: str, repo: str, path: str = "", ref: str | None = None, max_entries: int = 500
    ) -> dict[str, Any]:
        clean = path.strip().strip("/")
        ref = ref or await self._default_branch(owner, repo)
        endpoint = f"{self._repo(owner, repo)}/src/{quote(ref, safe='')}/" + (quote(clean, safe="/") + "/" if clean else "")
        entries: list[dict[str, Any]] = []
        token: str | None = None  # the first page is asked for without `page`; the next ones with the token of `next`
        while True:
            data = await self._get_json(endpoint, pagelen=100, page=token)
            if data.get("type") == "commit_file":
                raise BitbucketAPIError("The requested Bitbucket path is a file. Use get_file_contents.")
            entries += data.get("values", [])
            token = _page_token(data.get("next"))
            more = bool(data.get("next"))
            if not token or len(entries) >= max_entries:
                break
        kinds = {"commit_directory": "dir", "commit_file": "file"}
        return {
            "path": clean,
            "entries": [{"name": e["path"].rsplit("/", 1)[-1], "path": e["path"], "type": kinds.get(e["type"], e["type"]),
                         "size": e.get("size"), "sha": (e.get("commit") or {}).get("hash")} for e in entries[:max_entries]],
            "truncated": len(entries) > max_entries or more,
        }

    async def list_branches(self, owner: str, repo: str, per_page: int = 30, page: int = 1) -> dict[str, Any]:
        data = await self._get_json(f"{self._repo(owner, repo)}/refs/branches", pagelen=per_page, page=page)
        return {"page": page, "branches": [
            {"name": b["name"], "sha": (b.get("target") or {}).get("hash"), "protected": None}  # restrictions are not read
            for b in data.get("values", [])], "has_more": bool(data.get("next"))}

    async def search_code(self, owner: str, repo: str, query: str, per_page: int = 20, page: int = 1) -> dict[str, Any]:
        """Bitbucket's code search works per workspace and must be enabled there; the repository is a `repo:` filter."""
        try:
            data = await self._get_json(f"/workspaces/{quote(owner.strip().strip('/'), safe='')}/search/code",
                                        search_query=f"{query.strip()} repo:{repo.strip()}", pagelen=per_page, page=page)
        except BitbucketAPIError as exc:
            raise BitbucketAPIError(f"{exc} Code search needs the workspace to have it enabled; "
                                    "read the files with list_directory and get_file_contents instead.") from exc
        return {"total_count": data.get("size"), **self._page_info(page, data), "items": [
            {"name": v["file"]["path"].rsplit("/", 1)[-1], "path": v["file"]["path"], "sha": None,
             "html_url": (v["file"].get("links") or {}).get("self", {}).get("href"),
             "repository": f"{owner.strip('/')}/{repo}",
             "snippet": " ".join(
                 line.get("text", "") for m in v.get("content_matches", [])[:1] for line in m.get("lines", []))[:500]}
            for v in data.get("values", [])]}

    # ------------------------------------------------------------------ pull requests

    async def list_pull_requests(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        states = {"open": ["OPEN"], "closed": ["MERGED", "DECLINED", "SUPERSEDED"],
                  "all": ["OPEN", "MERGED", "DECLINED", "SUPERSEDED"]}[state]
        data = await self._get_json(f"{self._repo(owner, repo)}/pullrequests", state=states, pagelen=per_page, page=page)
        return {**self._page_info(page, data), "items": [
            {"number": r["id"], "title": r["title"], "state": r["state"].lower(), "draft": bool(r.get("draft", False)),
             "author": _who(r.get("author")), "head": r["source"]["branch"]["name"],
             "base": r["destination"]["branch"]["name"], "html_url": _href(r), "updated_at": r.get("updated_on")}
            for r in data.get("values", [])]}

    async def get_pull_request(
        self, owner: str, repo: str, pull_number: int, files_page: int = 1, include_patches: bool = True
    ) -> dict[str, Any]:
        root = f"{self._repo(owner, repo)}/pullrequests/{pull_number}"
        pr, stats = await asyncio.gather(self._get_json(root), self._get_json(f"{root}/diffstat", pagelen=100, page=files_page))
        patches = _patches((await self._get(f"{root}/diff")).text) if include_patches else None
        values = stats.get("values", [])
        more = bool(stats.get("next"))
        return {
            "number": pr["id"], "title": pr["title"], "body": pr.get("description"),
            "state": pr["state"].lower(), "draft": bool(pr.get("draft", False)), "author": _who(pr.get("author")),
            "head": {"ref": pr["source"]["branch"]["name"], "sha": (pr["source"].get("commit") or {}).get("hash")},
            "base": {"ref": pr["destination"]["branch"]["name"], "sha": (pr["destination"].get("commit") or {}).get("hash")},
            "html_url": _href(pr), "changed_files_total": stats.get("size"),
            "changed_files": [_file(v, patches) for v in values],
            "files_page": files_page, "files_has_more": more, "files_next_page": files_page + 1 if more else None,
        }

    async def fetch_pull_request_diff(self, owner: str, repo: str, pull_number: int) -> str:
        """The whole unified diff of a pull request, downloaded."""
        return (await self._get(f"{self._repo(owner, repo)}/pullrequests/{pull_number}/diff")).text

    async def get_pull_request_diff(
        self, owner: str, repo: str, pull_number: int, offset: int = 0, path: str | None = None, max_chars: int = 50000,
        diff: str | None = None,
    ) -> dict[str, Any]:
        if diff is None:
            diff = await self.fetch_pull_request_diff(owner, repo, pull_number)
        if path and path.strip():
            diff = diff_of_path(diff, path, BitbucketAPIError)
        window = GitHubClient._slice(diff, offset, max_chars)
        return {"diff": window.pop("content"), **window}

    async def get_pull_request_conversation(self, owner: str, repo: str, number: int, page: int = 1) -> dict[str, Any]:
        root = f"{self._repo(owner, repo)}/pullrequests/{number}"
        comments = await self._get_json(f"{root}/comments", pagelen=100, page=page)
        inline, general = [], []
        for c in comments.get("values", []):
            if c.get("deleted"):
                continue
            body = (c.get("content") or {}).get("raw", "")
            if c.get("inline"):
                inline.append({"id": c["id"], "user": _who(c.get("user")), "path": c["inline"].get("path"),
                               "line": c["inline"].get("to") or c["inline"].get("from"), "body": body,
                               "html_url": _href(c)})
            else:
                general.append({"id": c["id"], "user": _who(c.get("user")), "body": body,
                                "created_at": c.get("created_on"), "html_url": _href(c)})
        reviews: list[dict[str, Any]] = []
        if page == 1:
            pr = await self._get_json(root)
            reviews = [{"id": (p.get("user") or {}).get("uuid"), "user": _who(p.get("user")),
                        "state": (p.get("state") or "APPROVED").upper(), "body": None,
                        "submitted_at": p.get("participated_on"), "html_url": _href(pr)}
                       for p in pr.get("participants", []) if p.get("state") or p.get("approved")]
        more = bool(comments.get("next"))
        return {"page": page, "has_more": {"reviews": False, "review_comments": more, "issue_comments": more},
                "next_page": page + 1 if more else None,
                "reviews": reviews, "review_comments": inline, "issue_comments": general}

    # ------------------------------------------------------------------ build statuses ("checks"), commits, issues

    async def get_ci_checks(self, owner: str, repo: str, ref: str, page: int = 1) -> dict[str, Any]:
        """The build statuses (Bitbucket Pipelines and other CI report them) of a commit SHA or branch."""
        commit = await self._get_json(f"{self._repo(owner, repo)}/commit/{quote(ref.strip(), safe='')}")
        data = await self._get_json(f"{self._repo(owner, repo)}/commit/{commit['hash']}/statuses", pagelen=100, page=page)
        return {"total_count": data.get("size"), **self._page_info(page, data), "check_runs": [
            {"name": s.get("name") or s.get("key"), "status": _BUILD.get(s.get("state"), ("queued", None))[0],
             "conclusion": _BUILD.get(s.get("state"), ("queued", None))[1], "started_at": s.get("created_on"),
             "completed_at": s.get("updated_on") if s.get("state") != "INPROGRESS" else None,
             "html_url": s.get("url"), "app": s.get("key")} for s in data.get("values", [])]}

    async def list_commits(self, owner: str, repo: str, ref: str | None = None,
                           per_page: int = 20, page: int = 1) -> dict[str, Any]:
        endpoint = f"{self._repo(owner, repo)}/commits" + (f"/{quote(ref, safe='')}" if ref else "")
        data = await self._get_json(endpoint, pagelen=per_page, page=page)
        return {**self._page_info(page, data), "items": [
            {"sha": c["hash"], "message": c.get("message"),
             "author": _who((c.get("author") or {}).get("user")) or (c.get("author") or {}).get("raw"),
             "date": c.get("date"), "html_url": _href(c)} for c in data.get("values", [])]}

    async def get_commit(self, owner: str, repo: str, ref: str, files_page: int = 1) -> dict[str, Any]:
        root = self._repo(owner, repo)
        spec = quote(ref.strip(), safe="")
        commit, stats, diff = await asyncio.gather(
            self._get_json(f"{root}/commit/{spec}"),
            self._get_json(f"{root}/diffstat/{spec}", pagelen=100, page=files_page),
            self._get(f"{root}/diff/{spec}"))
        patches = _patches(diff.text)
        more = bool(stats.get("next"))
        return {"sha": commit["hash"], "message": commit.get("message"), "html_url": _href(commit),
                "files": [_file(v, patches) for v in stats.get("values", [])],
                "files_page": files_page, "files_has_more": more, "files_next_page": files_page + 1 if more else None}

    async def _issues(self, endpoint: str, **params: Any) -> Any:
        try:
            return await self._get_json(endpoint, **params)
        except BitbucketAPIError as exc:
            if "not found" in str(exc):
                raise BitbucketAPIError("This repository has no issue tracker enabled on Bitbucket (or it is not found).") from exc
            raise

    async def list_issues(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        names = {"open": _OPEN_ISSUE, "closed": _CLOSED_ISSUE}.get(state)
        query = " OR ".join(f'state="{n}"' for n in names) if names else None
        data = await self._issues(f"{self._repo(owner, repo)}/issues", q=query, pagelen=per_page, page=page, sort="-updated_on")
        return {**self._page_info(page, data), "items": [
            {"number": i["id"], "title": i["title"], "state": i["state"], "author": _who(i.get("reporter")),
             "body": (i.get("content") or {}).get("raw"), "html_url": _href(i), "comments": None,
             "updated_at": i.get("updated_on")} for i in data.get("values", [])]}

    async def get_issue(self, owner: str, repo: str, number: int, comments_page: int = 1) -> dict[str, Any]:
        root = f"{self._repo(owner, repo)}/issues/{number}"
        issue, comments = await asyncio.gather(
            self._issues(root), self._issues(f"{root}/comments", pagelen=100, page=comments_page))
        more = bool(comments.get("next"))
        return {"number": issue["id"], "title": issue["title"], "body": (issue.get("content") or {}).get("raw"),
                "state": issue["state"], "author": _who(issue.get("reporter")), "html_url": _href(issue),
                "comments": [{"user": _who(c.get("user")), "body": (c.get("content") or {}).get("raw"),
                              "created_at": c.get("created_on"), "html_url": _href(c)} for c in comments.get("values", [])],
                "comments_page": comments_page, "comments_has_more": more,
                "comments_next_page": comments_page + 1 if more else None}
