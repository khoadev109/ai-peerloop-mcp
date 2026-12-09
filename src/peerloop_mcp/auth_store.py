"""SQLite persistence for OAuth clients, pending GitHub handshakes, and tokens."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet


PURGE_INTERVAL = 600  # seconds between sweeps of expired rows


class AuthStore:
    def __init__(self) -> None:
        key = os.getenv("PEERLOOP_TOKEN_ENCRYPTION_KEY", "").strip().encode()
        if not key or key == b"replace_me":
            raise RuntimeError("Set PEERLOOP_TOKEN_ENCRYPTION_KEY to a generated Fernet key.")
        self._cipher = Fernet(key)
        self._path = Path(os.getenv("PEERLOOP_DATABASE_PATH", "./peerloop.sqlite3"))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY, client_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS github_pending (
                    state_hash TEXT PRIMARY KEY, payload_json TEXT NOT NULL, expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS github_connections (
                    subject TEXT PRIMARY KEY, login TEXT NOT NULL,
                    access_cipher TEXT NOT NULL, refresh_cipher TEXT,
                    expires_at INTEGER, updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY, code_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token_hash TEXT PRIMARY KEY, token_cipher TEXT NOT NULL,
                    kind TEXT NOT NULL, token_json TEXT NOT NULL, family_id TEXT NOT NULL
                );
            """)
        self._last_purge = 0.0
        self.purge_expired()

    def purge_expired(self, now: float | None = None) -> dict[str, int]:
        """Delete expired handshakes, authorization codes and MCP tokens; returns how many rows went from each table.

        Registered clients are kept. A stored platform connection is kept while it is used; one that nobody used for
        PEERLOOP_CONNECTION_IDLE_DAYS (default 90, 0 = never) is forgotten too (`purge_idle_connections`; it is not
        part of the returned counts).
        """
        now = time.time() if now is None else now
        removed: dict[str, int] = {}
        with self._connect() as db:
            for table, condition in (
                ("github_pending", "expires_at < ?"),
                ("oauth_codes", "CAST(json_extract(code_json, '$.expires_at') AS REAL) < ?"),
                ("oauth_tokens", "CAST(json_extract(token_json, '$.expires_at') AS REAL) < ?"),
            ):
                removed[table] = db.execute(f"DELETE FROM {table} WHERE {condition}", (now,)).rowcount
        self._last_purge = now
        self.purge_idle_connections(now)
        return removed

    @staticmethod
    def idle_days() -> int:
        try:
            return max(0, int(os.getenv("PEERLOOP_CONNECTION_IDLE_DAYS", "90")))
        except ValueError:
            return 90

    def purge_idle_connections(self, now: float | None = None, days: int | None = None) -> int:
        """Forget the users whose connection was not used for `days` days (default PEERLOOP_CONNECTION_IDLE_DAYS).

        `updated_at` moves every time the platform token is refreshed, and those tokens live hours, so any use after a
        few hours refreshes it: a user who still works with Peerloop is never forgotten. A forgotten user signs in again
        once; nothing else is lost. Returns how many users were forgotten.
        """
        days = self.idle_days() if days is None else days
        if days <= 0:
            return 0
        cutoff = (time.time() if now is None else now) - days * 86400
        with self._connect() as db:
            subjects = [row[0] for row in db.execute(
                "SELECT subject FROM github_connections WHERE updated_at < ?", (cutoff,)).fetchall()]
        for subject in subjects:
            self.delete_subject(subject)
        return len(subjects)

    def count_rows(self, table: str) -> int:
        if table not in {"oauth_clients", "oauth_tokens", "github_connections"}:
            raise ValueError("Unsupported database table")
        with self._connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def _maybe_purge(self) -> None:
        if time.time() - self._last_purge >= PURGE_INTERVAL:
            self.purge_expired()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def encrypt(self, value: str) -> str:
        return self._cipher.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        return self._cipher.decrypt(value.encode()).decode()

    def put_json(self, table: str, key_column: str, key: str, value: dict[str, Any], value_column: str) -> None:
        allowed = {"oauth_clients": ("client_id", "client_json"), "oauth_codes": ("code_hash", "code_json")}
        if allowed.get(table) != (key_column, value_column):
            raise ValueError("Unsupported database table")
        with self._connect() as db:
            db.execute(
                f"INSERT OR REPLACE INTO {table} ({key_column}, {value_column}) VALUES (?, ?)",
                (key, json.dumps(value)),
            )

    def get_json(self, table: str, key_column: str, key: str, value_column: str) -> dict[str, Any] | None:
        allowed = {"oauth_clients": ("client_id", "client_json"), "oauth_codes": ("code_hash", "code_json")}
        if allowed.get(table) != (key_column, value_column):
            raise ValueError("Unsupported database table")
        with self._connect() as db:
            row = db.execute(f"SELECT {value_column} FROM {table} WHERE {key_column}=?", (key,)).fetchone()
        return json.loads(row[value_column]) if row else None

    def pop_json(self, table: str, key_column: str, key: str, value_column: str) -> dict[str, Any] | None:
        if table != "oauth_codes" or (key_column, value_column) != ("code_hash", "code_json"):
            raise ValueError("Unsupported database table")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT code_json FROM oauth_codes WHERE code_hash=?", (key,)).fetchone()
            db.execute("DELETE FROM oauth_codes WHERE code_hash=?", (key,))
            db.commit()
        return json.loads(row[value_column]) if row else None

    def delete(self, table: str, key_column: str, key: str) -> None:
        allowed = {"oauth_codes": "code_hash", "github_pending": "state_hash"}
        if allowed.get(table) != key_column:
            raise ValueError("Unsupported database table")
        with self._connect() as db:
            db.execute(f"DELETE FROM {table} WHERE {key_column}=?", (key,))

    def put_pending(self, state: str, payload: dict[str, Any], expires_at: int) -> None:
        self._maybe_purge()
        with self._connect() as db:
            db.execute(
                "INSERT INTO github_pending VALUES (?, ?, ?)",
                (self.hash(state), json.dumps(payload), expires_at),
            )

    def get_pending(self, state: str, now: int) -> dict[str, Any] | None:
        """Read a pending handshake without consuming it (the consent, install and start pages use it)."""
        with self._connect() as db:
            row = db.execute(
                "SELECT payload_json, expires_at FROM github_pending WHERE state_hash=?", (self.hash(state),)
            ).fetchone()
        if not row or row["expires_at"] < now:
            return None
        return json.loads(row["payload_json"])

    def pop_pending(self, state: str, now: int) -> dict[str, Any] | None:
        state_hash = self.hash(state)
        with self._connect() as db:
            row = db.execute(
                "SELECT payload_json, expires_at FROM github_pending WHERE state_hash=?", (state_hash,)
            ).fetchone()
            db.execute("DELETE FROM github_pending WHERE state_hash=?", (state_hash,))
        if not row or row["expires_at"] < now:
            return None
        return json.loads(row["payload_json"])

    def save_github_connection(
        self, subject: str, login: str, access_token: str,
        refresh_token: str | None, expires_at: int | None, now: int,
    ) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO github_connections VALUES (?, ?, ?, ?, ?, ?)",
                (subject, login, self.encrypt(access_token),
                 self.encrypt(refresh_token) if refresh_token else None, expires_at, now),
            )

    def get_github_connection(self, subject: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM github_connections WHERE subject=?", (subject,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["access_token"] = self.decrypt(result.pop("access_cipher"))
        result["refresh_token"] = self.decrypt(result.pop("refresh_cipher")) if result["refresh_cipher"] else None
        return result

    def delete_github_connection(self, subject: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM github_connections WHERE subject=?", (subject,))

    def delete_subject(self, subject: str) -> dict[str, int]:
        """Forget one user: the stored platform token and every MCP token (access and refresh) issued to them."""
        with self._connect() as db:
            connections = db.execute("DELETE FROM github_connections WHERE subject=?", (subject,)).rowcount
            tokens = db.execute(
                "DELETE FROM oauth_tokens WHERE json_extract(token_json, '$.subject') = ?", (subject,)
            ).rowcount
        return {"connections": connections, "tokens": tokens}

    def put_oauth_token(self, token: str, kind: str, data: dict[str, Any], family_id: str) -> None:
        self._maybe_purge()
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO oauth_tokens VALUES (?, ?, ?, ?, ?)",
                (self.hash(token), self.encrypt(token), kind, json.dumps(data), family_id),
            )

    def get_oauth_token(self, token: str) -> tuple[str, dict[str, Any], str, str] | None:
        """(token, its data, family id, kind 'access' or 'refresh') or None."""
        with self._connect() as db:
            row = db.execute(
                "SELECT token_cipher, token_json, family_id, kind FROM oauth_tokens WHERE token_hash=?",
                (self.hash(token),),
            ).fetchone()
        if not row:
            return None
        return self.decrypt(row["token_cipher"]), json.loads(row["token_json"]), row["family_id"], row["kind"]

    def pop_oauth_token(self, token: str) -> tuple[str, dict[str, Any], str, str] | None:
        token_hash = self.hash(token)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT token_cipher, token_json, family_id, kind FROM oauth_tokens WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            db.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (token_hash,))
            db.commit()
        if not row:
            return None
        return self.decrypt(row["token_cipher"]), json.loads(row["token_json"]), row["family_id"], row["kind"]

    def revoke_family(self, family_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM oauth_tokens WHERE family_id=?", (family_id,))

    def remove_token(self, token: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (self.hash(token),))
