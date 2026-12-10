"""내부 캐시의 만료·상한·복사·동시 요청과 설정을 검증합니다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from app.config import get_feed_cache_settings
from app.feed_cache import FeedPageCache


@pytest.fixture
def clock():
    return [0.0]


def make_cache(clock, max_pages=2):
    return FeedPageCache(ttl_seconds=30, max_pages=max_pages, timer=lambda: clock[0])


def test_expiry_reads_fresh_data_at_ttl_boundary(clock):
    cache = make_cache(clock)
    key = ("latest", None, "경제", None, 20)
    loader = Mock(side_effect=[([{"article_id": "old"}], False), ([{"article_id": "new"}], True)])
    assert cache.get_or_load(key, loader) == (([{"article_id": "old"}], False), False)
    clock[0] = 29.9
    assert cache.get_or_load(key, loader) == (([{"article_id": "old"}], False), True)
    clock[0] = 30
    assert cache.get_or_load(key, loader) == (([{"article_id": "new"}], True), False)
    assert loader.call_count == 2


def test_returned_rows_and_nested_values_do_not_mutate_cache(clock):
    cache = make_cache(clock)
    original = ([{"article_id": "a", "tags": ["경제"]}], False)
    loader = Mock(return_value=original)
    page, _ = cache.get_or_load(("latest", None, None, None, 20), loader)
    page[0][0]["is_liked"] = True
    page[0][0]["impression_id"] = "request-only"
    page[0][0]["tags"].append("변경")
    original[0][0]["tags"].append("원본 변경")
    cached_page, hit = cache.get_or_load(("latest", None, None, None, 20), loader)
    assert hit
    assert cached_page == ([{"article_id": "a", "tags": ["경제"]}], False)


def test_empty_page_is_cached_and_exception_is_not(clock):
    cache = make_cache(clock)
    loader = Mock(side_effect=[RuntimeError("load failed"), ([], False)])
    key = ("latest", None, None, None, 20)
    with pytest.raises(RuntimeError, match="load failed"):
        cache.get_or_load(key, loader)
    assert cache.get_or_load(key, loader) == (([], False), False)
    assert cache.get_or_load(key, loader) == (([], False), True)
    assert loader.call_count == 2


def test_limit_evicts_least_recently_used_page(clock):
    cache = make_cache(clock)
    loader = Mock(return_value=([], False))
    a, b, c = ("latest", None, "a", None, 20), ("latest", None, "b", None, 20), ("latest", None, "c", None, 20)
    cache.get_or_load(a, loader)
    cache.get_or_load(b, loader)
    assert cache.get_or_load(a, loader)[1]
    cache.get_or_load(c, loader)
    assert cache.get_or_load(a, loader)[1]
    assert not cache.get_or_load(b, loader)[1]
    assert loader.call_count == 4


def test_invalidate_and_clear_force_reload(clock):
    cache = make_cache(clock)
    loader = Mock(return_value=([], False))
    a, b = ("latest", None, "a", None, 20), ("latest", None, "b", None, 20)
    cache.get_or_load(a, loader)
    cache.get_or_load(b, loader)
    cache.invalidate(a)
    assert not cache.get_or_load(a, loader)[1]
    assert cache.get_or_load(b, loader)[1]
    cache.clear()
    assert not cache.get_or_load(b, loader)[1]


def test_same_key_concurrent_requests_share_one_load(clock):
    cache = make_cache(clock)
    ready = Barrier(8)
    entered, release = Event(), Event()

    def load():
        entered.set()
        assert release.wait(timeout=5)
        return [{"article_id": "a", "tags": []}], False

    loader = Mock(side_effect=load)

    def request():
        ready.wait(timeout=5)
        return cache.get_or_load(("latest", None, None, None, 20), loader)

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(request) for _ in range(8)]
        assert entered.wait(timeout=5)
        release.set()
        results = [future.result(timeout=5) for future in futures]
    assert loader.call_count == 1
    assert sum(hit for _, hit in results) == 7
    assert len({id(page[0][0]) for page, _ in results}) == 8


def test_other_key_loads_while_one_loader_is_waiting(clock):
    cache = make_cache(clock)
    entered, release = Event(), Event()

    def slow():
        entered.set()
        assert release.wait(timeout=5)
        return [], False

    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(cache.get_or_load, ("latest", None, "a", None, 20), slow)
        try:
            assert entered.wait(timeout=5)
            independent = executor.submit(cache.get_or_load, ("latest", None, "b", None, 20), lambda: ([], False))
            assert independent.result(timeout=2) == (([], False), False)
        finally:
            release.set()
        pending.result(timeout=5)


def test_default_settings_enable_bounded_thirty_second_cache(monkeypatch):
    for key in ("FEED_CACHE_ENABLED", "FEED_CACHE_TTL_SECONDS", "FEED_CACHE_MAX_PAGES"):
        monkeypatch.delenv(key, raising=False)
    assert get_feed_cache_settings() == (True, 30.0, 128)
    monkeypatch.setenv("FEED_CACHE_ENABLED", "false")
    assert get_feed_cache_settings() == (False, 30.0, 128)


@pytest.mark.parametrize("key,value", [
    ("FEED_CACHE_ENABLED", "yes"), ("FEED_CACHE_ENABLED", ""),
    ("FEED_CACHE_TTL_SECONDS", "0"), ("FEED_CACHE_TTL_SECONDS", "-1"),
    ("FEED_CACHE_TTL_SECONDS", "nan"), ("FEED_CACHE_TTL_SECONDS", "inf"),
    ("FEED_CACHE_TTL_SECONDS", "bad"), ("FEED_CACHE_MAX_PAGES", "0"),
    ("FEED_CACHE_MAX_PAGES", "-1"), ("FEED_CACHE_MAX_PAGES", "1.5"),
])
def test_invalid_settings_are_rejected(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        get_feed_cache_settings()
