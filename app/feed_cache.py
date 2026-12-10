"""최신·인기·좋아요·급상승 첫 페이지의 공통 데이터 내부 캐시."""

from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from threading import Condition
from time import monotonic

from cachetools import TTLCache, cached

PAGE_SIZE = 20
type FeedPage = tuple[list[dict], bool]
type FeedCacheKey = tuple[str, datetime | None, str | None, str | None, int]


class FeedPageCache:
    def __init__(
        self, *, ttl_seconds: float, max_pages: int,
        timer: Callable[[], float] = monotonic,
    ):
        self._condition = Condition()
        self._cache = TTLCache(maxsize=max_pages, ttl=ttl_seconds, timer=timer)

        # 키별 중복 조회를 막고, 실제 DB 조회는 캐시 잠금 밖에서 실행합니다.
        @cached(self._cache, key=lambda key, loader: key, condition=self._condition)
        def load_page(key: FeedCacheKey, loader: Callable[[], FeedPage]) -> FeedPage:
            return deepcopy(loader())

        self._load_page = load_page

    def get_or_load(
        self, key: FeedCacheKey, loader: Callable[[], FeedPage],
    ) -> tuple[FeedPage, bool]:
        """독립된 복사본과 적중 여부를 반환합니다. 동시 조회 결과 재사용도 적중입니다."""
        loaded = False

        def load() -> FeedPage:
            nonlocal loaded
            loaded = True
            return loader()

        page = self._load_page(key, load)
        return deepcopy(page), not loaded

    def invalidate(self, key: FeedCacheKey) -> None:
        with self._condition:
            self._cache.pop(key, None)

    def clear(self) -> None:
        self._load_page.cache_clear()
