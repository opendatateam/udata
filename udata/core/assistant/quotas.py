"""Per-user and global quotas of the assistant, counted in the app's cache."""

import asyncio
import logging
import math
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

import redis
from flask import current_app
from flask_caching.backends import NullCache
from pydantic_ai.models import create_async_httpx2_client

from udata.app import cache

if TYPE_CHECKING:
    import httpx2
    from flask_caching.backends.base import BaseCache

log = logging.getLogger(__name__)

MINUTE = 60
DAY = 86_400
# No window ends a turn in progress: a guess at how long the user waits before asking again.
CONCURRENT_TURNS_RETRY_AFTER = 10
KEY_PREFIX = "assistant-quotas:"

GLOBAL_LIMITS = (
    ("AI_GLOBAL_REQUESTS_PER_MINUTE", "requests", MINUTE),
    ("AI_GLOBAL_REQUESTS_PER_DAY", "requests", DAY),
    ("AI_GLOBAL_TOKENS_PER_MINUTE", "tokens", MINUTE),
    ("AI_GLOBAL_TOKENS_PER_DAY", "tokens", DAY),
)

clock = time.time


def seconds_left(now: float, window: int) -> int:
    return max(1, math.ceil(window - now % window))


def _global_counter(unit: str, window: int) -> tuple[str, int]:
    return f"global:{unit}:{window}", window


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


class QuotaExceeded(Exception):
    def __init__(
        self,
        code: Literal["concurrent_turns", "user_daily_limit", "global_budget"],
        retry_after: int,
        limit: int,
    ):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.limit = limit


class TurnSlot:
    def __init__(self, store: QuotaStore | None = None, name: str | None = None):
        self._store = store
        self._name = name

    def release(self) -> None:
        store, self._store = self._store, None
        if store is None:
            return
        try:
            store.release(self._name)
        except redis.RedisError:
            # The counter then frees the turn at its timeout.
            log.exception("Could not release the assistant turn in progress %s", self._name)


class GlobalBudget:
    def __init__(self, store: QuotaStore, limits: list[tuple[str, str, int, int]]):
        self._store = store
        self._limits = limits

    @classmethod
    def from_config(cls) -> "GlobalBudget | None":
        limits = [
            (setting, unit, window, current_app.config[setting])
            for setting, unit, window in GLOBAL_LIMITS
            if current_app.config[setting] is not None
        ]
        if not limits or (store := QuotaStore.from_cache()) is None:
            return None
        return cls(store, limits)

    def check(self, now: float) -> None:
        counts = self._store.read(
            [_global_counter(unit, window) for _s, unit, window, _m in self._limits], now
        )
        reached = [
            (window, setting, maximum)
            for (setting, _unit, window, maximum), count in zip(self._limits, counts, strict=True)
            if count >= maximum
        ]
        if reached:
            window, setting, maximum = max(reached)
            log.warning("Assistant turn refused: %s (%s) reached", setting, maximum)
            raise QuotaExceeded("global_budget", seconds_left(now, window), maximum)

    def add_request(self, now: float | None = None) -> None:
        self._add("requests", 1, now)

    def add_tokens(self, tokens: int, now: float | None = None) -> None:
        self._add("tokens", tokens, now)

    def http_client(self) -> "httpx2.AsyncClient":
        async def count_request(request: "httpx2.Request") -> None:
            # Off the event loop, so that a slow cache never holds the stream or its cancellation.
            await asyncio.to_thread(self.add_request)

        client = create_async_httpx2_client()
        # Counted on the wire, so that each retry of the OpenAI client counts too.
        client.event_hooks = {
            **client.event_hooks,
            "request": [*client.event_hooks["request"], count_request],
        }
        return client

    def _add(self, unit: str, amount: int, now: float | None) -> None:
        now = clock() if now is None else now
        counters = [
            _global_counter(unit, window)
            for _setting, limit_unit, window, _maximum in self._limits
            if limit_unit == unit
        ]
        if not counters:
            return
        try:
            self._store.add(counters, amount, now)
        except redis.RedisError:
            # Called during a running turn, which a lost count must not cut.
            log.exception("Assistant quotas skipped: the cache failed while counting the %s", unit)


def admit_turn(
    user_id: str, *, slot_ttl: int, budget: GlobalBudget | None, now: float | None = None
) -> TurnSlot:
    now = clock() if now is None else now
    concurrency = current_app.config["AI_MAX_CONCURRENT_TURNS_PER_USER"]
    daily = current_app.config["AI_MAX_TURNS_PER_USER_PER_DAY"]
    store = QuotaStore.from_cache() if concurrency is not None or daily is not None else None
    name = f"turns-in-progress:{user_id}"
    slot = TurnSlot()
    try:
        if store is not None and concurrency is not None:
            if not store.acquire(name, concurrency, slot_ttl):
                raise QuotaExceeded("concurrent_turns", CONCURRENT_TURNS_RETRY_AFTER, concurrency)
            slot = TurnSlot(store, name)
        if budget is not None:
            budget.check(now)
        # Counted last, so that a turn refused for another reason costs no daily turn.
        if (
            store is not None
            and daily is not None
            and not store.add_within(f"turns:{user_id}", DAY, daily, now)
        ):
            raise QuotaExceeded("user_daily_limit", seconds_left(now, DAY), daily)
    except redis.RedisError:
        # The quotas guard the provider's budget; a failing cache must not take the assistant down.
        log.exception("Assistant quotas skipped: the cache failed while admitting a turn")
        slot.release()
        return TurnSlot()
    except Exception:
        slot.release()
        raise
    return slot
