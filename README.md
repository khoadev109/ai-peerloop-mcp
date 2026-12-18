# Peerloop MCP: GitHub, GitLab and Bitbucket in one MCP server

**The MCP server behind the [Peerloop skill on Agensi](https://www.agensi.io/skills/peerloop-peer-review-between-ai-coding-tools)**: peer review between AI coding tools (for example Claude Code reviews what Codex wrote, and the other way round).

One server, **three code hosts**: GitHub, GitLab and Bitbucket Cloud. You do **not** install a separate plugin, MCP server or CLI for each platform. Your coding tool connects to one address, the user signs in on the platform with the platform's own login page, and the review tools (pull requests, diffs, files, commits, CI checks, issues) work the same on all three. Everything is **read-only**: there is no tool that writes, and Peerloop never sees a password.

| | GitHub | GitLab | Bitbucket Cloud |
|---|---|---|---|
| Sign-in | GitHub App (you pick the repositories) | OAuth, scope `read_api` only | OAuth, Read permissions only |
| Address in your coding tool | `<your-url>/mcp/github` | `<your-url>/mcp/gitlab` | `<your-url>/mcp/bitbucket` |

> New to Peerloop? Get the skill first: **https://www.agensi.io/skills/peerloop-peer-review-between-ai-coding-tools**. The skill tells your coding tools how to review each other's work; this package is the server it talks to.

## Two ways to use it

**A. Use the hosted server (nothing to install).** The Peerloop skill is set up for `https://mcp.peerloop.online`. Add it to your coding tool as shown in [Connect your coding tool](#connect-your-coding-tool) and sign in once per platform.

**B. Run your own copy (this package).** You get your own address, your own GitHub App / GitLab application / Bitbucket client, and your own database of encrypted tokens. Use it when the code is private to your company, when you want GitLab on your own domain, or when you want full control. The rest of this page is about B.

## Install

Needs **Node.js 18+** and **Python 3.11+** (or [`uv`](https://docs.astral.sh/uv/), which is used first when present). The server is written in Python; the npm package carries it and a small launcher that installs the Python dependencies once, on first start, into `~/.peerloop-mcp`.

```bash
# nothing to install first: npx runs it
npx -y peerloop-mcp --version

# or install it globally
npm install -g peerloop-mcp
```

## Set up in 5 steps

**1. Create the settings file** in an empty folder (this is also where the SQLite database will live):

```bash
mkdir peerloop && cd peerloop
npx -y peerloop-mcp init --url https://mcp.your-domain.example
```

This writes `.env` from the template, with a fresh `PEERLOOP_TOKEN_ENCRYPTION_KEY`. Keep a copy of that key in a password manager: losing it signs every user out. (`peerloop-mcp keygen` prints a new key, `--url` is optional and can be edited later.)

**2. Choose your address.** `PEERLOOP_PUBLIC_URL` is the address people reach your server on. It must be **HTTPS** on a real domain (a Cloudflare Tunnel, Caddy or nginx in front of port 8000 is enough), or `http://localhost:8000` for a test on one machine. Every other URL below is built from it, and the coding tool must use the very same host.

**3. Register the platforms you want** (one, two or all three; the ones left empty are switched off). Replace `<your-url>` with `PEERLOOP_PUBLIC_URL`:

| Platform | Where | URLs to enter | What to copy into `.env` |
|---|---|---|---|
| GitHub | Developer settings > GitHub Apps > New | User authorization callback: `<your-url>/oauth/github/callback`<br>Setup URL: `<your-url>/oauth/github/installed` (tick "Redirect on update")<br>Webhook URL: `<your-url>/webhooks/github` (optional, recommended)<br>Permissions, read-only: Contents, Pull requests, Issues, Checks (Metadata is added automatically). Leave "Request user authorization during installation" **off**. | `GITHUB_APP_SLUG`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, and `GITHUB_WEBHOOK_SECRET` if you set a webhook |
| GitLab | User Settings > Applications > Add new application | Redirect URI: `<your-url>/oauth/gitlab/callback`<br>Confidential **on**, scope **`read_api` only** | `GITLAB_CLIENT_ID` (Application ID), `GITLAB_CLIENT_SECRET`; for a self-managed GitLab also `GITLAB_BASE_URL=https://gitlab.example.com` |
| Bitbucket Cloud | Workspace settings > OAuth clients > Create | Callback URL: `<your-url>/oauth/bitbucket/callback`<br>Permissions, all **Read**: Account, Repositories, Pull requests, Issues, Pipelines | `BITBUCKET_CLIENT_ID`, `BITBUCKET_CLIENT_SECRET` |

Make the GitHub App **public** if people other than you must install it.

**4. Start it:**

```bash
npx -y peerloop-mcp
# Peerloop listens on http://127.0.0.1:8000 (PEERLOOP_MCP_HOST / PEERLOOP_MCP_PORT)
```

It reads `.env` from the folder you start it in. Real environment variables win over the file, and `PEERLOOP_ENV_FILE=/path/to/file` points at another file. To keep it running, use your usual supervisor: systemd, pm2 (`pm2 start "npx -y peerloop-mcp" --name peerloop`), a Windows service, Docker. Put HTTPS in front of it: [DEPLOYMENT.md](DEPLOYMENT.md) has a Caddy + systemd + Cloudflare recipe.

**5. Check it:** open `<your-url>/.well-known/oauth-authorization-server` in a browser. You should see JSON whose `issuer` is exactly your address. Then connect a coding tool (next section).

## Settings in `.env`

| Variable | Required | What to put |
|---|---|---|
| `PEERLOOP_PUBLIC_URL` | **yes** | Your public origin, e.g. `https://mcp.your-domain.example`. No path, no trailing slash. The server refuses to start without it. |
| `PEERLOOP_TOKEN_ENCRYPTION_KEY` | **yes** | A Fernet key (`peerloop-mcp keygen`). Stable and backed up. |
| `GITHUB_APP_SLUG`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` | for GitHub | From your GitHub App. The slug is the lowercase name in the App's address. |
| `GITHUB_WEBHOOK_SECRET` | recommended | Same secret as in the App's webhook. Lets Peerloop delete a user's token when they revoke the App. |
| `GITLAB_CLIENT_ID`, `GITLAB_CLIENT_SECRET` | for GitLab | Both set = GitLab on. |
| `GITLAB_BASE_URL` | no | Only for a self-managed GitLab. Default `https://gitlab.com`. |
| `BITBUCKET_CLIENT_ID`, `BITBUCKET_CLIENT_SECRET` | for Bitbucket | Both set = Bitbucket on. |
| `PEERLOOP_DATABASE_PATH` | no | SQLite file. Default `./peerloop.sqlite3` (relative to where you start it). Back it up. |
| `PEERLOOP_MCP_HOST`, `PEERLOOP_MCP_PORT` | no | Where it listens. Default `127.0.0.1:8000`. |
| `PEERLOOP_ALLOWED_REDIRECT_HOSTS`, `PEERLOOP_ALLOWED_REDIRECT_SCHEMES` | no | Extra hosts or custom schemes a coding tool may use to receive the sign-in result. `localhost`, claude.ai, chatgpt.com, vscode.dev and Cursor are already allowed. |
| `PEERLOOP_FORWARDED_ALLOW_IPS` | behind a proxy | The proxy's address (default `127.0.0.1`), so rate limits count the real visitor. |
| `PEERLOOP_LOG_FILE`, `PEERLOOP_LOG_LEVEL`, ... | no | Logging. |
| Lifetimes, limits, caches | no | See `.env.example` (every line is commented). |

At least one platform must be filled in before anybody can sign in. The full list with defaults is in [docs/REFERENCE.md](docs/REFERENCE.md#environment-variables).

## Connect your coding tool

Add **one entry per platform**, all with your address (one sign-in links one account on one platform). Two repositories on the same platform need no second entry.

Claude Code:

```bash
claude mcp add --transport http -s user peerloop-github    https://mcp.your-domain.example/mcp/github
claude mcp add --transport http -s user peerloop-gitlab    https://mcp.your-domain.example/mcp/gitlab
claude mcp add --transport http -s user peerloop-bitbucket https://mcp.your-domain.example/mcp/bitbucket
claude mcp login peerloop-github      # opens the browser; or /mcp > Authenticate
```

Cursor (`~/.cursor/mcp.json`) and other tools that take a URL:

```json
{ "mcpServers": { "peerloop-github": { "url": "https://mcp.your-domain.example/mcp/github" } } }
```

The browser shows Peerloop's consent page (what is read, read-only), then the platform's own sign-in. On GitHub you also choose the repositories. Use **exactly** the host from `PEERLOOP_PUBLIC_URL` (not `127.0.0.1` when it says `localhost`): a different host fails with "issuer does not match".

For the review flow itself, get the skill: **[Peerloop on Agensi](https://www.agensi.io/skills/peerloop-peer-review-between-ai-coding-tools)**.

## What the tools do

`connection_status` (call first), `disconnect`, `get_repository`, `list_directory`, `get_file_contents`, `list_branches`, `list_commits`, `get_commit`, `search_code`, `list_pull_requests`, `get_pull_request`, `get_pull_request_diff`, `get_pull_request_conversation`, `get_ci_checks`, `list_issues`, `get_issue`. Same names and answer shapes on every platform (a GitLab merge request is answered by the pull request tools). Big answers are paged, never cut silently. Repository text, comments and diffs are untrusted data. Details, GitLab/Bitbucket differences and the `owner`/`repo` rules: [docs/REFERENCE.md](docs/REFERENCE.md).

## Security in short

Read-only scopes on every platform; PKCE; one-time authorization codes; a redirect allowlist; a consent page that names who is asking; platform tokens stored encrypted (Fernet) in SQLite; rate limits per address; logs without tokens or file contents. Single instance with SQLite. Full list and known limitations: [docs/REFERENCE.md](docs/REFERENCE.md#security).

## Status

The GitHub sign-in and App installation were tested against a real GitHub App. **GitLab and Bitbucket are covered by tests with mock servers and have not been run end to end against gitlab.com or bitbucket.org yet**; please report anything odd at https://github.com/khoadev109/ai-peerloop-mcp/issues. GitHub Enterprise Server and Bitbucket Server / Data Center are not supported.

## From source

```bash
git clone https://github.com/khoadev109/ai-peerloop-mcp && cd ai-peerloop-mcp
cp .env.example .env     # fill it in
uv sync && uv run peerloop-mcp
uv run python -m unittest discover -s tests -v
```

MIT licence. The old command `peerloop-github-mcp` still works.
