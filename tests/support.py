"""Shared set-up of the tests: a throw-away database, a made-up GitHub App, and no network.

Import this module BEFORE `peerloop_mcp.server` (the service reads its settings when it is imported).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

TMP = tempfile.mkdtemp(prefix="peerloop-mcp-test-")
os.environ.update(
    PEERLOOP_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    PEERLOOP_DATABASE_PATH=str(Path(TMP) / "test.sqlite3"),
    PEERLOOP_PUBLIC_URL="http://localhost:8000",
    GITHUB_APP_SLUG="peerloop-test",
    GITHUB_APP_CLIENT_ID="Iv1.test",
    GITHUB_APP_CLIENT_SECRET="test-secret",
    GITLAB_CLIENT_ID="gl-id",
    GITLAB_CLIENT_SECRET="gl-secret",
    BITBUCKET_CLIENT_ID="bb-id",
    BITBUCKET_CLIENT_SECRET="bb-secret",
    PEERLOOP_ENV_FILE=str(Path(TMP) / "does-not-exist.env"),
    PEERLOOP_RATE_LIMIT="off",  # the limits have their own tests; the others register many clients from one address
)
