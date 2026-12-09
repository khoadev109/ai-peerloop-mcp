"""A short-lived memory of pull request diffs, so reading one diff in windows (or file by file) downloads it once.

`get_pull_request_diff` hands out 50,000 characters at a time, and every call used to download the WHOLE diff again just
to cut a window out of it. A review that reads a diff of 300,000 characters, or file by file, downloaded it 6 to 40
times. Now the first call downloads it and the next ones, within a minute, cut their window from RAM.

Safety: the key starts with the signed-in account, so a diff is only ever returned to the account that downloaded it;
it expires after `ttl` seconds, the total size is capped, and it is dropped when the account disconnects.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable


class DiffCache:
    def __init__(
        self, ttl: float = 60.0, max_entries: int = 32, max_chars: int = 20_000_000, clock=time.monotonic
    ) -> None:
        self.ttl = ttl
        self._clock = clock
        self.max_entries = max_entries
        self.max_chars = max_chars
        self._items: "OrderedDict[tuple, tuple[float, str]]" = OrderedDict()  # key -> (expires at, text)
        self._loading: dict[tuple, "asyncio.Task[str]"] = {}  # downloads in progress, shared by concurrent callers
        self._chars = 0

    @staticmethod
    def key(subject: str, *parts: Hashable) -> tuple:
        return (subject, *parts)

    def _drop(self, key: tuple) -> None:
        entry = self._items.pop(key, None)
        if entry:
            self._chars -= len(entry[1])

    def _store(self, key: tuple, text: str) -> None:
        self._drop(key)
        if self.ttl <= 0 or len(text) > self.max_chars:
            return  # off, or too big to keep
        self._items[key] = (self._clock() + self.ttl, text)
        self._chars += len(text)
        while self._items and (len(self._items) > self.max_entries or self._chars > self.max_chars):
            self._drop(next(iter(self._items)))  # the oldest first

    def _fresh(self, key: tuple) -> str | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        if entry[0] <= self._clock():
            self._drop(key)
            return None
        self._items.move_to_end(key)
        return entry[1]

    async def get(self, key: tuple, load: Callable[[], Awaitable[str]], refresh: bool = False) -> str:
        """The cached text of `key`, or `load()` (stored). `refresh` skips what is stored and downloads again.
        Callers that ask for the same key while it downloads share that one download."""
        if not refresh:
            text = self._fresh(key)
            if text is not None:
                return text
            pending = self._loading.get(key)
            if pending is not None:
                return await asyncio.shield(pending)
        task = asyncio.ensure_future(load())
        self._loading[key] = task

        def finished(done: "asyncio.Task[str]") -> None:
            if self._loading.get(key) is done:
                del self._loading[key]
            if not done.cancelled() and done.exception() is None:
                self._store(key, done.result())

        task.add_done_callback(finished)
        return await asyncio.shield(task)  # a caller that gives up does not cancel the download the others wait for

    def invalidate(self, key: tuple) -> None:
        self._drop(key)

    def drop_subject(self, subject: str) -> None:
        """Forget everything of one account (it disconnected or was removed)."""
        for key in [k for k in self._items if k[0] == subject]:
            self._drop(key)

    def clear(self) -> None:
        self._items.clear()
        self._chars = 0
