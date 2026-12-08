import logging
import threading

import pytest
import redis
from flask_caching.backends import RedisCache
from redis.backoff import NoBackoff
from redis.retry import Retry

from udata.app import cache
from udata.core.assistant import quotas
from udata.core.assistant.quotas import (
    CONCURRENT_TURNS_RETRY_AFTER,
    DAY,
    KEY_PREFIX,
    MINUTE,
    GlobalBudget,
    QuotaExceeded,
    QuotaStore,
    admit_turn,
    seconds_left,
)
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


@pytest.fixture
def unreachable_cache(app):
    """A Redis cache on a port nobody listens on, without the client's retries to keep it quick."""
    cache.init_app(
        app,
        config={
            "CACHE_TYPE": "RedisCache",
            "CACHE_REDIS_PORT": 1,
            "CACHE_OPTIONS": {"retry": Retry(NoBackoff(), 0)},
        },
    )


def quota_errors(caplog):
    return [r for r in caplog.records if r.name == quotas.__name__ and r.levelno == logging.ERROR]


@pytest.mark.usefixtures("quota_cache")
class QuotaPolicyTest(PytestOnlyTestCase):
    def test_admit_turn_counts_nothing_when_no_limit_is_set(self, mocker):
        add = mocker.spy(cache.cache, "add")
        admit_turn("u", slot_ttl=180, budget=None)
        add.assert_not_called()

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=2)
    def test_a_third_concurrent_turn_is_refused(self):
        admit_turn("u", slot_ttl=180, budget=None)
        admit_turn("u", slot_ttl=180, budget=None)
        with pytest.raises(QuotaExceeded) as refusal:
            admit_turn("u", slot_ttl=180, budget=None)
        assert refusal.value.code == "concurrent_turns"
        assert refusal.value.retry_after == CONCURRENT_TURNS_RETRY_AFTER
        assert refusal.value.limit == 2

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_a_released_turn_lets_the_next_one_in(self):
        admit_turn("u", slot_ttl=180, budget=None).release()
        admit_turn("u", slot_ttl=180, budget=None)

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_releasing_a_turn_twice_frees_one_place(self):
        slot = admit_turn("u", slot_ttl=180, budget=None)
        slot.release()
        admit_turn("u", slot_ttl=180, budget=None)
        slot.release()
        assert in_progress() == 1

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=2)
    def test_the_daily_limit_refuses_the_turn_after_the_last_one(self):
        admit_turn("u", slot_ttl=180, budget=None, now=T)
        admit_turn("u", slot_ttl=180, budget=None, now=T)
        with pytest.raises(QuotaExceeded) as refusal:
            admit_turn("u", slot_ttl=180, budget=None, now=T)
        assert refusal.value.code == "user_daily_limit"
        assert refusal.value.retry_after == seconds_left(T, DAY)

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_a_refused_daily_turn_does_not_count(self, app):
        admit_turn("u", slot_ttl=180, budget=None, now=T)
        for _ in range(3):
            with pytest.raises(QuotaExceeded):
                admit_turn("u", slot_ttl=180, budget=None, now=T)
        assert QuotaStore(cache.cache).read([("turns:u", DAY)], T) == [1]
        app.config["AI_MAX_TURNS_PER_USER_PER_DAY"] = 2
        admit_turn("u", slot_ttl=180, budget=None, now=T)

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_the_daily_limit_is_per_user(self):
        admit_turn("u", slot_ttl=180, budget=None, now=T)
        with pytest.raises(QuotaExceeded):
            admit_turn("u", slot_ttl=180, budget=None, now=T)
        admit_turn("v", slot_ttl=180, budget=None, now=T)

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1, AI_MAX_TURNS_PER_USER_PER_DAY=2)
    def test_a_refused_concurrent_turn_does_not_spend_the_daily_allowance(self):
        slot = admit_turn("u", slot_ttl=180, budget=None, now=T)
        with pytest.raises(QuotaExceeded, match="concurrent_turns"):
            admit_turn("u", slot_ttl=180, budget=None, now=T)
        slot.release()
        admit_turn("u", slot_ttl=180, budget=None, now=T).release()

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=2, AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_a_daily_refusal_releases_the_turn_in_progress(self):
        admit_turn("u", slot_ttl=180, budget=None, now=T).release()
        with pytest.raises(QuotaExceeded, match="user_daily_limit"):
            admit_turn("u", slot_ttl=180, budget=None, now=T)
        assert in_progress() == 0

    @pytest.mark.parametrize(
        "setting,window",
        [
            ("AI_GLOBAL_REQUESTS_PER_MINUTE", MINUTE),
            ("AI_GLOBAL_REQUESTS_PER_DAY", DAY),
            ("AI_GLOBAL_TOKENS_PER_MINUTE", MINUTE),
            ("AI_GLOBAL_TOKENS_PER_DAY", DAY),
        ],
    )
    def test_the_global_budget_refuses_once_a_counter_reaches_its_maximum(
        self, app, setting, window
    ):
        app.config[setting] = 3
        budget = GlobalBudget.from_config()
        if "REQUESTS" in setting:
            for _ in range(3):
                budget.add_request(now=T)
        else:
            budget.add_tokens(3, now=T)
        with pytest.raises(QuotaExceeded) as refusal:
            admit_turn("u", slot_ttl=180, budget=GlobalBudget.from_config(), now=T)
        assert refusal.value.code == "global_budget"
        assert refusal.value.retry_after == seconds_left(T, window)

    @pytest.mark.options(
        AI_GLOBAL_REQUESTS_PER_MINUTE=10, AI_GLOBAL_REQUESTS_PER_DAY=10, AI_GLOBAL_TOKENS_PER_DAY=10
    )
    def test_the_budget_counts_each_unit_in_all_its_windows(self):
        budget = GlobalBudget.from_config()
        budget.add_request(now=T)
        budget.add_tokens(4, now=T)
        counters = [
            ("global:requests:60", MINUTE),
            ("global:requests:86400", DAY),
            ("global:tokens:86400", DAY),
        ]
        assert QuotaStore(cache.cache).read(counters, T) == [1, 1, 4]

    @pytest.mark.options(
        AI_MAX_CONCURRENT_TURNS_PER_USER=2,
        AI_MAX_TURNS_PER_USER_PER_DAY=5,
        AI_GLOBAL_REQUESTS_PER_MINUTE=1,
    )
    def test_a_global_refusal_spends_neither_turn_in_progress_nor_daily_turn(self):
        budget = GlobalBudget.from_config()
        budget.add_request(now=T)
        with pytest.raises(QuotaExceeded, match="global_budget"):
            admit_turn("u", slot_ttl=180, budget=budget, now=T)
        assert in_progress() == 0
        assert QuotaStore(cache.cache).read([("turns:u", DAY)], T) == [0]

    @pytest.mark.options(AI_GLOBAL_REQUESTS_PER_MINUTE=1, AI_GLOBAL_REQUESTS_PER_DAY=1)
    def test_the_global_retry_after_is_the_longest_window_reached(self):
        budget = GlobalBudget.from_config()
        budget.add_request(now=T)
        with pytest.raises(QuotaExceeded) as refusal:
            admit_turn("u", slot_ttl=180, budget=budget, now=T)
        assert refusal.value.retry_after == seconds_left(T, DAY)

    def test_the_budget_is_not_built_without_a_global_limit(self):
        assert GlobalBudget.from_config() is None

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1, AI_GLOBAL_TOKENS_PER_MINUTE=10)
    def test_a_cache_failure_while_counting_or_releasing_is_logged_not_raised(self, mocker, caplog):
        budget = GlobalBudget.from_config()
        slot = admit_turn("u", slot_ttl=180, budget=budget)
        mocker.patch.object(cache.cache, "inc", side_effect=redis.ConnectionError)
        mocker.patch.object(cache.cache, "dec", side_effect=redis.ConnectionError)
        with caplog.at_level(logging.ERROR, logger="udata.core.assistant.quotas"):
            budget.add_tokens(5)
            slot.release()
        assert len(quota_errors(caplog)) == 2

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=2, AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_a_cache_failure_after_the_turn_was_counted_in_progress_releases_it(self, mocker):
        mocker.patch.object(QuotaStore, "add_within", side_effect=redis.ConnectionError)
        admit_turn("u", slot_ttl=180, budget=None, now=T)
        assert in_progress() == 0


class UnavailableCacheTest(PytestOnlyTestCase):
    def test_from_cache_is_none_with_a_null_cache(self):
        assert QuotaStore.from_cache() is None

    @pytest.mark.options(
        AI_MAX_CONCURRENT_TURNS_PER_USER=1,
        AI_MAX_TURNS_PER_USER_PER_DAY=1,
        AI_GLOBAL_REQUESTS_PER_MINUTE=1,
    )
    def test_an_unreachable_cache_lets_every_turn_through_with_a_log_each(
        self, unreachable_cache, caplog
    ):
        with caplog.at_level(logging.ERROR, logger="udata.core.assistant.quotas"):
            for _ in range(3):
                admit_turn("u", slot_ttl=180, budget=GlobalBudget.from_config()).release()
        errors = quota_errors(caplog)
        assert len(errors) == 3
        assert all(isinstance(error.exc_info[1], redis.ConnectionError) for error in errors)

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=1, AI_GLOBAL_REQUESTS_PER_MINUTE=1)
    def test_quotas_are_inactive_and_silent_with_a_null_cache(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="udata.core.assistant.quotas"):
            for _ in range(3):
                admit_turn("u", slot_ttl=180, budget=GlobalBudget.from_config())
        assert not [r for r in caplog.records if r.name == quotas.__name__]
