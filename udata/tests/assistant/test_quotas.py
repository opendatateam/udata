import threading

import pytest
from flask_caching.backends import RedisCache

from udata.app import cache
from udata.core.assistant.quotas import KEY_PREFIX, QuotaStore, seconds_left
from udata.tests import PytestOnlyTestCase

T = 1_800_000_000.0


def test_seconds_left_ends_at_the_window_boundary():
    assert seconds_left(86400 * 3 + 3600, 86400) == 82800
    assert seconds_left(120.0, 60) == 60
    assert seconds_left(59.5, 60) == 1


def in_threads(target, count=20):
    threads = [threading.Thread(target=target) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def in_progress(user="u"):
    return cache.get(f"{KEY_PREFIX}turns-in-progress:{user}") or 0


@pytest.mark.usefixtures("quota_cache")
class QuotaStoreTest(PytestOnlyTestCase):
    def test_add_opens_the_window_then_adds(self):
        store = QuotaStore(cache.cache)
        assert store.add([("k", 60)], 1, T) == [1]
        assert store.add([("k", 60)], 5, T + 1) == [6]

    def test_add_counts_every_window_at_once(self):
        store = QuotaStore(cache.cache)
        assert store.add([("k", 60), ("k", 86400)], 2, T) == [2, 2]
        assert store.read([("k", 60), ("k", 86400)], T) == [2, 2]

    def test_add_starts_over_in_the_next_window(self):
        store = QuotaStore(cache.cache)
        store.add([("k", 60)], 1, T)
        assert store.add([("k", 60)], 1, T + 60) == [1]

    def test_a_window_key_is_opened_with_the_window_as_timeout(self, mocker):
        store = QuotaStore(cache.cache)
        add = mocker.spy(store.backend, "add")
        store.add([("k", 60)], 1, T)
        add.assert_called_once_with(f"{KEY_PREFIX}k:{int(T) // 60}", 0, timeout=60)

    def test_the_counters_are_keys_of_the_cache(self):
        store = QuotaStore(cache.cache)
        store.add([("k", 60)], 3, T)
        assert cache.get(f"{KEY_PREFIX}k:{int(T) // 60}") == 3

    def test_read_does_not_count(self):
        store = QuotaStore(cache.cache)
        assert store.read([("k", 60)], T) == [0]
        store.add([("k", 60)], 3, T)
        assert store.read([("k", 60)], T) == [3]
        assert store.read([("k", 60)], T) == [3]

    def test_add_is_exact_under_concurrent_threads(self):
        store = QuotaStore(cache.cache)
        results = []
        in_threads(lambda: results.extend(store.add([("k", 60)], 1, T)))
        assert sorted(results) == list(range(1, 21))

    def test_add_within_counts_until_the_limit_then_refuses_without_counting(self):
        store = QuotaStore(cache.cache)
        assert [store.add_within("k", 60, 2, T) for _ in range(4)] == [
            True,
            True,
            False,
            False,
        ]
        assert store.read([("k", 60)], T) == [2]

    def test_add_within_admits_again_once_the_limit_is_raised(self):
        store = QuotaStore(cache.cache)
        for _ in range(3):
            store.add_within("k", 60, 2, T)
        assert store.add_within("k", 60, 3, T)

    def test_add_within_never_admits_over_the_limit_under_concurrent_threads(self):
        store = QuotaStore(cache.cache)
        results = []
        in_threads(lambda: results.append(store.add_within("k", 60, 5, T)))
        assert 1 <= results.count(True) <= 5
        assert store.read([("k", 60)], T) == [results.count(True)]

    def test_two_workers_share_the_count(self):
        store = QuotaStore(cache.cache)
        store.add([("k", 60)], 1, T)
        other = QuotaStore(RedisCache(key_prefix=store.backend.key_prefix))
        assert other.add([("k", 60)], 1, T) == [2]

    def test_a_turn_is_refused_over_the_limit_and_leaves_no_trace(self):
        store = QuotaStore(cache.cache)
        assert store.acquire("turns-in-progress:u", limit=2, ttl=10)
        assert store.acquire("turns-in-progress:u", limit=2, ttl=10)
        assert not store.acquire("turns-in-progress:u", limit=2, ttl=10)
        assert in_progress() == 2

    def test_a_released_turn_frees_its_place(self):
        store = QuotaStore(cache.cache)
        store.acquire("turns-in-progress:u", limit=2, ttl=10)
        store.acquire("turns-in-progress:u", limit=2, ttl=10)
        store.release("turns-in-progress:u")
        assert store.acquire("turns-in-progress:u", limit=2, ttl=10)

    def test_the_turns_in_progress_get_the_safety_timeout(self, mocker):
        store = QuotaStore(cache.cache)
        add = mocker.spy(store.backend, "add")
        store.acquire("turns-in-progress:u", limit=2, ttl=10)
        add.assert_called_once_with(f"{KEY_PREFIX}turns-in-progress:u", 0, timeout=10)

    def test_the_last_release_drops_the_counter(self):
        store = QuotaStore(cache.cache)
        store.acquire("turns-in-progress:u", limit=2, ttl=10)
        store.release("turns-in-progress:u")
        assert not store.backend.has(f"{KEY_PREFIX}turns-in-progress:u")

    def test_a_release_after_the_counter_expired_leaves_no_negative_count(self):
        store = QuotaStore(cache.cache)
        store.acquire("turns-in-progress:u", limit=1, ttl=10)
        store.backend.delete(f"{KEY_PREFIX}turns-in-progress:u")
        store.release("turns-in-progress:u")
        assert not store.backend.has(f"{KEY_PREFIX}turns-in-progress:u")
        assert store.acquire("turns-in-progress:u", limit=1, ttl=10)
        assert not store.acquire("turns-in-progress:u", limit=1, ttl=10)

    def test_acquire_never_admits_over_the_limit_under_concurrent_threads(self):
        store = QuotaStore(cache.cache)
        results = []
        in_threads(lambda: results.append(store.acquire("turns-in-progress:u", limit=5, ttl=10)))
        assert 1 <= results.count(True) <= 5
        assert in_progress() == results.count(True)


class UnavailableCacheTest(PytestOnlyTestCase):
    def test_from_cache_is_none_with_a_null_cache(self):
        assert QuotaStore.from_cache() is None
