"""피드 조회·페이지 구성·추천 기사 결합과 반환 기록의 업무 순서."""

from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
import logging
from time import perf_counter
from uuid import uuid7

import psycopg

from ..clients import recommendation as recommendation_client
from ..clients.recommendation import CallObserver
from ..db import connect
from ..errors import InvalidFeedRequest, ResourceExpired, ServiceUnavailable
from ..feed_cache import FeedPageCache, PAGE_SIZE
from ..observability import (
    bind_feed_request_id, log_external_call, mark_preparation, observed_connection, send_log,
)
from ..repository import (
    fetch_news, fetch_ranked_news, fetch_news_by_ids, save_news_impressions,
    fetch_public_news, fetch_article_like_states,
    fetch_latest_ranking_snapshot, fetch_public_ranked_news,
)
from ..schemas.news import FeedCursor, FeedRequest, RankedFeedCursor

logger = logging.getLogger(__name__)


def get_feed(
    body: FeedRequest, reader_id: str, request_id: str, *, cache: FeedPageCache | None = None,
) -> dict:
    """정렬 방식에 맞는 피드를 구성하고 반환 기록 저장 후 결과를 반환합니다."""
    mark_preparation("service_entered")
    if body.sort_by == "recommended":
        return build_recommended_feed_response(
            reader_id, category=body.category, subcategory=body.subcategory, cursor=body.cursor,
            observe_call=lambda destination, operation: log_external_call(
                request_id, destination, operation,
            ),
        )
    return build_feed_response(body, reader_id, request_id, cache=cache)


def build_feed_response(
    body: FeedRequest, reader_id: str, request_id: str, *, cache: FeedPageCache | None = None,
) -> dict:
    cursor = body.cursor

    if body.sort_by == "latest":
        if cursor is not None and not isinstance(cursor, FeedCursor):
            raise InvalidFeedRequest("최신순에 맞는 커서가 필요합니다.")
    elif body.sort_by in ("popular", "likes", "trending"):
        if cursor is not None:
            if not isinstance(cursor, RankedFeedCursor):
                raise InvalidFeedRequest("순위 조회에 맞는 커서가 필요합니다.")
            if (
                cursor.sort_by != body.sort_by
                or cursor.category != body.category
                or cursor.subcategory != body.subcategory
            ):
                raise InvalidFeedRequest("조회 조건을 변경했다면 cursor 없이 다시 조회해 주세요.")
    else:
        raise ServiceUnavailable("추천순을 사용할 수 없습니다.")

    returned_count = cursor.returned_count if cursor is not None else 0
    observe = lambda destination, operation: log_external_call(request_id, destination, operation)
    phase = "read"

    try:
        with ExitStack() as connections:
            connection = None

            def get_connection():
                nonlocal connection
                if connection is None:
                    connection = connections.enter_context(observed_connection(connect, observe))
                return connection

            if cache is not None and cursor is None:
                # 공통 캐시 로딩을 기다리는 동안 개인별 처리용 연결은 확보하지 않습니다.
                items, has_more = load_first_page(
                    body, reader_id, request_id, cache, get_connection=get_connection,
                )
            else:
                conn = get_connection()
                if body.sort_by == "latest":
                    after = (
                        (cursor.published_at, cursor.article_id)
                        if cursor is not None
                        else None
                    )
                    with log_external_call(request_id, "db", "fetch_news"):
                        items, has_more = fetch_news(
                            conn,
                            reader_id,
                            category=body.category,
                            subcategory=body.subcategory,
                            after=after,
                        )
                else:
                    with log_external_call(request_id, "db", "fetch_ranked_news"):
                        items, has_more = fetch_ranked_news(
                            conn,
                            reader_id,
                            ranking_type=body.sort_by,
                            category=body.category,
                            subcategory=body.subcategory,
                            snapshot_at=cursor.snapshot_at if cursor is not None else None,
                            after_rank=cursor.rank_position if cursor is not None else 0,
                        )

            phase = "build"
            for position, item in enumerate(items, start=returned_count + 1):
                item["impression_id"] = str(uuid7())
                item["position"] = position

            next_cursor = None
            if has_more:
                last_item = items[-1]
                next_count = returned_count + len(items)

                if body.sort_by == "latest":
                    next_cursor = FeedCursor(
                        published_at=last_item["published_at"],
                        article_id=last_item["article_id"],
                        returned_count=next_count,
                    )
                else:
                    next_cursor = RankedFeedCursor(
                        sort_by=body.sort_by,
                        snapshot_at=last_item["snapshot_at"],
                        rank_position=last_item["rank_position"],
                        returned_count=next_count,
                        category=body.category,
                        subcategory=body.subcategory,
                    )

            response = {
                "request_id": str(uuid7()),
                "served_at": datetime.now(timezone.utc).isoformat(),
                "items": items,
                "next_cursor": next_cursor,
            }
            bind_feed_request_id(response["request_id"])

            phase = "write"
            conn = get_connection()
            with observe("db", "save_news_impressions"):
                save_news_impressions(conn, reader_id, response)
        # 커밋과 연결 반환이 완료된 뒤 응답합니다.
        return response
    except LookupError as exc:
        if phase != "read":
            raise
        if cursor is not None:
            raise ResourceExpired("순위 조회가 만료되었습니다. cursor 없이 새 목록을 조회해 주세요.") from exc
        raise ServiceUnavailable("사용할 수 있는 집계 순위가 아직 없습니다.") from exc
    except psycopg.Error as exc:
        if phase == "write":
            raise ServiceUnavailable("뉴스 전송내역 저장에 실패하였습니다.") from exc
        raise ServiceUnavailable("뉴스조회에 실패하였습니다.") from exc


def load_first_page(
    body: FeedRequest, reader_id: str, request_id: str, cache: FeedPageCache,
    *, get_connection=None,
) -> tuple[list[dict], bool]:
    snapshot_at = None
    if body.sort_by != "latest":
        # 최신 버전은 매번 확인하고, 공통 목록은 선택한 버전별로 재사용합니다.
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "fetch_latest_ranking_snapshot"):
                snapshot_at = fetch_latest_ranking_snapshot(conn)

    key = (body.sort_by, snapshot_at, body.category, body.subcategory, PAGE_SIZE)

    def load_public_page() -> tuple[list[dict], bool]:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            if body.sort_by == "latest":
                with log_external_call(request_id, "db", "fetch_public_news"):
                    return fetch_public_news(conn, category=body.category, subcategory=body.subcategory)
            with log_external_call(request_id, "db", "fetch_public_ranked_news"):
                return fetch_public_ranked_news(
                    conn, body.sort_by, category=body.category,
                    subcategory=body.subcategory, snapshot_at=snapshot_at,
                )

    started = perf_counter()
    (items, has_more), hit = cache.get_or_load(key, load_public_page)
    send_log(
        "cache.lookup.completed", request_id, cache="feed_first_page", sort_by=body.sort_by,
        hit=hit, duration_ms=(perf_counter() - started) * 1000,
    )

    if not items:
        return items, has_more

    # 공통 캐시 대기가 끝난 뒤에만 개인별 조회/저장용 연결을 확보합니다.
    connection_scope = (
        nullcontext(get_connection()) if get_connection is not None
        else observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        ))
    )
    with connection_scope as conn:
        with log_external_call(request_id, "db", "fetch_article_like_states"):
            states = fetch_article_like_states(conn, reader_id, [item["article_id"] for item in items])

        if any(item["article_id"] not in states for item in items):
            cache.invalidate(key)
            send_log(
                "cache.invalidated", request_id, cache="feed_first_page",
                sort_by=body.sort_by, reason="article_missing",
            )
            # 누락 시 재조회에도 같은 연결을 사용하고 호출자가 저장까지 이어갑니다.
            if body.sort_by == "latest":
                with log_external_call(request_id, "db", "fetch_news"):
                    return fetch_news(conn, reader_id, category=body.category, subcategory=body.subcategory)
            with log_external_call(request_id, "db", "fetch_ranked_news"):
                return fetch_ranked_news(
                    conn, reader_id, ranking_type=body.sort_by, category=body.category,
                    subcategory=body.subcategory, snapshot_at=snapshot_at,
                )

    for item in items:
        item["is_liked"] = states[item["article_id"]]
    return items, has_more


def build_recommended_feed_response(
    reader_id: str,
    *,
    category: str | None = None,
    subcategory: str | None = None,
    cursor: str | None = None,
    observe_call: CallObserver | None = None,
) -> dict:
    """추천 순서·커서를 유지하고 반환 기록 저장이 성공한 뒤 피드를 반환합니다."""
    observe = observe_call or (lambda _destination, _operation: nullcontext({}))
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise InvalidFeedRequest("추천순에는 추천 서버가 반환한 문자열 커서가 필요합니다.")
    if category == "" or subcategory == "":
        raise InvalidFeedRequest("전체 분류는 빈 문자열 대신 생략하거나 null로 보내 주세요.")

    feed_request_id = str(uuid7())
    bind_feed_request_id(feed_request_id)
    page = recommendation_client.request_recommendations(
        reader_id, feed_request_id=feed_request_id, category=category, subcategory=subcategory, cursor=cursor,
        observe_call=observe_call,
    )
    response = {
        "request_id": feed_request_id,
        "served_at": datetime.now(timezone.utc).isoformat(),
        "items": [],
        "next_cursor": page.next_cursor,
    }
    if not page.items:
        return response

    # HTTP 요청을 마친 뒤 DB 연결을 확보해 기사 조회·반환 기록 저장을 처리합니다.
    try:
        with observed_connection(connect, observe) as conn:
            with observe("db", "fetch_news_by_ids"):
                articles = fetch_news_by_ids(conn, reader_id, [item.article_id for item in page.items])
            by_id = {article["article_id"]: article for article in articles}
            if any(item.article_id not in by_id for item in page.items):
                logger.warning("추천 기사 DB 조회 불일치 feed_request_id=%s", feed_request_id)
                raise ServiceUnavailable("추천 기사 정보를 모두 조회할 수 없습니다.")
            response["items"] = [
                {
                    **by_id[item.article_id],
                    "impression_id": str(uuid7()),
                    "position": item.position,
                    "score": item.score,
                    "model_version": page.model_version,
                }
                for item in page.items
            ]
            with observe("db", "save_news_impressions"):
                save_news_impressions(conn, reader_id, response)
    except psycopg.Error as exc:
        logger.warning("추천 기사 조회·반환 기록 저장 실패 feed_request_id=%s", feed_request_id)
        raise ServiceUnavailable("추천 기사 조회 또는 전송내역 저장에 실패하였습니다.") from exc
    return response
