"""Load a `.env` file into the process environment (no extra dependency).

The service reads its configuration from environment variables. This loader lets `uv run peerloop-mcp` pick up
the `.env` file of the project (copy `.env.example`) without exporting every variable by hand. Real environment
variables always win over the file. Search order: `PEERLOOP_ENV_FILE`, `./.env`, then the project folder's `.env`.
"""

from __future__ import annotations

import os
from pathlib import Path


def _parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:  # an inline comment on an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        if key:
            values[key] = value
    return values


def public_url() -> str:
    """The public origin of the service, from `PEERLOOP_PUBLIC_URL` (environment or `.env`). There is NO default:
    a guessed address (such as localhost) would make the service advertise one host while the tools connect to
    another, and the tools refuse that."""
    value = os.environ.get("PEERLOOP_PUBLIC_URL", "").strip().rstrip("/")
    if not value:
        raise RuntimeError(
            "PEERLOOP_PUBLIC_URL is not set. Put it in the .env file or the environment, e.g. "
            "PEERLOOP_PUBLIC_URL=https://mcp.peerloop.online"
        )
    return value


def load(path: str | os.PathLike[str] | None = None) -> Path | None:
    """Set the variables of the first `.env` file found that are not already set; return that file (or None)."""
    explicit = path or os.environ.get("PEERLOOP_ENV_FILE")
    candidates = [Path(explicit)] if explicit else [Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env"]
    for candidate in candidates:
        if candidate.is_file():
            for key, value in _parse(candidate.read_text(encoding="utf-8")).items():
                os.environ.setdefault(key, value)
            return candidate
    return None
