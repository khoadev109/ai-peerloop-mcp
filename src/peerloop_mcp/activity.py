"""One line per thing the service did, so a bug can be traced afterwards: a tool call, a sign-in step, a refused token.

    2026-12-09 18:51:02 event=tool tool=get_pull_request platform=github user=3fa9c1d2 outcome=ok ms=412

Rules (the service keeps other people's code and tokens):
- never a token, an OAuth code, a `state`, a secret, a file's content or a repository / owner / path name;
- the user is a short hash of the subject (`user=3fa9c1d2`), enough to follow one person, not to name them;
- the one personal datum on purpose: the IP address of each request (`event=request`, see security.RequestLogMiddleware), to see where requests come from;
- a client id is public and is logged (the usual cause of "Client ID not found" is visible only with it).

The lines go to stderr (the service log of systemd / the console) and, when `PEERLOOP_LOG_FILE` names a file, also to that
file, rotated at 5 MB with 5 old copies (`PEERLOOP_LOG_MAX_MB`, `PEERLOOP_LOG_KEEP` change that).
"""

from __future__ import annotations

import hashlib
import logging
import logging.handlers
import os
import re

LOGGER_NAME = "peerloop"
_LOG = logging.getLogger(f"{LOGGER_NAME}.events")
_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_MAX_VALUE = 160
_SAFE = re.compile(r"^[\w.:/@+\-]+$")


def who(subject: str | None) -> str:
    """`3fa9c1d2`: the first 8 hex digits of the subject's hash, or `-` when there is none."""
    if not subject:
        return "-"
    return hashlib.sha256(subject.encode("utf-8")).hexdigest()[:8]


def _value(value: object) -> str:
    text = " ".join(str(value).split())
    if len(text) > _MAX_VALUE:
        text = text[: _MAX_VALUE - 3] + "..."
    if not text:
        return "-"
    return text if _SAFE.match(text) else '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def line(event: str, **fields: object) -> str:
    """`event=<name> key=value ...`; a field whose value is None is left out; newlines can never split a record."""
    parts = [f"event={_value(event)}"]
    parts += [f"{key}={_value(value)}" for key, value in fields.items() if value is not None]
    return " ".join(parts)


def emit(event: str, level: int = logging.INFO, **fields: object) -> None:
    _LOG.log(level, line(event, **fields))


def setup() -> None:
    """Attach the handlers to the `peerloop` logger (call once, from main(); the tests do not, caplog sees the records)."""
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_peerloop_ready", False):
        return
    logger.setLevel(os.getenv("PEERLOOP_LOG_LEVEL", "INFO").upper())
    logger.propagate = False
    formatter = logging.Formatter(_FORMAT, "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    path = os.getenv("PEERLOOP_LOG_FILE", "").strip()
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            path, maxBytes=int(float(os.getenv("PEERLOOP_LOG_MAX_MB", "5")) * 1024 * 1024),
            backupCount=int(os.getenv("PEERLOOP_LOG_KEEP", "5")), encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger._peerloop_ready = True  # type: ignore[attr-defined]
