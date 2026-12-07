"""추천 HTTP 호출·피드 페이지 연결·실제 PostgreSQL 반환 기록을 검증합니다."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from unittest.mock import Mock
from uuid import UUID

import psycopg
import pytest
import requests

from app import recommendation
from app.repository import set_like
from tests.helpers import insert_articles


def http_response(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


def ranking_page(ids, *, start=1, next_cursor=None):
    return {
        "model_version": "test-model@7",
        "items": [
            {"article_id": article_id, "score": 0.8, "position": position}
            for position, article_id in enumerate(ids, start=start)
        ],
        "next_cursor": next_cursor,
    }


def article_row(article_id):
    return {
        "article_id": article_id, "title": f"제목 {article_id}", "subtitle": None,
        "summary": None, "tags": [], "category": "경제", "subcategory": "증권",
        "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "author": None, "publisher": None, "language": "ko-KR", "is_synthetic": True,
        "url": None, "image_url": None, "image_caption": None, "is_liked": False,
    }


@pytest.fixture
def recommend_http(monkeypatch):
    monkeypatch.setenv("RECOMMEND_API_BASE_URL", "http://recommend.test:8080/")
    monkeypatch.setenv("RECOMMEND_API_TIMEOUT_SECONDS", "2.5")
    post = Mock(return_value=http_response(ranking_page([])))
    monkeypatch.setattr(recommendation.requests, "post", post)
    return post


@pytest.mark.parametrize("base_url", [None, "", "   "])
def test_unset_or_empty_url_uses_default_server(reader_client, recommend_http, monkeypatch, base_url):
    if base_url is None:
        monkeypatch.delenv("RECOMMEND_API_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("RECOMMEND_API_BASE_URL", base_url)
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 200
    assert recommend_http.call_args.args == ("http://10.10.0.220:8080/v1/recommend",)


def test_recommended_pages_keep_order_cursor_positions_and_metadata(reader_client, fake_db, recommend_http):
    first_ids = [f"article-{i}" for i in range(1, 21)]
    second_ids = [f"article-{i}" for i in range(21, 26)]
    cursor = "opaque-cursor-from-recommendation-server"
    first_page = ranking_page(first_ids, next_cursor=cursor)
    second_page = ranking_page(second_ids, start=21)
    # 기사마다 점수를 달리해 응답에서 누락되거나 다른 기사에 붙는 경우를 확인합니다.
    for page in (first_page, second_page):
        for item in page["items"]:
            item["score"] = round(1 - item["position"] / 100, 2)
    recommend_http.side_effect = [
        http_response(first_page),
        http_response(second_page),
    ]
    filters = {"sort_by": "recommended", "category": "경제", "subcategory": "증권"}
    first_conn = fake_db.set(results=[[article_row(i) for i in reversed(first_ids)]])
    first = reader_client.post("/v1/news/feed", json=filters)
    assert first.status_code == 200
    first_body = first.json()
    assert [i["article_id"] for i in first_body["items"]] == first_ids
    assert [i["position"] for i in first_body["items"]] == list(range(1, 21))
    assert first_body["next_cursor"] == cursor
    UUID(first_body["request_id"])
    first_logs = [params for sql, params in first_conn.executed if "INSERT INTO public.news_impressions" in sql]
    assert len(first_logs) == 20
    first_expected = {item["article_id"]: item for item in first_page["items"]}
    for item, row in zip(first_body["items"], first_logs, strict=True):
        expected = first_expected[item["article_id"]]
        assert item["score"] == expected["score"]
        assert item["model_version"] == first_page["model_version"]
        assert row[0] == item["impression_id"]
        assert row[1] == first_body["request_id"]
        assert row[3:5] == (item["article_id"], item["position"])
        assert row[6:] == (expected["score"], first_page["model_version"], None)

    second_conn = fake_db.set(results=[[article_row(i) for i in reversed(second_ids)]])
    second = reader_client.post("/v1/news/feed", json={**filters, "cursor": first_body["next_cursor"]})
    assert second.status_code == 200
    second_body = second.json()
    assert [i["article_id"] for i in second_body["items"]] == second_ids
    assert [i["position"] for i in second_body["items"]] == list(range(21, 26))
    assert second_body["next_cursor"] is None
    assert second_body["request_id"] != first_body["request_id"]
    assert len({i["impression_id"] for i in first_body["items"] + second_body["items"]}) == 25
    second_logs = [params for sql, params in second_conn.executed if "INSERT INTO public.news_impressions" in sql]
    assert len(second_logs) == 5
    second_expected = {item["article_id"]: item for item in second_page["items"]}
    for item, row in zip(second_body["items"], second_logs, strict=True):
        expected = second_expected[item["article_id"]]
        assert item["score"] == expected["score"]
        assert item["model_version"] == second_page["model_version"]
        assert row[0] == item["impression_id"]
        assert row[1] == second_body["request_id"]
        assert row[3:5] == (item["article_id"], item["position"])
        assert row[6:] == (expected["score"], second_page["model_version"], None)
    for index, body in enumerate((first_body, second_body)):
        call = recommend_http.call_args_list[index]
        assert call.args == ("http://recommend.test:8080/v1/recommend",)
        assert call.kwargs["timeout"] == 2.5
        assert call.kwargs["allow_redirects"] is False
        payload = call.kwargs["json"]
        assert payload["size"] == 20
        assert payload["request_id"] == body["request_id"]
        assert payload["category"] == "경제"
        assert payload["subcategory"] == "증권"
    assert "cursor" not in recommend_http.call_args_list[0].kwargs["json"]
    assert recommend_http.call_args_list[1].kwargs["json"]["cursor"] == cursor
    reader_id = reader_client.post("/user/anonymous").json()["reader_id"]
    assert all(call.kwargs["json"]["reader_id"] == reader_id for call in recommend_http.call_args_list)


@pytest.mark.parametrize("sort_by", ["latest", "popular", "likes", "trending"])
def test_non_recommended_pages_return_null_model_metadata(reader_client, fake_db, recommend_http, sort_by):
    article_ids = [f"article-{i}" for i in range(1, 26)]
    articles = [article_row(article_id) for article_id in article_ids]
    if sort_by != "latest":
        for rank, article in enumerate(articles, start=1):
            article.update({
                "snapshot_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                "rank_position": rank,
                "ranking_score": 500 - rank,  # 집계 점수를 모델의 예측 점수로 내보내지 않습니다.
            })

    body = {"sort_by": sort_by}
    returned_count = 0
    for rows, expected_ids in (
        (articles[:21], article_ids[:20]),
        (articles[20:], article_ids[20:]),
    ):
        connection = fake_db.set(results=[rows])
        response = reader_client.post("/v1/news/feed", json=body)

        assert response.status_code == 200
        result = response.json()
        assert [item["article_id"] for item in result["items"]] == expected_ids
        assert [item["position"] for item in result["items"]] == list(
            range(returned_count + 1, returned_count + len(expected_ids) + 1)
        )
        saved = [params for sql, params in connection.executed if "INSERT INTO public.news_impressions" in sql]
        assert len(saved) == len(expected_ids)
        for item, row in zip(result["items"], saved, strict=True):
            assert item["model_version"] is None
            assert item["score"] is None
            assert row[3] == item["article_id"]
            assert row[6:] == (None, None, None)
        returned_count += len(expected_ids)
        if returned_count < len(article_ids):
            assert result["next_cursor"] is not None
        else:
            assert result["next_cursor"] is None
        body["cursor"] = result["next_cursor"]

    recommend_http.assert_not_called()


def test_empty_recommendation_omits_filters_and_does_not_acquire_db(reader_client, fake_db, recommend_http):
    fake_db.fail_connect()
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["next_cursor"] is None
    payload = recommend_http.call_args.kwargs["json"]
    assert not {"category", "subcategory", "cursor", "candidates", "device"} & payload.keys()


@pytest.mark.parametrize("error", [requests.Timeout("timeout"), requests.ConnectionError("unreachable")])
def test_transport_failure_returns_503_before_db_access(reader_client, recommend_http, monkeypatch, error):
    recommend_http.side_effect = error
    connect = Mock()
    monkeypatch.setattr(recommendation, "connect", connect)
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503
    connect.assert_not_called()


@pytest.mark.parametrize("status,payload", [
    (503, {"detail": "not ready"}),
    (500, {"detail": "failed"}),
    (400, {"error": "invalid size", "field": "body.size"}),
    (400, {"error": "cursor error without incoming cursor", "field": "body.cursor"}),
    (302, {}),
])
def test_upstream_errors_do_not_fall_back_to_db_feed(reader_client, recommend_http, monkeypatch, status, payload):
    recommend_http.return_value = http_response(payload, status)
    connect = Mock()
    monkeypatch.setattr(recommendation, "connect", connect)
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503
    connect.assert_not_called()


@pytest.mark.parametrize("reason", ["expired", "filters differ", "invalid cursor"])
def test_cursor_errors_return_410_without_restarting_or_using_db(reader_client, recommend_http, monkeypatch, reason):
    recommend_http.return_value = http_response({"error": reason, "field": "body.cursor"}, 400)
    connect = Mock()
    monkeypatch.setattr(recommendation, "connect", connect)
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended", "cursor": "unchanged-cursor"})
    assert response.status_code == 410
    assert recommend_http.call_count == 1
    assert recommend_http.call_args.kwargs["json"]["cursor"] == "unchanged-cursor"
    connect.assert_not_called()


@pytest.mark.parametrize("payload", [
    ranking_page([f"article-{i}" for i in range(21)]),
    ranking_page(["duplicate", "duplicate"]),
    {**ranking_page(["a"]), "items": [{"article_id": "a", "score": 1.5, "position": 1}]},
    {**ranking_page(["a", "b"]), "items": [
        {"article_id": "a", "score": 0.8, "position": 1},
        {"article_id": "b", "score": 0.7, "position": 3},
    ]},
    ranking_page(["a"], start=2),
    ranking_page([], next_cursor="nonempty"),
    {"items": [], "next_cursor": None},
    {"model_version": "test-model@7", "items": []},
])
def test_invalid_upstream_page_is_rejected_before_cursor_can_skip_articles(reader_client, recommend_http, monkeypatch, payload):
    recommend_http.return_value = http_response(payload)
    connect = Mock()
    monkeypatch.setattr(recommendation, "connect", connect)
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503
    connect.assert_not_called()


def test_non_json_response_returns_503(reader_client, recommend_http):
    response = http_response({})
    response._content = b"not json"
    recommend_http.return_value = response
    assert reader_client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 503


def test_nonadvancing_cursor_returns_503(reader_client, recommend_http):
    recommend_http.return_value = http_response(ranking_page(["a"], start=21, next_cursor="same"))
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended", "cursor": "same"})
    assert response.status_code == 503


@pytest.mark.parametrize("body", [
    {"sort_by": "recommended", "cursor": ""},
    {"sort_by": "recommended", "cursor": {
        "published_at": "2026-12-01T00:00:00Z", "article_id": "a", "returned_count": 1,
    }},
    {"sort_by": "recommended", "category": ""},
    {"sort_by": "recommended", "subcategory": ""},
    *[{"sort_by": sort_by, "cursor": "recommendation-cursor"}
      for sort_by in ("latest", "popular", "likes", "trending")],
])
def test_mixed_cursor_types_and_empty_filters_are_rejected(reader_client, recommend_http, body):
    response = reader_client.post("/v1/news/feed", json=body)
    assert response.status_code == 422
    recommend_http.assert_not_called()


@pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf", "invalid"])
def test_invalid_timeout_returns_503_without_http_request(reader_client, recommend_http, monkeypatch, timeout):
    monkeypatch.setenv("RECOMMEND_API_TIMEOUT_SECONDS", timeout)
    assert reader_client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 503
    recommend_http.assert_not_called()


def test_missing_article_fails_whole_page_before_impressions(reader_client, fake_db, recommend_http):
    recommend_http.return_value = http_response(ranking_page(["present", "missing"], next_cursor="next"))
    conn = fake_db.set(results=[[article_row("present")]])
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503
    assert len(conn.executed) == 1
    assert "SELECT" in conn.executed[0][0]


def test_db_failure_after_recommendation_returns_503(reader_client, fake_db, recommend_http):
    recommend_http.return_value = http_response(ranking_page(["a"]))
    fake_db.fail_connect()
    assert reader_client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 503


def test_commit_failure_does_not_return_success(reader_client, fake_db, recommend_http, monkeypatch):
    recommend_http.return_value = http_response(ranking_page(["a"]))
    conn = fake_db.set(results=[[article_row("a")]])

    @contextmanager
    def fail_commit():
        yield conn
        raise psycopg.OperationalError("test commit failure")

    monkeypatch.setattr(recommendation, "connect", fail_commit)
    assert reader_client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 503


def test_recommended_feed_reads_real_articles_likes_and_stores_metadata(
    postgres_client, postgres_connection, recommend_http,
):
    insert_articles(postgres_connection, [
        (article_id, f"제목 {article_id}", "경제", "증권", "2026-12-01T00:00:00Z")
        for article_id in ("a", "b", "c")
    ])
    reader_id = postgres_client.post("/user/anonymous").json()["reader_id"]
    set_like(postgres_connection, reader_id, "b", True)
    first_page = ranking_page(["b", "a"], next_cursor="next-page")
    first_page["items"][0]["score"] = 0.9
    recommend_http.side_effect = [http_response(first_page), http_response(ranking_page(["c"], start=3))]
    first = postgres_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert first.status_code == 200
    first_body = first.json()
    assert [i["article_id"] for i in first_body["items"]] == ["b", "a"]
    assert [i["is_liked"] for i in first_body["items"]] == [True, False]
    second = postgres_client.post("/v1/news/feed", json={"sort_by": "recommended", "cursor": first_body["next_cursor"]})
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["items"][0]["position"] == 3
    assert second_body["next_cursor"] is None
    rows = postgres_connection.execute(
        """SELECT impression_id, request_id, reader_id, article_id, position, served_at,
                  score, model_version, features_as_of
           FROM public.news_impressions ORDER BY position""",
    ).fetchall()
    assert len(rows) == 3
    for row, item in zip(rows, first_body["items"] + second_body["items"], strict=True):
        body = first_body if row["position"] <= 2 else second_body
        assert str(row["impression_id"]) == item["impression_id"]
        assert str(row["request_id"]) == body["request_id"]
        assert row["reader_id"] == reader_id
        assert row["article_id"] == item["article_id"]
        assert row["position"] == item["position"]
        assert row["served_at"] == datetime.fromisoformat(body["served_at"])
        assert item["score"] == row["score"] == (0.9 if row["article_id"] == "b" else 0.8)
        assert item["model_version"] == row["model_version"] == "test-model@7"
        assert row["features_as_of"] is None


def test_impression_failure_rolls_back_real_transaction(
    postgres_client, postgres_connection, recommend_http, monkeypatch,
):
    insert_articles(postgres_connection, [("a", "기사", "경제", None, "2026-12-01T00:00:00Z")])
    recommend_http.return_value = http_response(ranking_page(["a"]))

    @contextmanager
    def transaction():
        with postgres_connection.transaction():
            yield postgres_connection

    original = recommendation.save_news_impressions

    def fail_after_insert(*args):
        original(*args)
        raise psycopg.OperationalError("test write failure")

    monkeypatch.setattr(recommendation, "connect", transaction)
    monkeypatch.setattr(recommendation, "save_news_impressions", fail_after_insert)
    response = postgres_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503
    assert postgres_connection.execute("SELECT count(*) AS n FROM public.news_impressions").fetchone()["n"] == 0
