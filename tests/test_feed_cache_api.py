"""캐시 적중 시에도 독자별 상태·커서·반환 기록 계약을 검증합니다."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from unittest.mock import Mock

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import main, repository
from app.feed_cache import FeedPageCache
from app.schemas.news import ArticleDetail
from app.services import feed
from tests.helpers import insert_articles


def public_article(article_id="cache-a", category="경제"):
    article = {key: None for key in ArticleDetail.model_fields}
    article.pop("paragraphs")
    article.pop("is_liked")
    article.update(
        article_id=article_id, title="캐시 기사", tags=["공통"], category=category,
        published_at=datetime(2026, 12, 10, tzinfo=timezone.utc), is_synthetic=True,
    )
    return article


def test_cache_reuses_only_common_data_and_preserves_each_reader_and_impression(
    cached_client, fake_db, monkeypatch, capsys,
):
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    reader_a = cached_client.post("/v1/user/anonymous").json()["reader_id"]
    first_conn = fake_db.set(results=[
        [public_article()], [{"article_id": "cache-a", "is_liked": True}],
    ])
    first = cached_client.post("/v1/news/feed", json={}).json()
    second_conn = fake_db.set(results=[[{"article_id": "cache-a", "is_liked": False}]])
    second = cached_client.post("/v1/news/feed", json={}).json()
    cached_client.cookies.clear()
    reader_b = cached_client.post("/v1/user/anonymous").json()["reader_id"]
    third_conn = fake_db.set(results=[[{"article_id": "cache-a", "is_liked": False}]])
    third = cached_client.post("/v1/news/feed", json={}).json()

    assert reader_a != reader_b
    assert [body["items"][0]["is_liked"] for body in (first, second, third)] == [True, False, False]
    assert len({body["request_id"] for body in (first, second, third)}) == 3
    assert len({body["items"][0]["impression_id"] for body in (first, second, third)}) == 3
    assert public.call_count == 1
    for conn, body, reader in ((first_conn, first, reader_a), (second_conn, second, reader_a), (third_conn, third, reader_b)):
        saved = [row for sql, row in conn.executed if "INSERT INTO public.news_impressions" in sql]
        assert len(saved) == 1
        assert saved[0][:5] == (body["items"][0]["impression_id"], body["request_id"], reader, "cache-a", 1)
        assert saved[0][6:] == (None, None, None)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    lookups = [event for event in events if event["event"] == "cache.lookup.completed"]
    assert [event["hit"] for event in lookups] == [False, True, True]
    assert all(event["duration_ms"] >= 0 for event in lookups)
    assert all("reader_id" not in event and "key" not in event for event in lookups)


def test_cache_keys_separate_subcategories(cached_client, fake_db, monkeypatch):
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    for subcategory in ("증권", "부동산"):
        fake_db.set(results=[[public_article()], [{"article_id": "cache-a", "is_liked": False}]])
        assert cached_client.post("/v1/news/feed", json={"category": "경제", "subcategory": subcategory}).status_code == 200
    assert public.call_count == 2


def test_empty_page_is_reused_but_response_id_is_new(cached_client, fake_db, monkeypatch):
    public = Mock(wraps=feed.fetch_public_news)
    save = Mock(wraps=feed.save_news_impressions)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    monkeypatch.setattr(feed, "save_news_impressions", save)
    fake_db.set(results=[[]])
    first = cached_client.post("/v1/news/feed", json={}).json()
    fake_db.set()
    second = cached_client.post("/v1/news/feed", json={}).json()
    assert first["items"] == second["items"] == []
    assert first["next_cursor"] is second["next_cursor"] is None
    assert first["request_id"] != second["request_id"]
    assert public.call_count == 1
    assert save.call_count == 2


def test_following_page_uses_original_cursor_query(cached_client, fake_db, monkeypatch):
    articles = [public_article(f"a-{i}") for i in range(21)]
    fake_db.set(results=[articles, [{"article_id": f"a-{i}", "is_liked": False} for i in range(20)]])
    first = cached_client.post("/v1/news/feed", json={}).json()
    assert len(first["items"]) == 20
    assert first["next_cursor"]["article_id"] == "a-19"
    original = Mock(wraps=feed.fetch_news)
    monkeypatch.setattr(feed, "fetch_news", original)
    row = {**public_article("a-20"), "is_liked": True}
    fake_db.set(results=[[row]])
    response = cached_client.post("/v1/news/feed", json={"cursor": first["next_cursor"]})
    assert response.status_code == 200
    assert response.json()["items"][0]["position"] == 21
    assert response.json()["next_cursor"] is None
    assert original.call_count == 1
    assert original.call_args.kwargs["after"][1] == "a-19"


def test_impression_save_failure_on_hit_still_returns_503(cached_client, fake_db, monkeypatch):
    fake_db.set(results=[[public_article()], [{"article_id": "cache-a", "is_liked": False}]])
    assert cached_client.post("/v1/news/feed", json={}).status_code == 200
    fake_db.set(results=[[{"article_id": "cache-a", "is_liked": False}]])
    monkeypatch.setattr(feed, "save_news_impressions", Mock(side_effect=psycopg.OperationalError("private")))
    response = cached_client.post("/v1/news/feed", json={})
    assert response.status_code == 503
    assert response.json() == {"detail": "뉴스 전송내역 저장에 실패하였습니다."}


def test_like_query_failure_on_hit_does_not_reuse_another_readers_state(cached_client, fake_db):
    fake_db.set(results=[[public_article()], [{"article_id": "cache-a", "is_liked": True}]])
    assert cached_client.post("/v1/news/feed", json={}).status_code == 200
    fake_db.set(error=psycopg.OperationalError("private"))
    response = cached_client.post("/v1/news/feed", json={})
    assert response.status_code == 503
    assert response.json() == {"detail": "뉴스조회에 실패하였습니다."}


def test_failed_public_query_is_retried_next_request(cached_client, fake_db, monkeypatch):
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    fake_db.set(error=psycopg.OperationalError("private"))
    assert cached_client.post("/v1/news/feed", json={}).status_code == 503
    fake_db.set(results=[[]])
    assert cached_client.post("/v1/news/feed", json={}).status_code == 200
    assert public.call_count == 2


def test_missing_article_invalidates_page_and_reloads(cached_client, fake_db, monkeypatch):
    fake_db.set(results=[[public_article()], [{"article_id": "cache-a", "is_liked": False}]])
    assert cached_client.post("/v1/news/feed", json={}).status_code == 200
    fake_db.set(results=[[], [{**public_article("replacement"), "is_liked": False}]])
    response = cached_client.post("/v1/news/feed", json={})
    assert response.status_code == 200
    assert [item["article_id"] for item in response.json()["items"]] == ["replacement"]
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    fake_db.set(results=[[]])
    assert cached_client.post("/v1/news/feed", json={}).status_code == 200
    assert public.call_count == 1


def test_each_app_lifecycle_creates_and_clears_its_cache(fake_db, reader_cookie_settings, monkeypatch):
    monkeypatch.delenv("FEED_CACHE_ENABLED", raising=False)
    with TestClient(main.app, base_url=reader_cookie_settings):
        first = main.app.state.feed_cache
        assert isinstance(first, FeedPageCache)
        first.get_or_load(("latest", None, None, None, 20), lambda: ([], False))
    assert main.app.state.feed_cache is None
    assert first.get_or_load(("latest", None, None, None, 20), lambda: ([], False))[1] is False
    with TestClient(main.app, base_url=reader_cookie_settings):
        assert main.app.state.feed_cache is not first


def test_public_query_matches_original_rows_without_reader_state(postgres_connection):
    insert_articles(postgres_connection, [
        ("a", "이전", "경제", "증권", "2026-12-09T00:00:00Z"),
        ("b", "최근", "경제", "증권", "2026-12-10T00:00:00Z"),
    ])
    repository.set_like(postgres_connection, "reader", "a", True)
    original, more = repository.fetch_news(postgres_connection, "reader", category="경제")
    public, public_more = repository.fetch_public_news(postgres_connection, category="경제")
    assert public == [{key: value for key, value in row.items() if key != "is_liked"} for row in original]
    assert more == public_more
    assert repository.fetch_article_like_states(postgres_connection, "reader", ["a", "b", "missing"]) == {"a": True, "b": False}
    assert repository.fetch_article_like_states(postgres_connection, "other", ["a", "b"]) == {"a": False, "b": False}
    assert repository.fetch_article_like_states(postgres_connection, "reader", []) == {}


def test_new_articles_refresh_after_expiry(
    cached_postgres_client, postgres_connection, cache_clock, monkeypatch,
):
    insert_articles(postgres_connection, [("old", "이전", "경제", None, "2026-12-09T00:00:00Z")])
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    first = cached_postgres_client.post("/v1/news/feed", json={}).json()
    insert_articles(postgres_connection, [("new", "최근", "경제", None, "2026-12-10T00:00:00Z")])
    warm = cached_postgres_client.post("/v1/news/feed", json={}).json()
    assert [row["article_id"] for row in first["items"]] == ["old"]
    assert [row["article_id"] for row in warm["items"]] == ["old"]
    cache_clock[0] = 30
    refreshed = cached_postgres_client.post("/v1/news/feed", json={}).json()
    assert [row["article_id"] for row in refreshed["items"]] == ["new", "old"]
    assert public.call_count == 2


def test_real_like_changes_and_impressions_are_preserved_on_hit(cached_postgres_client, postgres_connection, monkeypatch):
    insert_articles(postgres_connection, [("a", "기사", "경제", None, "2026-12-10T00:00:00Z")])
    reader = cached_postgres_client.post("/v1/user/anonymous").json()["reader_id"]
    public = Mock(wraps=feed.fetch_public_news)
    monkeypatch.setattr(feed, "fetch_public_news", public)
    repository.set_like(postgres_connection, reader, "a", True)
    first = cached_postgres_client.post("/v1/news/feed", json={}).json()
    repository.set_like(postgres_connection, reader, "a", False)
    second = cached_postgres_client.post("/v1/news/feed", json={}).json()
    assert first["items"][0]["is_liked"] is True
    assert second["items"][0]["is_liked"] is False
    assert public.call_count == 1
    rows = postgres_connection.execute("SELECT impression_id::text AS id, request_id::text AS request_id FROM public.news_impressions").fetchall()
    assert {row["id"] for row in rows} == {first["items"][0]["impression_id"], second["items"][0]["impression_id"]}
    assert {row["request_id"] for row in rows} == {first["request_id"], second["request_id"]}


def test_deleted_article_is_not_served_from_cached_page(cached_postgres_client, postgres_connection):
    insert_articles(postgres_connection, [("deleted", "기사", "경제", None, "2026-12-10T00:00:00Z")])
    assert cached_postgres_client.post("/v1/news/feed", json={}).json()["items"]
    postgres_connection.execute("DELETE FROM public.news_articles WHERE id = 'deleted'")
    response = cached_postgres_client.post("/v1/news/feed", json={})
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_cached_impression_write_failure_rolls_back_real_transaction(
    cached_postgres_client, postgres_connection, monkeypatch,
):
    insert_articles(postgres_connection, [("a", "기사", "경제", None, "2026-12-10T00:00:00Z")])
    first = cached_postgres_client.post("/v1/news/feed", json={}).json()
    original_save = feed.save_news_impressions

    @contextmanager
    def transaction():
        with postgres_connection.transaction():
            yield postgres_connection

    def fail_after_insert(*args):
        original_save(*args)
        raise psycopg.OperationalError("private write failure")

    monkeypatch.setattr(feed, "connect", transaction)
    monkeypatch.setattr(feed, "save_news_impressions", fail_after_insert)
    response = cached_postgres_client.post("/v1/news/feed", json={})
    assert response.status_code == 503
    rows = postgres_connection.execute("SELECT impression_id::text AS id FROM public.news_impressions").fetchall()
    assert [row["id"] for row in rows] == [first["items"][0]["impression_id"]]
