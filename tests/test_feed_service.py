"""HTTP 서버 없이 피드의 업무 규칙과 오류 경계를 검증합니다."""

from contextlib import nullcontext
from unittest.mock import Mock
from uuid import UUID

import psycopg
import pytest

from app.clients.recommendation import RecommendItem, RecommendPage
from app.errors import InvalidFeedRequest, ServiceUnavailable
from app.schemas.news import FeedRequest
from app.services import feed


@pytest.fixture
def unobserved_feed(monkeypatch):
    # 이 테스트는 HTTP 로그가 아닌 업무 결과를 검사합니다.
    monkeypatch.setattr(feed, "log_external_call", lambda *_args: nullcontext({}))


def test_invalid_latest_cursor_is_rejected_before_db_access(monkeypatch, unobserved_feed):
    connect = Mock()
    monkeypatch.setattr(feed, "connect", connect)

    with pytest.raises(InvalidFeedRequest, match="최신순에 맞는 커서"):
        feed.get_feed(FeedRequest(cursor="recommendation-cursor"), "reader", "request")

    connect.assert_not_called()


def test_recommended_feed_keeps_order_and_persists_metadata_without_http(
    fake_db, monkeypatch, unobserved_feed,
):
    page = RecommendPage(
        model_version="model@7", next_cursor="next-page",
        items=[
            RecommendItem(article_id="b", score=0.9, position=1),
            RecommendItem(article_id="a", score=0.7, position=2),
        ],
    )
    recommend = Mock(return_value=page)
    monkeypatch.setattr(feed.recommendation_client, "request_recommendations", recommend)
    connection = fake_db.set(results=[[
        {"article_id": "a", "is_liked": False},
        {"article_id": "b", "is_liked": True},
    ]])

    result = feed.get_feed(
        FeedRequest(sort_by="recommended", category="경제"), "reader", "request",
    )

    assert [item["article_id"] for item in result["items"]] == ["b", "a"]
    assert [item["position"] for item in result["items"]] == [1, 2]
    assert result["next_cursor"] == "next-page"
    UUID(result["request_id"])
    assert len({item["impression_id"] for item in result["items"]}) == 2
    assert recommend.call_args.kwargs["feed_request_id"] == result["request_id"]
    saved = [params for sql, params in connection.executed if "INSERT INTO public.news_impressions" in sql]
    assert [row[3] for row in saved] == ["b", "a"]
    assert [row[6:8] for row in saved] == [(0.9, "model@7"), (0.7, "model@7")]
    assert all(row[1] == result["request_id"] and row[2] == "reader" for row in saved)


def test_impression_failure_is_a_business_error(fake_db, monkeypatch, unobserved_feed):
    fake_db.set(results=[[]])
    save = Mock(side_effect=psycopg.OperationalError("private DB error"))
    monkeypatch.setattr(feed, "save_news_impressions", save)

    with pytest.raises(ServiceUnavailable, match="뉴스 전송내역 저장에 실패하였습니다") as failure:
        feed.get_feed(FeedRequest(), "reader", "request")

    assert "private DB error" not in str(failure.value)
    save.assert_called_once()
