"""Read-only GitLab REST API client (v4) using one user's delegated token.

It answers the same questions as GitHubClient with the same answer shapes (a GitLab merge request is a "pull request",
a pipeline job is a "check run"), so the MCP tools do not care which platform they talk to. `owner` is the group path
(it may hold sub-groups: `group/sub`) and `repo` the project name, together the project path `group/sub/project`.
"""

from __future__ import annotations

import base64
import binascii
import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx

from peerloop_mcp import http_pool, platforms
from peerloop_mcp.github_api import GitHubAPIError, GitHubClient, diff_of_path

_FINISHED = {"success": "success", "failed": "failure", "canceled": "cancelled", "skipped": "skipped"}


class GitLabAPIError(GitHubAPIError):
    label = "GitLab"


def _count(patch: str | None) -> tuple[int, int]:
    """(added, removed) lines of one file's patch; GitLab's file diffs carry no counts."""
    added = removed = 0
    for line in (patch or "").splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _file(change: dict[str, Any], include_patch: bool = True) -> dict[str, Any]:
    status = ("added" if change.get("new_file") else "removed" if change.get("deleted_file")
              else "renamed" if change.get("renamed_file") else "modified")
    added, removed = _count(change.get("diff"))
    row = {"filename": change.get("new_path") or change.get("old_path"), "status": status,
           "additions": added, "deletions": removed}
    if include_patch:
        row["patch"] = change.get("diff")
    return row


def _who(user: dict[str, Any] | None) -> str | None:
    return (user or {}).get("username")


class GitLabClient:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None, base: str | None = None) -> None:
        self._site = (base or platforms.gitlab_base()).rstrip("/")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "Peerloop-MCP/0.3.0"}
        if transport is None:  # the service: the shared connection pool, this call's token in each request
            self._client = http_pool.TokenSession(http_pool.shared_client(f"{self._site}/api/v4"), headers)
        else:  # tests pass a mock transport
            self._client = httpx.AsyncClient(
                transport=transport, base_url=f"{self._site}/api/v4", headers=headers,
                timeout=httpx.Timeout(30.0), follow_redirects=False, verify=platforms.SSL_CONTEXT,
            )

    async def __aenter__(self) -> "GitLabClient":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.is_success:
            return
        messages = {
            401: "GitLab authorization expired or was revoked. Reconnect GitLab to Peerloop.",
            403: "GitLab denied access or the API rate limit was reached. Check the project access.",
            404: "GitLab resource was not found or this GitLab account cannot access it.",
            429: "GitLab rate limit reached. Try again in a minute.",
        }
        raise GitLabAPIError(messages.get(response.status_code, f"GitLab API returned HTTP {response.status_code}."))

    async def _get(self, endpoint: str, **params: Any) -> httpx.Response:
        response = await self._client.get(endpoint, params={k: v for k, v in params.items() if v is not None})
        self._raise_for_status(response)
        return response

    async def _get_json(self, endpoint: str, **params: Any) -> Any:
        return (await self._get(endpoint, **params)).json()

    @staticmethod
    def _project(owner: str, repo: str) -> str:
        path = owner.strip().strip("/") + "/" + repo.strip()
        return "/projects/" + quote(path, safe="")  # the whole path is one URL segment: group%2Fsub%2Fproject

    def _web(self, owner: str, repo: str) -> str:
        return f"{self._site}/{owner.strip().strip('/')}/{repo.strip()}"

    @staticmethod
    def _page_info(page: int, rows: int, per_page: int) -> dict[str, Any]:
        return GitHubClient._page_info(page, rows, per_page)

    async def _default_branch(self, owner: str, repo: str) -> str:
        data = await self._get_json(self._project(owner, repo))
        branch = data.get("default_branch")
        if not branch:
            raise GitLabAPIError("This GitLab project has no branch yet.")
        return branch

    # ------------------------------------------------------------------ repository

    async def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        data = await self._get_json(self._project(owner, repo))
        return {
            "full_name": data["path_with_namespace"], "description": data.get("description"),
            "default_branch": data.get("default_branch"), "private": data.get("visibility") != "public",
            "html_url": data["web_url"],
        }

    async def get_file_contents(
        self, owner: str, repo: str, path: str, ref: str | None = None, offset: int = 0, max_chars: int = 40000
    ) -> dict[str, Any]:
        clean = path.strip().strip("/")
        ref = ref or await self._default_branch(owner, repo)
        try:
            data = await self._get_json(
                f"{self._project(owner, repo)}/repository/files/{quote(clean, safe='')}", ref=ref)
        except GitLabAPIError as exc:
            if "not found" in str(exc):
                raise GitLabAPIError(f"{exc} If this path is a folder, use list_directory.") from exc
            raise
        if data.get("encoding") != "base64":
            raise GitLabAPIError("GitLab did not return this file as base64 content.")
        try:
            content = base64.b64decode(data["content"], validate=False).decode("utf-8", errors="replace")
        except (KeyError, binascii.Error) as exc:
            raise GitLabAPIError("Could not decode the file content returned by GitLab.") from exc
        return {"path": data["file_path"], "sha": data.get("blob_id"),
                "html_url": f"{self._web(owner, repo)}/-/blob/{quote(ref, safe='/')}/{quote(clean, safe='/')}",
                **GitHubClient._slice(content, offset, max_chars)}

    async def list_directory(
        self, owner: str, repo: str, path: str = "", ref: str | None = None, max_entries: int = 500
    ) -> dict[str, Any]:
        clean = path.strip().strip("/")
        entries: list[dict[str, Any]] = []
        page, more = 1, False
        while True:
            rows = await self._get_json(
                f"{self._project(owner, repo)}/repository/tree", path=clean or None, ref=ref, per_page=100, page=page)
            entries += rows
            more = len(rows) == 100
            if not more or len(entries) >= max_entries:
                break
            page += 1
        kinds = {"tree": "dir", "blob": "file", "commit": "submodule"}
        return {
            "path": clean,
            "entries": [{"name": e["name"], "path": e["path"], "type": kinds.get(e["type"], e["type"]),
                         "size": None, "sha": e["id"]} for e in entries[:max_entries]],
            "truncated": len(entries) > max_entries or (more and len(entries) >= max_entries),
        }

    async def list_branches(self, owner: str, repo: str, per_page: int = 30, page: int = 1) -> dict[str, Any]:
        rows = await self._get_json(f"{self._project(owner, repo)}/repository/branches", per_page=per_page, page=page)
        return {
            "page": page,
            "branches": [{"name": b["name"], "sha": b["commit"]["id"], "protected": b.get("protected", False)} for b in rows],
            "has_more": len(rows) == per_page,
        }

    async def search_code(self, owner: str, repo: str, query: str, per_page: int = 20, page: int = 1) -> dict[str, Any]:
        response = await self._get(f"{self._project(owner, repo)}/search", scope="blobs", search=query.strip(),
                                  per_page=per_page, page=page)
        rows = response.json()
        total = response.headers.get("x-total")
        return {"total_count": int(total) if total and total.isdigit() else None,
                **self._page_info(page, len(rows), per_page), "items": [
                    {"name": r.get("filename", "").rsplit("/", 1)[-1], "path": r.get("path") or r.get("filename"),
                     "sha": r.get("ref"), "repository": f"{owner.strip('/')}/{repo}", "line": r.get("startline"),
                     "snippet": (r.get("data") or "")[:500],
                     "html_url": f"{self._web(owner, repo)}/-/blob/{quote(str(r.get('ref') or ''), safe='/')}/"
                                 f"{quote(str(r.get('path') or r.get('filename') or ''), safe='/')}#L{r.get('startline') or 1}"}
                    for r in rows]}

    # ------------------------------------------------------------------ merge requests ("pull requests")

    async def list_pull_requests(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        """`closed` means closed WITHOUT being merged on GitLab; `all` also lists the merged ones."""
        rows = await self._get_json(
            f"{self._project(owner, repo)}/merge_requests", state={"open": "opened"}.get(state, state),
            per_page=per_page, page=page, order_by="updated_at")
        items = [
            {"number": r["iid"], "title": r["title"], "state": r["state"],
             "draft": bool(r.get("draft", r.get("work_in_progress", False))), "author": _who(r.get("author")),
             "head": r["source_branch"], "base": r["target_branch"], "html_url": r["web_url"],
             "updated_at": r["updated_at"]}
            for r in rows
        ]
        return {**self._page_info(page, len(rows), per_page), "items": items}

    async def get_pull_request(
        self, owner: str, repo: str, pull_number: int, files_page: int = 1, include_patches: bool = True
    ) -> dict[str, Any]:
        root = f"{self._project(owner, repo)}/merge_requests/{pull_number}"
        mr, files = await asyncio.gather(self._get_json(root), self._get_json(f"{root}/diffs", per_page=100, page=files_page))
        refs = mr.get("diff_refs") or {}
        total = str(mr.get("changes_count") or "")
        return {
            "number": mr["iid"], "title": mr["title"], "body": mr.get("description"),
            "state": mr["state"], "draft": bool(mr.get("draft", mr.get("work_in_progress", False))),
            "author": _who(mr.get("author")),
            "head": {"ref": mr["source_branch"], "sha": refs.get("head_sha") or mr.get("sha")},
            "base": {"ref": mr["target_branch"], "sha": refs.get("base_sha")},
            "html_url": mr["web_url"],
            "changed_files_total": int(total) if total.isdigit() else (total or None),  # GitLab says "1000+" for very big ones
            "changed_files": [_file(f, include_patches) for f in files],
            "files_page": files_page,
            "files_has_more": len(files) == 100,
            "files_next_page": files_page + 1 if len(files) == 100 else None,
        }

    async def fetch_pull_request_diff(self, owner: str, repo: str, pull_number: int) -> str:
        """The whole unified diff of a merge request, downloaded."""
        return (await self._get(f"{self._project(owner, repo)}/merge_requests/{pull_number}/raw_diffs")).text

    async def get_pull_request_diff(
        self, owner: str, repo: str, pull_number: int, offset: int = 0, path: str | None = None, max_chars: int = 50000,
        diff: str | None = None,
    ) -> dict[str, Any]:
        if diff is None:
            diff = await self.fetch_pull_request_diff(owner, repo, pull_number)
        if path and path.strip():
            diff = diff_of_path(diff, path, GitLabAPIError)
        window = GitHubClient._slice(diff, offset, max_chars)
        return {"diff": window.pop("content"), **window}

    async def get_pull_request_conversation(self, owner: str, repo: str, number: int, page: int = 1) -> dict[str, Any]:
        """Approvals (as reviews), inline comments and general comments; `has_more` says which lists go on."""
        root = f"{self._project(owner, repo)}/merge_requests/{number}"
        threads = await self._get_json(f"{root}/discussions", per_page=100, page=page)
        web = f"{self._web(owner, repo)}/-/merge_requests/{number}"
        inline, general = [], []
        for thread in threads:
            for note in thread.get("notes", []):
                if note.get("system"):
                    continue
                position = note.get("position") or {}
                if note.get("type") == "DiffNote" and position:
                    inline.append({"id": note["id"], "user": _who(note.get("author")),
                                   "path": position.get("new_path") or position.get("old_path"),
                                   "line": position.get("new_line") or position.get("old_line"),
                                   "body": note["body"], "html_url": f"{web}#note_{note['id']}"})
                else:
                    general.append({"id": note["id"], "user": _who(note.get("author")), "body": note["body"],
                                    "created_at": note.get("created_at"), "html_url": f"{web}#note_{note['id']}"})
        reviews: list[dict[str, Any]] = []
        if page == 1:
            try:  # approvals are a GitLab feature of some plans: no answer is not an error here
                approvals = await self._get_json(f"{root}/approvals")
                reviews = [{"id": a["user"]["id"], "user": a["user"]["username"], "state": "APPROVED", "body": None,
                            "submitted_at": None, "html_url": web} for a in approvals.get("approved_by", [])]
            except (GitLabAPIError, KeyError):
                reviews = []
        more = {"reviews": False, "review_comments": len(threads) == 100, "issue_comments": len(threads) == 100}
        return {"page": page, "has_more": more, "next_page": page + 1 if len(threads) == 100 else None,
                "reviews": reviews, "review_comments": inline, "issue_comments": general}

    # ------------------------------------------------------------------ pipelines ("checks"), commits, issues

    async def get_ci_checks(self, owner: str, repo: str, ref: str, page: int = 1) -> dict[str, Any]:
        """The jobs of the newest pipeline of a commit SHA or branch."""
        project = self._project(owner, repo)
        by = {"sha": ref} if re.fullmatch(r"[0-9a-fA-F]{7,64}", ref.strip()) else {"ref": ref.strip()}
        pipelines = await self._get_json(f"{project}/pipelines", per_page=1, order_by="id", sort="desc", **by)
        if not pipelines:
            return {"total_count": 0, **self._page_info(page, 0, 100), "check_runs": []}
        pipeline = pipelines[0]
        jobs = await self._get_json(f"{project}/pipelines/{pipeline['id']}/jobs", per_page=100, page=page)
        return {"total_count": None, **self._page_info(page, len(jobs), 100),
                "pipeline": {"id": pipeline["id"], "status": pipeline["status"], "html_url": pipeline.get("web_url")},
                "check_runs": [
                    {"name": j["name"], "stage": j.get("stage"),
                     "status": "completed" if j["status"] in _FINISHED else
                               "in_progress" if j["status"] == "running" else "queued",
                     "conclusion": _FINISHED.get(j["status"]), "started_at": j.get("started_at"),
                     "completed_at": j.get("finished_at"), "html_url": j.get("web_url"), "app": "GitLab CI"}
                    for j in jobs]}

    async def list_commits(self, owner: str, repo: str, ref: str | None = None,
                           per_page: int = 20, page: int = 1) -> dict[str, Any]:
        rows = await self._get_json(f"{self._project(owner, repo)}/repository/commits", ref_name=ref,
                                    per_page=per_page, page=page)
        return {**self._page_info(page, len(rows), per_page), "items": [
            {"sha": c["id"], "message": c.get("message") or c.get("title"), "author": c.get("author_name"),
             "date": c.get("authored_date") or c.get("created_at"), "html_url": c.get("web_url")} for c in rows]}

    async def get_commit(self, owner: str, repo: str, ref: str, files_page: int = 1) -> dict[str, Any]:
        root = f"{self._project(owner, repo)}/repository/commits/{quote(ref, safe='')}"
        commit, files = await asyncio.gather(self._get_json(root), self._get_json(f"{root}/diff", per_page=100, page=files_page))
        return {"sha": commit["id"], "message": commit.get("message") or commit.get("title"),
                "html_url": commit.get("web_url"), "files": [_file(f) for f in files],
                "files_page": files_page, "files_has_more": len(files) >= 100,
                "files_next_page": files_page + 1 if len(files) >= 100 else None}

    async def list_issues(
        self, owner: str, repo: str, state: str = "open", per_page: int = 20, page: int = 1
    ) -> dict[str, Any]:
        rows = await self._get_json(f"{self._project(owner, repo)}/issues", state={"open": "opened"}.get(state, state),
                                    per_page=per_page, page=page, order_by="updated_at")
        return {**self._page_info(page, len(rows), per_page), "items": [
            {"number": i["iid"], "title": i["title"], "state": i["state"], "author": _who(i.get("author")),
             "body": i.get("description"), "html_url": i["web_url"], "comments": i.get("user_notes_count"),
             "updated_at": i["updated_at"]} for i in rows]}

    async def get_issue(self, owner: str, repo: str, number: int, comments_page: int = 1) -> dict[str, Any]:
        root = f"{self._project(owner, repo)}/issues/{number}"
        issue, notes = await asyncio.gather(
            self._get_json(root), self._get_json(f"{root}/notes", per_page=100, page=comments_page, sort="asc"))
        return {"number": issue["iid"], "title": issue["title"], "body": issue.get("description"),
                "state": issue["state"], "author": _who(issue.get("author")), "html_url": issue["web_url"],
                "comments": [{"user": _who(n.get("author")), "body": n["body"], "created_at": n.get("created_at"),
                              "html_url": f"{issue['web_url']}#note_{n['id']}"} for n in notes if not n.get("system")],
                "comments_page": comments_page, "comments_has_more": len(notes) == 100,
                "comments_next_page": comments_page + 1 if len(notes) == 100 else None}
