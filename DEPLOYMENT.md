# Deploying Peerloop MCP

> **Status:** written 2026-12-02 from the service's code and general knowledge of Linux, Caddy and the three platforms. **Nothing here has been run on a real server**, no load test was made, and the facts about GitHub, GitLab, Bitbucket and Cloudflare come from memory: check them against the platforms' own documentation before the first release.

This is the plan for running the service for many people (a public GitHub App and public OAuth clients). For a test on one machine, use the README instead (`http://localhost:8000`).

## 1. What you are going to run

- One process (`peerloop-mcp`, Python, asynchronous). It keeps the encrypted platform tokens of every user in one SQLite file.
- **One service instance only.** The rate limits and the per-user token refresh locks live in the process memory, and the MCP sessions too. A second instance would count and lock on its own.
- A reverse proxy in front of it that does the HTTPS.

## 2. Recommended: a small Linux VPS, Caddy, systemd

Why this one: a local disk (SQLite is happy on it), automatic HTTPS, few moving parts, and the response streaming of `/mcp` is not buffered.

Not recommended:
- **IIS on Windows:** an asynchronous Python server with streamed answers needs a forwarding module, buffering is easy to get wrong, and backups and updates are harder.
- **Azure App Service:** its shared storage is a network drive; SQLite in WAL mode on a network drive is unreliable. Use a VM, or move the data to PostgreSQL first.

### 2.1 The server

1. A Linux VPS (a small one is enough to start), a DNS record `peerloop.example.com` pointing at its address.
2. A user without a login shell for the service: `sudo useradd --system --home /opt/peerloop-mcp --shell /usr/sbin/nologin peerloop`.
3. Install the code in `/opt/peerloop-mcp` (with `uv sync`), create `/var/lib/peerloop` (owner `peerloop`, mode 700) for the database.
4. Install Caddy.

### 2.2 The settings file `/etc/peerloop/peerloop.env` (owner root, group peerloop, mode 640)

```
PEERLOOP_PUBLIC_URL=https://peerloop.example.com
PEERLOOP_MCP_HOST=127.0.0.1
PEERLOOP_MCP_PORT=8000
PEERLOOP_DATABASE_PATH=/var/lib/peerloop/peerloop.sqlite3
PEERLOOP_TOKEN_ENCRYPTION_KEY=<a generated Fernet key>
PEERLOOP_FORWARDED_ALLOW_IPS=127.0.0.1
# PEERLOOP_ALLOWED_REDIRECT_SCHEMES=   # cursor:// is built in; only extra schemes go here
PEERLOOP_CONNECTION_IDLE_DAYS=90

GITHUB_APP_SLUG=<slug>
GITHUB_APP_CLIENT_ID=<id>
GITHUB_APP_CLIENT_SECRET=<secret>
GITHUB_WEBHOOK_SECRET=<a long random string>
GITLAB_CLIENT_ID=<id>
GITLAB_CLIENT_SECRET=<secret>
BITBUCKET_CLIENT_ID=<id>
BITBUCKET_CLIENT_SECRET=<secret>
```

- `PEERLOOP_PUBLIC_URL` has no default: the service refuses to start without it. Its host is accepted as the `Host` / `Origin` of requests (DNS rebinding protection), so a proxy or tunnel needs no other setting; without it the tools get HTTP 421 "Invalid Host header".
- The service refuses to start for a non-local host unless `PEERLOOP_PUBLIC_URL` is `https://`.
- The address in every tool entry must have the same host as `PEERLOOP_PUBLIC_URL` (the tool compares it with the OAuth `issuer`).
- `PEERLOOP_FORWARDED_ALLOW_IPS` is the address the proxy connects from (`127.0.0.1` when Caddy is on the same machine). Without it every user shares the proxy's address and the per-address rate limits punish everybody together.
- Generate the key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. **Keep a copy of the key somewhere else than the server and its backups**: losing it makes every stored token useless, and everybody has to sign in again.

### 2.3 systemd: `/etc/systemd/system/peerloop-mcp.service`

```
[Unit]
Description=Peerloop MCP
After=network-online.target
Wants=network-online.target

[Service]
User=peerloop
Group=peerloop
WorkingDirectory=/opt/peerloop-mcp
EnvironmentFile=/etc/peerloop/peerloop.env
ExecStart=/opt/peerloop-mcp/.venv/bin/peerloop-mcp
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/peerloop

[Install]
WantedBy=multi-user.target
```

`sudo systemctl enable --now peerloop-mcp`, then `journalctl -u peerloop-mcp -f`.

### 2.4 Caddy: `/etc/caddy/Caddyfile`

```
peerloop.example.com {
    reverse_proxy 127.0.0.1:8000 {
        flush_interval -1
    }
}
```

`flush_interval -1` sends the streamed answers of `/mcp` at once instead of buffering them. Caddy gets and renews the certificate by itself (ports 80 and 443 must be reachable from the internet).

### 2.5 Hardening checklist

- Firewall: allow only 22, 80 and 443 (`ufw`); the service listens on `127.0.0.1` only, so only Caddy reaches it.
- SSH: keys only, no password login, no root login, `fail2ban`. Automatic security updates for the system.
- The service runs as its own user, never as root. The database folder is readable by that user only.
- The encryption key is not stored with the database or the backups.
- Do not put a login wall (such as Cloudflare Access) in front of `/mcp`, `/oauth`, `/.well-known`, `/authorize`, `/token`, `/register` or `/webhooks`: it blocks the sign-in flow of the coding tools.
- Already in the service: PKCE, a consent page with a CSRF token and the browser binding, the redirect allowlist, read-only scopes, rate limits, no OAuth code or token in the logs.

## 3. Settings on the platforms (all with the public address)

- **GitHub App:** make it public ("Any account" in the App's *Advanced* settings); Callback URL `https://peerloop.example.com/oauth/github/callback`; Setup URL `https://peerloop.example.com/oauth/github/installed`; Webhook URL `https://peerloop.example.com/webhooks/github` with the secret of `GITHUB_WEBHOOK_SECRET`, subscribed to **GitHub App authorization**.
- **GitLab application:** Redirect URI `https://peerloop.example.com/oauth/gitlab/callback`, confidential, scope `read_api` only.
- **Bitbucket OAuth client:** Callback URL `https://peerloop.example.com/oauth/bitbucket/callback`, all permissions Read.
- **The skill:** build it with the public address, `PEERLOOP_MCP_URL=https://peerloop.example.com/mcp npm run build` in `ai-peerloop-agensi` (each platform gets `<address>/github`, `/gitlab`, `/bitbucket`), then `npm run build:zip` and upload it.

## 4. Webhook, idle clean-up, backups

- **Webhook (GitHub only).** When a user revokes Peerloop on GitHub, `github_app_authorization` / `revoked` deletes that user's stored token and every MCP token issued to them. GitLab and Bitbucket do not send such an event (from memory), so for them a revoked token simply stops working: the next refresh is refused and the service forgets the connection. Uninstalling or suspending the GitHub App is acknowledged and ignored: the token stays and sees no repositories.
- **Idle clean-up.** A connection that nobody used for `PEERLOOP_CONNECTION_IDLE_DAYS` (default 90, `0` switches it off) is deleted together with the user's MCP tokens, at start-up and then whenever tokens are issued, at most every 10 minutes. Use is measured by `updated_at`, which moves every time the platform token is refreshed (those tokens live hours), so a user who still works with Peerloop is never forgotten. A forgotten user signs in again once; nothing else is lost.
- **Backups.** The database holds every connection. Make a consistent copy with SQLite's own command, not a plain file copy of a database in use:
  ```
  sqlite3 /var/lib/peerloop/peerloop.sqlite3 ".backup '/var/backups/peerloop/peerloop-$(date +%F).sqlite3'"
  ```
  from a daily cron, encrypt the copy (for example with `age` or `gpg`), keep it on another machine, and delete old copies. Test a restore once. The copy is useless without the key, which is stored elsewhere.
- **Find a bug:** `journalctl -u peerloop-mcp | grep event=` (or `grep` the file named by `PEERLOOP_LOG_FILE`). Where a request came from: `grep event=request` (`ip=`, `country=`, `ua=`; with Cloudflare check that `ip=` equals `cf_ip=`). Follow one person with their `user=` hash, one coding tool with its `client=` id; `outcome=` says why a step failed. The fields are listed in the README ("Activity log").
- **Watch:** the service log (errors, 429s), the free disk space, the age of the certificate, and the size of `peerloop.sqlite3`.

## 5. Cloudflare: optional

- **Not needed** to start: DNS straight to the VPS and Caddy is enough.
- **Cloudflare in front (proxy on):** adds protection against floods, rate limiting at the edge and hides the server's address. Set its SSL mode to *Full (strict)*. Two points to test before relying on it: Cloudflare cuts a connection when the server sends nothing for about 100 seconds (error 524), which can hit a long streamed `/mcp` call; and `PEERLOOP_FORWARDED_ALLOW_IPS` must name the address the proxy connects from, or the per-address rate limits stop working.
- **Cloudflare Tunnel (`cloudflared`):** the program on the server connects *out* to Cloudflare, which forwards the public name to `localhost:8000`; no open port and no certificate on your side. It is for servers that have no public address. A VPS does not need it.
- Never cache these paths (the service already answers `Cache-Control: no-store` on the consent page).

## 6. Many users: what to expect

- One instance handles many users, because the work is waiting for the platforms' answers; SQLite is in WAL mode, so reads do not block each other and only the short writes (sign-in, token refresh) queue. The first measurements (2026-12-08, one busy Windows laptop, fake GitLab, load test in `D:\Claude\peerloop-loadtest`) found two things that were fixed:
  - Every tool call built a new `httpx.AsyncClient`, and building its TLS context costs 120-150 ms of CPU (seconds at times), which froze the single event loop (about 7 platform calls per second at most). One shared context (`platforms.SSL_CONTEXT`) is used now.
  - Each SQLite call opens a new connection and took 2-5 ms on Windows; run directly in the event loop, 600 look-ups froze it for 1.3-1.7 s. The hot paths (token check, platform connection, token refresh, the OAuth provider) now run in worker threads (`asyncio.to_thread`): the same 600 look-ups leave the loop lag at 5-8 ms. The browser sign-in pages still call SQLite directly (rare, limited to 60 per minute per address).
  - **Not measured yet:** the whole service at 200-400 sessions on a quiet machine (the laptop was at 50-100 % CPU from other programs, so the full runs were not trustworthy). Repeat `loadtest.py` on the machine that will run the service.
- The usual first limit is the platforms' API quota (each user's token has its own).
- When one instance is not enough (or you want no single point of failure): move the data to PostgreSQL, move the rate limits and the refresh locks to Redis, and either keep each MCP session on one instance (sticky routing) or switch the MCP server to its stateless mode. None of this exists in the code yet.

## 7. Before the first release

- [ ] Public GitHub App, webhook set and tested with its *Redeliver* button
- [ ] OAuth clients of GitLab and Bitbucket on the public address
- [ ] Key backed up away from the server; a backup made and a restore tested
- [ ] A privacy notice: Peerloop stores an encrypted access token per user and can read the repositories they chose
- [ ] The skill built with the public address and uploaded; a full review done with a real account on each platform
