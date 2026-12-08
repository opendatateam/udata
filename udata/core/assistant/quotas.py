"""Per-user and global quotas of the assistant, counted in the app's cache."""

import math
from collections.abc import Iterable
from typing import TYPE_CHECKING

from flask_caching.backends import NullCache

from udata.app import cache

if TYPE_CHECKING:
    from flask_caching.backends.base import BaseCache

KEY_PREFIX = "assistant-quotas:"


def seconds_left(now: float, window: int) -> int:
    return max(1, math.ceil(window - now % window))


class QuotaStore:
    def __init__(self, backend: "BaseCache"):
        self.backend = backend

    @classmethod
    def from_cache(cls) -> "QuotaStore | None":
        backend = cache.cache
        # Silent, as udata silences the NullCache warning (CACHE_NO_NULL_WARNING).
        return None if isinstance(backend, NullCache) else cls(backend)

    @staticmethod
    def _window_key(name: str, window: int, now: float) -> str:
        return f"{KEY_PREFIX}{name}:{int(now) // window}"

    def add(self, counters: Iterable[tuple[str, int]], amount: int, now: float) -> list[int]:
        counts = []
        for name, window in counters:
            key = self._window_key(name, window, now)
            # Opened first, so that the window expires: an increment alone never would.
            self.backend.add(key, 0, timeout=window)
            counts.append(self.backend.inc(key, amount))
        return counts

    def read(self, counters: Iterable[tuple[str, int]], now: float) -> list[int]:
        keys = [self._window_key(name, window, now) for name, window in counters]
        return [value or 0 for value in self.backend.get_many(*keys)]

    def add_within(self, name: str, window: int, limit: int, now: float) -> bool:
        if self.add([(name, window)], 1, now)[0] <= limit:
            return True
        # Taken back, so that a refused attempt does not count.
        self.backend.dec(self._window_key(name, window, now))
        return False

    def acquire(self, name: str, limit: int, ttl: int) -> bool:
        key = f"{KEY_PREFIX}{name}"
        self.backend.add(key, 0, timeout=ttl)
        if self.backend.inc(key) <= limit:
            return True
        self.release(name)
        return False

    def release(self, name: str) -> None:
        key = f"{KEY_PREFIX}{name}"
        # Dropped when idle: later turns get a fresh timeout, and a count gone negative is reset.
        if self.backend.dec(key) <= 0:
            self.backend.delete(key)
