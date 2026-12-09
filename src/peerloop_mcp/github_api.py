"""Read-only GitHub REST API client using one user's delegated token."""

from __future__ import annotations

import base64
import binascii
import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx

from peerloop_mcp import http_pool
from peerloop_mcp.platforms import SSL_CONTEXT


class GitHubAPIError(RuntimeError):
    """An API error safe to return to the MCP caller. GitLabAPIError and BitbucketAPIError (own modules) are subclasses
    with their own `label`, so the tool error names the platform that answered."""

    label = "GitHub"
    status: int | None = None  # the HTTP status behind the message, when there is one


def diff_sections(diff: str) -> list[str]:
    """A unified diff split per file (each section starts with `diff --git`)."""
    return [s for s in re.split(r"(?m)^(?=diff --git )", diff) if s.startswith("diff --git ")]


def diff_of_path(diff: str, path: str, error: type[GitHubAPIError] = GitHubAPIError) -> str:
    """Only the changes of `path` (a name as listed in changed_files); an error when the diff has none."""
    wanted = path.strip().strip("/")
    matches = [s for s in diff_sections(diff) if s.split("\n", 1)[0].endswith(f" b/{wanted}")]
    if not matches:
        raise error("This pull request has no change to that path. Check changed_files for the exact name.")
    return "".join(matches)


class GitHubClient:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Peerloop-MCP/0.2.0",
        }
        if transport is None:  # the service: the shared connection pool, this call's token in each request
            self._client = http_pool.TokenSession(http_pool.shared_client("https://api.github.com"), headers)
        else:  # tests pass a mock transport
            self._client = httpx.AsyncClient(
                transport=transport, base_url="https://api.github.com", headers=headers,
                timeout=httpx.Timeout(30.0), follow_redirects=False, verify=SSL_CONTEXT,
            )

    async def __aenter__(self) -> "GitHubClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._client.aclose()

    async def _get_json(self, endpoint: str, **params: Any) -> Any:
        response = await self._client.get(endpoint, params=params)
        self._raise_for_status(response)
        return response.json()

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.is_success:
            return
        messages = {
            401: "GitHub authorization expired or was revoked. Reconnect GitHub to Peerloop.",
            403: "GitHub denied access or the API rate limit was reached. Check repository access.",
            404: "GitHub resource was not found or this GitHub account cannot access it.",
        }
        error = GitHubAPIError(messages.get(response.status_code, f"GitHub API returned HTTP {response.status_code}."))
        error.status = response.status_code
        raise error

    @staticmethod
    def _page_info(page: int, rows: int, per_page: int) -> dict[str, Any]:
        """Where a paged answer stands: ask for `next_page` while `has_more` is true."""
        more = rows >= per_page
        return {"page": page, "has_more": more, "next_page": page + 1 if more else None}

    @staticmethod
    def _slice(text: str, offset: int, max_chars: int) -> dict[str, Any]:
        """A window of a long text: ask again with `offset=next_offset` while `truncated` is true."""
        end = offset + max_chars
        more = len(text) > end
        return {"content": text[offset:end], "offset": offset, "next_offset": end if more else None,
                "total_chars": len(text), "truncated": more}

    async def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        data = await self._get_json(f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}")
        return {
            "full_name": data["full_name"], "description": data.get("description"),
            "default_branch": data["default_branch"], "private": data["private"],
            "html_url": data["html_url"],
        }

    async def list_pull_requests(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        rows = await self._get_json(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls",
            state=state, per_page=per_page, page=page,
        )
        items = [
            {
                "number": row["number"], "title": row["title"], "state": row["state"],
                "draft": row["draft"], "author": row["user"]["login"],
                "head": row["head"]["ref"], "base": row["base"]["ref"],
                "html_url": row["html_url"], "updated_at": row["updated_at"],
            }
            for row in rows
        ]
        return {**self._page_info(page, len(rows), per_page), "items": items}

    async def get_pull_request(
        self, owner: str, repo: str, pull_number: int, files_page: int = 1, include_patches: bool = True
    ) -> dict[str, Any]:
        root = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{pull_number}"
        pr, files = await asyncio.gather(
            self._get_json(root),
            self._get_json(f"{root}/files", per_page=100, page=files_page),
        )
        return {
            "number": pr["number"], "title": pr["title"], "body": pr.get("body"),
            "state": pr["state"], "draft": pr["draft"], "author": pr["user"]["login"],
            "head": {"ref": pr["head"]["ref"], "sha": pr["head"]["sha"]},
            "base": {"ref": pr["base"]["ref"], "sha": pr["base"]["sha"]},
            "html_url": pr["html_url"],
            "changed_files_total": pr.get("changed_files"),
            "changed_files": [
                {"filename": f["filename"], "status": f["status"],
                 "additions": f["additions"], "deletions": f["deletions"],
                 **({"patch": f.get("patch")} if include_patches else {})}
                for f in files
            ],
            "files_page": files_page,
            "files_has_more": len(files) == 100,
            "files_next_page": files_page + 1 if len(files) == 100 else None,
        }

    async def fetch_pull_request_diff(self, owner: str, repo: str, pull_number: int) -> str:
        """The whole unified diff of a pull request, downloaded."""
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{pull_number}"
        response = await self._client.get(endpoint, headers={"Accept": "application/vnd.github.diff"})
        self._raise_for_status(response)
        return response.text

    async def get_pull_request_diff(
        self, owner: str, repo: str, pull_number: int, offset: int = 0, path: str | None = None, max_chars: int = 50000,
        diff: str | None = None,
    ) -> dict[str, Any]:
        """The unified diff in windows of `max_chars`; `path` narrows it to the changes of one file.
        `diff` is the whole diff when the caller already has it (the service keeps it for a minute): nothing is downloaded."""
        if diff is None:
            diff = await self.fetch_pull_request_diff(owner, repo, pull_number)
        if path and path.strip():
            diff = diff_of_path(diff, path)
        window = self._slice(diff, offset, max_chars)
        return {"diff": window.pop("content"), **window}

    async def get_file_contents(
        self, owner: str, repo: str, path: str, ref: str | None = None, offset: int = 0, max_chars: int = 40000
    ) -> dict[str, Any]:
        path_parts = [quote(part, safe="") for part in path.strip("/").split("/")]
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{'/'.join(path_parts)}"
        data = await self._get_json(endpoint, **({"ref": ref} if ref else {}))
        if isinstance(data, list) or data.get("type") != "file":
            raise GitHubAPIError("The requested GitHub path is not a file. Use list_directory for a folder.")
        if data.get("encoding") != "base64":
            raise GitHubAPIError("GitHub did not return this file as base64 content.")
        try:
            content = base64.b64decode(data["content"], validate=False).decode("utf-8", errors="replace")
        except (KeyError, binascii.Error) as exc:
            raise GitHubAPIError("Could not decode the file content returned by GitHub.") from exc
        return {"path": data["path"], "sha": data["sha"], "html_url": data["html_url"],
                **self._slice(content, offset, max_chars)}

    async def list_directory(
        self, owner: str, repo: str, path: str = "", ref: str | None = None, max_entries: int = 500
    ) -> dict[str, Any]:
        """The entries of a folder (an empty path is the repository root)."""
        clean = path.strip().strip("/")
        base = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents"
        endpoint = base + (f"/{'/'.join(quote(part, safe='') for part in clean.split('/'))}" if clean else "")
        data = await self._get_json(endpoint, **({"ref": ref} if ref else {}))
        if not isinstance(data, list):
            raise GitHubAPIError("The requested GitHub path is a file. Use get_file_contents.")
        return {
            "path": clean,
            "entries": [
                {"name": e["name"], "path": e["path"], "type": e["type"], "size": e.get("size"), "sha": e["sha"]}
                for e in data[:max_entries]
            ],
            "truncated": len(data) > max_entries,
        }

    async def list_branches(self, owner: str, repo: str, per_page: int = 30, page: int = 1) -> dict[str, Any]:
        root = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        rows = await self._get_json(f"{root}/branches", per_page=per_page, page=page)
        return {
            "page": page,
            "branches": [{"name": b["name"], "sha": b["commit"]["sha"], "protected": b.get("protected", False)} for b in rows],
            "has_more": len(rows) == per_page,
        }

    async def list_installations(self, max_installations: int = 20, max_repositories: int = 100) -> list[dict[str, Any]]:
        """Where the Peerloop GitHub App is installed for this user, and which repositories it may read there."""
        data = await self._get_json("/user/installations", per_page=100)
        installations = data.get("installations", [])[:max_installations]
        pages = await asyncio.gather(
            *(self._get_json(f"/user/installations/{int(i['id'])}/repositories", per_page=max_repositories) for i in installations)
        )
        return [
            {
                "account": i["account"]["login"], "account_type": i["account"].get("type"),
                "repository_selection": i.get("repository_selection"),
                "manage_url": i.get("html_url"),  # where this installation's repositories are changed on GitHub
                "repositories": [r["full_name"] for r in page.get("repositories", [])],
                "repositories_total": page.get("total_count", 0),
                "truncated": page.get("total_count", 0) > len(page.get("repositories", [])),
            }
            for i, page in zip(installations, pages)
        ]

    async def search_code(self, owner: str, repo: str, query: str, per_page: int = 20, page: int = 1) -> dict[str, Any]:
        terms = f"{query.strip()} repo:{owner}/{repo}"
        data = await self._get_json("/search/code", q=terms, per_page=per_page, page=page)
        return {"total_count": data["total_count"], **self._page_info(page, len(data.get("items", [])), per_page), "items": [
            {"name": row["name"], "path": row["path"], "sha": row["sha"],
             "html_url": row["html_url"], "repository": row["repository"]["full_name"]}
            for row in data.get("items", [])
        ]}

    async def get_pull_request_conversation(self, owner: str, repo: str, number: int, page: int = 1) -> dict[str, Any]:
        """Reviews, inline comments and general comments, 100 of each per page; `has_more` says which lists go on."""
        root = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{number}"
        issue_root = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues/{number}/comments"
        reviews, review_comments, issue_comments = await asyncio.gather(
            self._get_json(f"{root}/reviews", per_page=100, page=page),
            self._get_json(f"{root}/comments", per_page=100, page=page),
            self._get_json(issue_root, per_page=100, page=page),
        )
        more = {"reviews": len(reviews) == 100, "review_comments": len(review_comments) == 100,
                "issue_comments": len(issue_comments) == 100}
        return {
            "page": page, "has_more": more, "next_page": page + 1 if any(more.values()) else None,
            "reviews": [{"id": r["id"], "user": r["user"]["login"], "state": r["state"],
                         "body": r.get("body"), "submitted_at": r.get("submitted_at"),
                         "html_url": r.get("html_url")} for r in reviews],
            "review_comments": [{"id": c["id"], "user": c["user"]["login"], "path": c["path"],
                                 "line": c.get("line"), "body": c["body"], "html_url": c["html_url"]}
                                for c in review_comments],
            "issue_comments": [{"id": c["id"], "user": c["user"]["login"], "body": c["body"],
                                "created_at": c["created_at"], "html_url": c["html_url"]}
                               for c in issue_comments],
        }

    async def get_ci_checks(self, owner: str, repo: str, ref: str, page: int = 1) -> dict[str, Any]:
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits/{quote(ref, safe='')}/check-runs"
        data = await self._get_json(endpoint, per_page=100, page=page)
        return {"total_count": data["total_count"], **self._page_info(page, len(data.get("check_runs", [])), 100), "check_runs": [
            {"name": c["name"], "status": c["status"], "conclusion": c.get("conclusion"),
             "started_at": c.get("started_at"), "completed_at": c.get("completed_at"),
             "html_url": c.get("html_url"), "app": c.get("app", {}).get("name")}
            for c in data.get("check_runs", [])
        ]}

    async def list_commits(self, owner: str, repo: str, ref: str | None = None,
                           per_page: int = 20, page: int = 1) -> dict[str, Any]:
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits"
        rows = await self._get_json(endpoint, **({"sha": ref} if ref else {}), per_page=per_page, page=page)
        return {**self._page_info(page, len(rows), per_page), "items": [
            {"sha": c["sha"], "message": c["commit"]["message"],
             "author": (c.get("author") or {}).get("login"), "date": c["commit"]["author"].get("date"),
             "html_url": c["html_url"]} for c in rows]}

    async def get_commit(self, owner: str, repo: str, ref: str, files_page: int = 1) -> dict[str, Any]:
        data = await self._get_json(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits/{quote(ref, safe='')}",
            per_page=100, page=files_page,
        )
        files = data.get("files", [])
        return {"sha": data["sha"], "message": data["commit"]["message"],
                "html_url": data["html_url"], "files": [
                    {"filename": f["filename"], "status": f["status"], "additions": f["additions"],
                     "deletions": f["deletions"], "patch": f.get("patch")}
                    for f in files[:100]
                ], "files_page": files_page, "files_has_more": len(files) >= 100,
                "files_next_page": files_page + 1 if len(files) >= 100 else None}

    async def list_issues(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues"
        rows = await self._get_json(endpoint, state=state, per_page=per_page, page=page)
        items = [{"number": i["number"], "title": i["title"], "state": i["state"],
                 "author": i["user"]["login"], "body": i.get("body"), "html_url": i["html_url"],
                 "comments": i["comments"], "updated_at": i["updated_at"]}
                for i in rows if "pull_request" not in i]
        return {**self._page_info(page, len(rows), per_page), "items": items}

    async def get_issue(self, owner: str, repo: str, number: int, comments_page: int = 1) -> dict[str, Any]:
        root = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues/{number}"
        issue, comments = await asyncio.gather(self._get_json(root), self._get_json(f"{root}/comments", per_page=100, page=comments_page))
        if "pull_request" in issue:
            raise GitHubAPIError("This number is a pull request. Use get_pull_request instead.")
        return {"number": issue["number"], "title": issue["title"], "body": issue.get("body"),
                "state": issue["state"], "author": issue["user"]["login"], "html_url": issue["html_url"],
                "comments": [{"user": c["user"]["login"], "body": c["body"],
                              "created_at": c["created_at"], "html_url": c["html_url"]} for c in comments],
                "comments_page": comments_page, "comments_has_more": len(comments) == 100,
                "comments_next_page": comments_page + 1 if len(comments) == 100 else None}
